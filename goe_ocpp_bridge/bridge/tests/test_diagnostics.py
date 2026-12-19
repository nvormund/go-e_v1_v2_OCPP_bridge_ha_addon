import asyncio
import json
import logging
from pathlib import Path

from aiohttp import web
import pytest
import websockets
import yaml

from goe_ocpp_bridge.config import AppConfig, BridgeConfig, GoeConfig, OcppConfig, load_config
from goe_ocpp_bridge.diagnostics import DiagnosticConnection, endpoint_summary, goe_status_summary, log_failure
from goe_ocpp_bridge.goe_v1 import GoeV1Client, parse_v1_status
from goe_ocpp_bridge.goe_v2 import GoeV2Client, parse_v2_status
from goe_ocpp_bridge.logging_setup import setup_logging
from goe_ocpp_bridge.main import create_goe_client
from goe_ocpp_bridge.models import ChargerStatus
from goe_ocpp_bridge.ocpp_bridge import run_bridge, _wait_session_tasks
from goe_ocpp_bridge.state import StateStore

RAW = {
    "car": "2", "alw": "1", "err": "0", "eto": "123", "dws": "36000",
    "nrg": [230, 231, 229, 0, 100, 110, 120, 0, 0, 0, 0, 720],
    "wifiPassword": "GOE-WIFI-SECRET", "rfid": ["GOE-RFID-SECRET"],
}
DIAG = "goe_ocpp_bridge.diagnostics"


def config(tmp_path, host="127.0.0.1", backend="ws://127.0.0.1:9000/private-path", api="v1"):
    return AppConfig(
        goe=GoeConfig(host=host, api_version=api, timeout_seconds=1),
        ocpp=OcppConfig(backend_url=backend, charge_point_id="test", basic_auth_user="secret-user", basic_auth_password="secret-password"),
        bridge=BridgeConfig(debug_mode=True, meter_interval_seconds=0.1, heartbeat_interval_seconds=1),
        base_dir=tmp_path,
    )


@pytest.mark.parametrize("parser,expected_wh", [(parse_v1_status, 12300), (parse_v2_status, 123)])
def test_mapping_is_unchanged(parser, expected_wh, caplog):
    with caplog.at_level(logging.DEBUG, logger=DIAG):
        snapshot = parser(RAW)
    assert snapshot.status is ChargerStatus.CHARGING
    assert snapshot.meter.energy_wh == expected_wh
    assert snapshot.meter.power_w == 7200
    assert snapshot.meter.current_a == 12
    assert snapshot.meter.voltage_v == 230
    if parser is parse_v1_status:
        assert snapshot.meter.session_energy_wh == 100
    assert "mapped status=Charging" in caplog.text
    assert "GOE-WIFI-SECRET" not in caplog.text
    assert "GOE-RFID-SECRET" not in caplog.text


def test_endpoint_masks_all_secrets():
    summary = endpoint_summary("wss://user:pass@example.org/hide/charger?auth=token#fragment", "charger")
    assert "host=example.org" in summary
    assert "path_ends_with_charge_point_id=True" in summary
    for secret in ("user:", "pass@", "hide", "charger", "token", "fragment"):
        assert secret not in summary


def test_status_allowlist():
    summary = goe_status_summary({**RAW, "amp": "SECRET", "nrg": [1, "SECRET"]})
    assert summary["telemetry"]["eto"] == "123"
    assert summary["telemetry"]["nrg"] == [1, "<str: omitted>"]
    assert "SECRET" not in str(summary)
    assert goe_status_summary([]) == {"unexpected_type": "list"}


class FakeConnection:
    def __init__(self):
        self.sent = []
        self.to_receive = asyncio.Queue()

    async def send(self, message):
        self.sent.append(message)

    async def recv(self):
        return await self.to_receive.get()


