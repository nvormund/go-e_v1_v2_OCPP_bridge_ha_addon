"""Private, read-only Ingress archive. Never collect raw frames or log text."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import sqlite3
import sys
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from aiohttp import web

LOG = logging.getLogger(__name__)
WEEK = 7 * 86400
LIMIT = 150 * 1024 * 1024
SUPERVISOR = "172.30.32.2"
_active = None


def record(kind, *, event=True, **fields):
    if _active is not None:
        _active.enqueue(kind, event, fields)


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def observe(snapshot, status, connector):
    """Record physical transitions independently of OCPP delivery."""
    if _active is None:
        return
    car = number(snapshot.raw.get("car"))
    allow = number(snapshot.raw.get("alw"))
    fields = dict(car=car, allow=allow, error=number(snapshot.raw.get("err")),
                  connector=connector, status=status, watts=number(snapshot.meter.power_w),
                  wh=number(snapshot.meter.energy_wh))
    old = _active.previous
    current = (car, allow, status)
    record("sample", event=current != old, **fields)
    if old and old[0] in (1, 2, 3, 4) and car in (1, 2, 3, 4):
        if (old[0] == 1) != (car == 1):
            record("unplugged" if car == 1 else "plugged", **fields)
        if (old[2] == "Charging") != (status == "Charging"):
            record("charge_started" if status == "Charging" else "charge_stopped", **fields)
    _active.previous = current


def outgoing(action, payload):
    if _active is None:
        return {}
    fields = dict(action=action, ref=uuid4().hex)
    if action == "StatusNotification":
        fields.update(connector=payload.connector_id, status=payload.status)
    record("request", event=action in ("StartTransaction", "StopTransaction"), **fields)
    return fields


def result(fields, outcome, elapsed, response=None):
    if not fields or _active is None:
        return
    action = fields["action"]
    event = outcome != "confirmed" or action in ("BootNotification", "StartTransaction", "StopTransaction")
    if action == "StatusNotification":
        key = fields["connector"]
        state = (fields["status"], outcome)
        event |= _active.last_reply.get(key) != state
        _active.last_reply[key] = state
    # Keep only enumerated protocol results. No backend-provided free text.
    status = getattr(response, "status", None)
    info = getattr(response, "id_tag_info", None)
    if isinstance(info, dict):
        status = info.get("status")
    if status in ("Accepted", "Pending", "Rejected", "Blocked", "Expired", "Invalid", "ConcurrentTx"):
        fields["decision"] = status
    record(outcome, event=event, ms=round(elapsed, 1), **fields)


class Archive:
    def __init__(self, directory, limit=LIMIT):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "archive.sqlite", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA temp_store=MEMORY")
        page = self.db.execute("PRAGMA page_size").fetchone()[0]
        self.pages = limit // page
        self.db.execute(f"PRAGMA max_page_count={self.pages}")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS records(
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, event INTEGER, body TEXT);
            CREATE INDEX IF NOT EXISTS by_time ON records(ts);
            CREATE INDEX IF NOT EXISTS events ON records(ts) WHERE event=1;
        """)
        self.queue = asyncio.Queue(maxsize=4096)
        self.lock = asyncio.Lock()
        self.previous = None
        self.last_reply = {}
        self.dropped = 0

    def enqueue(self, kind, event, fields):
        try:
            self.queue.put_nowait((time.time(), int(event), json.dumps(dict(kind=kind, **fields))))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped == 1:
                LOG.warning("History queue full, dropping records")

    def write(self, rows, now):
        cutoff = now - WEEK
        while True:
            with self.db:
                deleted = self.db.execute(
                    "DELETE FROM records WHERE id IN (SELECT id FROM records WHERE ts < ? LIMIT 256)",
                    (cutoff,)).rowcount
            if deleted < 256:
                break
        if not rows:
            return
        # Reserve headroom for a bounded transaction and the rollback journal.
        used = self.db.execute("PRAGMA page_count").fetchone()[0] - self.db.execute(
            "PRAGMA freelist_count").fetchone()[0]
        if used > self.pages * 0.94:
            with self.db:
                self.db.execute("DELETE FROM records WHERE id IN (SELECT id FROM records ORDER BY id LIMIT 512)")
        with self.db:
            self.db.executemany("INSERT INTO records(ts,event,body) VALUES(?,?,?)", rows)

    async def writer(self):
        while True:
            rows = []
            try:
                rows.append(await asyncio.wait_for(self.queue.get(), 60))
                await asyncio.sleep(0.15)
                while len(rows) < 128 and not self.queue.empty():
                    rows.append(self.queue.get_nowait())
            except asyncio.TimeoutError:
                pass
            try:
                async with self.lock:
                    await asyncio.to_thread(self.write, rows, time.time())
            except sqlite3.Error:
                self.dropped += len(rows)
                LOG.error("History write failed; charging continues")
            finally:
                for _ in rows:
                    self.queue.task_done()

    def read(self, events, start, end, before, limit):
        clause = "AND event=1" if events else ""
        rows = self.db.execute(f"""SELECT id,ts,body FROM records WHERE ts>=? AND ts<?
            AND id<? {clause} ORDER BY ts DESC,id DESC LIMIT ?""",
            (max(start, time.time()-WEEK), end, before, limit))
        return [dict(id=i, utc=datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                     **json.loads(body)) for i, ts, body in rows]

    async def get(self, request):
        if request.remote != SUPERVISOR:
            raise web.HTTPForbidden()
        q = request.query
        try:
            if set(q) - {"start", "end", "before", "limit"}:
                raise ValueError
            start = float(q.get("start", "0"))
            end = float(q.get("end", str(time.time()+1)))
            before = int(q.get("before", str(2**63-1)))
            limit = int(q.get("limit", "50"))
            if not (0 <= start < end < 1e12 and 0 < before < 2**63 and 1 <= limit <= 200):
                raise ValueError
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid time range, cursor or limit") from None
        async with self.lock:
            rows = await asyncio.to_thread(self.read, request.path != "/api/logs", start, end, before, limit)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if request.path != "/":
            return web.json_response({"records": rows, "dropped_since_start": self.dropped}, headers=headers)
        lines = "".join("<tr><td>" + html.escape(r["utc"]) + "</td><td>" + html.escape(r["kind"])
                        + "</td><td>" + html.escape(json.dumps({k:v for k,v in r.items()
                          if k not in ("id","utc","kind")})) + "</td></tr>" for r in rows)
        older = f'<a href="?before={rows[-1]["id"]}">Ältere Ereignisse</a>' if len(rows)==limit else ""
        return web.Response(content_type="text/html", headers=headers, text=(
            '<!doctype html><meta charset="utf-8"><title>OCPP</title>'
            '<style>body{font:16px system-ui;margin:3%;color:#16334b}td,th{padding:.6em;'
            'border-bottom:1px solid #ccd;text-align:left;overflow-wrap:anywhere}table{width:100%}'
            'tr:nth-child(even){background:#eef6fa}</style><h1>OCPP · Ereignisse</h1>'
            '<p>Letzte sieben Tage · Zeiten in UTC · <a href="./">Aktualisieren</a> · '
            '<a href="api/logs">Protokoll (JSON)</a></p><table><tr><th>Zeit (UTC)</th>'
            '<th>Ereignis</th><th>Details</th></tr>' + lines + '</table>' + older))


