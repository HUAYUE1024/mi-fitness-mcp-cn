"""Lightweight benchmark for mi-fitness-mcp-cn (Mock & Live modes).

Measures:
1. Cold start latency (ms): CLI import, MCP server import, DB open, demo warm startup.
2. Typical MCP Tool Cold-Cache vs Warm-Cache P50 / P95 latency (ms).
3. HTTP request counts (and SQLite connection opens) for compound & repeated operations.
4. MCP response payload size (UTF-8 bytes) and estimated LLM token consumption.

Usage:
    python tools/benchmark.py --mode mock --save-baseline baseline.json
    python tools/benchmark.py --mode mock --compare baseline.json
    python tools/benchmark.py --mode live
    python tools/benchmark.py --mode mock --extended --compare baseline.json

For an exact release comparison, run this same script with PYTHONPATH pointing
to the release checkout's src directory and save its extended JSON first.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import subprocess
import sys
import tempfile
import time
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx


def estimate_tokens(text: str) -> int:
    """Estimate LLM token count for mixed ASCII JSON + CJK text."""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return math.ceil(other / 4.0 + cjk / 1.5)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (p / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 3)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 3)


def _measure_subprocess_ms(code: str, runs: int = 5) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
        )
        _ = proc.stdout
        samples.append((time.perf_counter() - t0) * 1000.0)
    return {
        "p50_ms": percentile(samples, 50),
        "p95_ms": percentile(samples, 95),
        "min_ms": round(min(samples), 3),
    }


def measure_cold_start(runs: int = 5) -> dict[str, Any]:
    cli_import = _measure_subprocess_ms(
        "import mi_fitness_mcp.main; mi_fitness_mcp.main.build_parser()",
        runs=runs,
    )
    server_import = _measure_subprocess_ms(
        "import asyncio, mi_fitness_mcp.server as s; asyncio.run(s.list_tools())",
        runs=runs,
    )
    with tempfile.TemporaryDirectory() as tmp:
        db_file = Path(tmp) / "bench_demo.db"
        # First open seeds the demo DB; subsequent opens test warm demo startup
        seed_code = (
            f"from mi_fitness_mcp.demo import demo_database; "
            f"db = demo_database(r'{db_file}', days=90)"
        )
        first_demo = _measure_subprocess_ms(seed_code, runs=1)
        warm_demo = _measure_subprocess_ms(seed_code, runs=min(runs, 3))

        # Measure opening an already-initialized SQLite DB
        init_code = (
            f"from mi_fitness_mcp.storage import Database; "
            f"db = Database(r'{db_file}')"
        )
        existing_db_open = _measure_subprocess_ms(init_code, runs=runs)

    return {
        "cli_import": cli_import,
        "server_import_and_list_tools": server_import,
        "existing_db_open": existing_db_open,
        "demo_first_startup": first_demo,
        "demo_repeat_startup": warm_demo,
    }


def _seed_realistic_db(db_path: Path, days: int = 90) -> tuple[Any, str, str]:
    """Populate a realistic DB: 90-day demo data + realistic multi-segment sleep stages."""
    from mi_fitness_mcp.demo import DEMO_USER_ID, generate_demo_data
    from mi_fitness_mcp.models import SleepSession, SleepStage
    from mi_fitness_mcp.storage import Database

    db = Database(db_path)
    end = date.today()
    start = end - timedelta(days=days - 1)
    generate_demo_data(db, days=days, seed=42, end=end)

    # Replace sleep sessions with realistic Xiaomi 48-segment nights (~40-60 segments/night)
    tz = timezone(timedelta(hours=8))
    realistic_sleeps: list[SleepSession] = []
    pattern = ("light", "deep", "light", "rem", "light", "awake")
    for offset in range(days - 1, -1, -1):
        day = end - timedelta(days=offset)
        bed = datetime(day.year, day.month, day.day, 23, 15, tzinfo=tz) - timedelta(days=1)
        stages = [SleepStage(stage=pattern[i % len(pattern)], minutes=9) for i in range(48)]
        duration = sum(s.minutes for s in stages)
        awake = sum(s.minutes for s in stages if s.stage == "awake")
        wake = bed + timedelta(minutes=duration)
        key = day.isoformat()
        realistic_sleeps.append(
            SleepSession(
                id=f"demo_sleep_{key}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id=DEMO_USER_ID,
                timezone="Asia/Shanghai",
                collected_at=wake,
                sleep_id=f"demo_{key}",
                start_at=bed,
                end_at=wake,
                duration_minutes=duration,
                time_asleep_minutes=duration - awake,
                time_awake_minutes=awake,
                sleep_score=84,
                is_nap=False,
                stages=stages,
            )
        )
    db.upsert("sleep", realistic_sleeps)
    return db, start.isoformat(), end.isoformat()


class _CountingMockTransport(httpx.AsyncBaseTransport):
    """Simulates Xiaomi Cloud login + RC4 encrypted fitness endpoints with configurable RTT."""

    def __init__(self, rtt_ms: float = 40.0):
        self.rtt_s = rtt_ms / 1000.0
        self.request_count = 0
        self.by_endpoint: dict[str, int] = {}
        self._ssecurity = base64.b64encode(b"0123456789abcdef").decode()

    def reset(self) -> None:
        self.request_count = 0
        self.by_endpoint.clear()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from mi_fitness_mcp.adapters.mi_fitness_cloud import _gen_signed_nonce, _rc4_crypt

        self.request_count += 1
        path = request.url.path
        self.by_endpoint[path] = self.by_endpoint.get(path, 0) + 1
        if self.rtt_s > 0:
            await asyncio.sleep(self.rtt_s)

        if path == "/pass/serviceLogin":
            payload = {
                "passToken": "mock_pass_token_v2",
                "userId": "1000001",
                "ssecurity": self._ssecurity,
                "location": "https://sts.api.io.mi.com/sts/mock",
            }
            return httpx.Response(200, text="&&&START&&&" + json.dumps(payload))

        if path == "/sts/mock":
            return httpx.Response(
                200,
                text="ok",
                headers={"Set-Cookie": "serviceToken=mock_svc_token; Path=/"},
            )

        # Encrypted fitness/sport endpoints
        from urllib.parse import parse_qs

        form = parse_qs(request.content.decode("utf-8"))
        nonce = base64.b64decode(form["_nonce"][0])
        signed_nonce = _gen_signed_nonce(base64.b64decode(self._ssecurity), nonce)
        raw_data = _rc4_crypt(signed_nonce, base64.b64decode(form["data"][0]))
        req_json = json.loads(raw_data.decode("utf-8"))

        now_ts = int(datetime.now(timezone(timedelta(hours=8))).timestamp())
        start_ts = int(req_json.get("start_time", now_ts - 86400))
        mid_ts = start_ts + 3600

        if path == "/app/v1/data/get_sport_records_by_time":
            resp_obj = {
                "code": 0,
                "result": {
                    "sport_records": [
                        {
                            "sid": "1000001",
                            "key": "outdoor_running",
                            "time": mid_ts,
                            "zone_offset": 28800,
                            "zone_name": "Asia/Shanghai",
                            "value": json.dumps(
                                {
                                    "start_time": mid_ts,
                                    "end_time": mid_ts + 1800,
                                    "duration": 1800,
                                    "distance": 5200,
                                    "calories": 380,
                                    "avg_hrm": 146,
                                    "max_hrm": 172,
                                }
                            ),
                        }
                    ],
                    "has_more": False,
                },
            }
        else:
            key = req_json.get("key", "steps")
            data_list = self._fake_records_for_key(key, mid_ts)
            resp_obj = {"code": 0, "result": {"data_list": data_list, "has_more": False}}

        plain = json.dumps(resp_obj, separators=(",", ":")).encode("utf-8")
        cipher_b64 = base64.b64encode(_rc4_crypt(signed_nonce, plain)).decode("ascii")
        return httpx.Response(200, text=cipher_b64)

    @staticmethod
    def _fake_records_for_key(key: str, ts: int) -> list[dict[str, Any]]:
        base = {"sid": "1000001", "time": ts, "zone_offset": 28800, "zone_name": "Asia/Shanghai"}
        if key == "steps":
            return [{**base, "value": json.dumps({"steps": 7500, "distance": 5100, "calories": 280})}]
        if key == "calories":
            return [{**base, "value": json.dumps({"calories": 310})}]
        if key == "heart_rate":
            return [
                {**base, "time": ts + i * 60, "value": json.dumps({"bpm": 68 + (i % 15), "type": 0})}
                for i in range(60)
            ]
        if key == "resting_heart_rate":
            return [{**base, "value": json.dumps({"bpm": 56, "date_time": ts})}]
        if key == "sleep":
            return [
                {
                    **base,
                    "value": json.dumps(
                        {
                            "bedtime": ts - 27000,
                            "wake_up_time": ts,
                            "duration": 450,
                            "awake_duration": 20,
                            "score": 85,
                            "items": [
                                {
                                    "start_time": ts - 27000 + i * 600,
                                    "end_time": ts - 27000 + (i + 1) * 600,
                                    "state": (i % 4) + 1,
                                }
                                for i in range(40)
                            ],
                        }
                    ),
                }
            ]
        if key == "weight":
            return [{**base, "value": json.dumps({"weight": 72.5, "bmi": 23.4, "body_fat_rate": 19.2})}]
        if key == "spo2":
            return [{**base, "value": json.dumps({"spo2": 98, "time": ts})}]
        if key == "stress":
            return [{**base, "value": json.dumps({"stress": 42, "time": ts})}]
        if key == "abnormal_heart_beat":
            return []
        return []


async def _benchmark_mcp_tools(
    db: Any,
    user_id: str,
    start_30d: str,
    start_7d: str,
    end_date: str,
    iterations: int = 15,
) -> dict[str, Any]:
    import sqlite3

    from mi_fitness_mcp import server
    from mi_fitness_mcp.services.analytics import AnalyticsService

    server.db = db
    server.demo_mode = True
    server.query_service = AnalyticsService(db, user_id)

    # Count real sqlite3.connect calls during tool execution
    real_connect = sqlite3.connect
    connect_counter = {"n": 0}

    def counted_connect(*args: Any, **kwargs: Any):
        connect_counter["n"] += 1
        return real_connect(*args, **kwargs)

    sqlite3.connect = counted_connect  # type: ignore[assignment]

    tool_cases: list[tuple[str, str, dict[str, Any]]] = [
        ("get_health_overview", "get_health_overview", {"date": end_date}),
        ("get_period_report_30d", "get_period_report", {"start_date": start_30d, "end_date": end_date}),
        ("get_heart_rate_summary_30d", "get_heart_rate_summary", {"start_date": start_30d, "end_date": end_date}),
        ("get_personal_records", "get_personal_records", {"step_goal": 8000}),
        ("query_sleep_30d", "query_sleep", {"start_date": start_30d, "end_date": end_date}),
        ("query_workouts_30d", "query_workouts", {"start_date": start_30d, "end_date": end_date}),
        ("query_heart_rate_7d_nolimit", "query_heart_rate", {"start_date": start_7d, "end_date": end_date}),
        ("query_heart_rate_7d_limit200", "query_heart_rate", {"start_date": start_7d, "end_date": end_date, "limit": 200}),
        ("find_data_gaps_30d", "find_data_gaps", {"start_date": start_30d, "end_date": end_date}),
    ]

    results: dict[str, Any] = {}
    try:
        for label, tool_name, args in tool_cases:
            # Cold call (clear cache if present)
            if hasattr(server, "clear_caches"):
                server.clear_caches()
            if hasattr(server.query_service, "clear_cache"):
                server.query_service.clear_cache()

            cold_latencies: list[float] = []
            cold_sqlite_opens = 0
            payload_text = ""

            for i in range(min(5, iterations)):
                if hasattr(server, "clear_caches"):
                    server.clear_caches()
                if hasattr(server.query_service, "clear_cache"):
                    server.query_service.clear_cache()
                connect_counter["n"] = 0
                t0 = time.perf_counter()
                (content,) = await server.call_tool(tool_name, args)
                cold_latencies.append((time.perf_counter() - t0) * 1000.0)
                if i == 0:
                    cold_sqlite_opens = connect_counter["n"]
                    payload_text = content.text

            # Warm calls (do NOT clear cache)
            warm_latencies: list[float] = []
            connect_counter["n"] = 0
            for _ in range(iterations):
                t0 = time.perf_counter()
                (content,) = await server.call_tool(tool_name, args)
                warm_latencies.append((time.perf_counter() - t0) * 1000.0)
            warm_sqlite_opens = round(connect_counter["n"] / iterations, 2)

            payload_bytes = len(payload_text.encode("utf-8"))
            results[label] = {
                "cold_p50_ms": percentile(cold_latencies, 50),
                "cold_p95_ms": percentile(cold_latencies, 95),
                "warm_p50_ms": percentile(warm_latencies, 50),
                "warm_p95_ms": percentile(warm_latencies, 95),
                "cold_sqlite_opens": cold_sqlite_opens,
                "warm_sqlite_opens_avg": warm_sqlite_opens,
                "payload_bytes": payload_bytes,
                "est_tokens": estimate_tokens(payload_text),
            }
    finally:
        sqlite3.connect = real_connect  # type: ignore[assignment]

    return results


async def _benchmark_cloud_mock(rtt_ms: float = 40.0) -> dict[str, Any]:
    from mi_fitness_mcp import server
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.config import Config
    from mi_fitness_mcp.services.analytics import AnalyticsService
    from mi_fitness_mcp.services.sync_service import SyncService
    from mi_fitness_mcp.storage import Database

    transport = _CountingMockTransport(rtt_ms=rtt_ms)
    real_async_client = httpx.AsyncClient

    def patched_async_client(*args: Any, **kwargs: Any):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    httpx.AsyncClient = patched_async_client  # type: ignore[misc]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "cloud_bench.db")
            adapter = MiFitnessCloudAdapter(user_id="1000001", pass_token="mock_pt", region="cn")
            cfg = Config(mode="mi_fitness_cloud", region="cn", database_path=Path(tmp) / "cloud_bench.db")
            sync_svc = SyncService(adapter, db, default_lookback_days=14, chunk_days=7)

            server.config = cfg
            server.db = db
            server.adapter = adapter
            server.sync_service = sync_svc
            server.query_service = AnalyticsService(db, "1000001")
            server.demo_mode = False
            server.sync_active = False

            # 1) Concurrent initial connection (5 simultaneous calls)
            transport.reset()
            t0 = time.perf_counter()
            await asyncio.gather(*(adapter.connect() for _ in range(5)))
            concurrent_connect_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            concurrent_connect_reqs = transport.request_count

            # 2) Repeated get_connection_status (5 sequential calls)
            transport.reset()
            status_latencies: list[float] = []
            status_payload = ""
            for _ in range(5):
                t0 = time.perf_counter()
                (content,) = await server.call_tool("get_connection_status", {})
                status_latencies.append((time.perf_counter() - t0) * 1000.0)
                status_payload = content.text
            status_reqs = transport.request_count

            # 3) Cold 14-day full sync (all 8 data types)
            end_dt = date.today()
            start_14d = (end_dt - timedelta(days=13)).isoformat()
            end_str = end_dt.isoformat()

            transport.reset()
            t0 = time.perf_counter()
            (sync_cold_content,) = await server.call_tool(
                "sync_data",
                {"start_date": start_14d, "end_date": end_str},
            )
            sync_cold_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            sync_cold_reqs = transport.request_count
            sync_cold_bytes = len(sync_cold_content.text.encode("utf-8"))

            # 4) Warm / Repeat 14-day sync immediately after
            transport.reset()
            t0 = time.perf_counter()
            (sync_warm_content,) = await server.call_tool(
                "sync_data",
                {"start_date": start_14d, "end_date": end_str},
            )
            sync_warm_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            sync_warm_reqs = transport.request_count
            sync_warm_bytes = len(sync_warm_content.text.encode("utf-8"))

            await adapter.close()
            if hasattr(db, "close"):
                db.close()

            return {
                "rtt_ms": rtt_ms,
                "concurrent_connect_5x": {
                    "elapsed_ms": concurrent_connect_ms,
                    "http_requests": concurrent_connect_reqs,
                },
                "get_connection_status_5x": {
                    "cold_ms": round(status_latencies[0], 2),
                    "warm_p50_ms": percentile(status_latencies[1:], 50),
                    "warm_p95_ms": percentile(status_latencies[1:], 95),
                    "total_http_requests": status_reqs,
                    "payload_bytes": len(status_payload.encode("utf-8")),
                    "est_tokens": estimate_tokens(status_payload),
                },
                "sync_all_8_types_14d_cold": {
                    "elapsed_ms": sync_cold_ms,
                    "http_requests": sync_cold_reqs,
                    "payload_bytes": sync_cold_bytes,
                    "est_tokens": estimate_tokens(sync_cold_content.text),
                },
                "sync_all_8_types_14d_warm": {
                    "elapsed_ms": sync_warm_ms,
                    "http_requests": sync_warm_reqs,
                    "payload_bytes": sync_warm_bytes,
                    "est_tokens": estimate_tokens(sync_warm_content.text),
                },
            }
    finally:
        httpx.AsyncClient = real_async_client  # type: ignore[misc]


async def _benchmark_live(iterations: int = 5) -> dict[str, Any]:
    """Run read + status benchmarks against real local config & Xiaomi credentials."""
    from mi_fitness_mcp import server
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.auth import load_mi_fitness_token
    from mi_fitness_mcp.config import load_config
    from mi_fitness_mcp.services.analytics import AnalyticsService
    from mi_fitness_mcp.services.sync_service import SyncService
    from mi_fitness_mcp.storage import Database

    cfg = load_config()
    if cfg.mode != "mi_fitness_cloud":
        raise RuntimeError("Live mode requires configured mi_fitness_cloud mode (`mi-fitness-mcp setup`)")
    user_id, pass_token = load_mi_fitness_token()
    if not user_id or not pass_token:
        raise RuntimeError("Live mode requires Xiaomi credentials in OS keyring")

    db = Database(cfg.database_path)
    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=cfg.region)
    adapter.http_timeout = cfg.http_timeout_seconds
    adapter.request_retries = cfg.request_retries
    adapter.max_pages = cfg.max_pages

    server.config = cfg
    server.db = db
    server.adapter = adapter
    server.sync_service = SyncService(adapter, db, cfg.default_lookback_days, cfg.sync_chunk_days)
    server.query_service = AnalyticsService(db, user_id)
    server.demo_mode = False

    end_dt = date.today()
    start_30d = (end_dt - timedelta(days=29)).isoformat()
    start_7d = (end_dt - timedelta(days=6)).isoformat()
    end_str = end_dt.isoformat()

    try:
        tools_report = await _benchmark_mcp_tools(db, user_id, start_30d, start_7d, end_str, iterations=iterations)

        status_latencies: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            await server.call_tool("get_connection_status", {})
            status_latencies.append((time.perf_counter() - t0) * 1000.0)

        return {
            "tools": tools_report,
            "live_connection_status": {
                "cold_ms": round(status_latencies[0], 2),
                "warm_p50_ms": percentile(status_latencies[1:], 50),
                "warm_p95_ms": percentile(status_latencies[1:], 95),
            },
        }
    finally:
        await adapter.close()
        if hasattr(db, "close"):
            db.close()


def _pct_delta(before: float, after: float) -> str:
    if before == 0:
        return "0.0%" if after == 0 else "N/A"
    delta = (after - before) / before * 100.0
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.1f}%"


def print_comparison(before: dict[str, Any], after: dict[str, Any]) -> None:
    print("\n" + "=" * 78)
    print("BEFORE vs AFTER PERFORMANCE COMPARISON")
    print("=" * 78)

    print("\n[1] Cold Start Latency (ms)")
    print(f"{'Metric':<34} {'Before P50':>12} {'After P50':>12} {'Delta':>10}")
    for key in before["cold_start"]:
        b = before["cold_start"][key]["p50_ms"]
        a = after["cold_start"][key]["p50_ms"]
        print(f"{key:<34} {b:>12.2f} {a:>12.2f} {_pct_delta(b, a):>10}")

    if "tools" in before and "tools" in after:
        print("\n[2] MCP Tool Latency (ms) - Cold & Warm P50 / P95")
        print(
            f"{'Tool':<30} {'Cold P95 B->A':>22} {'Warm P95 B->A':>22} {'SQLite Open B->A':>18}"
        )
        for key in before["tools"]:
            bt, at = before["tools"][key], after["tools"][key]
            cold_s = f"{bt['cold_p95_ms']:.1f}->{at['cold_p95_ms']:.1f} ({_pct_delta(bt['cold_p95_ms'], at['cold_p95_ms'])})"
            warm_s = f"{bt['warm_p95_ms']:.1f}->{at['warm_p95_ms']:.1f} ({_pct_delta(bt['warm_p95_ms'], at['warm_p95_ms'])})"
            open_s = f"{bt['cold_sqlite_opens']}->{at['cold_sqlite_opens']}"
            print(f"{key:<30} {cold_s:>22} {warm_s:>22} {open_s:>18}")

        print("\n[4] MCP Payload Bytes & Estimated Tokens")
        print(f"{'Tool':<30} {'Bytes Before':>12} {'Bytes After':>12} {'Delta':>10} {'Tokens B->A':>18}")
        for key in before["tools"]:
            bt, at = before["tools"][key], after["tools"][key]
            print(
                f"{key:<30} {bt['payload_bytes']:>12} {at['payload_bytes']:>12} "
                f"{_pct_delta(bt['payload_bytes'], at['payload_bytes']):>10} "
                f"{bt['est_tokens']}->{at['est_tokens']:>6}"
            )

    if "cloud_mock" in before and "cloud_mock" in after:
        print("\n[3] Cloud Mock HTTP Requests & Latency")
        bc, ac = before["cloud_mock"], after["cloud_mock"]
        rows = [
            (
                "concurrent_connect_5x",
                bc["concurrent_connect_5x"]["http_requests"],
                ac["concurrent_connect_5x"]["http_requests"],
                bc["concurrent_connect_5x"]["elapsed_ms"],
                ac["concurrent_connect_5x"]["elapsed_ms"],
            ),
            (
                "get_connection_status_5x",
                bc["get_connection_status_5x"]["total_http_requests"],
                ac["get_connection_status_5x"]["total_http_requests"],
                bc["get_connection_status_5x"]["warm_p95_ms"],
                ac["get_connection_status_5x"]["warm_p95_ms"],
            ),
            (
                "sync_8_types_14d_cold",
                bc["sync_all_8_types_14d_cold"]["http_requests"],
                ac["sync_all_8_types_14d_cold"]["http_requests"],
                bc["sync_all_8_types_14d_cold"]["elapsed_ms"],
                ac["sync_all_8_types_14d_cold"]["elapsed_ms"],
            ),
            (
                "sync_8_types_14d_warm",
                bc["sync_all_8_types_14d_warm"]["http_requests"],
                ac["sync_all_8_types_14d_warm"]["http_requests"],
                bc["sync_all_8_types_14d_warm"]["elapsed_ms"],
                ac["sync_all_8_types_14d_warm"]["elapsed_ms"],
            ),
        ]
        print(f"{'Scenario':<26} {'HTTP B->A':>16} {'Req Delta':>10} {'Latency B->A (ms)':>22} {'Lat Delta':>10}")
        for name, br, ar, bl, al in rows:
            print(
                f"{name:<26} {f'{br}->{ar}':>16} {_pct_delta(br, ar):>10} "
                f"{f'{bl:.1f}->{al:.1f}':>22} {_pct_delta(bl, al):>10}"
            )


def compare_reports(before: dict[str, Any], after: dict[str, Any]) -> None:
    if "extended" in before and "extended" in after:
        from benchmark_extended import print_extended_comparison, verify_extended_compatibility

        verify_extended_compatibility(before["extended"], after["extended"])
        print_comparison(before, after)
        print_extended_comparison(before["extended"], after["extended"])
    else:
        print_comparison(before, after)


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark mi-fitness-mcp-cn performance")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--runs", type=int, default=5, help="Subprocess runs for cold start")
    parser.add_argument("--iterations", type=int, default=15, help="Warm cache iterations")
    parser.add_argument("--rtt-ms", type=float, default=40.0, help="Simulated RTT in mock cloud mode")
    parser.add_argument("--save-baseline", type=Path, help="Save benchmark JSON report to file")
    parser.add_argument("--compare", type=Path, help="Compare current results against baseline JSON")
    parser.add_argument("--extended", action="store_true", help="Offline full-year SQLite, crypto, real stdio and HTTP suite")
    args = parser.parse_args()
    if args.runs < 1 or args.iterations < 1:
        parser.error("--runs and --iterations must be positive")
    if args.extended and args.mode != "mock":
        parser.error("--extended is offline; use --mode mock")

    report: dict[str, Any] = {
        "mode": args.mode,
        "timestamp": datetime.now(UTC).isoformat(),
        "cold_start": measure_cold_start(runs=args.runs),
    }

    if args.mode == "mock":
        with tempfile.TemporaryDirectory() as tmp:
            db, _start_90d, end_str = _seed_realistic_db(Path(tmp) / "bench.db", days=90)
            end_dt = date.fromisoformat(end_str)
            start_30d = (end_dt - timedelta(days=29)).isoformat()
            start_7d = (end_dt - timedelta(days=6)).isoformat()
            report["tools"] = asyncio.run(
                _benchmark_mcp_tools(
                    db, "demo", start_30d, start_7d, end_str, iterations=args.iterations
                )
            )
            if hasattr(db, "close"):
                db.close()
        report["cloud_mock"] = asyncio.run(_benchmark_cloud_mock(rtt_ms=args.rtt_ms))
        if args.extended:
            from benchmark_extended import measure_extended

            with tempfile.TemporaryDirectory(prefix="mi-fitness-extended-") as tmp:
                report["extended"] = measure_extended(Path(tmp), args.runs, args.iterations)
    else:
        report.update(asyncio.run(_benchmark_live(iterations=args.iterations)))

    if args.save_baseline:
        args.save_baseline.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Saved report to {args.save_baseline}")

    print(json.dumps(report, indent=2, ensure_ascii=False))

    if args.compare:
        before = json.loads(args.compare.read_text(encoding="utf-8"))
        compare_reports(before, report)


if __name__ == "__main__":
    main()