@pytest.mark.asyncio
async def test_ocpp_frames_and_callerror_are_correlated_without_secrets(caplog):
    backend = FakeConnection()
    conn = DiagnosticConnection(backend)
    with caplog.at_level(logging.DEBUG, logger=DIAG):
        call = json.dumps([2, "arbitrary-secret-id", "RemoteStartTransaction",
                           {"idTag": "RFID-SECRET", "connectorId": 1, "password": "SECRET"}])
        await backend.to_receive.put(call)
        assert await conn.recv() == call
        reply = json.dumps([3, "arbitrary-secret-id", {"status": "Accepted"}])
        await conn.send(reply)
        assert backend.sent == [reply]
        request = json.dumps([2, "a", "MeterValues", {"connectorId": 1}])
        await conn.send(request)
        error = json.dumps([4, "a", "PropertyConstraintViolation", "PRIVATE-ERROR", {"password": "SECRET"}])
        await backend.to_receive.put(error)
        assert await conn.recv() == error
        await backend.to_receive.put("malformed with SECRET")
        assert await conn.recv() == "malformed with SECRET"
    assert "OCPP RX CALL" in caplog.text
    assert "OCPP TX CALLRESULT" in caplog.text
    assert "OCPP RX CALLERROR" in caplog.text
    assert "action=MeterValues" in caplog.text
    assert "code=PropertyConstraintViolation" in caplog.text
    assert "frame could not be summarized" in caplog.text
    for secret in ("arbitrary-secret-id", "RFID-SECRET", "PRIVATE-ERROR", "SECRET"):
        assert secret not in caplog.text
    assert not conn.pending


def test_exception_text_not_logged(caplog):
    with caplog.at_level(logging.DEBUG, logger=DIAG):
        try:
            raise TimeoutError("wss://user:SECRET@host/?token=PRIVATE")
        except Exception as exc:
            log_failure(logging.getLogger("test"), "HTTP request failed", exc)
    assert "TimeoutError" in caplog.text
    assert "traceback" in caplog.text
    assert "SECRET" not in caplog.text and "PRIVATE" not in caplog.text


def test_logging_setup_controls_debug_and_blocks_raw_lib_logs(tmp_path, capsys):
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    diag = logging.getLogger(DIAG)
    ocpp = logging.getLogger("ocpp")
    ws = logging.getLogger("websockets")
    old_levels = [logger.level for logger in (diag, ocpp, ws)]
    try:
        log_path = tmp_path / "bridge.log"
        setup_logging("WARNING", log_path, True)
        diag.debug("diagnostics activated")
        logging.getLogger("websockets.client").warning("Authorization: Basic SECRET")
        ocpp.error("raw frame contains SECRET")
        handler = next(h for h in root.handlers if hasattr(h, "maxBytes"))
        assert handler.maxBytes == 5 * 1024 * 1024 and handler.backupCount == 3
        assert "diagnostics activated" in log_path.read_text()
        assert "SECRET" not in log_path.read_text()
        assert "SECRET" not in capsys.readouterr().err
        setup_logging("DEBUG", log_path, False)
        diag.debug("disabled diagnostic")
        assert "disabled diagnostic" not in log_path.read_text()
    finally:
        for h in root.handlers:
            h.close()
        root.handlers = old_handlers
        root.setLevel(old_level)
        for logger, level in zip((diag, ocpp, ws), old_levels):
            logger.setLevel(level)


@pytest.mark.asyncio
async def test_session_cleanup():
    cancelled = asyncio.Event()
    started = asyncio.Event()

    async def long_task():
        started.set()
        try:
            await asyncio.sleep(1000)
        finally:
            cancelled.set()

    async def fail():
        await started.wait()
        raise RuntimeError("fail")

    with pytest.raises(RuntimeError):
        await _wait_session_tasks(asyncio.create_task(long_task()), asyncio.create_task(fail()))
    assert cancelled.is_set()


async def _start_http(app):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, f"127.0.0.1:{port}"


