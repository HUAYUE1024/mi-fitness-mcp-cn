"""Regression tests for v1.1.4 stability fixes (cross-date single-stream merge, cache isolation, frontend)."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import server as server_module
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.annual import build_annual_report
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.api import _queries as api_queries
from mi_fitness_mcp.cache import TTLCache, local_today_str
from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
from mi_fitness_mcp.models import ActivitySample, DailyActivity
from mi_fitness_mcp.services.analytics import DEFAULT_CONTEXT_METRICS, AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.web import DEFAULT_ASSETS_DIR

STATIC_ROOT = DEFAULT_ASSETS_DIR / "static"


def _make_daily(
    day: str,
    *,
    steps: int,
    steps_recorded: bool,
    distance_m: float,
    active_kcal: float,
    tz: str = "UTC",
    collected_at: datetime | None = None,
) -> DailyActivity:
    now = datetime(2026, 6, 10, 0, 0, 0)
    return DailyActivity(
        id=f"mi_fitness_activity_{day}",
        provider="mi_fitness",
        source_type="cloud_session",
        user_id="u1",
        timezone=tz,
        collected_at=collected_at or now,
        date=day,
        steps=steps,
        steps_recorded=steps_recorded,
        distance_m=distance_m,
        active_kcal=active_kcal,
        created_at=now,
        updated_at=now,
    )


def _make_sample(
    raw_ts: int,
    offset_sec: int,
    *,
    steps: int | None,
    distance_m: float,
    active_kcal: float,
    calories_source: str,
    sid: str = "band.1",
    tz: str = "UTC",
    collected_at: datetime | None = None,
) -> ActivitySample:
    tzinfo = timezone(timedelta(seconds=offset_sec))
    dt = datetime.fromtimestamp(raw_ts, tz=tzinfo)
    day = dt.date().isoformat()
    bucket = dt.replace(minute=0 if dt.minute < 30 else 30, second=0, microsecond=0).isoformat()
    now = datetime(2026, 6, 10, 0, 0, 0)
    return ActivitySample(
        id=f"mi_fitness_act_min_{raw_ts}",
        provider="mi_fitness",
        source_type="cloud_session",
        source_record_id=str(raw_ts),
        user_id="u1",
        timezone=tz,
        collected_at=collected_at or now,
        date=day,
        timestamp=dt,
        bucket_start=bucket,
        sid=sid,
        steps=steps,
        distance_m=distance_m,
        active_kcal=active_kcal,
        calories_source=calories_source,
        created_at=now,
        updated_at=now,
    )


def _dump_activity(db: Database) -> tuple[dict[str, dict], list[dict]]:
    daily = {r["date"]: r for r in db.daily_activity_days("u1", "2026-05-30", "2026-06-10")}
    samples = db.activity_samples_page("u1", "2026-05-30", "2026-06-10", granularity="minute")["items"]
    return daily, samples


def _assert_daily_sample_parity(db: Database, dates: list[str]) -> None:
    daily = {r["date"]: r for r in db.daily_activity_days("u1", min(dates), max(dates))}
    for d in dates:
        rows = db.activity_samples_page("u1", d, d, granularity="minute")["items"]
        if not rows:
            continue
        assert d in daily, f"Missing daily_activity for populated day {d}"
        step_vals = [r["steps"] for r in rows if r["steps"] is not None]
        expected_steps = sum(step_vals) if step_vals else None
        assert daily[d]["steps"] == expected_steps
        assert daily[d]["distance_m"] == round(sum(float(r["distance_m"]) for r in rows), 2)
        assert daily[d]["active_kcal"] == round(sum(float(r["active_kcal"]) for r in rows), 2)


# ------------------------------------------------------------------ P0: Cross-date single-stream activity merge


def test_cross_date_calorie_only_preserves_steps_and_distance_and_order_invariant(tmp_path):
    """P0-1A: Cross-date calorie-only resync must preserve existing steps & distance regardless of arrival order."""
    ts_cross = int(datetime(2026, 6, 1, 16, 30, 0, tzinfo=UTC).timestamp())
    ts_day1 = int(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC).timestamp())

    # Order 1: steps (UTC -> 2026-06-01), then calorie-only (+08:00 -> 2026-06-02).
    db1 = Database(tmp_path / "order1.db")
    try:
        db1.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=1500, steps_recorded=True, distance_m=1200.0, active_kcal=60.0)],
            [
                _make_sample(ts_day1, 0, steps=300, distance_m=250.0, active_kcal=15.0, calories_source="steps"),
                _make_sample(ts_cross, 0, steps=1200, distance_m=950.0, active_kcal=45.0, calories_source="steps"),
            ],
            "u1",
            {"2026-06-01": (True, False)},
        )
        db1.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=0, steps_recorded=False, distance_m=0.0, active_kcal=50.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=None, distance_m=0.0, active_kcal=50.0, calories_source="calories", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (False, True)},
        )
        d1, s1 = _dump_activity(db1)
        assert d1["2026-06-01"]["steps"] == 300
        assert d1["2026-06-01"]["distance_m"] == 250.0
        assert d1["2026-06-02"]["steps"] == 1200
        assert d1["2026-06-02"]["distance_m"] == 950.0
        assert d1["2026-06-02"]["active_kcal"] == 50.0
        assert sum(r["steps"] or 0 for r in s1) == 1500
        assert round(sum(r["distance_m"] for r in s1), 2) == 1200.0
        _assert_daily_sample_parity(db1, ["2026-06-01", "2026-06-02"])
    finally:
        db1.close()

    # Order 2: steps (+08:00 -> 2026-06-02), then calorie-only (UTC -> 2026-06-01).
    # Non-UTC (+08:00) must win placement and keep steps, distance, and merged calories on 2026-06-02.
    db2 = Database(tmp_path / "order2.db")
    try:
        db2.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=1200, steps_recorded=True, distance_m=950.0, active_kcal=45.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=1200, distance_m=950.0, active_kcal=45.0, calories_source="steps", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (True, False)},
        )
        db2.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=0, steps_recorded=False, distance_m=0.0, active_kcal=50.0, tz="UTC")],
            [_make_sample(ts_cross, 0, steps=None, distance_m=0.0, active_kcal=50.0, calories_source="calories", tz="UTC")],
            "u1",
            {"2026-06-01": (False, True)},
        )
        d2, s2 = _dump_activity(db2)
        assert "2026-06-01" not in d2
        assert d2["2026-06-02"]["steps"] == 1200
        assert d2["2026-06-02"]["distance_m"] == 950.0
        assert d2["2026-06-02"]["active_kcal"] == 50.0
        assert len(s2) == 1 and s2[0]["date"] == "2026-06-02"
        _assert_daily_sample_parity(db2, ["2026-06-01", "2026-06-02"])
    finally:
        db2.close()


def test_cross_date_step_only_preserves_standalone_calories_both_orders(tmp_path):
    """P0-1B: Cross-date step-only resync must preserve standalone calories in both UTC/+08:00 directions."""
    ts_cross = int(datetime(2026, 6, 1, 16, 30, 0, tzinfo=UTC).timestamp())

    # Direction A: calories (UTC, 06-01) -> step-only (+08:00, 06-02)
    db_a = Database(tmp_path / "step_a.db")
    try:
        db_a.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=0, steps_recorded=False, distance_m=0.0, active_kcal=80.0)],
            [_make_sample(ts_cross, 0, steps=None, distance_m=0.0, active_kcal=80.0, calories_source="calories")],
            "u1",
            {"2026-06-01": (False, True)},
        )
        db_a.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=1200, steps_recorded=True, distance_m=950.0, active_kcal=0.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=1200, distance_m=950.0, active_kcal=0.0, calories_source="steps", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (True, False)},
        )
        da, sa = _dump_activity(db_a)
        assert "2026-06-01" not in da
        assert da["2026-06-02"]["steps"] == 1200
        assert da["2026-06-02"]["distance_m"] == 950.0
        assert da["2026-06-02"]["active_kcal"] == 80.0
        assert len(sa) == 1 and sa[0]["date"] == "2026-06-02"
        _assert_daily_sample_parity(db_a, ["2026-06-01", "2026-06-02"])
    finally:
        db_a.close()

    # Direction B: calories (+08:00, 06-02) -> step-only (UTC, 06-01)
    db_b = Database(tmp_path / "step_b.db")
    try:
        db_b.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=0, steps_recorded=False, distance_m=0.0, active_kcal=80.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=None, distance_m=0.0, active_kcal=80.0, calories_source="calories", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (False, True)},
        )
        db_b.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=1200, steps_recorded=True, distance_m=950.0, active_kcal=0.0, tz="UTC")],
            [_make_sample(ts_cross, 0, steps=1200, distance_m=950.0, active_kcal=0.0, calories_source="steps", tz="UTC")],
            "u1",
            {"2026-06-01": (True, False)},
        )
        db_days, sb = _dump_activity(db_b)
        assert "2026-06-01" not in db_days
        assert db_days["2026-06-02"]["steps"] == 1200
        assert db_days["2026-06-02"]["distance_m"] == 950.0
        assert db_days["2026-06-02"]["active_kcal"] == 80.0
        assert len(sb) == 1 and sb[0]["date"] == "2026-06-02"
        _assert_daily_sample_parity(db_b, ["2026-06-01", "2026-06-02"])
    finally:
        db_b.close()


def test_cross_date_distance_only_and_zero_cal_preserve_steps_and_calories(tmp_path):
    """P0-1C & P0-1D: Distance-only and zero-calorie cross-date payloads must never wipe existing steps or positive calories."""
    ts_cross = int(datetime(2026, 6, 1, 16, 30, 0, tzinfo=UTC).timestamp())

    # 1C: distance-only (+08:00) collides with existing (UTC) steps + standalone calories
    db_dist = Database(tmp_path / "dist.db")
    try:
        db_dist.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=1200, steps_recorded=True, distance_m=950.0, active_kcal=45.0)],
            [_make_sample(ts_cross, 0, steps=1200, distance_m=950.0, active_kcal=45.0, calories_source="calories")],
            "u1",
            {"2026-06-01": (True, True)},
        )
        db_dist.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=0, steps_recorded=False, distance_m=100.0, active_kcal=0.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=None, distance_m=100.0, active_kcal=0.0, calories_source="steps", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (True, False)},
        )
        dd, sd = _dump_activity(db_dist)
        assert "2026-06-01" not in dd
        assert dd["2026-06-02"]["steps"] == 1200
        assert dd["2026-06-02"]["distance_m"] == 100.0
        assert dd["2026-06-02"]["active_kcal"] == 45.0
        assert len(sd) == 1 and sd[0]["steps"] == 1200 and sd[0]["active_kcal"] == 45.0
        _assert_daily_sample_parity(db_dist, ["2026-06-01", "2026-06-02"])
    finally:
        db_dist.close()

    # 1D: standalone 0.0 kcal (+08:00) colliding with UTC row upgrades placement to +08:00
    # (matching B->A and one-shot A+B) while value protection preserves all steps, distance, and positive calories.
    db_zero = Database(tmp_path / "zero.db")
    try:
        db_zero.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=1200, steps_recorded=True, distance_m=950.0, active_kcal=45.0)],
            [_make_sample(ts_cross, 0, steps=1200, distance_m=950.0, active_kcal=45.0, calories_source="calories")],
            "u1",
            {"2026-06-01": (True, True)},
        )
        db_zero.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=0, steps_recorded=False, distance_m=0.0, active_kcal=0.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=None, distance_m=0.0, active_kcal=0.0, calories_source="calories", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (False, True)},
        )
        dz, sz = _dump_activity(db_zero)
        assert "2026-06-01" not in dz
        assert dz["2026-06-02"]["steps"] == 1200
        assert dz["2026-06-02"]["distance_m"] == 950.0
        assert dz["2026-06-02"]["active_kcal"] == 45.0
        assert len(sz) == 1 and sz[0]["date"] == "2026-06-02"
        assert sz[0]["steps"] == 1200 and sz[0]["distance_m"] == 950.0 and sz[0]["active_kcal"] == 45.0
        _assert_daily_sample_parity(db_zero, ["2026-06-01", "2026-06-02"])
    finally:
        db_zero.close()


def test_cross_date_displacement_preserves_legacy_pre_v110_daily_activity(tmp_path):
    """P0-1E: Moving a calorie-only sample off a day with legacy v1.0.x daily_activity must not delete legacy steps/distance."""
    ts_cross = int(datetime(2026, 6, 1, 16, 30, 0, tzinfo=UTC).timestamp())
    db = Database(tmp_path / "legacy.db")
    try:
        # Legacy pre-v1.1.0 daily_activity row without activity_samples
        db.upsert(
            "daily_activity",
            [_make_daily("2026-06-01", steps=8000, steps_recorded=True, distance_m=6000.0, active_kcal=300.0)],
        )
        # Single-stream calorie-only sample lands on 2026-06-01
        db.upsert_activity_bundle(
            [_make_daily("2026-06-01", steps=0, steps_recorded=False, distance_m=0.0, active_kcal=20.0)],
            [_make_sample(ts_cross, 0, steps=None, distance_m=0.0, active_kcal=20.0, calories_source="calories")],
            "u1",
            {"2026-06-01": (False, True)},
        )
        # Later that same sample is synced under +08:00 on 2026-06-02
        db.upsert_activity_bundle(
            [_make_daily("2026-06-02", steps=100, steps_recorded=True, distance_m=80.0, active_kcal=20.0, tz="Asia/Shanghai")],
            [_make_sample(ts_cross, 28800, steps=100, distance_m=80.0, active_kcal=20.0, calories_source="calories", tz="Asia/Shanghai")],
            "u1",
            {"2026-06-02": (True, True)},
        )
        days, _ = _dump_activity(db)
        assert "2026-06-01" in days
        assert days["2026-06-01"]["steps"] == 8000
        assert days["2026-06-01"]["distance_m"] == 6000.0
        assert days["2026-06-02"]["steps"] == 100
        assert days["2026-06-02"]["active_kcal"] == 20.0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_e2e_sync_service_cross_date_single_stream_preserves_steps(tmp_path):
    """P0 E2E: SyncService + MiFitnessCloudAdapter cross-date delayed single-stream sync preserves steps and distance."""
    ts_cross = int(datetime(2026, 6, 1, 16, 30, 0, tzinfo=UTC).timestamp())
    ts_day1 = int(datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC).timestamp())
    steps_items = [
        {
            "time": ts_day1,
            "zone_offset": 0,
            "zone_name": "UTC",
            "sid": "band.1",
            "value": json.dumps({"time": ts_day1, "steps": 300, "distance": 250, "calories": 15}),
        },
        {
            "time": ts_cross,
            "zone_offset": 0,
            "zone_name": "UTC",
            "sid": "band.1",
            "value": json.dumps({"time": ts_cross, "steps": 1200, "distance": 950, "calories": 45}),
        },
    ]
    cal_items = [
        {
            "time": int(datetime(2026, 6, 5, 10, 0, 0, tzinfo=UTC).timestamp()),
            "zone_offset": 28800,
            "zone_name": "Asia/Shanghai",
            "sid": "band.1",
            "value": json.dumps({"time": ts_cross, "calories": 50}),
        }
    ]

    class FakeAdapter(MiFitnessCloudAdapter):
        def __init__(self, phase: int):
            super().__init__(user_id="u1", pass_token="tok", region="cn")
            self.phase = phase

        def is_connected(self) -> bool:
            return True

        async def _fetch_pair(self, key_a: str, key_b: str, start_date: str, end_date: str):
            return (steps_items, []) if self.phase == 1 else ([], cal_items)

    db = Database(tmp_path / "e2e_sync.db")
    try:
        await SyncService(FakeAdapter(1), db, 7, 7).sync_data_type(
            "daily_activity", start_date="2026-06-01", end_date="2026-06-01", force_full=True
        )
        await SyncService(FakeAdapter(2), db, 7, 7).sync_data_type(
            "daily_activity", start_date="2026-06-02", end_date="2026-06-02", force_full=True
        )
        days, samples = _dump_activity(db)
        assert days["2026-06-01"]["steps"] == 300
        assert days["2026-06-02"]["steps"] == 1200
        assert days["2026-06-02"]["distance_m"] == 950.0
        assert days["2026-06-02"]["active_kcal"] == 50.0
        assert sum(r["steps"] or 0 for r in samples) == 1500
        _assert_daily_sample_parity(db, ["2026-06-01", "2026-06-02"])
    finally:
        db.close()


# ------------------------------------------------------------------ P1: readonly_cache_reads isolation


def test_readonly_cache_reads_no_cross_entry_mutation_leak():
    """P1: Mutating outputs of get_health_context / get_anomalies / build_annual_report must not corrupt inner caches."""
    db = demo_database()
    try:
        qs = AnalyticsService(db, DEMO_USER_ID)
        rep1 = qs.get_period_report("2026-03-01", "2026-03-14", metrics=list(DEFAULT_CONTEXT_METRICS))
        orig_days = rep1["period"]["days"]
        orig_unit = rep1["evidence"]["avg_daily_steps"]["unit"]
        ctx = qs.get_health_context(start_date="2026-03-01", end_date="2026-03-14", detail="full")
        ctx["period"]["days"] = 99999
        ctx["evidence"]["steps"]["unit"] = "CORRUPTED"
        rep2 = qs.get_period_report("2026-03-01", "2026-03-14", metrics=list(DEFAULT_CONTEXT_METRICS))
        assert rep2["period"]["days"] == orig_days
        assert rep2["evidence"]["avg_daily_steps"]["unit"] == orig_unit

        qs.clear_cache()
        pi1 = qs.get_personal_insights("2026-03-15", 30, selected=("steps",), include_associations=False)
        orig_pi_unit = pi1["evidence"]["steps"]["unit"]
        anom = qs.get_anomalies(end_date="2026-03-21", days=7, metrics=["steps"])
        anom["evidence"]["steps"]["baseline"]["unit"] = "CORRUPTED"
        pi2 = qs.get_personal_insights("2026-03-15", 30, selected=("steps",), include_associations=False)
        assert pi2["evidence"]["steps"]["unit"] == orig_pi_unit

        qs.clear_cache()
        today = local_today_str()
        yr = int(today[:4])
        qs.get_sleep_summary(f"{yr}-01-01", today, include_daily=True, include_timeline=True)
        ann = build_annual_report(qs, year=yr)
        ann["sleep"]["stage_share_pct"]["CORRUPTED"] = 99.9
        slp2 = qs.get_sleep_summary(f"{yr}-01-01", today, include_daily=True, include_timeline=True)
        assert "CORRUPTED" not in (slp2.get("total_stage_share_pct") or {})
    finally:
        db.close()


# ------------------------------------------------------------------ P2/P3: Backend storage, cache, API, MCP, annual


def test_activity_samples_hour_rounding_matches_30m_and_csv_handles_blob(tmp_path):
    """P2/P3: hour rounding matches SQLite half-away-from-zero (0.125->0.13) and numeric BLOB escapes cleanly in CSV."""
    db = Database(tmp_path / "round_blob.db")
    try:
        now = datetime(2026, 6, 1, 10, 0, 0)
        s = ActivitySample(
            id="mi_fitness_act_min_1",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="UTC",
            collected_at=now,
            date="2026-06-01",
            timestamp=datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC),
            bucket_start="2026-06-01T10:00:00+00:00",
            sid="b1",
            steps=10,
            distance_m=0.125,
            active_kcal=0.625,
            calories_source="steps",
            created_at=now,
            updated_at=now,
        )
        db.upsert("activity_samples", [s])
        p30 = db.activity_samples_page("u1", "2026-06-01", "2026-06-01", granularity="30m")["items"][0]
        phr = db.activity_samples_page("u1", "2026-06-01", "2026-06-01", granularity="hour")["items"][0]
        assert p30["distance_m"] == 0.13
        assert phr["distance_m"] == 0.13
        assert p30["active_kcal"] == 0.63
        assert phr["active_kcal"] == 0.63

        # Insert raw BLOB starting with formula + comma into a numeric column to verify CSV sanitization.
        conn = sqlite3.connect(db.db_path)
        try:
            conn.execute(
                "UPDATE activity_samples SET distance_m = ? WHERE id = ?",
                (b"=1,2", "mi_fitness_act_min_1"),
            )
            conn.commit()
        finally:
            conn.close()
        with db.export_rows(
            "activity_samples",
            "u1",
            "2026-06-01",
            "2026-06-01",
            ("date", "distance_m"),
            as_csv=True,
        ) as (_, cur):
            line = cur.fetchone()[0]
        assert line == "2026-06-01,\"'=1,2\""
    finally:
        db.close()


def test_api_cached_json_budget_cap_and_gzip_q_whitespace(monkeypatch):
    """P2/P3: _accepts_gzip_header handles 'gzip; q = 0' and _cached_json never caches combined>512KiB."""
    assert api_queries._accepts_gzip_header("gzip; q = 0") is False
    assert api_queries._accepts_gzip_header("gzip; q = 0.000") is False
    assert api_queries._accepts_gzip_header("gzip; q = 0.5") is True

    # Simulate an incompressible payload where raw=400KiB, gz=300KiB (combined=700KiB > 512KiB cap).
    fake_raw = b"x" * (400 * 1024)
    fake_gz = b"z" * (300 * 1024)
    payload = api_context._CachedPayload(raw=fake_raw, gz=fake_gz, etag='W/"t"', weight=len(fake_raw) + len(fake_gz))
    assert api_context._api_entry_weight(payload) > api_context._API_CACHE_MAX_BYTES

    # Verify via actual _cached_json call with mocked _json_bytes + gzip.compress.
    cache = api_context._new_response_cache()
    monkeypatch.setattr(api_queries, "_response_cache", lambda _req: cache)
    monkeypatch.setattr(api_queries, "_json_bytes", lambda _p: fake_raw)
    monkeypatch.setattr(api_queries.gzip, "compress", lambda _b, compresslevel=5: fake_gz)

    class _DummyQS:
        user_id = "u1"
        _instance_id = 1
        _clear_epoch = 0

        def _cache_version(self, *, unpinned: bool = False) -> str:
            return "1.1.UTC.2026-06-10"

    class _DummyCtx:
        query_service = _DummyQS()

    async def _resolve(_req):
        return _DummyCtx()

    monkeypatch.setattr(api_context, "_resolve_context_async", _resolve)

    class _FakeReq:
        headers = {"accept-encoding": "gzip"}

    resp = asyncio.run(
        api_queries._cached_json(_FakeReq(), "big_test", {}, "2026-06-01", lambda _qs: {"ok": True})
    )
    assert resp.status_code == 200
    assert cache.stats()["size"] == 0, "Oversized combined (raw+gz > 512KiB) entry must not be cached"


def test_selective_gzip_adds_vary_and_static_asset_cache_tracks_ctime(tmp_path, monkeypatch):
    """P3: _SelectiveGZipMiddleware sets Vary: Accept-Encoding on identity responses; static cache checks st_ctime_ns."""
    client = TestClient(api_module.app, base_url="http://127.0.0.1:8321")
    resp = client.get("/healthz", headers={"Accept-Encoding": "gzip; q = 0"})
    assert resp.status_code == 200
    assert "accept-encoding" in (resp.headers.get("vary") or "").lower()

    # Static asset cache must include st_ctime_ns and enforce _FILE_ETAG_CACHE bound.
    f = tmp_path / "sample.js"
    f.write_text("console.log('a');\n", encoding="utf-8")
    api_module._STATIC_ASSET_CACHE.clear()
    api_module._FILE_ETAG_CACHE.clear()
    entry1 = api_module._cached_static_asset(f)
    assert entry1 is not None
    # Key must have 5 elements including st_ctime_ns
    key = next(iter(api_module._STATIC_ASSET_CACHE))
    assert len(key) == 5


@pytest.mark.asyncio
async def test_ttl_cache_get_or_set_async_clones_outside_lock():
    """P3: TTLCache.get_or_set_async must not hold self._lock while cloning cached hit values."""
    cache = TTLCache("async_lock_test", copy_on_read=True)
    cache.set("k", {"nested": [1, 2, 3]}, 60.0)
    lock_held_during_read = []
    orig_read = cache._read_value

    def spy_read(val, *, copy=None):
        acquired = cache._lock.acquire(blocking=False)
        lock_held_during_read.append(not acquired)
        if acquired:
            cache._lock.release()
        return orig_read(val, copy=copy)

    cache._read_value = spy_read  # type: ignore[method-assign]
    out = await cache.get_or_set_async("k", lambda: asyncio.sleep(0, result={}), 60.0)
    assert out == {"nested": [1, 2, 3]}
    assert lock_held_during_read == [False], "_read_value/_clone must run after releasing self._lock"


def test_annual_extract_workouts_forwards_force_refresh(monkeypatch):
    """P2: build_annual_report(force_refresh=True) must forward force_refresh=True to _workout_days."""
    db = demo_database()
    try:
        qs = AnalyticsService(db, DEMO_USER_ID)
        seen_flags: list[bool] = []
        orig = qs._workout_days

        def spy_workout_days(start: str, end: str, *, force_refresh: bool):
            seen_flags.append(force_refresh)
            return orig(start, end, force_refresh=force_refresh)

        monkeypatch.setattr(qs, "_workout_days", spy_workout_days)
        today = local_today_str()
        yr = int(today[:4])
        # Ensure workouts have synced_days so _extract_workouts enters the synced_by_month branch.
        with db._write_connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sync_days (user_id, data_type, day) VALUES (?, 'workouts', ?)",
                (DEMO_USER_ID, f"{yr}-01-15"),
            )
            conn.commit()
        build_annual_report(qs, year=yr, force_refresh=True)
        assert seen_flags and all(flag is True for flag in seen_flags)
    finally:
        db.close()


@pytest.mark.asyncio
async def test_mcp_cache_separates_wire_modes_and_offloads_cache_version(monkeypatch):
    """P2: MCP wire formatting must not mutate cached entry weight post-insert and must offload _cache_version."""
    db = demo_database()
    qs = AnalyticsService(db, DEMO_USER_ID)
    orig_qs = server_module.query_service
    orig_db = server_module.db
    orig_demo = server_module.demo_mode
    orig_agent = server_module.agent_mode
    orig_pool = server_module._query_pool
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        server_module.db = db
        server_module.query_service = qs
        server_module.demo_mode = True
        server_module.agent_mode = True
        server_module._query_pool = pool
        server_module._mcp_response_cache.clear()

        import threading

        main_tid = threading.get_ident()
        ver_tids: list[int] = []
        orig_ver = qs._cache_version

        def spy_ver(*, unpinned: bool = False):
            ver_tids.append(threading.get_ident())
            return orig_ver(unpinned=unpinned)

        monkeypatch.setattr(qs, "_cache_version", spy_ver)
        payload, text = await server_module._call_tool_payload(
            "get_health_context", {"days": 7, "metrics": ["steps"]}, for_agent_wire=True
        )
        assert payload["status"] == "ok"
        assert text
        assert ver_tids and all(tid != main_tid for tid in ver_tids), "_cache_version must run off the event loop"

        # Mutating returned payload must not corrupt cached subsequent call.
        orig_period = dict(payload["data"]["period"])
        payload["data"]["period"]["days"] = 99999
        payload2, _ = await server_module._call_tool_payload(
            "get_health_context", {"days": 7, "metrics": ["steps"]}, for_agent_wire=True
        )
        assert payload2["data"]["period"] == orig_period
    finally:
        server_module.query_service = orig_qs
        server_module.db = orig_db
        server_module.demo_mode = orig_demo
        server_module.agent_mode = orig_agent
        server_module._query_pool = orig_pool
        server_module._mcp_response_cache.clear()
        pool.shutdown(wait=True)
        db.close()


# ------------------------------------------------------------------ P1/P3: Frontend JS regressions


def test_frontend_v114_charts_access_and_seed_cache_regressions():
    """P1/P3: Isolated dots on >120d sparse charts, area fill theme toggle, access key clear/switch, seedCache epoch."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';

