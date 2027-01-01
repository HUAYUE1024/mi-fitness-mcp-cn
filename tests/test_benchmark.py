"""Negative control for the real benchmark comparison entry point."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mi_fitness_mcp.demo import DEMO_USER_ID
from mi_fitness_mcp.storage import Database


async def test_extended_benchmark_measures_the_cursor_transaction(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import benchmark_extended

    first, last = "2024-02-28", "2024-02-29"
    monkeypatch.setattr(benchmark_extended, "START", first)
    monkeypatch.setattr(benchmark_extended, "STOP", last)
    monkeypatch.setattr(benchmark_extended, "SAMPLES", 2 * 1441)
    db = Database(tmp_path / "bench.db")
    try:
        result = await benchmark_extended._dense_sync(db, trace=False)
        assert result["rows"] == db.count("heart_rate", DEMO_USER_ID, first, last) == 2 * 1441
        assert result["upsert_ms"] > 0 and result["upsert_rows_s"] > 0
        assert db.get_sync_state(DEMO_USER_ID, "heart_rate")["last_record_timestamp"].startswith(last)
    finally:
        db.close()


def test_extended_comparison_exits_nonzero_on_contract_mismatches(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import benchmark
    import benchmark_extended

    baseline = tmp_path / "baseline.json"
    before = {
        "mcp_stdio": {"schema_sha256": "schema-before"},
        "http": {"all_export_hashes": {"heart_rate_csv": "csv-before"}},
    }
    baseline.write_text(json.dumps({"cold_start": {}, "extended": before}), encoding="utf-8")
    after = {
        "mcp_stdio": {"schema_sha256": "schema-after"},
        "http": {"all_export_hashes": {"heart_rate_csv": "csv-after"}},
    }

    async def mocked(*_a, **_kw):
        return {}

    monkeypatch.setattr(sys, "argv", ["benchmark.py", "--extended", "--compare", str(baseline)])
    monkeypatch.setattr(benchmark, "measure_cold_start", lambda **_: {})
    monkeypatch.setattr(benchmark, "_seed_realistic_db", lambda *_a, **_kw: (
        SimpleNamespace(close=lambda: None), "2025-01-01", "2025-02-01",
    ))
    monkeypatch.setattr(benchmark, "_benchmark_mcp_tools", mocked)
    monkeypatch.setattr(benchmark, "_benchmark_cloud_mock", mocked)
    monkeypatch.setattr(benchmark_extended, "measure_extended", lambda *_: after)
    with pytest.raises(SystemExit, match="MCP schema SHA-256.*HTTP export SHA-256") as exc:
        benchmark.main()
    assert exc.value.code
    benchmark_extended.verify_extended_compatibility(before, before)


async def test_live_benchmark_never_migrates_or_requests_cloud_credentials(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from mi_fitness_mcp import auth, server
    from mi_fitness_mcp.config import Config
    from mi_fitness_mcp.storage import SCHEMA_VERSION, DatabaseNotReadyError

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import benchmark

    path = tmp_path / "installed.db"
    Database(path).close()
    cfg = Config(mode="mi_fitness_cloud", database_path=path)

    def account(*, local_only):
        assert local_only
        return cfg, "benchmark-fixture", None

    monkeypatch.setattr(auth, "load_default_account", account)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION - 1}")
        with pytest.raises(DatabaseNotReadyError):
            await benchmark._benchmark_live(1)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    async def fake(name, args):
        assert not server.demo_mode and server.db._read_only
        assert name != "get_connection_status"
        return {"status": "ok"}, "{}"

    monkeypatch.setattr(server, "_call_tool_payload", fake)
    result = await benchmark._benchmark_live(1)
    assert result["source"] == "local_read_only" and "get_health_context_30d" in result["tools"]

    async def error(name, args):
        return {"status": "error"}, "{}"

    monkeypatch.setattr(server, "_call_tool_payload", error)
    with pytest.raises(RuntimeError, match="Benchmark failed"):
        await benchmark._benchmark_live(1)
