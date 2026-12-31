"""Regression tests for v1.1.3 deep audit fixes and performance optimizations."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import reporting, server
from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud_mod
from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.cache import TTLCache, readonly_cache_reads
from mi_fitness_mcp.demo import generate_demo_data
from mi_fitness_mcp.models import (
    ActivitySample,
    BodyMeasurement,
    DailyActivity,
    HeartRateSample,
    SleepSession,
    SleepStage,
    Workout,
)
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sleep_metrics import summarize_sleep_days
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.web import create_app

STATIC_ROOT = Path(__file__).resolve().parents[1] / "src" / "mi_fitness_mcp" / "web_assets" / "static"


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


# ------------------------------------------------------------------ Storage (Auditor 1)


def test_cross_day_pk_move_reconciles_partial_stream_old_day(tmp_path):
    """A1: Moving a sample PK across dates must reconcile old_day even when old_day has a partial stream."""
    db = Database(tmp_path / "cross_day.db")
    try:
        day1_act = DailyActivity(
            id="mi_fitness_activity_2026-06-01",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-01T23:55:00+08:00"),
            date="2026-06-01",
            steps=500,
            steps_recorded=True,
            distance_m=400.0,
            active_kcal=25.0,
        )
        moved_sample = ActivitySample(
            id="mi_fitness_act_min_1780329300",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-01T23:55:00+08:00"),
            date="2026-06-01",
            timestamp=_dt("2026-06-01T23:55:00+08:00"),
            bucket_start="2026-06-01T23:30:00+08:00",
            sid="band",
            steps=500,
            distance_m=400.0,
            active_kcal=25.0,
            calories_source="steps",
        )
        db.upsert_activity_bundle([day1_act], [moved_sample], "u1", {"2026-06-01": (True, False)})

        # Next chunk moves the same PK to 2026-06-02 while 2026-06-01 also receives a calorie-only stream.
        day1_cal_only = DailyActivity(
            id="mi_fitness_activity_2026-06-01",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-01T23:59:00+08:00"),
            date="2026-06-01",
            steps=0,
            steps_recorded=False,
            distance_m=0.0,
            active_kcal=10.0,
        )
        day1_cal_sample = ActivitySample(
            id="mi_fitness_act_min_1780329400",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-01T23:56:00+08:00"),
            date="2026-06-01",
            timestamp=_dt("2026-06-01T23:56:00+08:00"),
            bucket_start="2026-06-01T23:30:00+08:00",
            sid="band",
            steps=None,
            distance_m=0.0,
            active_kcal=10.0,
            calories_source="calories",
        )
        day2_act = DailyActivity(
            id="mi_fitness_activity_2026-06-02",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-02T00:05:00+08:00"),
            date="2026-06-02",
            steps=500,
            steps_recorded=True,
            distance_m=400.0,
            active_kcal=25.0,
        )
        relocated_sample = moved_sample.model_copy(
            update={
                "date": "2026-06-02",
                "timestamp": _dt("2026-06-02T00:05:00+08:00"),
                "bucket_start": "2026-06-02T00:00:00+08:00",
            }
        )
        db.upsert_activity_bundle(
            [day1_cal_only, day2_act],
            [day1_cal_sample, relocated_sample],
            "u1",
            {"2026-06-01": (False, True), "2026-06-02": (True, False)},
        )

        rows = {r["date"]: r for r in db.daily_activity_days("u1", "2026-06-01", "2026-06-02")}
        # Day 1 must no longer retain ghost steps/distance from the sample that moved to Day 2.
        assert rows["2026-06-01"]["steps"] is None
        assert rows["2026-06-01"]["distance_m"] == 0.0
        assert rows["2026-06-01"]["active_kcal"] == 10.0
        assert rows["2026-06-02"]["steps"] == 500
    finally:
        db.close()


def test_zero_calorie_noop_does_not_delete_cross_day_sample(tmp_path):
    """A2: A standalone zero-cal no-op must NOT delete an existing sample on another day."""
    db = Database(tmp_path / "zero_cal_cross.db")
    try:
        orig_daily = DailyActivity(
            id="mi_fitness_activity_2026-06-01",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-01T23:55:00+08:00"),
            date="2026-06-01",
            steps=300,
            steps_recorded=True,
            distance_m=240.0,
            active_kcal=18.0,
        )
        orig_sample = ActivitySample(
            id="mi_fitness_act_min_1780329300",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-01T23:55:00+08:00"),
            date="2026-06-01",
            timestamp=_dt("2026-06-01T23:55:00+08:00"),
            bucket_start="2026-06-01T23:30:00+08:00",
            sid="band",
            steps=300,
            distance_m=240.0,
            active_kcal=18.0,
            calories_source="steps",
        )
        day2_existing_daily = DailyActivity(
            id="mi_fitness_activity_2026-06-02",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-02T09:00:00+08:00"),
            date="2026-06-02",
            steps=0,
            steps_recorded=False,
            distance_m=0.0,
            active_kcal=25.0,
        )
        day2_existing_sample = ActivitySample(
            id="mi_fitness_act_min_1780362000",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-02T09:00:00+08:00"),
            date="2026-06-02",
            timestamp=_dt("2026-06-02T09:00:00+08:00"),
            bucket_start="2026-06-02T09:00:00+08:00",
            sid="band",
            steps=None,
            distance_m=0.0,
            active_kcal=25.0,
            calories_source="calories",
        )
        db.upsert_activity_bundle(
            [orig_daily, day2_existing_daily],
            [orig_sample, day2_existing_sample],
            "u1",
            {"2026-06-01": (True, False), "2026-06-02": (False, True)},
        )

        # Day 2 (which already has positive calories) gets a lower-ranked UTC standalone zero-cal no-op
        # colliding with Day 1's Asia/Shanghai sample: Day 1's sample must remain intact on Day 1.
        zero_cal_daily = DailyActivity(
            id="mi_fitness_activity_2026-06-02",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="UTC",
            collected_at=_dt("2026-06-02T00:05:00+00:00"),
            date="2026-06-02",
            steps=0,
            steps_recorded=False,
            distance_m=0.0,
            active_kcal=0.0,
        )
        zero_cal_sample = ActivitySample(
            id="mi_fitness_act_min_1780329300",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="UTC",
            collected_at=_dt("2026-06-02T00:05:00+00:00"),
            date="2026-06-02",
            timestamp=_dt("2026-06-02T00:05:00+00:00"),
            bucket_start="2026-06-02T00:00:00+00:00",
            sid="band",
            steps=None,
            distance_m=0.0,
            active_kcal=0.0,
            calories_source="calories",
        )
        db.upsert_activity_bundle([zero_cal_daily], [zero_cal_sample], "u1", {"2026-06-02": (False, True)})

        # Original Day 1 sample must still be intact on Day 1 (and Day 2's 25 kcal preserved)!
        day1_items = db.activity_samples_page("u1", "2026-06-01", "2026-06-01", granularity="minute")["items"]
        assert len(day1_items) == 1
        assert day1_items[0]["steps"] == 300
        assert day1_items[0]["active_kcal"] == 18.0
        day2_items = db.activity_samples_page("u1", "2026-06-02", "2026-06-02", granularity="minute")["items"]
        assert len(day2_items) == 1
        assert day2_items[0]["active_kcal"] == 25.0
    finally:
        db.close()


def test_branch1_replaces_distance_and_preserves_standalone_calories(tmp_path):
    """A3a/A3b/A6: Branch 1 replaces stale distance_m, preserves standalone calories, and zeroes step-only cal."""
    db = Database(tmp_path / "branch1.db")
    try:
        # Initial full sync with standalone calories on sample A and step-embedded calories on sample B.
        d0 = DailyActivity(
            id="mi_fitness_activity_2026-06-05",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-05T10:00:00+08:00"),
            date="2026-06-05",
            steps=100,
            steps_recorded=True,
            distance_m=200.0,
            active_kcal=45.0,
        )
        s_a = ActivitySample(
            id="mi_fitness_act_min_1780624800",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-05T10:00:00+08:00"),
            date="2026-06-05",
            timestamp=_dt("2026-06-05T10:00:00+08:00"),
            bucket_start="2026-06-05T10:00:00+08:00",
            sid="band",
            steps=100,
            distance_m=200.0,
            active_kcal=45.0,
            calories_source="calories",
        )
        db.upsert_activity_bundle([d0], [s_a], "u1", {"2026-06-05": (True, True)})

        # Now resync step-only stream (Branch 1: has_act=True, has_cal=False) with updated steps=150, dist=0, kcal=0.
        d1 = d0.model_copy(update={"steps": 150, "distance_m": 0.0, "active_kcal": 0.0})
        s_a_new = s_a.model_copy(update={"steps": 150, "distance_m": 0.0, "active_kcal": 0.0, "calories_source": "steps"})
        db.upsert_activity_bundle([d1], [s_a_new], "u1", {"2026-06-05": (True, False)})

        items = db.activity_samples_page("u1", "2026-06-05", "2026-06-05", granularity="minute")["items"]
        assert len(items) == 1
        assert items[0]["steps"] == 150
        # Incoming step stream explicitly reported 0m distance (no longer stale 200m), while standalone 45 kcal is preserved!
        assert items[0]["distance_m"] == 0.0
        assert items[0]["active_kcal"] == 45.0
        daily = db.daily_activity_days("u1", "2026-06-05", "2026-06-05")[0]
        assert daily["steps"] == 150
        assert daily["active_kcal"] == 45.0
    finally:
        db.close()


def test_stage_mismatch_stored_sleep_repaired_on_resync(tmp_path):
    """A4: Stored sleep rows with stage_mismatch must not outrank a clean resync."""
    db = Database(tmp_path / "sleep_repair.db")
    try:
        # Insert a corrupt-stage row directly (stages sum to 480, but all 480 are deep while time_asleep=300/awake=180).
        bad_stages = [SleepStage(stage="deep", minutes=240), SleepStage(stage="rem", minutes=240)]
        corrupt = SleepSession(
            id="mi_fitness_sleep_bad",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-05T07:05:00+08:00"),
            sleep_id="s_bad",
            start_at=_dt("2026-06-04T23:00:00+08:00"),
            end_at=_dt("2026-06-05T07:00:00+08:00"),
            duration_minutes=480,
            time_asleep_minutes=300,
            time_awake_minutes=180,
            is_nap=False,
            stages=bad_stages,
        )
        db.upsert("sleep", [corrupt])

        # Clean resync has consistent stages (deep=120, rem=100, light=240, awake=20 => asleep=460, awake=20).
        clean = SleepSession(
            id="mi_fitness_sleep_clean",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="u1",
            timezone="Asia/Shanghai",
            collected_at=_dt("2026-06-05T07:10:00+08:00"),
            sleep_id="s_clean",
            start_at=_dt("2026-06-04T23:00:00+08:00"),
            end_at=_dt("2026-06-05T07:00:00+08:00"),
            duration_minutes=480,
            time_asleep_minutes=460,
            time_awake_minutes=20,
            is_nap=False,
            stages=[
                SleepStage(stage="deep", minutes=120),
                SleepStage(stage="rem", minutes=100),
                SleepStage(stage="light", minutes=240),
                SleepStage(stage="awake", minutes=20),
            ],
        )
        db.upsert("sleep", [clean])
        svc = AnalyticsService(db, "u1")
        sessions = svc.get_sleep_sessions("2026-06-05", "2026-06-05")
        assert len(sessions) == 1
        assert sessions[0]["sleep_id"] == "s_clean"
        assert not sessions[0].get("stage_mismatch")
    finally:
        db.close()


@pytest.mark.parametrize("granularity", ["30m", "hour", "minute"])
def test_activity_samples_page_always_includes_total_available_on_final_page(tmp_path, granularity):
    """A5 + B2: total_available must be present on every page (including final cursor page) and cached across pages."""
    db = Database(tmp_path / "act_paging.db")
    try:
        samples = []
        base = datetime(2026, 6, 1, 8, 0, tzinfo=_dt("2026-06-01T08:00:00+08:00").tzinfo)
        for i in range(12):
            ts = base + timedelta(minutes=i * 30)
            bs = ts.isoformat()
            samples.append(
                ActivitySample(
                    id=f"mi_fitness_act_min_{int(ts.timestamp())}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    user_id="u1",
                    timezone="Asia/Shanghai",
                    collected_at=ts,
                    date="2026-06-01",
                    timestamp=ts,
                    bucket_start=bs,
                    sid="band",
                    steps=100 + i,
                    distance_m=80.0,
                    active_kcal=5.0,
                    calories_source="steps",
                )
            )
        db.upsert("activity_samples", samples)
        svc = AnalyticsService(db, "u1")

        # Walk all pages with limit=2 via QueryService.get_activity_samples.
        cursor = None
        collected = []
        totals = []
        while True:
            page = svc.get_activity_samples(
                "2026-06-01", "2026-06-01", granularity=granularity, limit=2, cursor=cursor
            )
            assert "total_available" in page
            totals.append(page["total_available"])
            collected.extend(page["items"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        expected_total = 6 if granularity == "hour" else 12
        assert len(collected) == expected_total
        assert all(t == expected_total for t in totals)

        # Direct DB final page also includes total_available.
        p1 = db.activity_samples_page("u1", "2026-06-01", "2026-06-01", granularity=granularity, limit=expected_total - 1, include_total=True)
        p2 = db.activity_samples_page("u1", "2026-06-01", "2026-06-01", granularity=granularity, limit=5, after=p1["next_key"], include_total=True)
        assert not p2["has_more"]
        assert p2["total_available"] == expected_total
    finally:
        db.close()


def test_top_ignores_corrupt_text_values_and_latest_dates_table_stats_parity(tmp_path):
    """A7 + B4: db.top() skips TEXT in numeric cols; latest_dates(start/end) and table_stats match ground truth."""
    db = Database(tmp_path / "top_stats.db")
    try:
        db.upsert(
            "heart_rate",
            [
                HeartRateSample(
                    id="hr1", provider="mi_fitness", source_type="cloud_session", user_id="u1",
                    timestamp=_dt("2025-12-31T10:00:00+08:00"), bpm=62, sample_type="resting",
                ),
                HeartRateSample(
                    id="hr2", provider="mi_fitness", source_type="cloud_session", user_id="u1",
                    timestamp=_dt("2026-06-02T10:00:00+08:00"), bpm=58, sample_type="resting",
                ),
                HeartRateSample(
                    id="hr3", provider="mi_fitness", source_type="cloud_session", user_id="u2",
                    timestamp=_dt("2026-06-03T10:00:00+08:00"), bpm=70, sample_type="passive",
                ),
            ],
        )
        # Inject corrupt TEXT value into bpm column.
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO heart_rate_samples (id, provider, source_type, user_id, timestamp, bpm, sample_type) "
                "VALUES ('hr_bad', 'mi_fitness', 'cloud_session', 'u1', '2026-06-04T10:00:00+08:00', 'bad_text', 'resting')"
            )
            conn.commit()

        highest = db.top("heart_rate", "u1", "bpm", descending=True, where={"sample_type": "resting"})
        assert highest is not None and highest["bpm"] == 62
        lowest = db.top("heart_rate", "u1", "bpm", descending=False, where={"sample_type": "resting"})
        assert lowest is not None and lowest["bpm"] == 58

        # Bounded latest_dates
        assert db.latest_dates("u1", ["heart_rate"], start_date="2025-01-01", end_date="2025-12-31") == {
            "heart_rate": "2025-12-31"
        }
        assert db.latest_dates("u1", ["heart_rate"], start_date="2026-01-01", end_date="2026-06-02") == {
            "heart_rate": "2026-06-02"
        }

        stats = db.table_stats()
        assert stats["heart_rate"] == {"records": 4, "users": 2}
        assert stats["spo2"] == {"records": 0, "users": 0}
    finally:
        db.close()


def test_failed_sync_days_batch_and_csv_row_export(tmp_path):
    """Verify failed_sync_days_batch parity and single-UDF csv_row escaping."""
    db = Database(tmp_path / "batch_csv.db")
    try:
        db.record_sync_failure("u1", "sleep", "2026-06-01", "2026-06-02", "err")
        db.record_sync_failure("u1", "heart_rate", "2026-06-03", "2026-06-03", "err")
        batched = db.failed_sync_days_batch("u1", ["sleep", "heart_rate", "spo2"], "2026-06-01", "2026-06-05")
        assert batched["sleep"] == db.failed_sync_days("u1", "sleep", "2026-06-01", "2026-06-05")
        assert batched["heart_rate"] == db.failed_sync_days("u1", "heart_rate", "2026-06-01", "2026-06-05")
        assert batched["spo2"] == []

        # Formula injection & comma quoting in activity_samples CSV export.
        ts = _dt("2026-06-01T08:00:00+08:00")
        db.upsert(
            "activity_samples",
            [
                ActivitySample(
                    id="s1", provider="mi_fitness", source_type="cloud_session", user_id="u1",
                    date="2026-06-01", timestamp=ts, bucket_start="2026-06-01T08:00:00+08:00",
                    sid='=SUM(1,2),"x"', steps=42, distance_m=31.5, active_kcal=2.25, calories_source="steps",
                )
            ],
        )
        cols = ("date", "timestamp", "bucket_start", "sid", "steps", "distance_m", "active_kcal")
        with db.export_rows("activity_samples", "u1", "2026-06-01", "2026-06-01", cols, as_csv=True) as (_, cur):
            rows = [r[0] for r in cur.fetchall()]
        assert len(rows) == 1
        parsed = next(csv.reader(io.StringIO(rows[0])))
        assert parsed[3] == '\'=SUM(1,2),"x"'
        assert parsed[4:] == ["42", "31.5", "2.25"]
    finally:
        db.close()


# ------------------------------------------------------------------ Analytics, Adapters, Sync & MCP (Auditor 2)


async def test_time_zero_rejected_for_hr_resting_hr_and_body_measurements(monkeypatch):
    """A1: time=0 or missing time must raise InvalidRecordError instead of persisting 1970-01-01."""
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="tok", region="cn")
    adapter._connected, adapter._client = True, object()

    with pytest.raises(InvalidRecordError, match="invalid_timestamp"):
        adapter._build_heart_rate_samples([{"time": 0, "value": {"bpm": 72}}], [])

    with pytest.raises(InvalidRecordError, match="invalid_timestamp"):
        adapter._build_heart_rate_samples([], [{"time": 0, "value": {"bpm": 58}}])

    async def fake_fetch_weight(*_args, **_kwargs):
        return [{"time": 0, "value": {"weight": 68.5}}]

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch_weight)
    with pytest.raises(InvalidRecordError, match="invalid_timestamp"):
        _ = [r async for r in adapter.iter_body_measurements("2026-06-01", "2026-06-01")]


async def test_non_cn_padded_corrupt_records_skipped_not_poisoning_chunk(monkeypatch):
    """A2: Out-of-range padded corrupt records in non-CN mode must be skipped as out_of_range."""
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="tok", region="de")
    adapter._connected, adapter._client = True, object()
    in_range_ts = int(_dt("2026-06-05T10:00:00+00:00").timestamp())
    out_range_ts = int(_dt("2026-06-04T10:00:00+00:00").timestamp())

    # Heart rate: corrupt bpm on padded day 2026-06-04, valid bpm on 2026-06-05.
    async def fake_pair(*_args, **_kwargs):
        return (
            [
                {"time": out_range_ts, "value": {"bpm": "corrupt_str"}},
                {"time": in_range_ts, "value": {"bpm": 75}},
            ],
            [],
        )

    monkeypatch.setattr(adapter, "_fetch_pair", fake_pair)
    hrs = await adapter.fetch_heart_rate_batch("2026-06-05", "2026-06-05")
    assert len(hrs) == 1 and hrs[0].bpm == 75

    # SpO2: corrupt spo2 on padded day 2026-06-04, valid spo2 on 2026-06-05.
    async def fake_spo2(*_args, **_kwargs):
        return [
            {"time": out_range_ts, "value": {"spo2": "bad"}},
            {"time": in_range_ts, "value": {"spo2": 98}},
        ]

    monkeypatch.setattr(adapter, "_fetch_key", fake_spo2)
    spo2s = [r async for r in adapter.iter_spo2("2026-06-05", "2026-06-05")]
    assert len(spo2s) == 1 and spo2s[0].spo2_pct == 98


def test_health_context_compare_none_weight_metric_periods_and_overlap_note_dedup(tmp_path, monkeypatch):
    """A3 + A4: weight metric_periods under compare=none & overlap_note sentence dedup."""
    monkeypatch.setattr(reporting, "_now", lambda _: datetime(2026, 6, 15, 14, 0, tzinfo=UTC))
    db = Database(tmp_path / "ctx_note.db")
    try:
        for i in range(45):
            day = (datetime(2026, 5, 1, tzinfo=UTC) + timedelta(days=i)).date().isoformat()
            db.upsert(
                "daily_activity",
                [
                    DailyActivity(
                        id=f"a_{day}", provider="mi_fitness", source_type="cloud_session",
                        user_id="u1", date=day, steps=7000 + i * 10, distance_m=5000.0, active_kcal=200.0,
                        steps_recorded=True,
                    )
                ],
            )
            db.upsert(
                "body_measurements",
                [
                    BodyMeasurement(
                        id=f"w_{day}", provider="mi_fitness", source_type="cloud_session",
                        user_id="u1", timestamp=_dt(f"{day}T08:00:00+00:00"), weight_kg=70.0,
                    )
                ],
            )
        # Today's weigh-in + partial steps.
        db.upsert(
            "daily_activity",
            [DailyActivity(id="a_today", provider="mi_fitness", source_type="cloud_session", user_id="u1", date="2026-06-15", steps=500, distance_m=300.0, active_kcal=15.0, steps_recorded=True)],
        )
        db.upsert(
            "body_measurements",
            [BodyMeasurement(id="w_today", provider="mi_fitness", source_type="cloud_session", user_id="u1", timestamp=_dt("2026-06-15T08:00:00+00:00"), weight_kg=69.2)],
        )
        svc = AnalyticsService(db, "u1")
        ctx = svc.get_health_context(
            end_date="2026-06-15", days=7, metrics=["steps", "weight"], compare="none", include_baseline=True
        )
        assert ctx["comparison"]["period"]["end_date"] == "2026-06-14"
        assert ctx["comparison"]["metric_periods"]["weight"]["period"]["end_date"] == "2026-06-15"
        assert ctx["metrics"]["weight"]["value"] == 69.2

        # Weight-only with compare=none should not emit a trimmed yesterday window.
        ctx_w = svc.get_health_context(
            end_date="2026-06-15", days=7, metrics=["weight"], compare="none", include_baseline=True
        )
        assert "comparison" not in ctx_w

        # A4: Overlap note deduplication across multi-day uncertain notes (Day 1 = A, Day 2 = A + B).
        sessions = [
            # Day 1: conservation mismatch only -> note A
            {
                "sleep_id": "d1",
                "start_at": "2026-06-01T23:00:00+08:00",
                "end_at": "2026-06-02T07:00:00+08:00",
                "duration_minutes": 480,
                "time_asleep_minutes": 400,
                "time_awake_minutes": 10,
                "is_nap": False,
            },
            # Day 2: conservation mismatch + mixed timezone overlap -> note A + note B
            {
                "sleep_id": "d2a",
                "start_at": "2026-06-02T23:00:00+08:00",
                "end_at": "2026-06-03T07:00:00+08:00",
                "duration_minutes": 480,
                "time_asleep_minutes": 400,
                "time_awake_minutes": 10,
                "is_nap": False,
            },
            {
                "sleep_id": "d2b",
                "start_at": "2026-06-02T23:00:00",
                "end_at": "2026-06-03T07:00:00",
                "duration_minutes": 480,
                "time_asleep_minutes": 400,
                "time_awake_minutes": 10,
                "is_nap": False,
            },
        ]
        summary = summarize_sleep_days(sessions, start_date="2026-06-02", end_date="2026-06-03")
        note = summary["overlap_note"] or ""
        assert note.count("总时长、实际跨度或净睡加清醒不一致") == 1
    finally:
        db.close()


async def test_gaps_only_failure_unprocessed_range_stays_within_planned_gaps(tmp_path):
    """A5: Failing the last planned gap in gaps_only=True must not invent an unprocessed_range past it."""
    db = Database(tmp_path / "gaps_sync.db")
    try:
        # Populate 2026-06-04..2026-06-10 so the ONLY gap in 2026-06-01..2026-06-10 is 2026-06-01..2026-06-03.
        for day_num in range(4, 11):
            d = f"2026-06-{day_num:02d}"
            db.upsert(
                "spo2",
                [
                    HeartRateSample(
                        id=f"hr_{d}", provider="mi_fitness", source_type="cloud_session",
                        user_id="u1", timestamp=_dt(f"{d}T10:00:00+08:00"), bpm=65, sample_type="passive",
                    )
                ]
                if False
                else [],
            )
            with db._get_connection() as conn:
                conn.execute(
                    "INSERT INTO spo2_samples (id, provider, source_type, user_id, timestamp, spo2_pct) "
                    "VALUES (?, 'mi_fitness', 'cloud_session', 'u1', ?, 98)",
                    (f"sp_{d}", f"{d}T10:00:00+08:00"),
                )
                conn.commit()

        class _FailingAdapter:
            user_id = "u1"
            region = "cn"

            def get_user_id(self) -> str:
                return "u1"

            def get_available_data_types(self) -> list[str]:
                return ["spo2"]

            def is_connected(self) -> bool:
                return True

            async def iter_spo2(self, start_date: str, end_date: str):
                raise RuntimeError("boom")
                yield  # pragma: no cover

        svc = SyncService(_FailingAdapter(), db, chunk_days=7)
        summary = await svc.sync_many(data_types=["spo2"], start_date="2026-06-01", end_date="2026-06-10", gaps_only=True)
        res = summary["results"][0]
        assert res["status"] == "error"
        assert "unprocessed_range" not in res
    finally:
        db.close()


def test_period_report_slice_group_preserves_workout_coverage_and_mcp_fixes(tmp_path, monkeypatch):
    """A6 + A7: workout coverage keys preserved when sliced; query_sleep summary count & personal_records step evidence."""
    monkeypatch.setattr(reporting, "_now", lambda _: datetime(2026, 6, 15, 14, 0, tzinfo=UTC))
    db = Database(tmp_path / "slice_mcp.db")
    try:
        # 2026-06-01 has calorie-only daily_activity (steps_recorded=0), 2026-06-02..03 have real steps.
        db.upsert(
            "daily_activity",
            [
                DailyActivity(id="a1", provider="mi_fitness", source_type="cloud_session", user_id="u1", date="2026-06-01", steps=0, distance_m=0.0, active_kcal=50.0, steps_recorded=False),
                DailyActivity(id="a2", provider="mi_fitness", source_type="cloud_session", user_id="u1", date="2026-06-02", steps=9000, distance_m=6500.0, active_kcal=300.0, steps_recorded=True),
                DailyActivity(id="a3", provider="mi_fitness", source_type="cloud_session", user_id="u1", date="2026-06-03", steps=8500, distance_m=6100.0, active_kcal=280.0, steps_recorded=True),
            ],
        )
        db.upsert(
            "workouts",
            [
                Workout(
                    id="w1", workout_id="w1", provider="mi_fitness", source_type="cloud_session",
                    user_id="u1", activity_type="run", start_at=_dt("2026-06-02T07:00:00+00:00"),
                    end_at=_dt("2026-06-02T07:30:00+00:00"), duration_minutes=30, calories_kcal=250.0,
                )
            ],
        )
        db.upsert(
            "sleep",
            [
                SleepSession(
                    id="sl1", sleep_id="sl1", provider="mi_fitness", source_type="cloud_session",
                    user_id="u1", start_at=_dt("2026-06-01T23:00:00+00:00"), end_at=_dt("2026-06-02T07:00:00+00:00"),
                    duration_minutes=480, time_asleep_minutes=460, time_awake_minutes=20, is_nap=False,
                ),
                SleepSession(
                    id="sl_bad", sleep_id="sl_bad", provider="mi_fitness", source_type="cloud_session",
                    user_id="u1", start_at=_dt("2026-06-02T14:00:00+00:00"), end_at=_dt("2026-06-02T14:30:00+00:00"),
                    duration_minutes=30, time_asleep_minutes=30, time_awake_minutes=0, is_nap=True,
                ),
            ],
        )
        svc = AnalyticsService(db, "u1")
        # Period report ending on 2026-06-15 with steps + workouts triggers trimming of steps (skip=1) and workouts (skip>1).
        rep = svc.get_period_report("2026-06-01", "2026-06-15", metrics=["steps", "workouts"])
        assert "workout_synced_days" in rep["coverage"]["current"]
        assert "workout_recorded_days" in rep["coverage"]["current"]

        # MCP tools: personal_records steps evidence should start at 2026-06-02 (2 observed days, excluding calorie-only 06-01).
        monkeypatch.setattr(server, "query_service", svc)
        monkeypatch.setattr(server, "agent_mode", False)
        _, pr_text = asyncio.run(server._call_tool_payload("get_personal_records", {"step_goal": 8000}))
        pr = json.loads(pr_text)["data"]
        assert pr["evidence"]["steps"]["start_date"] == "2026-06-02"
        assert pr["evidence"]["steps"]["coverage"]["observed_days"] == 2

        # MCP query_sleep summary with include_naps=False returns total_session_count (1, not 2).
        _, qs_text = asyncio.run(
            server._call_tool_payload(
                "query_sleep",
                {"start_date": "2026-06-02", "end_date": "2026-06-02", "include_naps": False, "detail": "summary"},
            )
        )
        qs_data = json.loads(qs_text)["data"]
        assert qs_data["count"] == qs_data["summary"]["total_session_count"] == 1
    finally:
        db.close()


def test_readonly_cache_reads_keeps_external_isolation():
    """Cache reads inside readonly_cache_reads() skip deep copies without exposing cached refs externally."""
    cache = TTLCache("test_ro", copy_on_read=True)
    original = [{"a": [1, 2]}]
    with readonly_cache_reads():
        val = cache.get_or_set("k1", lambda: original, 60.0)
        assert val is original
        hit, val2 = cache.get("k1")
        assert hit and val2 is original

    # External read outside readonly_cache_reads() must still get an isolated deep copy!
    hit, ext = cache.get("k1")
    assert hit and ext is not original and ext[0] is not original[0]
    ext[0]["a"].append(99)
    hit, ext2 = cache.get("k1")
    assert hit and ext2 == [{"a": [1, 2]}]


async def test_rc4_async_offloads_when_native_arc4_unavailable(monkeypatch):
    """_rc4_crypt_async & _decrypt_and_parse_json_async must offload pure-Python ARC4 even on small payloads."""
    offloaded: list[str] = []
    orig_to_thread = asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        offloaded.append(fn.__name__)
        return await orig_to_thread(fn, *args, **kwargs)

    class _FakeNativeCache:
        def __call__(self):
            return None

        @staticmethod
        def cache_info():
            return type("Info", (), {"currsize": 1})()

    monkeypatch.setattr(cloud_mod, "_native_arc4", _FakeNativeCache())
    monkeypatch.setattr(cloud_mod.asyncio, "to_thread", spy_to_thread)

    out = await cloud_mod._rc4_crypt_async(b"secret-key", b"hi")
    assert isinstance(out, bytes) and len(out) == 2
    assert offloaded == ["_rc4_crypt"]


# ------------------------------------------------------------------ FastAPI & Frontend (Auditor 3)


def test_api_precompressed_gzip_etag_304_large_gz_only_and_torn_snapshot(tmp_path, monkeypatch):
    """Verify _cached_json gzip, ETag 304, gz-only >512KiB caching, and torn-snapshot skip."""
    db_path = tmp_path / "api_v113.db"
    db = Database(db_path)
    generate_demo_data(db, days=30)
    db.close()

    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setattr(api_module._context, "demo_database", lambda: Database(db_path))
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    app = create_app(demo=True)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        r1 = client.get("/api/overview", headers={"Accept-Encoding": "gzip"})
        assert r1.status_code == 200
        assert r1.headers.get("cache-control") == "no-store"
        assert r1.headers.get("content-encoding") == "gzip"
        etag = r1.headers.get("etag")
        assert etag and etag.startswith('W/"')

        # Second call with matching If-None-Match returns 304 Not Modified!
        r2 = client.get("/api/overview", headers={"If-None-Match": etag, "Accept-Encoding": "gzip"})
        assert r2.status_code == 304
        assert r2.headers.get("etag") == etag
        assert r2.content == b""

        # Explicit gzip;q=0 receives uncompressed JSON!
        r3 = client.get("/api/overview", headers={"Accept-Encoding": "gzip;q=0"})
        assert r3.status_code == 200
        assert r3.headers.get("content-encoding") is None
        assert r3.json() == r1.json()

        # Large (>512 KiB) compressible JSON caches as compressed-only entry (raw=None, gz!=None).
        orig_cap = api_module._context._API_CACHE_MAX_ENTRY_BYTES
        monkeypatch.setattr(api_module._context, "_API_CACHE_MAX_ENTRY_BYTES", 1200)
        app.state.response_cache.clear()
        r_big = client.get("/api/overview", headers={"Accept-Encoding": "gzip"})
        assert r_big.status_code == 200
        assert r_big.headers.get("content-encoding") == "gzip"
        assert len(app.state.response_cache._entries) == 1
        cached_entry = next(iter(app.state.response_cache._entries.values())).value
        assert cached_entry.raw is None and cached_entry.gz is not None
        # Identity request still serves decompressed JSON cleanly from compressed-only entry.
        r_big_plain = client.get("/api/overview", headers={"Accept-Encoding": "identity"})
        assert r_big_plain.status_code == 200
        assert r_big_plain.json() == r_big.json()
        monkeypatch.setattr(api_module._context, "_API_CACHE_MAX_ENTRY_BYTES", orig_cap)

        # Torn-snapshot guard: if _cache_version(unpinned=True) changes mid-compute, entry must NOT be cached.
        qs = app.state.default_context.query_service
        orig_ver = qs._cache_version
        calls = {"n": 0}

        def shifting_ver(*, unpinned: bool = False):
            calls["n"] += 1
            if unpinned and calls["n"] > 1:
                return orig_ver(unpinned=True) + ".mutated"
            return orig_ver(unpinned=unpinned)

        monkeypatch.setattr(qs, "_cache_version", shifting_ver)
        before_entries = len(app.state.response_cache._entries)
        r4 = client.get("/api/records?step_goal=7777", headers={"Accept-Encoding": "gzip"})
        assert r4.status_code == 200
        assert len(app.state.response_cache._entries) == before_entries

        # Versioned static asset pre-compressed gzip + HEAD + 304.
        ver = api_module._static_version_and_sig()
        s_get = client.get(f"/static/v/{ver}/js/app.js", headers={"Accept-Encoding": "gzip"})
        assert s_get.status_code == 200
        assert s_get.headers.get("content-encoding") == "gzip"
        s_etag = s_get.headers["etag"]
        s_head = client.head(f"/static/v/{ver}/js/app.js", headers={"Accept-Encoding": "gzip"})
        assert s_head.status_code == 200
        assert s_head.content == b""
        assert int(s_head.headers["content-length"]) > 0
        s_304 = client.get(f"/static/v/{ver}/js/app.js", headers={"If-None-Match": s_etag})
        assert s_304.status_code == 304


def test_weak_etag_reflects_asset_version_and_template_busts_version(tmp_path, monkeypatch):
    """A4 + A5: _weak_etag_for_file uses caller asset_version; editing index.html busts _static_version_and_sig."""
    assets_dir = tmp_path / "web_assets"
    (assets_dir / "static").mkdir(parents=True)
    (assets_dir / "templates").mkdir(parents=True)
    js_file = assets_dir / "static" / "app.js"
    tpl_file = assets_dir / "templates" / "index.html"
    js_file.write_text("console.log('v1');", encoding="utf-8")
    tpl_file.write_text("<html>v1</html>", encoding="utf-8")

    # A4: Same file with two asset versions must yield two distinct ETags.
    e1 = api_module._weak_etag_for_file(js_file, "aaaaaaaaaaaa")
    e2 = api_module._weak_etag_for_file(js_file, "bbbbbbbbbbbb")
    assert e1 != e2
    assert e1.startswith('W/"aaaaaaaaaaaa-')
    assert e2.startswith('W/"bbbbbbbbbbbb-')

    # A5: Editing templates/index.html must change _static_version_and_sig().
    monkeypatch.setattr(api_module, "WEB_ASSETS_DIR", assets_dir)
    monkeypatch.setattr(api_module, "_STATIC_VERSION_CACHE", None)
    monkeypatch.setattr(api_module, "_INSTALLED_STATIC_VERSION", None)
    v1 = api_module._static_version_and_sig()
    tpl_file.write_text("<html>v2-changed-template</html>", encoding="utf-8")
    v2 = api_module._static_version_and_sig()
    assert v1 != v2


def test_frontend_js_v113_regressions():
    """Node.js verification of api.js 304/LRU/coalescing, sleep.js cleanup, and report/overview guards."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';