async def start(directory):
    global _active
    archive = Archive(Path(directory))
    app = web.Application()
    for path in ("/", "/api/logs", "/api/events"):
        app.router.add_get(path, archive.get)
    runner = web.AppRunner(app, access_log=None, handle_signals=False)
    await runner.setup()
    _active = archive
    archive.worker = asyncio.create_task(archive.writer())
    archive.input_task = asyncio.create_task(stdin_reader(archive))
    record("startup")
    await web.TCPSite(runner, "0.0.0.0", 8099).start()


async def export(archive, query):
    """Bounded, read-only replay via Supervisor stdin for installations without Ingress proxy."""
    if not isinstance(query, dict) or set(query) - {"archive", "ref", "start", "end", "before", "limit"}:
        return
    ref = query.get("ref")
    stream = query.get("archive")
    if stream not in ("logs", "events") or not isinstance(ref, str) or not re.fullmatch("[a-f0-9]{12}", ref):
        return
    start, end = query.get("start", 0), query.get("end", int(time.time())+1)
    before, limit = query.get("before", 2**63-1), query.get("limit", 20)
    if not all(type(v) is int for v in (start, end, before, limit)):
        return
    if not (0 <= start < end < 10**12 and 0 < before < 2**63 and 1 <= limit <= 50):
        return
    async with archive.lock:
        rows = await asyncio.to_thread(archive.read, stream == "events", start, end, before, limit)
    for row in rows:
        print("OCPP-HISTORY", ref, json.dumps(row, separators=(",", ":")), flush=True)
    print("OCPP-HISTORY", ref, "count", len(rows), "dropped", archive.dropped, flush=True)


async def stdin_reader(archive):
    reader = asyncio.StreamReader()
    loop = asyncio.get_running_loop()
    try:
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    except (OSError, ValueError):
        LOG.warning("No Supervisor input stream")
        return
    buf = ""
    while data := await reader.read(4096):
        buf = (buf + data.decode("utf-8", "replace")).strip()
        while buf:
            try:
                query, offset = json.JSONDecoder().raw_decode(buf)
            except (ValueError, RecursionError):
                if len(buf) > 4096 or "\n" in buf:
                    buf = buf.partition("\n")[2].strip()
                    continue
                break
            buf = buf[offset:].strip()
            try:
                await export(archive, query)
            except (sqlite3.Error, OSError):
                LOG.error("History export failed")
