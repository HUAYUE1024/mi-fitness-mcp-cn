"""Regression tests for covering indexes, multi-row upsert, cache isolation, and streaming export."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest

from mi_fitness_mcp.adapters.mi_fitness_cloud import _RAW_PAGE_CACHE_BYTES, _raw_page_weight
from mi_fitness_mcp.api._auth import _create_key_record
from mi_fitness_mcp.api._context import _migrate_key_secrets
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.constants import HEART_RATE_ZONES
from mi_fitness_mcp.models import (
    HeartRateSample,
    SleepSession,
    SleepStage,
    SpO2Sample,
    StressSample,
)
from mi_fitness_mcp.security import xiaomi_https_url
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database
from mi_fitness_mcp.storage.schema import TABLES


def _hr(
    ident: str,
    ts: str,
    bpm: int = 72,
    sample_type: str = "passive",
    user_id: str = "u1",
    collected_at: str | None = None,
) -> HeartRateSample:
    dt = datetime.fromisoformat(ts)
    cdt = datetime.fromisoformat(collected_at) if collected_at else dt
    return HeartRateSample(
        id=ident,
        provider="mi_fitness",
        source_type="cloud_session",
        user_id=user_id,
        collected_at=cdt,
        timestamp=dt,
        bpm=bpm,
        sample_type=sample_type,
    )


def test_schema_v5_to_v6_upgrades_covering_indexes_atomically(tmp_path):
    """Opening a v5 DB must atomically upgrade sample indexes in-place to covering indexes."""
    path = tmp_path / "legacy_v5.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        for table in TABLES.values():
            conn.execute(table.ddl())
            # Create the legacy v5 non-covering indexes.
            conn.execute(
                f"CREATE INDEX {table.time_index} ON {table.name}(user_id, {table.time_col})"
            )
        conn.execute(
            "CREATE INDEX idx_heart_rate_samples_user_type_ts "
            "ON heart_rate_samples(user_id, sample_type, timestamp)"
        )
        conn.execute(
            "CREATE INDEX idx_heart_rate_samples_user_type_bpm "
            "ON heart_rate_samples(user_id, sample_type, bpm)"
        )
        conn.execute(
            "CREATE INDEX idx_stress_samples_user_level_ts "
            "ON stress_samples(user_id, level, timestamp)"
        )
        conn.executemany(
            "INSERT INTO heart_rate_samples "
            "(id, provider, source_type, user_id, timestamp, bpm, sample_type) "
            "VALUES (?, 'mi_fitness', 'cloud_session', 'u1', '2026-04-01T08:00:00+08:00', ?, ?)",
            [("hr1", 52, "resting"), ("hr2", 79, "passive"), ("hr3", 70, "passive")],
        )
        conn.execute("PRAGMA user_version = 5")
        conn.commit()
    finally:
        conn.close()

    db = Database(path)
    try:
        with db._get_connection() as c:
            assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            idx_sql = dict(
                c.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
                ).fetchall()
            )
            assert (
                idx_sql["idx_heart_rate_samples_user_timestamp"]
                == "CREATE INDEX idx_heart_rate_samples_user_timestamp "
                "ON heart_rate_samples(user_id, timestamp, sample_type, bpm)"
            )
            assert (
                idx_sql["idx_heart_rate_samples_user_type_ts"]
                == "CREATE INDEX idx_heart_rate_samples_user_type_ts "
                "ON heart_rate_samples(user_id, sample_type, timestamp, bpm)"
            )
            assert (
                idx_sql["idx_spo2_samples_user_timestamp"]
                == "CREATE INDEX idx_spo2_samples_user_timestamp "
                "ON spo2_samples(user_id, timestamp, spo2_pct)"
            )
            assert (
                idx_sql["idx_stress_samples_user_timestamp"]
                == "CREATE INDEX idx_stress_samples_user_timestamp "
                "ON stress_samples(user_id, timestamp, stress_score, level)"
            )
            assert (
                idx_sql["idx_stress_samples_user_level_ts"]
                == "CREATE INDEX idx_stress_samples_user_level_ts "
                "ON stress_samples(user_id, level, timestamp, stress_score)"
            )

            plan_hr = [
                r[3]
                for r in c.execute(
                    "EXPLAIN QUERY PLAN SELECT ROUND(AVG(bpm), 1) FROM heart_rate_samples "
                    "WHERE user_id='u1' AND timestamp>='2026-04-01' AND timestamp<'2026-04-02'"
                )
            ]
            assert any("USING COVERING INDEX" in step for step in plan_hr), plan_hr

            plan_stress = [
                r[3]
                for r in c.execute(
                    "EXPLAIN QUERY PLAN SELECT timestamp, stress_score, level FROM stress_samples "
                    "WHERE user_id='u1' AND level='high' AND timestamp>='2026-04-01' AND timestamp<'2026-04-02'"
                )
            ]
            assert any("USING COVERING INDEX" in step for step in plan_stress), plan_stress

        args = ("heart_rate", "u1", "2026-04-01", "2026-04-01")
        assert [r["bpm"] for r in db.query(*args)] == [52, 79, 70]
        assert db.query(*args, descending=True, limit=1)[0]["bpm"] == 70
        assert db.query(*args, where={"sample_type": "passive"}, limit=1)[0]["bpm"] == 79
        with db.export_rows(*args, ("bpm",), as_json=True) as (_, rows):
            assert [json.loads(row[0])["bpm"] for row in rows] == [52, 79, 70]
        with db.export_rows(*args, ("bpm",)) as (_, rows):
            assert [row[0] for row in rows] == [52, 79, 70]
    finally:
        db.close()


def test_heart_rate_summary_and_period_stats_exact_with_and_without_type_index(tmp_path):
    """Fast split-index paths must match fallback results identically across all sample types."""
    db = Database(tmp_path / "hr_exact.db")
    try:
        start = datetime(2026, 3, 1, 0, 0)
        samples: list[HeartRateSample] = []
        for d in range(3):
            for m in range(40):
                ts = (start + timedelta(days=d, minutes=m)).isoformat()
                samples.append(_hr(f"p-{d}-{m}", ts, bpm=65 + (m % 50), sample_type="passive"))
            day_dt = start + timedelta(days=d)
            samples.append(_hr(f"r-{d}", (day_dt + timedelta(hours=6)).isoformat(), bpm=52 + d, sample_type="resting"))
            samples.append(_hr(f"a-{d}", (day_dt + timedelta(hours=8)).isoformat(), bpm=142, sample_type="active"))
            samples.append(_hr(f"w-{d}", (day_dt + timedelta(hours=9)).isoformat(), bpm=165, sample_type="workout"))
        db.upsert("heart_rate", samples)
        # A type preserved from a local import is not one of the current model literals.
        with db._get_connection() as conn:
            conn.execute(
                "UPDATE heart_rate_samples SET sample_type='legacy' WHERE id='a-0'"
            )
            conn.commit()

        fast_summary = db.heart_rate_summary_data("u1", "2026-03-01", "2026-03-03", HEART_RATE_ZONES)
        fast_period = db.period_heart_rate_stats("u1", "2026-03-01", "2026-03-03")
        # Also verify empty edges works cleanly.
        empty_edges = db.heart_rate_summary_data("u1", "2026-03-01", "2026-03-03", ())
        assert empty_edges["zone_samples"] == {}

        with db._get_connection() as conn:
            conn.execute("DROP INDEX idx_heart_rate_samples_user_type_ts")
            conn.commit()

        fallback_summary = db.heart_rate_summary_data("u1", "2026-03-01", "2026-03-03", HEART_RATE_ZONES)
        fallback_period = db.period_heart_rate_stats("u1", "2026-03-01", "2026-03-03")
        assert fast_summary == fallback_summary
        assert fast_period == fallback_period
    finally:
        db.close()


def test_heart_rate_summary_short_window_skips_old_non_passive_rows(tmp_path):
    db = Database(tmp_path / "short-window.db")
    try:
        db.upsert("heart_rate", [_hr("today", "2026-04-01T08:00:00")])
        with db._get_connection() as conn:
            conn.executemany(
                "INSERT INTO heart_rate_samples (id, provider, source_type, user_id, timestamp, bpm, sample_type)"
                " VALUES (?, 'mi_fitness', 'cloud_session', 'u1', '2025-01-01T08:00:00', 67, 'active')",
                [(str(i),) for i in range(5000)],
            )
            conn.commit()
            # Set an instruction ceiling instead of asserting a flaky wall-clock time.
            conn.set_progress_handler(lambda: 1, 3000)
            try:
                result = db.heart_rate_summary_data("u1", "2026-04-01", "2026-04-01", HEART_RATE_ZONES)
            finally:
                conn.set_progress_handler(None, 0)
        assert result["overall"]["count"] == sum(result["zone_samples"].values()) == 1
    finally:
        db.close()


@pytest.mark.parametrize("variable_limit", [999, 49])
def test_upsert_honors_connection_variable_limit(tmp_path, variable_limit):
    db = Database(tmp_path / "vars.db")
    try:
        with db._get_connection() as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, variable_limit)
        single = [_hr(str(i), "2026-04-01T08:00:00") for i in range(1200)]
        mixed = [_hr(str(i), "2026-04-01T08:00:00", user_id=f"u{2 + i % 2}") for i in range(100)]
        assert db.upsert("heart_rate", single)["added"] == 1200
        assert db.upsert("heart_rate", mixed)["added"] == 100
        assert db.upsert("heart_rate", mixed) == {"added": 0, "updated": 0, "skipped": 100}
    finally:
        db.close()


def test_upsert_fast_multi_row_insert_mixed_users_and_compiled_encode(tmp_path):
    """Verify single-user multi-row insert (>500 rows), updates, skips, multi-user batches, and stages encode."""
    db = Database(tmp_path / "upsert.db")
    try:
        base = datetime(2026, 5, 1, 0, 0)
        # 1,250 fresh single-user rows -> splits across 500 + 500 + 250 multi-row INSERTs.
        batch1 = [
            _hr(f"h-{i}", (base + timedelta(minutes=i)).isoformat(), bpm=60 + (i % 40))
            for i in range(1250)
        ]
        # Distinct collected_at != timestamp on one row to exercise non-identical branch in fast encoder.
        batch1[0] = _hr(
            "h-0",
            base.isoformat(),
            bpm=60,
            collected_at=(base + timedelta(seconds=5)).isoformat(),
        )
        assert db.upsert("heart_rate", batch1) == {"added": 1250, "updated": 0, "skipped": 0}
        # Idempotent re-upsert skips all rows.
        assert db.upsert("heart_rate", batch1) == {"added": 0, "updated": 0, "skipped": 1250}

        # Partial update + new rows (existing > 0 path).
        modified = batch1[:10]
        modified[0] = modified[0].model_copy(update={"bpm": 99})
        modified.append(_hr("h-new", (base + timedelta(days=2)).isoformat(), bpm=75))
        assert db.upsert("heart_rate", modified) == {"added": 1, "updated": 1, "skipped": 9}

        # Multi-user mixed batch (>400 rows) exercises _MULTI_USER_PROBE_CHUNK fallback.
        mixed = [
            _hr(f"m-{i}", (base + timedelta(minutes=i)).isoformat(), bpm=70, user_id="u1" if i % 2 == 0 else "u2")
            for i in range(450)
        ]
        assert db.upsert("heart_rate", mixed) == {"added": 450, "updated": 0, "skipped": 0}
        assert db.upsert("heart_rate", mixed[:50]) == {"added": 0, "updated": 0, "skipped": 50}

        # Generic compiled encoder with SleepSession list-of-models (stages).
        sleep = SleepSession(
            id="s1",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            sleep_id="s1",
            start_at=datetime(2026, 5, 1, 23, 0),
            end_at=datetime(2026, 5, 2, 7, 0),
            duration_minutes=480,
            time_asleep_minutes=450,
            time_awake_minutes=30,
            stages=[SleepStage(stage="deep", minutes=120), SleepStage(stage="light", minutes=330)],
        )
        assert db.upsert("sleep", [sleep]) == {"added": 1, "updated": 0, "skipped": 0}
        rows = db.query("sleep", "u1", "2026-05-02", "2026-05-02", columns=("stages",))
        assert json.loads(rows[0]["stages"]) == [
            {"stage": "deep", "minutes": 120},
            {"stage": "light", "minutes": 330},
        ]
    finally:
        db.close()


def test_indexed_days_multi_year_dense_and_stress_spo2_skip_scans(tmp_path):
    """Long dense ranges use one day-seek query, while small sparse ranges scan."""
    db_dense = Database(tmp_path / "dense_3yr.db")
    db_sparse = Database(tmp_path / "sparse_3yr.db")
    try:
        # Three windows of samples in a 1,100-day span.
        d0 = datetime(2023, 1, 1, 0, 0)
        dense_rows: list[HeartRateSample] = []
        for offset_days in (*range(0, 32), *range(535, 567), *range(1068, 1100)):
            for m in range(36):
                ts = (d0 + timedelta(days=offset_days, minutes=m)).isoformat()
                dense_rows.append(_hr(f"d-{offset_days}-{m}", ts))
        db_dense.upsert("heart_rate", dense_rows)

        # Also add dense stress & spo2 samples across 3 days.
        stress_rows = [
            StressSample(
                id=f"st-{d}-{m}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id="u1",
                timestamp=d0 + timedelta(days=d, minutes=m),
                stress_score=40,
                level="medium",
            )
            for d in range(3)
            for m in range(40)
        ]
        spo2_rows = [
            SpO2Sample(
                id=f"sp-{d}-{m}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id="u1",
                timestamp=d0 + timedelta(days=d, minutes=m),
                spo2_pct=98,
            )
            for d in range(3)
            for m in range(40)
        ]
        db_dense.upsert("stress", stress_rows)
        db_dense.upsert("spo2", spo2_rows)

        start_s = d0.date().isoformat()
        end_s = (d0 + timedelta(days=1099)).date().isoformat()
        trace_dense: list[str] = []
        with db_dense._get_connection() as conn:
            conn.set_trace_callback(trace_dense.append)
            try:
                days = db_dense.distinct_dates("heart_rate", "u1", start_s, end_s)
                stress_days = db_dense.distinct_dates("stress", "u1", start_s, "2023-01-03")
                spo2_days = db_dense.distinct_dates("spo2", "u1", start_s, "2023-01-03")
            finally:
                conn.set_trace_callback(None)
        assert len(days) == 96
        assert days == sorted({row.timestamp.date().isoformat() for row in dense_rows})
        assert sum("WITH RECURSIVE days" in q for q in trace_dense) == 3
        assert stress_days == ["2023-01-01", "2023-01-02", "2023-01-03"]
        assert spo2_days == ["2023-01-01", "2023-01-02", "2023-01-03"]
        assert not any("SELECT DISTINCT" in q for q in trace_dense)

        # Sparse 1,100-day range (1 row/day) must fall back to SELECT DISTINCT.
        sparse_rows = [
            _hr(f"s-{d}", (d0 + timedelta(days=d)).isoformat()) for d in range(1100)
        ]
        db_sparse.upsert("heart_rate", sparse_rows)
        trace_sparse: list[str] = []
        with db_sparse._get_connection() as conn:
            conn.set_trace_callback(trace_sparse.append)
            try:
                sparse_days = db_sparse.distinct_dates("heart_rate", "u1", start_s, end_s)
            finally:
                conn.set_trace_callback(None)
        assert sparse_days == [row.timestamp.date().isoformat() for row in sparse_rows]
        assert any("SELECT DISTINCT" in q for q in trace_sparse)
    finally:
        db_dense.close()
        db_sparse.close()


def test_observer_lock_decoupled_from_conn_lock_and_close_safe(tmp_path):
    """cache_token() must not stall on _conn_lock once initialized and must reject calls after close."""
    db = Database(tmp_path / "observer.db")
    try:
        token1 = db.cache_token()
        # Hold _conn_lock in current thread and call cache_token() from another thread:
        # with _observer_lock decoupled, cache_token() completes immediately without waiting on _conn_lock!
        observed: list[tuple[int, int]] = []
        err: list[BaseException] = []

        def read_token():
            try:
                observed.append(db.cache_token())
            except BaseException as exc:
                err.append(exc)

        with db._conn_lock:
            t = threading.Thread(target=read_token)
            t.start()
            t.join(timeout=2.0)
            assert not t.is_alive(), "cache_token() blocked on _conn_lock"
        assert not err
        assert observed == [token1]
    finally:
        db.close()

    with pytest.raises(RuntimeError, match="closed"):
        db.cache_token()


@pytest.mark.asyncio
async def test_cache_singleflight_mutation_isolation_and_readonly_zero_clone():
    """Leader mutation cannot corrupt cached values or coalesced followers; copy=False avoids cloning."""
    # 1. Normal-sized entry with coalesced follower
    cache = TTLCache("test_iso", copy_on_read=True)
    started = asyncio.Event()
    release = asyncio.Event()

    async def load():
        started.set()
        await release.wait()
        return [{"bpm": 70, "tag": "ok"}]

    t1 = asyncio.create_task(cache.get_or_set_async("k1", load, 60.0))
    await started.wait()
    t2 = asyncio.create_task(cache.get_or_set_async("k1", load, 60.0))
    await asyncio.sleep(0)
    release.set()

    r1 = await t1
    r1[0]["bpm"] = 999  # Mutate immediately after leader finishes!
    r2 = await t2
    assert r2 == [{"bpm": 70, "tag": "ok"}]
    hit, r3 = cache.get("k1")
    assert hit and r3 == [{"bpm": 70, "tag": "ok"}]

    # 2. Oversized entry (not stored in cache) with coalesced follower
    budget_cache = TTLCache("test_over", copy_on_read=True, budget=(10, lambda _: 100))
    started2 = asyncio.Event()
    release2 = asyncio.Event()

    async def load_big():
        started2.set()
        await release2.wait()
        return [{"bpm": 88}]

    b1 = asyncio.create_task(budget_cache.get_or_set_async("big", load_big, 60.0))
    await started2.wait()
    b2 = asyncio.create_task(budget_cache.get_or_set_async("big", load_big, 60.0))
    await asyncio.sleep(0)
    release2.set()

    out1 = await b1
    out1[0]["bpm"] = -1
    out2 = await b2
    assert out2 == [{"bpm": 88}]

    # 3. Read-only copy=False returns same object on hit, while copy=True stays isolated.
    ro_cache = TTLCache("test_ro", copy_on_read=True)
    original = [{"bpm": 60}]
    v1 = await ro_cache.get_or_set_async("ro", lambda: asyncio.sleep(0, result=original), 60.0, copy=False)
    v2 = await ro_cache.get_or_set_async("ro", lambda: asyncio.sleep(0, result=[]), 60.0, copy=False)
    assert v1 is original and v2 is original
    v3 = await ro_cache.get_or_set_async("ro", lambda: asyncio.sleep(0, result=[]), 60.0, copy=True)
    v3[0]["bpm"] = 123
    assert original == [{"bpm": 60}]

    # 4. _raw_page_weight charges actual values and stops on oversized pages.
    small = [{"time": i, "value": '{"bpm":72}'} for i in range(10)]
    large = [{"time": i, "value": '{"bpm":72}'} for i in range(1000)]
    w_small = _raw_page_weight(small)
    w_large = _raw_page_weight(large)
    assert w_small > 0
    assert 50 * w_small < w_large < 200 * w_small
    huge = [{"value": "x" * (_RAW_PAGE_CACHE_BYTES // 10)} for _ in range(40)]
    assert _raw_page_weight(huge) > _RAW_PAGE_CACHE_BYTES


def test_cache_budget_counts_large_item_between_small_items(monkeypatch):
    from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud

    monkeypatch.setattr(cloud, "_RAW_PAGE_CACHE_BYTES", 65_536)
    cache = cloud.MiFitnessCloudAdapter()._cloud_cache
    page = [{"value": "short"} for _ in range(64)]
    page[1]["value"] = "x" * 65_537
    cache.set("oversized", page, 60)
    assert cache.stats()["size"] == 0


def test_export_rows_as_json_matches_python_dumps_byte_for_byte(tmp_path):
    """SQLite json_object() projection must match Python json.dumps() across edge characters."""
    db = Database(tmp_path / "exp.db")
    try:
        db.upsert("heart_rate", [_hr("h1", "2026-04-01T08:00:00+08:00", 72, "passive")])
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO heart_rate_samples "
                "(id, provider, source_type, user_id, timestamp, bpm, sample_type) "
                "VALUES ('h2', 'mi_fitness', 'cloud_session', 'u1', "
                "'2026-04-01T08:01:00+08:00', 80, ?)",
                ('a"b\\c\n中\t/test',),
            )
            conn.commit()
        cols = ("timestamp", "bpm", "sample_type")
        with db.export_rows("heart_rate", "u1", "2026-04-01", "2026-04-01", cols, include_count=True, as_json=True) as (
            count,
            cur,
        ):
            sql_json = [r[0] for r in cur.fetchall()]
        assert count == 2
        py_rows = db.query("heart_rate", "u1", "2026-04-01", "2026-04-01", columns=cols)
        py_json = [
            json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            for row in py_rows
        ]
        assert sql_json == py_json
    finally:
        db.close()


def test_api_key_write_helpers_serialize_with_db_write_lock(tmp_path, monkeypatch):
    """_create_key_record and _migrate_key_secrets must acquire db._write_lock cleanly."""
    secrets_store: dict[str, str] = {}
    monkeypatch.setattr("mi_fitness_mcp.api._context.store_api_key_secret", lambda k, v: (secrets_store.__setitem__(k, v) or True))
    monkeypatch.setattr("mi_fitness_mcp.api._context.load_api_key_secret", lambda k: secrets_store.get(k))
    monkeypatch.setattr("mi_fitness_mcp.api._context.delete_api_key_secret", lambda k: secrets_store.pop(k, None))

    db = Database(tmp_path / "keys.db")
    try:
        # Hold _write_lock on main thread and verify _create_key_record waits for it.
        created: list[str] = []
        entered = threading.Event()

        def create_in_thread():
            entered.set()
            created.append(_create_key_record(db, "u1", "tok", "cn", "lbl"))

        with db._write_lock:
            t = threading.Thread(target=create_in_thread)
            t.start()
            entered.wait(timeout=1.0)
            t.join(timeout=0.05)
            assert t.is_alive(), "_create_key_record bypassed db._write_lock"
        t.join(timeout=2.0)
        assert not t.is_alive() and len(created) == 1

        # Seed a legacy plaintext key and verify _migrate_key_secrets clears it under lock.
        with db._write_lock, db._get_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at) "
                "VALUES ('mif_sk_legacy', 'old', 'u1', 'plain_secret', 'cn', '2026-01-01')"
            )
            conn.commit()
        _migrate_key_secrets(db)
        assert secrets_store[db.api_key_row("mif_sk_legacy")["key"]] == "plain_secret"
        assert db.api_key_row("mif_sk_legacy")["pass_token"] == ""
    finally:
        db.close()


def test_security_xiaomi_https_url_allows_apex_and_rejects_spoofs():
    for ok in (
        "https://xiaomi.com/login",
        "https://io.mi.com/sts",
        "https://account.xiaomi.com/pass/serviceLogin",
        "https://hlth.io.mi.com/app/v1",
        "https://ACCOUNT.XIAOMI.COM/pass",
    ):
        assert xiaomi_https_url(ok) == ok

    for bad in (
        "http://xiaomi.com/login",
        "https://evilxiaomi.com/login",
        "https://xiaomi.com.evil.com/login",
        "https://io.mi.com.attacker.test/",
        "https://user:pass@xiaomi.com/",
        "javascript:alert(1)",
    ):
        with pytest.raises(ValueError):
            xiaomi_https_url(bad)


@pytest.mark.asyncio
async def test_server_main_drains_sync_tasks_before_pool_shutdown(monkeypatch):
    """server.main() shutdown must cancel/gather sync_tasks before pool.shutdown() and db.close()."""
    from mi_fitness_mcp import server

    events: list[str] = []

    class FakePool:
        def __init__(self, *args, **kwargs):
            pass

        def shutdown(self, wait=True, cancel_futures=False):
            events.append("pool_shutdown")

    class FakeDB:
        def close(self):
            events.append("db_close")

    @asynccontextmanager
    async def fake_stdio():
        yield object(), object()

    async def fake_run(*args, **kwargs):
        # Register a pending background sync task that records cancellation cleanup.
        async def bg():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                events.append("sync_cancelled")
                raise

        task = asyncio.create_task(bg())
        await asyncio.sleep(0)
        server.sync_tasks["s1"] = {"task": task}

    prev = (
        server.config,
        server.db,
        server.adapter,
        server.sync_service,
        server.query_service,
        server._query_pool,
        server.demo_mode,
        dict(server.sync_tasks),
    )
    try:
        server.sync_tasks.clear()
        monkeypatch.setattr(server, "ThreadPoolExecutor", FakePool)
        monkeypatch.setattr(server, "configure_demo", lambda: setattr(server, "db", FakeDB()))
        monkeypatch.setattr(server.app, "run", fake_run)
        monkeypatch.setattr(server.app, "create_initialization_options", lambda: None)
        monkeypatch.setattr("mcp.server.stdio.stdio_server", fake_stdio)

        await server.main(demo=True)
        assert events == ["sync_cancelled", "pool_shutdown", "db_close"]
    finally:
        (
            server.config,
            server.db,
            server.adapter,
            server.sync_service,
            server.query_service,
            server._query_pool,
            server.demo_mode,
            old_tasks,
        ) = prev
        server.sync_tasks.clear()
        server.sync_tasks.update(old_tasks)


def test_export_rows_as_csv_matches_csv_writer_byte_for_byte(tmp_path):
    """SQLite RFC 4180 CSV projection must match Python csv.writer on quotes, commas, newlines, CJK."""
    import csv
    import io

    db = Database(tmp_path / "exp_csv.db")
    try:
        db.upsert("heart_rate", [_hr("h1", "2026-04-01T08:00:00+08:00", 72, "passive")])
        edge_values = [
            ('h2', '2026-04-01T08:01:00+08:00', 80, 'a,b'),
            ('h3', '2026-04-01T08:02:00+08:00', 81, 'say "hi"'),
            ('h4', '2026-04-01T08:03:00+08:00', 82, 'line1\nline2'),
            ('h5', '2026-04-01T08:04:00+08:00', 83, 'cr\r\n中,文"测试"'),
            ('h6', '2026-04-01T08:05:00+08:00', 84, ''),
        ]
        with db._get_connection() as conn:
            conn.executemany(
                "INSERT INTO heart_rate_samples "
                "(id, provider, source_type, user_id, timestamp, bpm, sample_type) "
                "VALUES (?, 'mi_fitness', 'cloud_session', 'u1', ?, ?, ?)",
                edge_values,
            )
            conn.commit()
        cols = ("timestamp", "bpm", "sample_type")
        with db.export_rows("heart_rate", "u1", "2026-04-01", "2026-04-01", cols, as_csv=True) as (_, cur):
            sql_csv = "\ufeff" + ",".join(cols) + "\r\n" + "\r\n".join(r[0] for r in cur.fetchall()) + "\r\n"
        with db.export_rows("heart_rate", "u1", "2026-04-01", "2026-04-01", cols) as (_, cur):
            buf = io.StringIO()
            buf.write("\ufeff")
            w = csv.writer(buf)
            w.writerow(cols)
            w.writerows(cur.fetchall())
            py_csv = buf.getvalue()
        assert sql_csv == py_csv
    finally:
        db.close()


def test_storage_strict_iso_date_export_guards_and_empty_bucket_counts(tmp_path):
    from mi_fitness_mcp.storage import validate_date

    with pytest.raises(ValueError):
        validate_date("2026-1-5")
    with pytest.raises(ValueError):
        validate_date("2026-01-5")
    assert validate_date("2026-01-05") == "2026-01-05"

    db = Database(tmp_path / "edge.db")
    try:
        db.upsert("heart_rate", [_hr("h1", "2026-04-01T08:00:00+08:00", 72, "passive")])
        with pytest.raises(ValueError, match="columns"):
            db.export_rows("heart_rate", "u1", "2026-04-01", "2026-04-01", (), as_csv=True)
        with pytest.raises(ValueError, match="start_date must not be after end_date"):
            db.export_rows("heart_rate", "u1", "2026-04-02", "2026-04-01", ("bpm",))
        # Single numeric column as_csv must yield TEXT rather than int.
        with db.export_rows("heart_rate", "u1", "2026-04-01", "2026-04-01", ("bpm",), as_csv=True) as (_, cur):
            rows = cur.fetchall()
            assert rows == [("72",)] and isinstance(rows[0][0], str)
            # Closing DB from the same thread while export_rows holds a lease must raise instead of deadlock.
            with pytest.raises(RuntimeError, match="active connection"):
                db.close()
        assert db.bucket_counts("heart_rate", "u1", "2026-04-01", "2026-04-01", "bpm", ()) == {}
    finally:
        db.close()



def test_csv_formula_protection_matches_streams_and_preserves_numbers(tmp_path):
    import csv
    import io

    from mi_fitness_mcp.services.export import _to_csv, iter_sample_csv

    fields = ["=1+2", "  @test", "-text", "+a,b", "\ttext", '\r"quoted"', "normal"]
    expected = ["'" + v for v in fields[:-1]] + ["normal"]
    flat = _to_csv([{"label": v, "number": -2} for v in fields])
    assert list(csv.reader(io.StringIO(flat)))[1:] == [[v, "-2"] for v in expected]
    db = Database(tmp_path / "csv.db")
    try:
        with db._get_connection() as conn:
            conn.executemany(
                "INSERT INTO heart_rate_samples (id, provider, source_type, user_id, timestamp, bpm, sample_type) "
                "VALUES (?, 'mi_fitness', 'cloud_session', 'u', '2025-01-01T12:00:00', 72, ?)", enumerate(fields),
            )
            conn.commit()
        args = ("heart_rate", "u", "2025-01-01", "2025-01-01", ("sample_type", "bpm"))
        with db.export_rows(*args, as_csv=True) as (_, cur):
            rest = [row[0] for row in cur]
        with db.export_rows(*args) as (_, cur):
            cli = "".join(iter_sample_csv(cur, args[-1]))
        assert list(csv.reader(io.StringIO("\r\n".join(rest)))) == [[v, "72"] for v in expected]
        assert list(csv.reader(io.StringIO(cli)))[1:] == [[v, "72"] for v in expected]
    finally:
        db.close()
