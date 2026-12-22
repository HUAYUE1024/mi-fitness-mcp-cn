"""Offline, reproducible phase-4 workloads for benchmark.py --extended."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import tracemalloc
from contextlib import ExitStack, contextmanager
from datetime import date, timedelta
from pathlib import Path
from queue import Queue
from typing import Any

import httpx

END = date(2026, 12, 3)
START = (END - timedelta(days=364)).isoformat()
STOP = END.isoformat()
FULL = {"start_date": START, "end_date": STOP}
SAMPLES = 365 * 1441
MIB = 1024**2


def _dist(values: list[float]) -> dict[str, float]:
    from benchmark import percentile

    return {"p50": percentile(values, 50), "p95": percentile(values, 95), "n": len(values)}


def _timed(fn, n: int) -> dict[str, float]:
    samples = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)
    return _dist(samples)


def _rss_reader():
    if os.name == "nt":
        import ctypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                *((f"x{i}", ctypes.c_size_t) for i in range(8)),
            ]

        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        process = kernel.GetCurrentProcess()
        read = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        read.argtypes = (ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_uint32)

        def sample():
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            return counters.x1 if read(process, ctypes.byref(counters), counters.cb) else 0

        return sample
    if Path("/proc/self/statm").is_file():
        page = os.sysconf("SC_PAGE_SIZE")
        return lambda: int(Path("/proc/self/statm").read_text().split()[1]) * page
    return lambda: 0


class _Memory:
    def __init__(self, trace: bool = True):
        self.trace = trace
        self.read = _rss_reader()
        self.base = self.peak = self.read()
        self.done = threading.Event()
        if trace:
            tracemalloc.start()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.done.wait(0.008):
            self.peak = max(self.peak, self.read())

    def finish(self):
        self.peak = max(self.peak, self.read())
        self.done.set()
        self.thread.join()
        result = {
            "rss_peak_mib": round(self.peak / MIB, 3) if self.peak else None,
            "rss_delta_mib": round((self.peak - self.base) / MIB, 3) if self.base else None,
        }
        if self.trace:
            result["python_peak_mib"] = round(tracemalloc.get_traced_memory()[1] / MIB, 3)
            tracemalloc.stop()
        return result


async def _dense_sync(db, trace: bool) -> dict[str, Any]:
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.demo import DEMO_USER_ID
    from mi_fitness_mcp.services.sync_service import SyncService

    class Offline(MiFitnessCloudAdapter):
        calls = 0

        def is_connected(self):
            return True

        async def _request(self, base_url, api_path, payload):
            assert api_path == "/app/v1/data/get_fitness_data_by_time"
            self.calls += 1
            await asyncio.sleep(0)  # Decoded cloud pages; no RTT or cipher in this workload.
            lo, hi = payload["start_time"], payload["end_time"]
            resting = payload["key"] == "resting_heart_rate"
            at = lo + 21600 if resting else int(payload.get("next_key") or lo)
            stop = hi + 1 if resting else min(hi + 1, at + 720 * 60)
            rows = [
                {"time": ts, "zone_offset": 28800, "zone_name": "Asia/Shanghai",
                 "value": f'{{"bpm":{55 if resting else 50 + i % 100},"type":{i % 27 == 0:d}}}'}
                for i, ts in enumerate(range(at, stop, 86400 if resting else 60))
            ]
            return {"data_list": rows, "has_more": stop <= hi, "next_key": str(stop)}

    a = Offline(user_id=DEMO_USER_ID, region="cn")
    write_ms = []
    writer = "upsert_with_cursor" if hasattr(db, "upsert_with_cursor") else "upsert"
    original = getattr(db, writer)

    def measured(*args, **kwargs):
        t0 = time.perf_counter()
        result = original(*args, **kwargs)
        write_ms.append((time.perf_counter() - t0) * 1000)
        return result

    setattr(db, writer, measured)
    mem = _Memory(trace)
    t0 = time.perf_counter()
    try:
        result = await SyncService(a, db).sync_data_type("heart_rate", START, STOP)
        total = (time.perf_counter() - t0) * 1000
    finally:
        setattr(db, writer, original)
        usage = mem.finish()
        await a.close()
    assert result["status"] == "ok" and result["added"] == SAMPLES, result
    assert write_ms, "Did not observe the sync writer"
    db_ms = sum(write_ms)
    return {
        "elapsed_ms": round(total, 3), "upsert_ms": round(db_ms, 3),
        "upsert_rows_s": round(SAMPLES / (db_ms / 1000)), "rows": result["added"],
        "decoded_pages": a.calls, "cloud_cache": a.cache_stats(), **usage,
    }


def _storage(db, iterations):
    from mi_fitness_mcp.demo import DEMO_USER_ID
    from mi_fitness_mcp.services.analytics import AnalyticsService

    q = AnalyticsService(db, DEMO_USER_ID)

    def sliding(read, cold):
        # One cold start per sequence, not eight independent cache clears.
        if cold:
            q.clear_cache()
        return [
            read((END - timedelta(days=364 + i)).isoformat(), (END - timedelta(days=i)).isoformat())
            for i in range(8)
        ]

    workloads = {
        "get_data_coverage": lambda force: q.get_data_coverage(force_refresh=force),
        "coverage_sleep_only": lambda force: q.get_data_coverage(["sleep"], force_refresh=force),
        "get_heart_rate_summary": lambda force: q.get_heart_rate_summary(START, STOP, force_refresh=force),
        "heart_rate_summary_recent_day": lambda force: q.get_heart_rate_summary(STOP, STOP, force_refresh=force),
        "get_period_report": lambda force: q.get_period_report(START, STOP, force_refresh=force),
        "sliding_8_reports": lambda force: sliding(q.get_period_report, force),
        "sliding_8_heart_summaries": lambda force: sliding(q.get_heart_rate_summary, force),
        "get_personal_records": lambda force: q.get_personal_records(force_refresh=force),
        "find_heart_rate_gaps": lambda force: q.find_data_gaps(START, STOP, ["heart_rate"], force_refresh=force),
        "daily_avg_heart_rate": lambda force: q.get_metric_series("avg_heart_rate", START, STOP, force_refresh=force),
        "daily_latest_heart_rate": lambda force: q.get_metric_series(
            "avg_heart_rate", START, STOP, aggregation="latest", force_refresh=force,
        ),
        "query_resting_desc": lambda _: db.query(
            "heart_rate", DEMO_USER_ID, START, STOP, where={"sample_type": "resting"}, limit=501,
            descending=True, columns=("timestamp", "bpm", "sample_type"),
        ),
    }
    output = {}
    with db._get_connection() as conn:
        for name, fn in workloads.items():
            q.clear_cache()
            cold = _timed(lambda fn=fn: fn(True), iterations)
            warm = _timed(lambda fn=fn: fn(False), iterations)
            statements = {}

            def trace(sql, statements=statements):
                if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                    signature = re.sub(r"'(?:[^']|'')*'", "?", sql)
                    statements.setdefault(signature, sql)

            conn.set_trace_callback(trace)
            try:
                data = fn(True)
            finally:
                conn.set_trace_callback(None)
            plans = [{
                "sql": sql,
                "detail": [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)],
            } for sql in statements.values()]
            if name in {"get_heart_rate_summary", "query_resting_desc", "find_heart_rate_gaps"}:
                assert any("SEARCH heart_rate_samples USING" in s for plan in plans for s in plan["detail"]), plans
            digest = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()
            output[name] = {"cold_ms": cold, "warm_ms": warm, "plans": plans, "sha256": digest}
    return output


def _day_seek_controls(directory: Path, iterations: int):
    from mi_fitness_mcp.storage import Database

    results = {}
    start = date(2016, 1, 1)
    for label, days, per_day in (("sparse", 3650, 1), ("missing_time_index", 180, 60)):
        db = Database(directory / f"{label}.db")
        try:
            with db._get_connection() as conn:
                conn.executemany(
                    "INSERT INTO heart_rate_samples "
                    "(id, provider, source_type, user_id, timestamp, bpm, sample_type) "
                    "VALUES (?, 'mi_fitness', 'cloud_session', 'bench', ?, 65, 'resting')",
                    ((str(d * 1440 + i), f"{start + timedelta(days=d)}T00:{i:02}:00+08:00")
                     for d in range(days) for i in range(per_day)),
                )
                if label == "missing_time_index":
                    conn.execute("DROP INDEX idx_heart_rate_samples_user_timestamp")
                conn.commit()
            args = ("heart_rate", "bench", start.isoformat(), (start + timedelta(days=days - 1)).isoformat())

            def distinct(args=args, db=db):
                return db.distinct_dates(*args)

            def grouped(args=args, db=db):
                return db.aggregate(*args, "bpm", group="day")

            assert len(distinct()) == len(grouped()) == days
            results[label] = {
                "rows": days * per_day,
                "distinct_ms": _timed(distinct, iterations),
                "aggregate_ms": _timed(grouped, iterations),
            }
        finally:
            db.close()
    return results


async def _crypto(iterations):
    from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud

    key = bytes(range(1, 33))
    assert cloud._rc4_crypt(key, bytes(16)).hex() == "7fec5bfd9f9b89ce6548309092d7e958"
    result = {}
    for kib in (64, 512, 2048):
        payload = bytes(range(256)) * (kib * 4)
        timing = _timed(lambda payload=payload: cloud._rc4_crypt(key, payload), iterations)
        result[str(kib)] = {"ms": timing, "mb_s": round(len(payload) / (timing["p50"] * 1000), 3)}

    front, back = b'{"code":0,"result":{"pad":"', b'"}}'
    plain = front + b"x" * (512 * 1024 - len(front) - len(back)) + back
    signed = cloud._gen_signed_nonce(key, bytes(12))
    wire = base64.b64encode(cloud._rc4_crypt(signed, plain))
    adapter = cloud.MiFitnessCloudAdapter(region="cn")
    adapter._ssecurity = key
    old_nonce = cloud._gen_nonce
    cloud._gen_nonce = lambda: bytes(12)
    delays, gaps, elapsed = [], [], []

    async def heartbeat():
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(0.001)
            delays.append(max(0.0, (time.perf_counter() - t0) * 1000 - 1))

    async def respond(_):
        await asyncio.sleep(0)
        return httpx.Response(200, content=wire)

    timer = asyncio.create_task(heartbeat())
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as c:
            adapter._client = c
            for _ in range(iterations):
                await asyncio.sleep(0.008)
                n = len(delays)
                t0 = time.perf_counter()
                body = await adapter._request("https://hlth.io.mi.com", "/bench", {"key": "heart_rate"})
                elapsed.append((time.perf_counter() - t0) * 1000)
                assert len(body["pad"]) == len(plain) - len(front) - len(back)
                await asyncio.sleep(0.006)
                gaps.append(max(delays[n:]))
    finally:
        cloud._gen_nonce = old_nonce
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
    return {
        "throughput": result, "request_512k_ms": _dist(elapsed),
        "request_512k_loop_delay_ms": _dist(gaps),
        "native": bool(getattr(cloud, "_native_arc4", lambda: None)()),
    }


@contextmanager
def _child(*args):
    p = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), *map(str, args)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        yield p
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=12)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=6)
            raise
        if p.returncode:
            raise RuntimeError(p.stderr.read().decode(errors="replace"))
        p.stdout.close()
        p.stderr.close()


class _Pipe:
    def __init__(self, proc):
        self.proc = proc
        self.queue = Queue()

        def read():
            for line in iter(proc.stdout.readline, b""):
                self.queue.put((line, time.perf_counter()))
            self.queue.put((b"", time.perf_counter()))

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def write(self, data):
        self.proc.stdin.write(data + b"\n")
        self.proc.stdin.flush()

    def read(self):
        raw, ts = self.queue.get(timeout=120)
        if not raw:
            raise RuntimeError("Benchmark fixture closed its output")
        return json.loads(raw), ts, raw

    def command(self, command):
        self.write(command.encode())
        return self.read()[0]


class _RPC:
    def __init__(self, p):
        self.pipe = _Pipe(p)
        self.responses = {}
        self.serial = 0

    def send(self, method, params=None, *, notification=False):
        self.serial += 1
        message = {"jsonrpc": "2.0", "method": method}
        if not notification:
            message["id"] = self.serial
        if params is not None:
            message["params"] = params
        t0 = time.perf_counter()
        self.pipe.write(json.dumps(message).encode())
        return self.serial, t0

    def wait(self, ticket):
        ident, t0 = ticket
        while ident not in self.responses:
            obj, ts, raw = self.pipe.read()
            if "id" in obj:
                self.responses[obj["id"]] = obj, ts, raw
        result, ts, raw = self.responses.pop(ident)
        assert "error" not in result, result
        return result["result"], (ts - t0) * 1000, len(raw)

    def heart(self, cold):
        args = {**FULL, **({"force_refresh": True} if cold else {})}
        return self.send("tools/call", {"name": "get_heart_rate_summary", "arguments": args})

    def heart_result(self, ticket):
        payload, delay, _ = self.wait(ticket)
        assert json.loads(payload["content"][0]["text"])["data"]["overall"]["count"] == SAMPLES
        return delay


def _mcp(path: Path, runs: int, iterations: int):
    from benchmark import estimate_tokens
    from mcp.types import LATEST_PROTOCOL_VERSION

    from mi_fitness_mcp.server import TOOLS

    starts, inits = [], []
    for run in range(runs):
        t0 = time.perf_counter()
        with _child("_stdio", path) as p:
            rpc = _RPC(p)
            rpc.wait(rpc.send("initialize", {
                "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "offline-benchmark", "version": "1"},
            }))
            inits.append((time.perf_counter() - t0) * 1000)
            rpc.send("notifications/initialized", notification=True)
            listed, _, wire_bytes = rpc.wait(rpc.send("tools/list"))
            starts.append((time.perf_counter() - t0) * 1000)
            if run != runs - 1:
                continue
            from mi_fitness_mcp.server import _enabled

            schema = json.dumps(listed["tools"], ensure_ascii=False, separators=(",", ":"))
            assert sorted(tool["name"] for tool in listed["tools"]) == sorted(
                name for name in TOOLS if _enabled(name)
            )
            out = {
                "initialize_ms": _dist(inits), "ready_ms": _dist(starts),
                "schema_bytes": len(schema.encode()), "schema_wire_bytes": wire_bytes,
                "schema_est_tokens": estimate_tokens(schema),
                "schema_sha256": hashlib.sha256(schema.encode()).hexdigest(),
                "serial": {}, "concurrent8": {},
            }
            for tag, cold in (("cold", True), ("warm", False)):
                rpc.heart_result(rpc.heart(cold))
                out["serial"][tag] = _dist([rpc.heart_result(rpc.heart(cold)) for _ in range(iterations)])
                requests, batches, pings = [], [], []
                for _ in range(runs):
                    start = time.perf_counter()
                    calls = [rpc.heart(cold) for _ in range(8)]
                    ping = rpc.send("ping")
                    requests.extend(rpc.heart_result(ticket) for ticket in calls)
                    batches.append((time.perf_counter() - start) * 1000)
                    pings.append(rpc.wait(ping)[1])
                out["concurrent8"][tag] = {
                    "call_ms": _dist(requests), "batch_ms": _dist(batches), "ping_ms": _dist(pings),
                }
            out["idle_ping_ms"] = _dist([rpc.wait(rpc.send("ping"))[1] for _ in range(iterations)])
    return out


def _http_fixture(kind: str, argument: str):
    from mi_fitness_mcp.demo import DEMO_USER_ID
    from mi_fitness_mcp.storage import Database

    lifecycle = {"open": 0, "closed": 0}
    slow = False
    if kind == "_api":
        import uvicorn

        from mi_fitness_mcp import api
        from mi_fitness_mcp.config import Config

        os.environ["MI_FITNESS_DEMO"] = "1"
        path = Path(argument).resolve(strict=True)
        context = getattr(api, "_context", api)  # Also benchmark the pre-split API.
        context.load_config = lambda: Config(database_path=path, logs_path=path.with_suffix(".log"))
        context.demo_database = lambda: Database(path)
        export = getattr(Database, "export_rows", None)

        class MeasuredCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchmany(self, n):
                if slow:
                    time.sleep(0.006)
                return self.cursor.fetchmany(n)

        if export is not None:
            def measured(*args, **kwargs):
                source = export(*args, **kwargs)

                @contextmanager
                def observed():
                    opened = False
                    try:
                        with source as (count, cursor):
                            lifecycle["open"] += 1
                            opened = True
                            yield count, MeasuredCursor(cursor)
                    finally:
                        if opened:
                            lifecycle["closed"] += 1  # Cursor, connection and lease have exited.

                return observed()

            Database.export_rows = measured

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(api.app, log_level="critical", access_log=False))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        while not server.started:
            if not worker.is_alive():
                raise RuntimeError("Uvicorn fixture did not start")
            time.sleep(0.005)

        def reset():
            assert api.app.state.default_context.user_id == DEMO_USER_ID
            api.app.state.default_context.query_service.clear_cache()

        def shutdown():
            server.should_exit = True

    def publish(data):
        print(json.dumps(data), flush=True)

    memory = None
    try:
        if api.app.state.db.db_path != path:
            raise RuntimeError("Benchmark did not open its synthetic database")
        publish({"url": f"http://127.0.0.1:{port}", "stream": hasattr(Database, "export_rows")})
        for command in sys.stdin:
            match command.strip():
                case "clear":
                    reset()
                    publish(True)
                case "trace":
                    memory = _Memory()
                    publish(True)
                case "memory":
                    publish(memory.finish())
                    memory = None
                case "slow":
                    reset()
                    slow = True
                    publish(lifecycle)
                case "stats":
                    publish(lifecycle)
    finally:
        if memory is not None:
            memory.finish()
        shutdown()
        worker.join(timeout=9)


def _download(client, url, fmt, kind="heart_rate"):
    t0 = time.perf_counter()
    count, first = 0, None
    digest = hashlib.sha256()
    with client.stream("GET", url, params={**FULL, "data_type": kind, "format": fmt}) as res:
        res.raise_for_status()
        for chunk in res.iter_bytes():
            if first is None and chunk:
                first = (time.perf_counter() - t0) * 1000
            count += len(chunk)
            digest.update(chunk)
        return {
            "ttfb_ms": round(first, 3), "total_ms": round((time.perf_counter() - t0) * 1000, 3),
            "bytes": count, "sha256": digest.hexdigest(),
        }


async def _dashboard(api, url, n, *, bundled=False, compact=False):
    start = (END - timedelta(days=29)).isoformat()
    period = {"start_date": start, "end_date": STOP}
    if compact:
        period["compact"] = "true"
    # Preserve the historical eight-request workload for comparisons. The
    # dashboard bundle replaces the seven overview reads, not the HR summary.
    calls = [("/api/dashboard", period)] if bundled or compact else [
        ("/api/overview", {"date": STOP}), ("/api/report", period),
        *(("/api/metric-series", {**period, "metric": metric})
          for metric in ("steps", "resting_heart_rate", "sleep_minutes", "spo2", "stress")),
        ("/api/heart-rate-summary", {**period, "start_date": (END - timedelta(days=6)).isoformat()}),
    ]
    async with httpx.AsyncClient(trust_env=False, timeout=40) as client:
        result = {}
        for tag in ("cold", "warm"):
            rounds = []
            for _ in range(n):
                if tag == "cold":
                    api.command("clear")
                t0 = time.perf_counter()
                for res in await asyncio.gather(*(client.get(url + path, params=arg) for path, arg in calls)):
                    res.raise_for_status()
                rounds.append((time.perf_counter() - t0) * 1000)
            result[tag] = _dist(rounds)
        return result


def _http(path, runs):
    from mi_fitness_mcp.constants import DATA_TYPES

    with ExitStack() as ctx:
        api = _Pipe(ctx.enter_context(_child("_api", path)))
        a = api.read()[0]
        client = ctx.enter_context(httpx.Client(trust_env=False, timeout=90))
        result = {
            "dashboard_direct_ms": asyncio.run(_dashboard(api, a["url"], max(5, runs))),
            "dashboard_bundle_ms": asyncio.run(_dashboard(api, a["url"], max(5, runs), bundled=True)),
            "dashboard_compact_ms": asyncio.run(_dashboard(api, a["url"], max(5, runs), compact=True)),
            "exports": {}, "all_export_hashes": {},
        }
        for fmt in ("csv", "json"):
            values = []
            for _ in range(runs):
                api.command("clear")
                values.append(_download(client, a["url"] + "/api/export", fmt))
            by_route = {
                "direct": {
                    **values[0], "ttfb_ms": _dist([v["ttfb_ms"] for v in values]),
                    "total_ms": _dist([v["total_ms"] for v in values]),
                }
            }
            api.command("clear")
            api.command("trace")
            try:
                _download(client, a["url"] + "/api/export", fmt)
            finally:
                by_route["api_memory"] = api.command("memory")
            result["exports"][fmt] = by_route
            for kind in DATA_TYPES:
                result["all_export_hashes"][f"{kind}_{fmt}"] = (
                    by_route["direct"]["sha256"] if kind == "heart_rate"
                    else _download(client, a["url"] + "/api/export", fmt, kind)["sha256"]
                )
        if a["stream"]:
            api_before = api.command("slow")
            with client.stream("GET", a["url"] + "/api/export",
                               params={**FULL, "data_type": "heart_rate", "format": "csv"}) as res:
                res.raise_for_status()
                assert next(res.iter_bytes())
            t0 = time.perf_counter()
            for _ in range(100):
                ac = api.command("stats")
                if ac["closed"] > api_before["closed"]:
                    break
                time.sleep(0.005)
            result["disconnect"] = {
                "release_ms": round((time.perf_counter() - t0) * 1000, 3),
                "api_closed": ac["closed"] - api_before["closed"],
            }
            assert result["disconnect"]["api_closed"] == 1
        return result


def measure_extended(directory: Path, runs: int, iterations: int):
    import mi_fitness_mcp
    from mi_fitness_mcp.demo import generate_demo_data
    from mi_fitness_mcp.storage import Database

    path = directory / "year.db"
    db = Database(path)
    try:
        generate_demo_data(db, days=365, end=END)
        with db._get_connection() as conn:
            conn.execute("DELETE FROM heart_rate_samples")  # Only this synthetic fixture.
            conn.commit()
        sync = asyncio.run(_dense_sync(db, trace=False))
        sql = _storage(db, iterations)
    finally:
        db.close()
    traced_db = Database(directory / "year-traced.db")
    try:
        sync["traced"] = asyncio.run(_dense_sync(traced_db, trace=True))
    finally:
        traced_db.close()
    return {
        "dataset": {**FULL, "rows": SAMPLES, "source": str(mi_fitness_mcp.__file__),
                    "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version},
        "storage": sql, "day_seek_controls": _day_seek_controls(directory, iterations),
        "sync": sync, "rc4": asyncio.run(_crypto(iterations)),
        "mcp_stdio": _mcp(path, runs, iterations), "http": _http(path, runs),
    }


def verify_extended_compatibility(before, after):
    failures = []
    old_schema = before["mcp_stdio"].get("schema_sha256")
    if not old_schema or old_schema != after["mcp_stdio"].get("schema_sha256"):
        failures.append("MCP schema SHA-256")
    old_exports = before["http"].get("all_export_hashes", {})
    new_exports = after["http"].get("all_export_hashes", {})
    if not old_exports or old_exports != new_exports:
        changed = sorted(k for k in old_exports.keys() | new_exports.keys() if old_exports.get(k) != new_exports.get(k))
        failures.append(f"HTTP export SHA-256 ({', '.join(changed) or 'missing hashes'})")
    if failures:
        raise SystemExit("Extended compatibility check failed: " + "; ".join(failures))


def print_extended_comparison(before, after):
    from benchmark import _pct_delta

    metrics = []

    def pair(name, b, a):
        metrics.append((name, b, a))

    for key, bn in before["storage"].items():
        an = after["storage"][key]
        for stage in ("cold_ms", "warm_ms"):
            for quantile in ("p50", "p95"):
                pair(f"SQLite {key} {stage} {quantile}", bn[stage][quantile], an[stage][quantile])
    for k, bn in before.get("day_seek_controls", {}).items():
        an = after.get("day_seek_controls", {}).get(k)
        if an is not None:
            for case in ("distinct_ms", "aggregate_ms"):
                for q in ("p50", "p95"):
                    pair(f"SQLite {k} {case} {q}", bn[case][q], an[case][q])
    for k in ("elapsed_ms", "upsert_ms", "upsert_rows_s", "rss_peak_mib", "decoded_pages"):
        pair("Year sync "+k, before["sync"][k], after["sync"][k])
    pair("Year sync traced Python MiB",
         before["sync"]["traced"]["python_peak_mib"], after["sync"]["traced"]["python_peak_mib"])
    for size, b in before["rc4"]["throughput"].items():
        pair(f"RC4 {size} KiB MB/s", b["mb_s"], after["rc4"]["throughput"][size]["mb_s"])
    for k in ("request_512k_ms", "request_512k_loop_delay_ms"):
        for q in ("p50", "p95"):
            pair(f"RC4 {k} {q}", before["rc4"][k][q], after["rc4"][k][q])
    b, a = before["mcp_stdio"], after["mcp_stdio"]
    for q in ("p50", "p95"):
        pair(f"MCP startup ready {q}", b["ready_ms"][q], a["ready_ms"][q])
        for k in ("cold", "warm"):
            pair(f"MCP serial {k} {q}", b["serial"][k][q], a["serial"][k][q])
            for field in ("call_ms", "batch_ms", "ping_ms"):
                pair(f"MCP 8-way {k} {field} {q}", b["concurrent8"][k][field][q],
                     a["concurrent8"][k][field][q])
    pair("MCP schema bytes", b["schema_bytes"], a["schema_bytes"])
    pair("MCP schema estimated tokens", b["schema_est_tokens"], a["schema_est_tokens"])
    for k in ("dashboard_direct_ms", "dashboard_proxy_ms", "dashboard_bundle_ms", "dashboard_compact_ms"):
        if k in before["http"] and k in after["http"]:
            for stage in ("cold", "warm"):
                for q in ("p50", "p95"):
                    pair(f"HTTP {k} {stage} {q}", before["http"][k][stage][q], after["http"][k][stage][q])
    for fmt in ("csv", "json"):
        b, a = before["http"]["exports"][fmt], after["http"]["exports"][fmt]
        for route in ("direct", "proxy"):
            if route in b and route in a:
                for stage in ("ttfb_ms", "total_ms"):
                    for q in ("p50", "p95"):
                        pair(f"HTTP {fmt} {route} {stage} {q}", b[route][stage][q], a[route][stage][q])
        for tier in ("api_memory", "proxy_memory"):
            if tier in b and tier in a:
                for field in ("python_peak_mib", "rss_delta_mib"):
                    pair(f"HTTP {fmt} {tier} {field}", b[tier][field], a[tier][field])
    print("\nEXTENDED: v0.5.0 vs worktree (latency in ms; smaller is better unless rows/s or MB/s)")
    print(f"{'Metric':<65} {'Before':>12} {'After':>12} {'Delta':>10}")
    for label, b, a in metrics:
        if b is not None and a is not None:
            print(f"{label:<65} {b:>12.3f} {a:>12.3f} {_pct_delta(b, a):>10}")
    print("MCP schema exact:", before["mcp_stdio"]["schema_sha256"] == after["mcp_stdio"]["schema_sha256"])
    print("All 8x2 HTTP export SHA-256 exact:", before["http"]["all_export_hashes"] == after["http"]["all_export_hashes"])
    print("Disconnect cleanup:", after["http"].get("disconnect"))
    print("SQL plans: see extended.storage.*.plans in the JSON reports")


if __name__ == "__main__":
    mode, value = sys.argv[1:3]
    if mode == "_stdio":
        from mi_fitness_mcp import config, demo
        from mi_fitness_mcp.main import main
        from mi_fitness_mcp.storage import Database

        path = Path(value).resolve(strict=True)
        config.load_config = lambda: config.Config(database_path=path, logs_path=path.with_suffix(".log"))
        demo.demo_database = lambda: Database(path)
        main(["serve", "--demo"])
    else:
        _http_fixture(mode, value)