const staticRoot = {json.dumps(str(STATIC_ROOT))};
const modUrl = (rel) => pathToFileURL(staticRoot + '/' + rel).href;

// 1. Minimal DOM / CSS / Chart.js stubs
const store = new Map();
globalThis.localStorage = {{
  getItem: (k) => store.get(k) ?? null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
}};
globalThis.sessionStorage = new Map();
globalThis.sessionStorage.getItem = (k) => globalThis.sessionStorage.get(k) ?? null;
globalThis.sessionStorage.setItem = (k, v) => globalThis.sessionStorage.set(k, String(v));
globalThis.sessionStorage.removeItem = (k) => globalThis.sessionStorage.delete(k);

const listeners = new Map();
const docEl = {{ dataset: {{ theme: 'light' }} }};
globalThis.document = {{
  documentElement: docEl,
  body: {{ append() {{}}, appendChild(n) {{ return n; }} }},
  querySelector() {{ return null; }},
  addEventListener(type, fn) {{
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(fn);
  }},
  dispatchEvent(ev) {{
    for (const fn of (listeners.get(ev.type) || [])) fn(ev);
  }},
  createElement(tag) {{
    return {{
      tagName: tag.toUpperCase(),
      style: {{}},
      dataset: {{}},
      attributes: {{}},
      classList: {{ add() {{}}, remove() {{}} }},
      append() {{}},
      prepend() {{}},
      appendChild(n) {{ return n; }},
      remove() {{}},
      setAttribute(k, v) {{ this.attributes[k] = v; }},
      querySelector() {{ return null; }},
      querySelectorAll() {{ return []; }},
      getContext() {{
        return {{
          createLinearGradient() {{
            const stops = [];
            return {{ stops, addColorStop(off, col) {{ stops.push([off, col]); }} }};
          }},
        }};
      }},
    }};
  }},
}};
globalThis.CustomEvent = class {{ constructor(t) {{ this.type = t; }} }};
globalThis.getComputedStyle = (el) => {{
  const dark = docEl.dataset.theme === 'dark';
  const map = {{
    '--c-oxygen': dark ? '#50d6df' : '#058fa4',
    '--c-body': dark ? '#5ed39b' : '#16a27a',
    '--line': dark ? 'rgba(230,236,255,0.09)' : 'rgba(40,49,80,0.09)',
    '--line-2': dark ? 'rgba(230,236,255,0.21)' : 'rgba(40,49,80,0.18)',
    '--text': dark ? '#f6f7fc' : '#181b28',
    '--text-3': dark ? '#a0aabe' : '#62697b',
    '--surface': dark ? '#1c2030' : '#ffffff',
    '--surface-3': dark ? '#313749' : '#e8ebf2',
    '--font-sans': 'sans-serif',
  }};
  let resolvedColor = el?.style?.backgroundColor || el?.style?.color || '';
  const m = /^var\\((--[^)]+)\\)$/.exec(resolvedColor);
  if (m && map[m[1]]) resolvedColor = map[m[1]];
  return {{
    color: resolvedColor,
    backgroundColor: resolvedColor,
    getPropertyValue: (name) => map[name] || '',
  }};
}};
globalThis.window = {{
  devicePixelRatio: 1,
  addEventListener() {{}},
}};
globalThis.location = {{ hash: '#access', pathname: '/', origin: 'http://127.0.0.1:8321' }};