@pytest.mark.asyncio
async def test_api_auto_fallback_and_http_failures(tmp_path, caplog):
    app = web.Application()

    async def v2(_):
        return web.Response(status=404)

    async def v1(_):
        return web.json_response(RAW)

    app.router.add_get("/api/status", v2)
    app.router.add_get("/status", v1)
    runner, host = await _start_http(app)
    try:
        with caplog.at_level(logging.DEBUG, logger=DIAG):
            client = await create_goe_client(config(tmp_path, host=host, api="auto"))
            try:
                assert isinstance(client, GoeV1Client)
                assert (await client.get_snapshot()).meter.energy_wh == 12300
            finally:
                await client.close()
        assert "status=404" in caplog.text
        assert "falling back to v1" in caplog.text
        assert "GET /status status=200" in caplog.text
        assert "GOE-WIFI-SECRET" not in caplog.text
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_invalid_http_json(tmp_path, caplog):
    app = web.Application()

    async def invalid(_):
        return web.Response(text="<html>SECRET</html>")

    app.router.add_get("/api/status", invalid)
    runner, host = await _start_http(app)
    client = GoeV2Client(config(tmp_path, host=host).goe)
    try:
        with caplog.at_level(logging.DEBUG, logger=DIAG):
            with pytest.raises(json.JSONDecodeError):
                await client.get_snapshot()
        assert "JSONDecodeError" in caplog.text
        assert "SECRET" not in caplog.text
    finally:
        await client.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("idle", [False, True])
async def test_http_and_ocpp_end_to_end(tmp_path, caplog, idle):
    seen = []
    meter_received = asyncio.Event()
    app = web.Application()

    async def status(_):
        if idle:
            return web.json_response({**RAW, "car": "1", "amp": "16", "nrg": [230] + [0] * 15})
        return web.json_response(RAW)

    app.router.add_get("/status", status)
    runner, host = await _start_http(app)

    async def server(ws):
        async for message in ws:
            kind, identifier, action, payload = json.loads(message)
            assert kind == 2
            seen.append((action, payload))
            result = {}
            if action == "BootNotification":
                result = {"status": "Accepted", "currentTime": "2026-01-01T00:00:00Z", "interval": 1}
            elif action == "Heartbeat":
                result = {"currentTime": "2026-01-01T00:00:00Z"}
            await ws.send(json.dumps([3, identifier, result]))
            if action == "MeterValues":
                meter_received.set()

    try:
        async with websockets.serve(server, "127.0.0.1", 0, subprotocols=["ocpp1.6"]) as backend:
            port = backend.sockets[0].getsockname()[1]
            cfg = config(tmp_path, host=host, backend=f"ws://127.0.0.1:{port}/private-path/test?token=PRIVATE")
            # Suppress the libraries' intentionally raw logs in this test, as in production.
            with caplog.at_level(logging.CRITICAL + 1, logger="websockets"), caplog.at_level(logging.CRITICAL + 1, logger="ocpp"), caplog.at_level(logging.DEBUG, logger=DIAG):
                task = asyncio.create_task(run_bridge(cfg, GoeV1Client(cfg.goe), StateStore(tmp_path / "state.json")))
                try:
                    await asyncio.wait_for(meter_received.wait(), timeout=5)
                    await asyncio.sleep(0.05)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert [action for action, _ in seen][:5] == [
                "BootNotification", "Heartbeat", "StatusNotification", "StatusNotification", "MeterValues",
            ]
            assert seen[3][1]["connectorId"] == 1
            assert seen[3][1]["status"] == ("Available" if idle else "Charging")
            meter = next(payload for action, payload in seen if action == "MeterValues")
            samples = {sample["measurand"]: sample["value"] for sample in meter["meterValue"][0]["sampledValue"]}
            assert samples == {
                "Energy.Active.Import.Register": "12300.0",
                "Power.Active.Import": "0.0" if idle else "7200.0",
                "Current.Import": "0.0" if idle else "12.0",
                "Voltage": "230.0",
            }
            assert "Telemetry cycle 1 begin" in caplog.text
            assert "OCPP RX CALLRESULT" in caplog.text and "action=MeterValues" in caplog.text
            assert "MeterValues response validated" in caplog.text
            assert "Bridge state saved" in caplog.text
            for secret in ("private-path", "secret-user", "secret-password", "PRIVATE", "GOE-WIFI-SECRET"):
                assert secret not in caplog.text
    finally:
        await runner.cleanup()


