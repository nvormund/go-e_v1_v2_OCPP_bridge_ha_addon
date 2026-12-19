import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import websockets
import yaml

from goe_ocpp_bridge.config import AppConfig, BridgeConfig, GoeConfig, OcppConfig, load_config
from goe_ocpp_bridge.goe_v1 import parse_v1_status
from goe_ocpp_bridge.ocpp_bridge import GoeOcppChargePoint, run_bridge, safe_close_reason
from goe_ocpp_bridge.state import StateStore, BridgeState


def config(tmp_path, url, mode, **kwargs):
    return AppConfig(GoeConfig("localhost"), OcppConfig(backend_url=url, charge_point_id="test"),
                     BridgeConfig(debug_mode=True, meter_interval_seconds=0.03,
                                  meter_values_mode=mode, **kwargs), tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,tx,expect", [
    ("disabled", None, False), ("disabled", 42, False),
    ("transaction_only", None, False), ("transaction_only", 0, True),
    ("always", None, True),
])
async def test_wire_modes(tmp_path, mode, tx, expect, caplog):
    seen = []
    store = StateStore(tmp_path / "state.json")
    store.save(BridgeState(active_transaction_id=tx))
    client = AsyncMock()
    client.get_snapshot.return_value = parse_v1_status({"car": "2", "alw": "1", "eto": "20"})

    async def server(ws):
        async for message in ws:
            _, mid, action, payload = json.loads(message)
            seen.append((action, payload))
            result = {}
            if action in ("BootNotification", "Heartbeat"):
                result["currentTime"] = "2026-01-01T00:00:00Z"
            if action == "BootNotification":
                result.update(status="Accepted", interval=1)
            await ws.send(json.dumps([3, mid, result]))
            if action == "StatusNotification" and sum(a == action for a, _ in seen) == 5:
                await ws.close(code=1008, reason="Setup connection closed")
                return

    with caplog.at_level(logging.DEBUG, logger="goe_ocpp_bridge.diagnostics"):
        async with websockets.serve(server, "127.0.0.1", 0, subprotocols=["ocpp1.6"]) as backend:
            cfg = config(tmp_path, f"ws://127.0.0.1:{backend.sockets[0].getsockname()[1]}/test", mode)
            with pytest.raises(websockets.exceptions.ConnectionClosedError):
                await asyncio.wait_for(run_bridge(cfg, client, store), 4)
    assert [a for a, _ in seen][:2] == ["BootNotification", "Heartbeat"]
    assert [p["connectorId"] for a, p in seen if a == "StatusNotification"] == [0, 1, 0, 1, 0]
    meters = [p for a, p in seen if a == "MeterValues"]
    assert len(meters) == (2 if expect else 0)
    assert all(p.get("transactionId") == tx for p in meters)
    assert "WebSocket close reason=Setup connection closed" in caplog.text
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_transaction_start_stop_and_filters(tmp_path):
    cfg = config(tmp_path, "ws://localhost", "transaction_only",
                 meter_values_energy_only=True, meter_values_integer_wh=True)
    cp = GoeOcppChargePoint(cfg, None, AsyncMock(), StateStore(tmp_path / "state.json"))
    cp.call = AsyncMock()
    snap = parse_v1_status({"wh": 123.8, "pwr": 1024})
    await cp.send_meter_values(snap)
    cp.call.assert_not_awaited()
    cp.state.active_transaction_id = 18
    await cp.send_meter_values(parse_v1_status({"pwr": 1024}))
    cp.call.assert_not_awaited()
    await cp.send_meter_values(snap)
    msg = cp.call.await_args.args[0]
    assert msg.transaction_id == 18
    sample, = msg.meter_value[0]["sampledValue"]
    assert sample["value"] == "124" and sample["unit"] == "Wh"
    assert cp.state.last_meter_wh == 123.8
    cp.state.active_transaction_id = None
    await cp.send_meter_values(snap)
    cp.call.assert_awaited_once()


def test_config_validation_and_redaction():
    assert safe_close_reason("Unauthorized: secret") == "<redacted>"
    assert safe_close_reason(None) == "<none>"
    with pytest.raises(ValueError):
        BridgeConfig(meter_values_mode="typo")
    with pytest.raises(ValueError):
        BridgeConfig(meter_values_integer_wh="false")