let createdCharts = [];
globalThis.Chart = class FakeChart {{
  constructor(ctx, cfg) {{
    this.ctx = ctx;
    this.data = cfg.data;
    this.options = cfg.options;
    this.chartArea = {{ top: 0, bottom: 200 }};
    this.updated = 0;
    createdCharts.push(this);
  }}
  update() {{ this.updated += 1; }}
  destroy() {{}}
}};

const charts = await import(modUrl('js/lib/charts.js'));

// Test A: >120d sparse daily line/area chart must NOT set pointRadius=0 on isolated observations.
const makeEl = () => {{
  const canvas = globalThis.document.createElement('canvas');
  return {{
    isConnected: true,
    innerHTML: '',
    append() {{}},
    querySelector(sel) {{ return sel === 'canvas' ? canvas : null; }},
  }};
}};
const sparseEl = makeEl();
const sparseSeries = [
  {{ date: '2026-01-10', value: 70.2 }},
  {{ date: '2026-03-15', value: 69.8 }},
  {{ date: '2026-06-20', value: 69.1 }},
  {{ date: '2026-10-05', value: 68.5 }},
];
charts.chart(sparseEl, sparseSeries, {{
  type: 'area',
  color: 'var(--c-body)',
  height: 200,
  label: '体重',
  dailyRange: {{ start: '2026-01-01', end: '2026-12-31' }},
}});
const sparseChart = createdCharts.at(-1);
const pr = sparseChart.data.datasets[0].pointRadius;
const hasVisiblePoints = typeof pr === 'number' ? pr > 0 : Array.isArray(pr) && pr.some((r) => r > 0);
assert.equal(hasVisiblePoints, true, 'Sparse >120d daily chart must render visible points when spanGaps=false');

