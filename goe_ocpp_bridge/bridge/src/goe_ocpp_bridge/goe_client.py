from __future__ import annotations

import abc
import logging
import time

import aiohttp
from typing import Any

from .diagnostics import elapsed_ms, goe_status_summary, log_failure
from .models import ChargerSnapshot

LOGGER = logging.getLogger("goe_ocpp_bridge.diagnostics")


class GoeClient(abc.ABC):
    @abc.abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    @abc.abstractmethod
    async def get_snapshot(self) -> ChargerSnapshot:
        raise NotImplementedError

    @abc.abstractmethod
    async def start_charging(self) -> None:
        raise NotImplementedError

    @abc.abstractmethod
    async def stop_charging(self) -> None:
        raise NotImplementedError


def normalize_host(host: str) -> str:
    host = host.strip().rstrip("/")
    if host.startswith("http://") or host.startswith("https://"):
        return host
    return f"http://{host}"


def number_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def nrg_value(nrg: list, index: int) -> float | None:
    if len(nrg) <= index:
        return None
    return number_or_none(nrg[index])


def nrg_current_a(nrg: list) -> float | None:
    currents = [value / 10 for value in (nrg_value(nrg, index) for index in (4, 5, 6)) if value]
    if not currents:
        return None
    return max(currents)


def nrg_power_w(nrg: list) -> float | None:
    total_power = nrg_value(nrg, 11)
    if total_power is not None:
        return total_power * 10
    phase_powers = [value * 100 for value in (nrg_value(nrg, index) for index in (7, 8, 9)) if value]
    if phase_powers:
        return sum(phase_powers)
    return None


async def request_goe(
    session: aiohttp.ClientSession,
    base_url: str,
    path: str,
    *,
    params: dict | None = None,
    read_status: bool = False,
) -> Any:
    """Trace HTTP request/response timing, without logging URLs or arbitrary bodies."""
    start = time.monotonic()
    LOGGER.debug("go-e HTTP TX GET %s control=%s", path, params is not None)
    try:
        async with session.get(f"{base_url}{path}", params=params) as response:
            LOGGER.debug(
                "go-e HTTP RX GET %s status=%s header_elapsed=%.1fms content_length=%s",
                path, response.status, elapsed_ms(start), response.content_length,
            )
            response.raise_for_status()
            if not read_status:
                return response.status
            data = await response.json(content_type=None)
            if LOGGER.isEnabledFor(logging.DEBUG):
                LOGGER.debug("go-e HTTP JSON %s elapsed=%.1fms %s", path, elapsed_ms(start), goe_status_summary(data))
            if not isinstance(data, dict):
                raise ValueError("go-e status was not a JSON object")
            if not any(key in data for key in ("car", "alw", "err", "nrg", "eto", "dws", "wh", "pwr", "amp", "acu")):
                LOGGER.warning("go-e HTTP %s JSON object has no recognized telemetry fields; check API version/endpoint", path)
            return data
    except Exception as exc:
        log_failure(LOGGER, f"go-e HTTP GET {path} failed after {elapsed_ms(start):.1f}ms", exc, level=logging.DEBUG)
        raise


def log_snapshot(api_version: str, snapshot: ChargerSnapshot, sources: dict, zero_fallbacks: list[str]) -> None:
    if LOGGER.isEnabledFor(logging.DEBUG):
        meter = snapshot.meter
        LOGGER.debug(
            "go-e %s mapped status=%s energy_wh=%s session_energy_wh=%s "
            "power_w=%s current_a=%s voltage_v=%s sources=%s",
            api_version, snapshot.status.value, meter.energy_wh, meter.session_energy_wh,
            meter.power_w, meter.current_a, meter.voltage_v, sources,
        )
        if zero_fallbacks:
            LOGGER.debug(
                "Mapping diagnostic: existing truthiness-based fallback selected another source for zero-valued fields: %s",
                zero_fallbacks,
            )