def test_addon_options_and_defaults(tmp_path):
    addon = Path(__file__).resolve().parents[2]
    data = yaml.safe_load((addon / "config.yaml").read_text())
    assert data["options"]["bridge_debug_mode"] is False
    assert data["schema"]["bridge_debug_mode"] == "bool"
    for lang in ("de", "en"):
        assert "bridge_debug_mode" in yaml.safe_load((addon / "translations" / f"{lang}.yaml").read_text())["configuration"]
    cfg = tmp_path / "config.yaml"
    cfg.write_text("goe: {host: localhost}\nocpp: {backend_url: 'ws://localhost/test', charge_point_id: test}\n")
    assert load_config(cfg).bridge.debug_mode is False


@pytest.mark.parametrize("car,allow,error,expected", [
    ("1", "1", "0", ChargerStatus.AVAILABLE),
    (1, 0, 0, ChargerStatus.AVAILABLE),
    (1, 1, 3, ChargerStatus.FAULTED),
    (2, 0, 0, ChargerStatus.PREPARING),
    (2, 1, 0, ChargerStatus.CHARGING),
])
def test_v1_status(car, allow, error, expected):
    assert parse_v1_status({"car": car, "alw": allow, "err": error}).status == expected


@pytest.mark.parametrize("phases,expected", [
    ([0, "0", 0], 0.0), ([0, 125, 62], 12.5), ([], None),
    ([None, "bad", "nan"], None), ([None, 0, None], 0.0),
])
def test_v1_current_ignores_pwm_limit(phases, expected):
    snap = parse_v1_status({"amp": "16", "nrg": [230, 0, 0, 0] + phases})
    assert snap.meter.current_a == expected


@pytest.mark.asyncio
async def test_active_transaction_energy_calculation(tmp_path, caplog):
    from goe_ocpp_bridge.ocpp_bridge import GoeOcppChargePoint
    from goe_ocpp_bridge.state import BridgeState
    store = StateStore(tmp_path / "state.json")
    store.save(BridgeState(
        active_transaction_id=42, active_id_tag="SECRET-TAG",
        transaction_start_meter_wh=12300, transaction_start_session_wh=100,
    ))
    cfg = config(tmp_path)
    charge_point = GoeOcppChargePoint(cfg, FakeConnection(), None, store)
    with caplog.at_level(logging.DEBUG, logger=DIAG):
        snap = parse_v1_status({**RAW, "dws": "72000"})
        assert charge_point._effective_meter_wh(snap) == 12400
    assert "transaction start + session delta (100.0 Wh)" in caplog.text
    assert "SECRET-TAG" not in caplog.text


@pytest.mark.asyncio
async def test_real_ocpp_callerror_and_remote_safety(tmp_path, caplog):
    from goe_ocpp_bridge.ocpp_bridge import GoeOcppChargePoint
    from goe_ocpp_bridge.state import StateStore
    from ocpp.v16 import call

    class NoControl:
        async def start_charging(self):
            pytest.fail("debugging must not bypass read-only mode")

        async def stop_charging(self):
            pytest.fail("debugging must not bypass read-only mode")

    wire = FakeConnection()
    charge_point = GoeOcppChargePoint(
        config(tmp_path), DiagnosticConnection(wire), NoControl(),
        StateStore(tmp_path / "state.json"),
    )

    async def reply_to_call():
        while not wire.sent:
            await asyncio.sleep(0)
        frame = json.loads(wire.sent[0])
        await wire.to_receive.put(json.dumps([4, frame[1], "InternalError", "SECRET", {}]))

    with caplog.at_level(logging.CRITICAL + 1, logger="ocpp"), caplog.at_level(logging.DEBUG, logger=DIAG):
        receive_task = asyncio.create_task(charge_point.start())
        reply_task = asyncio.create_task(reply_to_call())
        try:
            assert await asyncio.wait_for(charge_point.call(call.HeartbeatPayload()), timeout=2) is None
            start = await charge_point.on_remote_start_transaction("PRIVATE-TAG")
            stop = await charge_point.on_remote_stop_transaction(123)
            assert start.status == stop.status == "Rejected"
        finally:
            receive_task.cancel()
            await asyncio.gather(receive_task, reply_task, return_exceptions=True)
    assert "CALLERROR" in caplog.text and "action=Heartbeat" in caplog.text
    assert "returned no successful response" in caplog.text
    assert "read_only is enabled" in caplog.text
    assert "PRIVATE-TAG" not in caplog.text and "SECRET" not in caplog.text