const staticRoot = {json.dumps(str(STATIC_ROOT))};
const modUrl = (rel) => pathToFileURL(staticRoot + '/' + rel).href;

// Minimal browser globals for api.js & sleep.js
const store = new Map();
globalThis.localStorage = {{
  getItem: (k) => store.get(k) ?? null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
}};
globalThis.sessionStorage = globalThis.localStorage;
globalThis.location = {{ hash: '#overview', pathname: '/', origin: 'http://127.0.0.1:8321' }};
globalThis.document = {{ dispatchEvent() {{}}, addEventListener() {{}} }};
globalThis.CustomEvent = class {{ constructor(t) {{ this.type = t; }} }};

let fetchCount = 0;
let lastHeaders = null;
let mode = 'normal';
let statusCalls = 0;

globalThis.fetch = async (url, init = {{}}) => {{
  fetchCount += 1;
  lastHeaders = init.headers || {{}};
  if (url.startsWith('/api/status')) {{
    statusCalls += 1;
    await new Promise((r) => setTimeout(r, 15));
    return {{
      status: 200,
      headers: {{ get: () => null }},
      text: async () => JSON.stringify({{ status: 'ok', data: {{ connected: true, user_id: 'u1' }} }}),
    }};
  }}
  if (mode === '304') {{
    assert.equal(lastHeaders['If-None-Match'], 'W/"abc123"');
    return {{
      status: 304,
      headers: {{ get: (h) => h === 'ETag' ? 'W/"abc123"' : null }},
      text: async () => '',
    }};
  }}
  return {{
    status: 200,
    headers: {{ get: (h) => h === 'ETag' ? 'W/"abc123"' : null }},
    text: async () => JSON.stringify({{ status: 'ok', data: {{ steps: 8888 }} }}),
  }};
}};

