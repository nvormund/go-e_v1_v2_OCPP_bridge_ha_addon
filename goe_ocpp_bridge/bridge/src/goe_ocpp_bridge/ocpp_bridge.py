from __future__ import annotations

import asyncio
import base64
import logging
import time
from datetime import timezone
from typing import Any

import websockets
from ocpp.routing import on
from ocpp.v16 import ChargePoint as OcppChargePoint
from ocpp.v16 import call, call_result
from ocpp.v16.enums import RegistrationStatus, Reason

from . import archive
from .config import AppConfig
from .diagnostics import DiagnosticConnection, elapsed_ms, endpoint_summary, log_failure
from .goe_client import GoeClient
from .models import ChargerSnapshot
from .safety import may_remote_start, may_remote_stop
from .state import BridgeState, StateStore

LOGGER = logging.getLogger(__name__)
DIAG = logging.getLogger("goe_ocpp_bridge.diagnostics")


class GoeOcppChargePoint(OcppChargePoint):
    def __init__(self, config: AppConfig, connection: Any, goe_client: GoeClient, state_store: StateStore):
        super().__init__(config.ocpp.charge_point_id, connection)
        self.config = config
        self.goe_client = goe_client
        self.state_store = state_store
        self.state = state_store.load()
        self.heartbeat_interval_seconds = config.bridge.heartbeat_interval_seconds

    async def call(self, payload, suppress=True, unique_id=None):
        """Report delivery and response-validation failures without changing OCPP semantics."""
        action = type(payload).__name__.removesuffix("Payload")
        started = time.monotonic()
        fields = archive.outgoing(action, payload)
        try:
            response = await super().call(payload, suppress=suppress, unique_id=unique_id)
        except Exception as exc:
            archive.result(fields, "failed", elapsed_ms(started))
            log_failure(LOGGER, f"OCPP {action} failed after {elapsed_ms(started):.1f}ms", exc)
            raise
        archive.result(fields, "confirmed" if response is not None else "call_error", elapsed_ms(started), response)
        if response is None:
            LOGGER.warning("OCPP %s returned no successful response (CALLERROR suppressed by library)", action)
        else:
            DIAG.debug("OCPP %s response validated after %.1fms (including wait for call lock)", action, elapsed_ms(started))
        return response

    async def boot(self) -> None:
        while True:
            request = call.BootNotificationPayload(
                charge_point_model="go-eCharger",
                charge_point_vendor="go-e",
                firmware_version="unknown",
            )
            response = await self.call(request)
            LOGGER.info("BootNotification response: status=%s interval=%s", _enum_value(response.status), response.interval)

            if response.interval:
                self.heartbeat_interval_seconds = response.interval
                LOGGER.info("Using backend heartbeat interval: %s seconds", response.interval)

            status = _enum_value(response.status)
            if status == RegistrationStatus.accepted.value:
                return

            if status == RegistrationStatus.pending.value:
                retry_seconds = response.interval or self.config.bridge.reconnect_interval_seconds
                LOGGER.warning("BootNotification is pending. Retrying in %.1f seconds", retry_seconds)
                await asyncio.sleep(retry_seconds)
                continue

            raise RuntimeError(f"BootNotification was rejected by backend: {status}")

    async def send_heartbeat(self) -> None:
        response = await self.call(call.HeartbeatPayload())
        DIAG.debug("Heartbeat completed; successful_response=%s", response is not None)

    async def send_status(self, snapshot: ChargerSnapshot) -> None:
        status = snapshot.status
        if self.state.active_transaction_id is not None and snapshot.active_transaction_status is not None:
            status = snapshot.active_transaction_status
        archive.observe(snapshot, status.value, self.config.ocpp.connector_id)
        DIAG.debug(
            "Status mapping previous=%s current=%s connector=%s; connector 0=Available; errorCode=NoError",
            self.state.last_status, status.value, self.config.ocpp.connector_id,
        )
        if status.value == "Faulted":
            DIAG.debug("Faulted status currently uses the existing NoError mapping; raw go-e err is in HTTP diagnostics")
        await self.call(
            call.StatusNotificationPayload(
                connector_id=0,
                error_code="NoError",
                status="Available",
            )
        )
        await self.call(
            call.StatusNotificationPayload(
                connector_id=self.config.ocpp.connector_id,
                error_code="NoError",
                status=status.value,
            )
        )
        self.state.last_status = status.value
        self.state_store.save(self.state)

    async def send_meter_values(self, snapshot: ChargerSnapshot) -> None:
        options = self.config.bridge
        mode = options.meter_values_mode
        if mode == "disabled" or (mode == "transaction_only" and self.state.active_transaction_id is None):
            DIAG.debug("Skipping MeterValues mode=%s transaction_active=%s",
                       mode, self.state.active_transaction_id is not None)
            return
        sampled_values = []
        meter = snapshot.meter
        effective_energy_wh = self._effective_meter_wh(snapshot)
        DIAG.debug(
            "MeterValues inputs: register_wh=%s session_wh=%s effective_register_wh=%s "
            "last_meter_wh=%s transaction_id=%s start_meter_wh=%s start_session_wh=%s",
            meter.energy_wh, meter.session_energy_wh, effective_energy_wh,
            self.state.last_meter_wh, self.state.active_transaction_id,
            self.state.transaction_start_meter_wh, self.state.transaction_start_session_wh,
        )
        if effective_energy_wh is not None:
            sampled_values.append(
                {
                    "value": (str(round(effective_energy_wh)) if options.meter_values_integer_wh
                              else str(round(effective_energy_wh, 3))),
                    "context": "Sample.Periodic",
                    "format": "Raw",
                    "measurand": "Energy.Active.Import.Register",
                    "unit": "Wh",
                }
            )
            self.state.last_meter_wh = effective_energy_wh
        if not options.meter_values_energy_only and meter.power_w is not None:
            sampled_values.append(
                {
                    "value": str(round(meter.power_w, 3)),
                    "context": "Sample.Periodic",
                    "format": "Raw",
                    "measurand": "Power.Active.Import",
                    "unit": "W",
                }
            )
        if not options.meter_values_energy_only and meter.current_a is not None:
            sampled_values.append(
                {
                    "value": str(round(meter.current_a, 3)),
                    "context": "Sample.Periodic",
                    "format": "Raw",
                    "measurand": "Current.Import",
                    "unit": "A",
                }
            )
        if not options.meter_values_energy_only and meter.voltage_v is not None:
            sampled_values.append(
                {
                    "value": str(round(meter.voltage_v, 3)),
                    "context": "Sample.Periodic",
                    "format": "Raw",
                    "measurand": "Voltage",
                    "unit": "V",
                }
            )
        if options.meter_values_energy_only and not sampled_values:
            DIAG.debug("Skipping MeterValues energy_only: no energy register")
            return
        missing = [name for name, value in (
            ("Energy.Active.Import.Register", effective_energy_wh),
            ("Power.Active.Import", meter.power_w),
            ("Current.Import", meter.current_a),
            ("Voltage", meter.voltage_v),
        ) if value is None and (not options.meter_values_energy_only or name == "Energy.Active.Import.Register")]
        DIAG.debug("MeterValues configured connector=%s samples=%s omitted_missing=%s",
                   self.config.ocpp.connector_id, len(sampled_values), missing)
        if not sampled_values:
            LOGGER.warning("No meter values available in go-e snapshot; skipping MeterValues")
            return

        timestamp = meter.timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        await self.call(
            call.MeterValuesPayload(
                connector_id=self.config.ocpp.connector_id,
                meter_value=[{"timestamp": timestamp, "sampledValue": sampled_values}],
                transaction_id=self.state.active_transaction_id,
            )
        )
        self.state_store.save(self.state)

    async def start_transaction(self, id_tag: str) -> None:
        snapshot = await self.goe_client.get_snapshot()
        meter_start = _meter_wh_as_int(snapshot.meter.energy_wh, self.state.last_meter_wh)
        timestamp = _timestamp(snapshot)

        response = await self.call(
            call.StartTransactionPayload(
                connector_id=self.config.ocpp.connector_id,
                id_tag=id_tag,
                meter_start=meter_start,
                timestamp=timestamp,
            )
        )

        self.state.active_transaction_id = response.transaction_id
        self.state.active_id_tag = id_tag
        self.state.transaction_start_meter_wh = float(meter_start)
        self.state.transaction_start_session_wh = snapshot.meter.session_energy_wh
        self.state.last_meter_wh = snapshot.meter.energy_wh
        self.state_store.save(self.state)
        DIAG.debug("StartTransaction result: transaction_id=%s id_tag_status=%s meter_start=%s",
                   response.transaction_id, response.id_tag_info.get("status") if isinstance(response.id_tag_info, dict) else None, meter_start)
        LOGGER.info("StartTransaction response with transactionId=%s", response.transaction_id)

    async def stop_transaction(
        self,
        transaction_id: int | None = None,
        reason: Reason = Reason.remote,
        snapshot: ChargerSnapshot | None = None,
    ) -> None:
        snapshot = snapshot or await self.goe_client.get_snapshot()
        meter_stop = _meter_wh_as_int(self._effective_meter_wh(snapshot), snapshot.meter.energy_wh, self.state.last_meter_wh)
        ocpp_transaction_id = transaction_id or self.state.active_transaction_id
        if ocpp_transaction_id is None:
            LOGGER.warning("StopTransaction skipped because no transaction id is known")
            return

        response = await self.call(
            call.StopTransactionPayload(
                transaction_id=ocpp_transaction_id,
                meter_stop=meter_stop,
                timestamp=_timestamp(snapshot),
                reason=reason,
                id_tag=self.state.active_id_tag,
            )
        )

        LOGGER.info("StopTransaction response for transactionId=%s; successful_response=%s", ocpp_transaction_id, response is not None)
        self.state.active_transaction_id = None
        self.state.active_id_tag = None
        self.state.transaction_start_meter_wh = None
        self.state.transaction_start_session_wh = None
        self.state.last_meter_wh = snapshot.meter.energy_wh
        self.state_store.save(self.state)

    @on("RemoteStartTransaction")
    async def on_remote_start_transaction(self, id_tag: str, **kwargs: Any) -> call_result.RemoteStartTransactionPayload:
        decision = may_remote_start(self.config.bridge)
        archive.record("remote_start", allowed=decision.allowed)
        if not decision.allowed:
            LOGGER.warning("RemoteStartTransaction rejected: %s", decision.reason)
            return call_result.RemoteStartTransactionPayload(status="Rejected")

        LOGGER.info("RemoteStartTransaction accepted; idTag omitted")
        asyncio.create_task(self._handle_remote_start(id_tag), name="remote-start-transaction")
        return call_result.RemoteStartTransactionPayload(status="Accepted")

    @on("RemoteStopTransaction")
    async def on_remote_stop_transaction(self, transaction_id: int, **kwargs: Any) -> call_result.RemoteStopTransactionPayload:
        decision = may_remote_stop(self.config.bridge)
        archive.record("remote_stop", allowed=decision.allowed)
        if not decision.allowed:
            LOGGER.warning("RemoteStopTransaction rejected: %s; transactionId=%s", decision.reason, transaction_id)
            return call_result.RemoteStopTransactionPayload(status="Rejected")

        LOGGER.info("RemoteStopTransaction accepted for transactionId=%s", transaction_id)
        asyncio.create_task(self._handle_remote_stop(transaction_id), name="remote-stop-transaction")
        return call_result.RemoteStopTransactionPayload(status="Accepted")

    async def _handle_remote_start(self, id_tag: str) -> None:
        try:
            await self.goe_client.start_charging()
            await self.start_transaction(id_tag)
        except Exception as exc:
            log_failure(LOGGER, "Failed to execute RemoteStartTransaction workflow", exc)

    async def _handle_remote_stop(self, transaction_id: int) -> None:
        try:
            snapshot = await self.goe_client.get_snapshot()
            await self.goe_client.stop_charging()
            await self.stop_transaction(transaction_id, Reason.remote, snapshot)
        except Exception as exc:
            log_failure(LOGGER, "Failed to execute RemoteStopTransaction workflow", exc)

    def _effective_meter_wh(self, snapshot: ChargerSnapshot) -> float | None:
        meter = snapshot.meter
        if (
            self.state.active_transaction_id is not None
            and self.state.transaction_start_meter_wh is not None
            and self.state.transaction_start_session_wh is not None
            and meter.session_energy_wh is not None
        ):
            session_delta = max(0.0, meter.session_energy_wh - self.state.transaction_start_session_wh)
            DIAG.debug("Register source: transaction start + session delta (%s Wh)", session_delta)
            if meter.session_energy_wh < self.state.transaction_start_session_wh:
                DIAG.debug("Session counter fell below start counter; existing calculation clamps delta to zero")
            return self.state.transaction_start_meter_wh + session_delta
        DIAG.debug("Register source: go-e total energy register")
        return meter.energy_wh


