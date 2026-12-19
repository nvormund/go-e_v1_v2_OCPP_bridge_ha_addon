from __future__ import annotations

import math

import aiohttp

from .config import GoeConfig
from .goe_client import GoeClient, log_snapshot, normalize_host, nrg_value, nrg_power_w, number_or_none, request_goe
from .models import ChargerSnapshot, ChargerStatus, MeterReading, utc_now


class GoeV1Client(GoeClient):
    def __init__(self, config: GoeConfig):
        self.base_url = normalize_host(config.host)
        timeout = aiohttp.ClientTimeout(total=config.timeout_seconds)
        self.session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        await self.session.close()

    async def get_snapshot(self) -> ChargerSnapshot:
        data = await request_goe(self.session, self.base_url, "/status", read_status=True)
        return parse_v1_status(data)

    async def start_charging(self) -> None:
        await self._set("alw", "1")

    async def stop_charging(self) -> None:
        await self._set("alw", "0")

    async def _set(self, key: str, value: str) -> None:
        await request_goe(self.session, self.base_url, "/mqtt", params={"payload": f"{key}={value}"})


def parse_v1_status(data: dict) -> ChargerSnapshot:
    car_state = str(data.get("car", "0"))
    allow = str(data.get("alw", "0"))
    error = str(data.get("err", "0"))
    active_status = None
    if error not in {"0", "None", "none", ""}:
        status = ChargerStatus.FAULTED
    elif car_state == "2" and allow == "1":
        status = ChargerStatus.CHARGING
    elif car_state == "2":
        status = ChargerStatus.PREPARING
    elif car_state in {"3", "4"}:
        status = ChargerStatus.PREPARING if car_state == "3" else ChargerStatus.FINISHING
        active_status = ChargerStatus.SUSPENDED_EV if allow == "1" else ChargerStatus.SUSPENDED_EVSE
    else:
        status = ChargerStatus.AVAILABLE

    nrg = data.get("nrg") if isinstance(data.get("nrg"), list) else []
    voltage = number_or_none(nrg[0]) if len(nrg) > 0 else None
    # amp is the PWM limit. Only measured currents belong in Current.Import.
    phases = (nrg_value(nrg, index) for index in (4, 5, 6))
    current = max(
        (value / 10 for value in phases if value is not None and math.isfinite(value) and value >= 0),
        default=None,
    )
    energy_wh = v1_total_energy_wh(data)
    session_energy_wh = v1_session_energy_wh(data)
    raw_power = number_or_none(data.get("pwr"))
    power_w = raw_power or nrg_power_w(nrg)

    snapshot = ChargerSnapshot(
        status=status,
        meter=MeterReading(
            timestamp=utc_now(),
            energy_wh=energy_wh,
            session_energy_wh=session_energy_wh,
            power_w=power_w,
            current_a=current,
            voltage_v=voltage,
        ),
        raw=data,
        active_transaction_status=active_status,
    )

    log_snapshot("v1", snapshot, {
        "status": "car/alw/err",
        "car_api_v1_meaning": {"1": "ready/no vehicle", "2": "charging", "3": "waiting", "4": "finished/vehicle connected"}.get(car_state, "unknown"),
        "energy_wh": "eto * 100" if number_or_none(data.get("eto")) is not None else "wh",
        "session_energy_wh": "dws / 360",
        "power_w": "pwr" if raw_power else ("nrg[11] * 10" if number_or_none(nrg[11] if len(nrg) > 11 else None) is not None else "nrg[7..9] phase powers"),
        "current_a": "nrg[4..6] / 10 (max)" if current is not None else "missing phase measurements (amp is a limit)",
        "voltage_v": "nrg[0]",
    }, ["pwr"] if raw_power == 0 else [])
    return snapshot


def v1_total_energy_wh(data: dict) -> float | None:
    eto = number_or_none(data.get("eto"))
    if eto is not None:
        return eto * 100

    wh = number_or_none(data.get("wh"))
    if wh is not None:
        return wh

    return None


def v1_session_energy_wh(data: dict) -> float | None:
    dws = number_or_none(data.get("dws"))
    if dws is not None:
        return dws / 360

    return None
