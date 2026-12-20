import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from goe_ocpp_bridge import archive
from goe_ocpp_bridge.goe_v1 import parse_v1_status
from goe_ocpp_bridge.ocpp_bridge import GoeOcppChargePoint, OcppChargePoint
from goe_ocpp_bridge.state import StateStore
from test_compatibility import config, test_v1_plug_cycle_on_wire_without_authorization as wire_cycle


def test_retention_and_restart(tmp_path):
    now = time.time()
    a = archive.Archive(tmp_path)
    a.write([(now-archive.WEEK-10, 1, '{}'), (now-86400, 1, '{}')], now-60)
    a.db.close()
    b = archive.Archive(tmp_path)
    assert len(b.read(True, 0, now, 999, 10)) == 1
    b.write([], now)
    assert b.db.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
    b.db.close()


def test_size_rotation(tmp_path):
    cap = 1024 * 1024
    a = archive.Archive(tmp_path, limit=cap)
    now = time.time()
    for _ in range(120):
        a.write([(now, 1, json.dumps({"data": "a"*300}))]*80, now)
    low, high = a.db.execute("SELECT min(id),max(id) FROM records").fetchone()
    assert low > 1 and high == 9600
    assert (tmp_path/"archive.sqlite").stat().st_size <= cap
    a.db.close()


@pytest.mark.asyncio
async def test_ingress(tmp_path, monkeypatch):
    a = archive.Archive(tmp_path)
    now = time.time()
    a.write([(now-300, 1, '{"kind":"<test>"}'), (now-1, 0, '{"kind":"sample"}')], now)
    app = web.Application()
    for path in ("/", "/api/logs", "/api/events"):
        app.router.add_get(path, a.get)
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/api/logs", headers={"X-Forwarded-For":archive.SUPERVISOR})).status == 403
        monkeypatch.setattr(archive, "SUPERVISOR", "127.0.0.1")
        assert (await client.post("/api/logs")).status == 405
        assert (await client.get("/api/logs?limit=201")).status == 400
        assert (await client.get("/api/logs?path=options.json")).status == 400
        assert (await client.get("/api/logs?start=nan")).status == 400
        assert "&lt;test&gt;" in await (await client.get("/")).text()
        for path, ids in [("events", [1]), ("logs", [2,1]), ("logs?before=2", [1]),
                          (f"logs?start={now-15}", [2]), (f"logs?end={now-5}", [1])]:
            response = await client.get("/api/"+path)
            assert response.headers["Cache-Control"] == "no-store"
            assert [r["id"] for r in (await response.json())["records"]] == ids
    a.db.close()


@pytest.mark.asyncio
async def test_wire_history(tmp_path, monkeypatch):
    a = archive.Archive(tmp_path)
    monkeypatch.setattr(archive, "_active", a)
    task = asyncio.create_task(a.writer())
    try:
        await wire_cycle(tmp_path)
        await asyncio.wait_for(a.queue.join(), 3)
        rows = a.read(True, 0, time.time()+1, 1000, 100)
        assert [r["kind"] for r in rows if r["kind"] in ("plugged", "unplugged")] == ["unplugged", "plugged"]
        ack, = [r for r in rows if r["kind"] == "confirmed" and r.get("status") == "Preparing"]
        assert ack["connector"] == 1
        assert any(r["kind"] == "request" and r["ref"] == ack["ref"]
                   for r in a.read(False, 0, time.time()+1, 1000, 100))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        a.db.close()


@pytest.mark.asyncio
async def test_failures_and_secrets(tmp_path, monkeypatch):
    a = archive.Archive(tmp_path)
    monkeypatch.setattr(archive, "_active", a)
    cp = GoeOcppChargePoint(config(tmp_path, "ws://localhost", "disabled"), None,
                            AsyncMock(), StateStore(tmp_path/"state.json"))
    monkeypatch.setattr(OcppChargePoint, "call", AsyncMock(side_effect=[
        None, TimeoutError("secret"), SimpleNamespace(id_tag_info={"status":"secret"})]))
    for car in (1, 2, 4):
        snap = parse_v1_status({"car":car,"alw":1,"rfid":"secret","token":"secret"})
        archive.observe(snap, snap.status.value, 1)
    await cp.call(SimpleNamespace(id_tag="secret"))
    with pytest.raises(TimeoutError):
        await cp.call(SimpleNamespace(password="secret"))
    await cp.call(SimpleNamespace(id_tag="secret"))
    rows = [a.queue.get_nowait()[2] for _ in range(a.queue.qsize())]
    assert "secret" not in str(rows)
    assert {"failed","call_error","charge_started","charge_stopped"} <= {json.loads(r)["kind"] for r in rows}
    a.db.close()


@pytest.mark.asyncio
async def test_supervisor_export(tmp_path, capsys):
    a = archive.Archive(tmp_path)
    now = int(time.time())
    a.write([(now-86400, 1, '{"kind":"plugged"}'), (now, 0, '{"kind":"sample"}')], now)
    q = dict(archive="logs", ref="123456789abc", start=now-86500, end=now-86300)
    for bad in (dict(limit=51), dict(path="/data/options.json"), dict(ref="\n"), dict(start=-1)):
        await archive.export(a, {**q, **bad})
    assert capsys.readouterr().out == ""
    await archive.export(a, q)
    out = capsys.readouterr().out
    assert "OCPP-HISTORY 123456789abc" in out and "plugged" in out and "sample" not in out
    assert "count 1 dropped 0" in out
    a.db.close()