async def run_bridge(config: AppConfig, goe_client: GoeClient, state_store: StateStore) -> None:
    started = time.monotonic()
    try:
        LOGGER.info("Connecting to OCPP backend: %s", endpoint_summary(config.ocpp.backend_url, config.ocpp.charge_point_id))
        DIAG.debug("WebSocket handshake requested subprotocol=ocpp1.6 basic_auth=%s", bool(config.ocpp.basic_auth_user))
        async with _connect_websocket(config) as websocket:
            archive.record("connected")
            LOGGER.info("WebSocket connected; negotiated OCPP subprotocol=%s elapsed=%.1fms",
                        "ocpp1.6" if websocket.subprotocol == "ocpp1.6" else "<none/unexpected>",
                        elapsed_ms(started))
            if websocket.subprotocol != "ocpp1.6":
                LOGGER.warning("Backend did not negotiate the requested ocpp1.6 WebSocket subprotocol")
            charge_point = GoeOcppChargePoint(config, DiagnosticConnection(websocket), goe_client, state_store)
            try:
                await _wait_session_tasks(
                    asyncio.create_task(charge_point.start(), name="ocpp-receive"),
                    asyncio.create_task(_run_session(charge_point), name="ocpp-session"),
                )
            finally:
                if config.bridge.debug_mode and config.bridge.debug_close_reason:
                    DIAG.debug("WebSocket close reason=%s", safe_close_reason(websocket.close_reason))
                DIAG.debug("WebSocket session ending; close_code=%s latency_seconds=%s",
                           websocket.close_code, websocket.latency)
    finally:
        LOGGER.info("Closing go-e client after OCPP session ended")
        await goe_client.close()


