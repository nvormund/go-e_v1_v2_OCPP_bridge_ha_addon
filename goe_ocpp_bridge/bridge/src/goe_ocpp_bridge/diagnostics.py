"""Opt-in, privacy-conscious diagnostics for the two bridge interfaces.

Never log complete URLs, headers, arbitrary HTTP bodies or raw OCPP frames.
Diagnostic payloads are summaries; they are not used to drive the charger.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import traceback
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from jsonschema.exceptions import ValidationError
from ocpp.exceptions import OCPPError
from ocpp.v16 import enums as _enums
from websockets.exceptions import ConnectionClosed
from ocpp.v16.enums import Action

LOGGER = logging.getLogger(__name__)
_ACTIONS = {action.value for action in Action}
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_GO_E_FIELDS = ("car", "alw", "err", "nrg", "eto", "dws", "wh", "pwr", "amp", "acu")
_NUMERIC_FIELDS = {
    "connectorId", "transactionId", "meterStart", "meterStop", "interval",
    "value", "reservationId", "stackLevel", "limit",
    "startPeriod", "numberPhases", "duration", "minChargingRate",
}
_CONTAINER_FIELDS = {
    "meterValue", "sampledValue", "idTagInfo", "chargingProfile",
    "chargingSchedule", "chargingSchedulePeriod", "transactionData",
}
_ENUM_FIELDS = {
    "status", "errorCode", "reason", "context", "format", "measurand",
    "unit", "phase", "location", "chargingProfilePurpose", "chargingProfileKind",
    "recurrencyKind", "chargingRateUnit",
}
# Exact protocol values, not arbitrary strings supplied by another party.
_ENUM_VALUES = set()
for _name in (
    "RegistrationStatus", "AuthorizationStatus", "RemoteStartStopStatus",
    "ChargePointStatus", "ChargePointErrorCode", "Reason", "ReadingContext",
    "ValueFormat", "Measurand", "UnitOfMeasure", "Phase", "Location",
    "ChargingProfilePurposeType", "ChargingProfileKindType", "RecurrencyKindType",
    "ChargingRateUnitType",
):
    _enum = getattr(_enums, _name, None)
    if _enum is not None:
        _ENUM_VALUES.update(member.value for member in _enum)
_ERROR_CODES = {
    "NotImplemented", "NotSupported", "InternalError", "ProtocolError",
    "SecurityError", "FormationViolation", "FormatViolation",
    "PropertyConstraintViolation", "OccurenceConstraintViolation",
    "OccurrenceConstraintViolation", "TypeConstraintViolation", "GenericError",
}


def elapsed_ms(start: float) -> float:
    return (time.monotonic() - start) * 1000


def endpoint_summary(url: str, charge_point_id: str | None = None) -> str:
    """Identify the destination without exposing path, query or credentials."""
    try:
        parts = urlsplit(url)
        path_parts = [part for part in parts.path.split("/") if part]
        result = (
            f"scheme={parts.scheme} host={parts.hostname} port={parts.port or 'default'} "
            f"path_segments={len(path_parts)} query_present={bool(parts.query)} "
            f"url_credentials_present={parts.username is not None}"
        )
        if charge_point_id is not None:
            result += f" path_ends_with_charge_point_id={bool(path_parts and unquote(path_parts[-1]) == charge_point_id)}"
        return result
    except ValueError:
        return "invalid URL (contents omitted)"


def failure_details(exc: BaseException) -> str:
    """Describe exception categories without logging potentially secret text."""
    details = []
    visited = set()
    while exc is not None and id(exc) not in visited and len(visited) < 5:
        visited.add(id(exc))
        info = [type(exc).__name__]
        for name in ("status", "status_code", "errno", "verify_code"):
            try:
                value = getattr(exc, name, None)
                if isinstance(value, int):
                    info.append(f"{name}={value}")
            except Exception:
                pass
        if isinstance(exc, OCPPError) and getattr(exc, "code", None) in _ERROR_CODES:
            info.append(f"code={exc.code}")
        elif isinstance(exc, ConnectionClosed):
            info.append(f"received_close_code={exc.rcvd.code if exc.rcvd else 'none'}")
            info.append(f"sent_close_code={exc.sent.code if exc.sent else 'none'}")
        if isinstance(exc, ValidationError):
            # Report the schema location and failed validation rule, not the
            # invalid instance (which could contain credentials or RFID tags).
            safe_keys = _NUMERIC_FIELDS | _ENUM_FIELDS | _CONTAINER_FIELDS | {
                "idTag", "parentIdTag", "timestamp", "currentTime", "expiryDate",
                "chargePointVendor", "chargePointModel", "firmwareVersion",
            }
            path = ".".join(str(item) if isinstance(item, int) or item in safe_keys else "<field>"
                            for item in exc.absolute_path)
            if exc.validator in {"required", "type", "enum", "format", "minimum", "maximum",
                                 "minItems", "maxItems", "minLength", "maxLength", "additionalProperties"}:
                info.append(f"schema_validator={exc.validator} schema_path={path or '<root>'}")
        details.append(" ".join(info))
        exc = exc.__cause__ or exc.__context__
    return " <- ".join(details)


def log_failure(logger: logging.Logger, label: str, exc: BaseException, *, level: int = logging.ERROR) -> None:
    logger.log(level, "%s: %s", label, failure_details(exc))
    if LOGGER.isEnabledFor(logging.DEBUG):
        frames = traceback.extract_tb(exc.__traceback__)
        # File, line and function are useful; source lines and exception text
        # can contain passwords, URLs or full OCPP payloads.
        LOGGER.debug("%s traceback: %s", label, " -> ".join(
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames
        ))


def _numeric(value: Any) -> Any:
    if value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and len(value) <= 40 and _NUMBER.fullmatch(value):
        return value
    return f"<{type(value).__name__}: omitted>"


def goe_status_summary(data: Any) -> dict:
    if not isinstance(data, dict):
        return {"unexpected_type": type(data).__name__}
    fields = {}
    for key in _GO_E_FIELDS:
        if key not in data:
            continue
        value = data[key]
        fields[key] = (
            [_numeric(item) for item in value[:32]]
            if key == "nrg" and isinstance(value, list) else _numeric(value)
        )
    return {"field_count": len(data), "telemetry": fields,
            "missing_telemetry_fields": [key for key in _GO_E_FIELDS if key not in data]}


def _safe_payload(data: Any, depth: int = 0) -> Any:
    if depth > 7:
        return "<depth limit>"
    if isinstance(data, list):
        result = [_safe_payload(item, depth + 1) for item in data[:16]]
        if len(data) > 16:
            result.append(f"<{len(data) - 16} more entries omitted>")
        return result
    if not isinstance(data, dict):
        return f"<{type(data).__name__}: omitted>"
    result = {}
    omitted = 0
    for key, value in data.items():
        if key in {"idTag", "parentIdTag"}:
            result[key] = "<redacted>"
        elif key in _NUMERIC_FIELDS:
            result[key] = _numeric(value)
        elif key in _ENUM_FIELDS:
            result[key] = value if isinstance(value, str) and value in _ENUM_VALUES else "<unknown/omitted>"
        elif key in {"timestamp", "currentTime", "expiryDate"}:
            result[key] = value if isinstance(value, str) and len(value) <= 40 and re.fullmatch(r"[0-9TtZz:.+\-]+", value) else "<omitted>"
        elif key in {"chargePointModel", "chargePointVendor", "firmwareVersion"} and value in ("go-eCharger", "go-e", "unknown"):
            result[key] = value
        elif key in _CONTAINER_FIELDS:
            result[key] = _safe_payload(value, depth + 1)
        else:
            omitted += 1
    if omitted:
        result["_other_fields_omitted"] = omitted
    return result


def _message_id(value: str) -> str:
    # Keep normal UUIDs for correlation with backend logs; hash external IDs
    # because they can contain arbitrary strings.
    return value if _UUID.fullmatch(value) else "sha256:" + hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


class DiagnosticConnection:
    """Wrap send/recv without changing the bytes passed to the OCPP library."""

    def __init__(self, connection: Any):
        self.connection = connection
        self.pending: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()

    async def send(self, message: Any) -> None:
        self._observe("TX", message)
        await self.connection.send(message)

    async def recv(self) -> Any:
        message = await self.connection.recv()
        self._observe("RX", message)
        return message

    def _observe(self, direction: str, message: Any) -> None:
        try:
            frame = json.loads(message)
            if not isinstance(frame, list) or len(frame) < 3 or not isinstance(frame[1], str):
                raise ValueError("invalid frame shape")
            kind, raw_id = frame[:2]
            identifier = _message_id(raw_id)
            if kind == 2 and len(frame) == 4 and isinstance(frame[2], str):
                action = frame[2] if frame[2] in _ACTIONS else "<unknown action>"
                self.pending[(direction, raw_id)] = (action, time.monotonic())
                # Bounded even when calls time out or invalid requests arrive.
                while len(self.pending) > 256:
                    self.pending.popitem(last=False)
                if LOGGER.isEnabledFor(logging.DEBUG):
                    LOGGER.debug("OCPP %s CALL id=%s action=%s payload=%s", direction, identifier, action, _safe_payload(frame[3]))
            elif (kind == 3 and len(frame) == 3) or (kind == 4 and len(frame) == 5):
                origin = "TX" if direction == "RX" else "RX"
                pending = self.pending.pop((origin, raw_id), None)
                action, latency = (pending[0], f"{elapsed_ms(pending[1]):.1f}ms") if pending else ("<unmatched>", "unknown")
                if pending is None:
                    LOGGER.warning("OCPP %s response with unmatched id=%s", direction, identifier)
                if kind == 4:
                    code = frame[2] if isinstance(frame[2], str) and frame[2] in _ERROR_CODES else "<unknown>"
                    LOGGER.warning("OCPP %s CALLERROR id=%s action=%s elapsed=%s code=%s (description/details omitted)", direction, identifier, action, latency, code)
                elif LOGGER.isEnabledFor(logging.DEBUG):
                    LOGGER.debug("OCPP %s CALLRESULT id=%s action=%s elapsed=%s payload=%s", direction, identifier, action, latency, _safe_payload(frame[2]))
            else:
                raise ValueError("invalid frame type or length")
        except Exception as exc:
            # Diagnostics must not block or replace the original wire message.
            LOGGER.warning("OCPP %s frame could not be summarized: %s (raw frame omitted)", direction, type(exc).__name__)