// Also check a dense (>35 observed) >120d chart with an isolated single-day island: island must stay visible.
const islandEl = makeEl();
const islandSeries = [];
for (let i = 1; i <= 40; i++) {{
  const d = new Date(Date.UTC(2026, 0, i)).toISOString().slice(0, 10);
  islandSeries.push({{ date: d, value: 65 + (i % 3) }});
}}
islandSeries.push({{ date: '2026-08-15', value: 72 }}); // isolated island
charts.chart(islandEl, islandSeries, {{
  type: 'area',
  color: 'var(--c-oxygen)',
  height: 200,
  label: '血氧',
  dailyRange: {{ start: '2026-01-01', end: '2026-12-31' }},
}});
const islandChart = createdCharts.at(-1);
const islandRadii = islandChart.data.datasets[0].pointRadius;
assert.equal(Array.isArray(islandRadii), true);
// Index of 2026-08-15 in 2026 (non-leap): 31+28+31+30+31+30+31+14 = 226
assert.equal(islandRadii[226] > 0, true, 'Isolated single-day island on >120d chart must have visible dot');

// Test B: Theme toggle must refresh area fill gradient color.
const areaDs = islandChart.data.datasets[0];
const lightGrad = areaDs.backgroundColor({{ chart: islandChart }});
assert.equal(lightGrad.stops[0][1].toLowerCase().includes('5, 143, 164') || lightGrad.stops[0][1].toLowerCase().includes('058fa4'), true, 'Initial light gradient should use light --c-oxygen: ' + lightGrad.stops[0][1]);
docEl.dataset.theme = 'dark';
document.dispatchEvent(new CustomEvent('theme-changed'));
const darkGrad = areaDs.backgroundColor({{ chart: islandChart }});
assert.notEqual(darkGrad.stops[0][1], lightGrad.stops[0][1], 'Area fill gradient must update after dark theme toggle');