async def _run_session(charge_point: GoeOcppChargePoint) -> None:
    await charge_point.boot()
    LOGGER.info("OCPP boot completed; starting heartbeat and telemetry")
    await charge_point.send_heartbeat()
    await _run_periodic_tasks(charge_point)


async def _wait_session_tasks(*tasks: asyncio.Task) -> None:
    # Observe receive-loop failures even during boot, and do not leave old
    # periodic tasks running when a session fails or is cancelled.
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def safe_close_reason(reason: str | None) -> str:
    # Peer-supplied strings may contain credentials. Only emit known literals.
    if not reason:
        return "<none>"
    if reason in ("Setup connection closed", "Policy Violation", "Unauthorized",
                  "Forbidden", "Invalid credentials", "Normal closure"):
        return reason
    return "<redacted>"


def _connect_websocket(config: AppConfig):
    headers = _auth_headers(config)
    connect_kwargs = {
        "subprotocols": ["ocpp1.6"],
        "ping_interval": config.bridge.websocket_ping_interval_seconds,
        "ping_timeout": config.bridge.websocket_ping_timeout_seconds,
    }
    if headers:
        connect_kwargs["extra_headers"] = headers
    try:
        return websockets.connect(config.ocpp.backend_url, **connect_kwargs)
    except TypeError:
        if headers:
            connect_kwargs.pop("extra_headers", None)
            connect_kwargs["additional_headers"] = headers
        return websockets.connect(config.ocpp.backend_url, **connect_kwargs)