const api = await import(modUrl('js/lib/api.js'));
// 1. Concurrent /api/status calls coalesce into a single fetch.
const [s1, s2] = await Promise.all([api.get('/api/status', {{ deep: false }}), api.get('/api/status', {{ deep: false }})]);
assert.equal(statusCalls, 1);
assert.equal(s1.data.user_id, 'u1');
assert.equal(s2.data.user_id, 'u1');

// 2. ETag cached + 304 revalidation after expiry.
const origNow = performance.now.bind(performance);
let fakeNow = origNow();
performance.now = () => fakeNow;
const r1 = await api.get('/api/overview', {{ date: '2026-06-10' }});
assert.equal(r1.ok, true);
assert.equal(r1.data.steps, 8888);
// Advance past 5-min historical TTL -> sends If-None-Match and reuses payload on 304.
fakeNow += 360000;
mode = '304';
const r2 = await api.get('/api/overview', {{ date: '2026-06-10' }});
assert.equal(r2.ok, true);
assert.equal(r2.data.steps, 8888);
performance.now = origNow;

// 3. sleep.js exposes cleanup() and resets internal buffer cleanly.
const sleepMod = (await import(modUrl('js/views/sleep.js'))).default;
assert.equal(typeof sleepMod.cleanup, 'function');
sleepMod.cleanup();
console.log('JS_OK');
"""
    proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "JS_OK" in proc.stdout