// Test C: seedCache must respect expectedEpoch across clearCache().
const api = await import(modUrl('js/lib/api.js'));
assert.equal(typeof api.getCacheEpoch, 'function', 'api.js must export getCacheEpoch');
const epBefore = api.getCacheEpoch();
api.clearCache();
api.seedCache('/api/metric-series', {{ metric: 'steps', start_date: '2026-01-01', end_date: '2026-01-07' }}, {{
  ok: true, status: 200, data: [{{ date: '2026-01-01', value: 1111 }}], raw: {{ status: 'ok', data: [] }},
}}, epBefore);
let fetchedAfterStaleSeed = 0;
globalThis.fetch = async () => {{
  fetchedAfterStaleSeed += 1;
  return {{ status: 200, headers: {{ get: () => null }}, text: async () => JSON.stringify({{ status: 'ok', data: [{{ date: '2026-01-01', value: 2222 }}] }}) }};
}};
const freshResp = await api.get('/api/metric-series', {{ metric: 'steps', start_date: '2026-01-01', end_date: '2026-01-07' }});
assert.equal(fetchedAfterStaleSeed, 1, 'Stale-epoch seedCache must not populate cache after clearCache()');
assert.equal(freshResp.data[0].value, 2222);

// Test D: access.js clearing key / switching key in non-unlocked mode must clear stale logged-in account banner and re-fetch /api/status.
const {{ state }} = await import(modUrl('js/state.js'));
const access = (await import(modUrl('js/views/access.js'))).default;
let statusCalls = 0;
globalThis.fetch = async (url, init = {{}}) => {{
  if (url.startsWith('/api/auth/session')) {{
    return {{ status: 200, headers: {{ get: () => null }}, text: async () => JSON.stringify({{ status: 'ok', data: {{ direct_local: false, unlocked: false, can_unlock: false }} }}) }};
  }}
  if (url.startsWith('/api/status')) {{
    statusCalls += 1;
    const key = init.headers?.['X-API-Key'] || '';
    if (key === 'mif_sk_valid_B') {{
      return {{ status: 200, headers: {{ get: () => null }}, text: async () => JSON.stringify({{ status: 'ok', data: {{ mode: 'mi_fitness_cloud', user_id: 'user_B', region: 'cn', connected: true }} }}) }};
    }}
    return {{ status: 403, headers: {{ get: () => null }}, text: async () => JSON.stringify({{ detail: 'Forbidden' }}) }};
  }}
  return {{ status: 403, headers: {{ get: () => null }}, text: async () => JSON.stringify({{ detail: 'Forbidden' }}) }};
}};