async def _run_periodic_tasks(charge_point: GoeOcppChargePoint) -> None:
    heartbeat_task = asyncio.create_task(_heartbeat_loop(charge_point), name="heartbeat-loop")
    meter_task = asyncio.create_task(_meter_loop(charge_point), name="meter-loop")
    await _wait_session_tasks(heartbeat_task, meter_task)


async def _heartbeat_loop(charge_point: GoeOcppChargePoint) -> None:
    while True:
        await asyncio.sleep(charge_point.heartbeat_interval_seconds)
        await charge_point.send_heartbeat()


async def _meter_loop(charge_point: GoeOcppChargePoint) -> None:
    cycle = 0
    while True:
        cycle += 1
        started = time.monotonic()
        stage = "go-e status HTTP / parsing"
        DIAG.debug("Telemetry cycle %s begin", cycle)
        try:
            snapshot = await charge_point.goe_client.get_snapshot()
            stage = "OCPP StatusNotification"
            await charge_point.send_status(snapshot)
            stage = "OCPP MeterValues"
            await charge_point.send_meter_values(snapshot)
            DIAG.debug("Telemetry cycle %s finished elapsed=%.1fms", cycle, elapsed_ms(started))
        except Exception as exc:
            archive.record("telemetry_error", stage=stage)
            log_failure(LOGGER, f"Telemetry cycle {cycle} failed at {stage} after {elapsed_ms(started):.1f}ms", exc)
        await asyncio.sleep(charge_point.config.bridge.meter_interval_seconds)


def _auth_headers(config: AppConfig) -> dict[str, str]:
    user = config.ocpp.basic_auth_user
    password = config.ocpp.basic_auth_password
    if not user:
        return {}
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _timestamp(snapshot: ChargerSnapshot) -> str:
    return snapshot.meter.timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _meter_wh_as_int(*values: float | None) -> int:
    for value in values:
        if value is not None:
            return int(round(value))
    return 0


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)