@pytest.mark.parametrize("mode", [None, "disabled", "transaction_only", "always"])
def test_addon_conversion(tmp_path, mode):
    addon = Path(__file__).resolve().parents[2]
    data = yaml.safe_load((addon / "config.yaml").read_text())
    opts = data["options"]
    assert opts["bridge_meter_values_mode"] == "disabled"
    assert opts.keys() == data["schema"].keys()
    for lang in ("de", "en"):
        labels = yaml.safe_load((addon / "translations" / f"{lang}.yaml").read_text())
        assert opts.keys() == labels["configuration"].keys()
    if mode is None:
        opts = {k: v for k, v in opts.items() if not k.startswith("bridge_meter_values_") and k != "bridge_debug_close_reason"}
    else:
        opts["bridge_meter_values_mode"] = mode
    (tmp_path / "options.json").write_text(json.dumps(opts))
    script = (addon / "run.sh").read_text().split("<<'PY'\n")[1].split("\nPY\n")[0]
    exec(script.replace("/data/", str(tmp_path) + "/"), {})
    assert load_config(tmp_path / "bridge_config.yaml").bridge.meter_values_mode == (mode or "disabled")


@pytest.mark.asyncio
async def test_v1_plug_cycle_on_wire_without_authorization(tmp_path):
    client = AsyncMock()
    client.get_snapshot.side_effect = [
        parse_v1_status({"car": car, "alw": "0", "err": "0"})
        for car in ("1", "3", "1")
    ]
    statuses = []
    actions = []

    async def server(ws):
        async for message in ws:
            _, mid, action, payload = json.loads(message)
            actions.append(action)
            result = {}
            if action in ("BootNotification", "Heartbeat"):
                result["currentTime"] = "2026-12-19T14:56:38Z"
            if action == "BootNotification":
                result.update(status="Accepted", interval=15)
            if action == "StatusNotification":
                statuses.append((payload["connectorId"], payload["status"]))
            await ws.send(json.dumps([3, mid, result]))
            if len(statuses) == 6:
                await ws.close(code=1008, reason="End of test")
                return

    async with websockets.serve(server, "127.0.0.1", 0, subprotocols=["ocpp1.6"]) as backend:
        cfg = config(tmp_path, f"ws://127.0.0.1:{backend.sockets[0].getsockname()[1]}/test",
                     "transaction_only")
        with pytest.raises(websockets.exceptions.ConnectionClosedError):
            await asyncio.wait_for(run_bridge(cfg, client, StateStore(tmp_path / "state.json")), 4)
    assert statuses == [
        (0, "Available"), (1, "Available"),
        (0, "Available"), (1, "Preparing"),
        (0, "Available"), (1, "Available"),
    ]
    assert set(actions) == {"BootNotification", "Heartbeat", "StatusNotification"}
    client.start_charging.assert_not_awaited()
    client.stop_charging.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("car,allow,error,tx,expected", [
    (3, 1, 0, None, "Preparing"),
    ("3", "0", "0", 0, "SuspendedEVSE"),
    (3, 1, 0, 42, "SuspendedEV"),
    (4, 0, 0, None, "Finishing"),
    ("4", "1", "0", 42, "SuspendedEV"),
    (4, 0, 0, 42, "SuspendedEVSE"),
    (3, 0, 7, None, "Faulted"),
    (4, 1, 7, 42, "Faulted"),
])
async def test_v1_connected_status(tmp_path, car, allow, error, tx, expected):
    cfg = config(tmp_path, "ws://localhost", "transaction_only")
    cp = GoeOcppChargePoint(cfg, None, AsyncMock(), StateStore(tmp_path / "state.json"))
    cp.call = AsyncMock()
    cp.state.active_transaction_id = tx
    await cp.send_status(parse_v1_status({"car": car, "alw": allow, "err": error}))
    assert [(c.args[0].connector_id, c.args[0].status) for c in cp.call.await_args_list] == [
        (0, "Available"), (1, expected),
    ]
    assert cp.state.last_status == expected
    assert cp.state.active_transaction_id == tx