const rootHandlers = [];
const root = {{
  isConnected: true,
  innerHTML: '',
  addEventListener(type, fn) {{ rootHandlers.push([type, fn]); }},
  querySelector() {{ return null; }},
  querySelectorAll() {{ return []; }},
}};
access.init(root);
api.setKey('mif_sk_valid_A');
state.status = {{ mode: 'mi_fitness_cloud', user_id: 'user_A', region: 'cn', connected: true }};
// Click clear key -> state.status must be cleared so #access does NOT show user_A!
const clickHandler = rootHandlers.find(([t]) => t === 'click')[1];
clickHandler({{ target: {{ closest: (sel) => sel === '[data-clear-key]' ? {{ dataset: {{}} }} : null }} }});
await new Promise((r) => setTimeout(r, 30));
assert.equal(root.innerHTML.includes('user_A'), false, 'Clearing key must not leave stale user_A logged-in banner');

// Now switch from user_A to user_B via #browser-api-key submit -> must re-fetch /api/status and show user_B!
api.setKey('mif_sk_valid_A');
state.status = {{ mode: 'mi_fitness_cloud', user_id: 'user_A', region: 'cn', connected: true }};
const submitHandler = rootHandlers.find(([t]) => t === 'submit')[1];
globalThis.FormData = class {{ constructor() {{}} get() {{ return 'mif_sk_valid_B'; }} }};
statusCalls = 0;
submitHandler({{
  target: {{ id: 'browser-api-key', reset() {{}} }},
  preventDefault() {{}},
}});
await new Promise((r) => setTimeout(r, 30));
assert.equal(statusCalls >= 1, true, 'Switching X-API-Key must re-fetch /api/status even when state.status was non-null');
assert.equal(root.innerHTML.includes('user_B'), true, 'Switching X-API-Key must update UI to user_B');
assert.equal(root.innerHTML.includes('user_A'), false, 'Switching X-API-Key must not keep user_A');
console.log('V114_JS_OK');
"""
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "V114_JS_OK" in proc.stdout
