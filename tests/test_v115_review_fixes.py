"""Regression tests for v1.1.5 stability fixes (cross-date multi-record calorie order invariance & snapshot-bound pagination totals)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.models import DailyActivity
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database

UID = "u_v115_test"


def _cloud_item(
    ts: int, payload: dict, *, offset_hours: int = 8, sid: str = "band.1", update_time: int | None = None
) -> dict:
    tz_names = {8: "Asia/Shanghai", -5: "America/New_York", 0: "UTC"}
    return {
        "time": ts,
        "update_time": ts + 10 if update_time is None else update_time,
        "zone_offset": offset_hours * 3600,
        "zone_name": tz_names.get(offset_hours, "UTC"),
        "sid": sid,
        "value": json.dumps({**payload, "time": ts}),
    }


def _sync_mock_activity(db: Database, pages_by_key: dict[str, list[dict]], start_date: str, end_date: str) -> dict:
    class _FakeAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, _s: str, _e: str, region: str | None = None) -> list[dict]:
            return list(pages_by_key.get(key, []))

    adapter = _FakeAdapter(user_id=UID, pass_token="fake", region="cn")
    adapter._ssecurity = "fake"
    adapter._c_user_id = UID
    adapter._service_token = "fake"
    return asyncio.run(SyncService(adapter, db).sync_data_type("daily_activity", start_date, end_date, force_full=True))


def _activity_totals(
    db: Database, start_date: str, end_date: str
) -> tuple[tuple[int, float, float], tuple[int, float, float], list[tuple[str, int | None, float, float]]]:
    q = AnalyticsService(db, UID)
    days = q.get_daily_summaries(start_date, end_date)
    rows = q.get_activity_sample_rows(start_date, end_date)
    row_totals = (
        sum(int(r["steps"]) for r in rows if r["steps"] is not None),
        round(sum(float(r["distance_m"] or 0.0) for r in rows), 2),
        round(sum(float(r["active_kcal"] or 0.0) for r in rows), 2),
    )
    day_totals = (
        sum(int(r["steps"]) for r in days if r["steps"] is not None),
        round(sum(float(r["distance_m"] or 0.0) for r in days), 2),
        round(sum(float(r["active_kcal"] or 0.0) for r in days), 2),
    )
    row_shapes = [
        (r["date"], r["steps"], round(float(r["distance_m"] or 0.0), 2), round(float(r["active_kcal"] or 0.0), 2))
        for r in rows
    ]
    return row_totals, day_totals, row_shapes


# ------------------------------------------------------------------ P1: Cross-date multi-record calorie order invariance


@pytest.mark.parametrize(
    ("ts_iso", "d1", "d2", "step_off", "cal_off", "expected_kcal"),
    [
        # Positive offset (+08:00 vs UTC): 2026-12-20T20:00Z -> 2026-12-20 (UTC) / 2026-12-21 (+08)
        ("2026-12-20T20:00:00+00:00", "2026-12-20", "2026-12-21", 8, 0, 40.0),
        ("2026-12-20T20:00:00+00:00", "2026-12-20", "2026-12-21", 0, 8, 50.0),
        # Negative offset (-05:00 vs UTC): 2026-12-21T02:00Z -> 2026-12-20 (-05) / 2026-12-21 (UTC)
        ("2026-12-21T02:00:00+00:00", "2026-12-20", "2026-12-21", -5, 0, 40.0),
        ("2026-12-21T02:00:00+00:00", "2026-12-20", "2026-12-21", 0, -5, 50.0),
    ],
)
def test_cross_date_multi_record_order_invariance_both_offset_directions(
    tmp_path: Path,
    ts_iso: str,
    d1: str,
    d2: str,
    step_off: int,
    cal_off: int,
    expected_kcal: float,
) -> None:
    ts = int(datetime.fromisoformat(ts_iso).timestamp())
    sd = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=step_off))).date().isoformat()
    cd = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=cal_off))).date().isoformat()

    steps_payload = {
        "steps": [
            _cloud_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=step_off),
            _cloud_item(ts + 60, {"steps": 200, "distance": 140, "calories": 10}, offset_hours=step_off),
        ]
    }
    cals_payload = {
        "calories": [
            _cloud_item(ts, {"calories": 15}, offset_hours=cal_off),
            _cloud_item(ts + 120, {"calories": 25}, offset_hours=cal_off),
        ]
    }

    with closing(Database(tmp_path / "one_batch.db")) as db:
        assert _sync_mock_activity(db, {**steps_payload, **cals_payload}, d1, d2)["status"] == "ok"
        one_batch = _activity_totals(db, d1, d2)

    assert one_batch[0] == one_batch[1] == (300, 210.0, expected_kcal)

    sequences = [
        ("AB", [(steps_payload, sd), (cals_payload, cd)]),
        ("BA", [(cals_payload, cd), (steps_payload, sd)]),
        ("ABA", [(steps_payload, sd), (cals_payload, cd), (steps_payload, sd)]),
        ("BAB", [(cals_payload, cd), (steps_payload, sd), (cals_payload, cd)]),
    ]
    for label, seq in sequences:
        with closing(Database(tmp_path / f"{label}.db")) as db:
            for payload, day in seq:
                assert _sync_mock_activity(db, payload, day, day)["status"] == "ok"
            actual = _activity_totals(db, d1, d2)
            assert actual == one_batch, f"Sequence {label} diverged from one-batch: {actual} != {one_batch}"


def test_cross_date_multiple_shared_and_unshared_minutes_with_mixed_zero_cal(tmp_path: Path) -> None:
    d1, d2 = "2026-12-20", "2026-12-21"
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    steps_payload = {
        "steps": [
            _cloud_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=8),
            _cloud_item(ts + 60, {"steps": 150, "distance": 100, "calories": 8}, offset_hours=8),
            _cloud_item(ts + 120, {"steps": 200, "distance": 130, "calories": 12}, offset_hours=8),
        ]
    }
    cals_payload = {
        "calories": [
            _cloud_item(ts, {"calories": 15}, offset_hours=0),
            _cloud_item(ts + 60, {"calories": 0}, offset_hours=0),
            _cloud_item(ts + 180, {"calories": 25}, offset_hours=0),
        ]
    }

    with closing(Database(tmp_path / "batch.db")) as db:
        assert _sync_mock_activity(db, {**steps_payload, **cals_payload}, d1, d2)["status"] == "ok"
        expected = _activity_totals(db, d1, d2)

    assert expected[0] == expected[1] == (450, 300.0, 40.0)

    for label, seq in [
        ("steps_then_cal", [(steps_payload, d2), (cals_payload, d1)]),
        ("cal_then_steps", [(cals_payload, d1), (steps_payload, d2)]),
    ]:
        with closing(Database(tmp_path / f"{label}.db")) as db:
            for payload, day in seq:
                assert _sync_mock_activity(db, payload, day, day)["status"] == "ok"
            assert _activity_totals(db, d1, d2) == expected


@pytest.mark.parametrize(
    ("step_off", "cal_off", "expected_kcal"),
    [
        # Shared TS lands on 2026-12-21 with 0 standalone kcal while 25 kcal stays on 2026-12-20:
        # 2026-12-21 has no positive standalone calories, so embedded 5+10=15 kcal survives -> total 40.
        (8, 0, 40.0),
        # Shared TS lands on 2026-12-21 alongside +25 standalone kcal:
        # 2026-12-21 uses standalone (0+25=25), 2026-12-20 keeps unshared embedded 10 -> total 35.
        (0, 8, 35.0),
    ],
)
def test_cross_date_zero_shared_standalone_calorie_matches_one_batch(
    tmp_path: Path, step_off: int, cal_off: int, expected_kcal: float
) -> None:
    d1, d2 = "2026-12-20", "2026-12-21"
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    sd = d1 if step_off == 0 else d2
    cd = d1 if cal_off == 0 else d2

    steps_payload = {
        "steps": [
            _cloud_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=step_off),
            _cloud_item(ts + 60, {"steps": 200, "distance": 140, "calories": 10}, offset_hours=step_off),
        ]
    }
    cals_payload = {
        "calories": [
            _cloud_item(ts, {"calories": 0}, offset_hours=cal_off),
            _cloud_item(ts + 120, {"calories": 25}, offset_hours=cal_off),
        ]
    }

    with closing(Database(tmp_path / "batch.db")) as db:
        assert _sync_mock_activity(db, {**steps_payload, **cals_payload}, d1, d2)["status"] == "ok"
        expected = _activity_totals(db, d1, d2)

    assert expected[0] == expected[1] == (300, 210.0, expected_kcal)

    for label, seq in [
        ("steps_then_cal", [(steps_payload, sd), (cals_payload, cd)]),
        ("cal_then_steps", [(cals_payload, cd), (steps_payload, sd)]),
    ]:
        with closing(Database(tmp_path / f"{label}.db")) as db:
            for payload, day in seq:
                assert _sync_mock_activity(db, payload, day, day)["status"] == "ok"
            actual = _activity_totals(db, d1, d2)
            assert actual == expected, f"{label} ({step_off}/{cal_off}): {actual} != {expected}"


def test_cross_date_all_zero_standalone_calories_preserve_embedded_kcal(tmp_path: Path) -> None:
    d1, d2 = "2026-12-20", "2026-12-21"
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    steps_payload = {
        "steps": [
            _cloud_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=8),
            _cloud_item(ts + 60, {"steps": 200, "distance": 140, "calories": 10}, offset_hours=8),
        ]
    }
    zero_cals = {
        "calories": [
            _cloud_item(ts, {"calories": 0}, offset_hours=0),
            _cloud_item(ts + 120, {"calories": 0}, offset_hours=0),
        ]
    }
    for label, seq in [
        ("steps_then_zero", [(steps_payload, d2), (zero_cals, d1)]),
        ("zero_then_steps", [(zero_cals, d1), (steps_payload, d2)]),
        ("one_batch", [({**steps_payload, **zero_cals}, None)]),
    ]:
        with closing(Database(tmp_path / f"{label}.db")) as db:
            for payload, day in seq:
                s, e = (d1, d2) if day is None else (day, day)
                assert _sync_mock_activity(db, payload, s, e)["status"] == "ok"
            row_tot, day_tot, _ = _activity_totals(db, d1, d2)
            assert row_tot == day_tot == (300, 210.0, 15.0)


def test_cross_date_reconcile_preserves_legacy_daily_activity_row(tmp_path: Path) -> None:
    d1, d2 = "2026-12-20", "2026-12-21"
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    now = datetime(2026, 12, 21, 12, 0, 0)
    with closing(Database(tmp_path / "legacy.db")) as db:
        # Legacy pre-v1.1.0 daily_activity row on d2 without any backing activity_samples.
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id=f"mi_fitness_activity_{d2}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    user_id=UID,
                    timezone="Asia/Shanghai",
                    collected_at=now,
                    date=d2,
                    steps=5000,
                    steps_recorded=True,
                    distance_m=3500.0,
                    active_kcal=220.0,
                    created_at=now,
                    updated_at=now,
                )
            ],
        )
        # Seed a calorie-only sample on d1 (UTC), then resync calories at +08:00 (moving onto d2).
        assert _sync_mock_activity(db, {"calories": [_cloud_item(ts, {"calories": 10}, offset_hours=0)]}, d1, d1)["status"] == "ok"
        assert _sync_mock_activity(db, {"calories": [_cloud_item(ts, {"calories": 15}, offset_hours=8)]}, d2, d2)["status"] == "ok"
        days = {r["date"]: r for r in AnalyticsService(db, UID).get_daily_summaries(d1, d2)}
        assert d1 not in days
        assert days[d2]["steps"] == 5000
        assert days[d2]["distance_m"] == 3500.0
        assert days[d2]["active_kcal"] == 15.0


def test_cross_date_subsequent_calorie_update_converges_to_one_batch(tmp_path: Path) -> None:
    d1, d2 = "2026-12-20", "2026-12-21"
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    steps_payload = {
        "steps": [
            _cloud_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=8),
            _cloud_item(ts + 60, {"steps": 200, "distance": 140, "calories": 10}, offset_hours=8),
        ]
    }
    cal_v1 = {
        "calories": [
            _cloud_item(ts, {"calories": 15}, offset_hours=0),
            _cloud_item(ts + 120, {"calories": 25}, offset_hours=0),
        ]
    }
    cal_v2 = {
        "calories": [
            _cloud_item(ts, {"calories": 18}, offset_hours=0, update_time=ts + 600),
            _cloud_item(ts + 120, {"calories": 30}, offset_hours=0, update_time=ts + 600),
        ]
    }
    with closing(Database(tmp_path / "seq.db")) as db:
        assert _sync_mock_activity(db, steps_payload, d2, d2)["status"] == "ok"
        assert _sync_mock_activity(db, cal_v1, d1, d1)["status"] == "ok"
        assert _sync_mock_activity(db, cal_v2, d1, d1)["status"] == "ok"
        seq_res = _activity_totals(db, d1, d2)

    with closing(Database(tmp_path / "batch.db")) as db:
        assert _sync_mock_activity(db, {**steps_payload, **cal_v2}, d1, d2)["status"] == "ok"
        batch_res = _activity_totals(db, d1, d2)

    assert seq_res == batch_res
    assert seq_res[0] == seq_res[1] == (300, 210.0, 48.0)


# ------------------------------------------------------------------ P2: Snapshot-bound cursor pagination total_available


def _seed_three_hours(db: Database, day: str = "2026-12-20", hours: tuple[int, ...] = (8, 9)) -> None:
    items = []
    for idx, hour in enumerate(hours):
        ts = int(datetime(2026, 12, 20, hour, 0, tzinfo=timezone(timedelta(hours=8))).timestamp())
        items.append(_cloud_item(ts, {"steps": 100 * (idx + 1), "distance": 70 * (idx + 1), "calories": 4 * (idx + 1)}, offset_hours=8))
    assert _sync_mock_activity(db, {"steps": items}, day, day)["status"] == "ok"


@pytest.mark.parametrize("granularity", ["minute", "30m", "hour"])
def test_cached_page_total_updates_on_concurrent_external_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, granularity: str
) -> None:
    db_path = tmp_path / f"race_insert_{granularity}.db"
    day = "2026-12-20"
    with closing(Database(db_path)) as db:
        _seed_three_hours(db, day, hours=(8, 9))
        q = AnalyticsService(db, UID)
        p1 = q.get_activity_samples(day, day, granularity=granularity, limit=1)
        assert p1["count"] == 1
        assert p1["total_available"] == 2
        assert p1["has_more"] is True

        original = db.activity_samples_page
        called = 0

        def _interleaved(*args, **kwargs):
            nonlocal called
            called += 1
            if called == 1:
                with closing(sqlite3.connect(db_path)) as ext:
                    ext.execute(
                        "INSERT INTO activity_samples "
                        "(id, user_id, provider, source_type, date, timestamp, bucket_start, sid, steps, distance_m, active_kcal, calories_source) "
                        "VALUES ('extra_row', ?, 'mi_fitness', 'cloud_session', ?, '2026-12-20T10:00:00+08:00', '2026-12-20T10:00:00+08:00', 'band.1', 300, 210, 12, 'steps')",
                        (UID, day),
                    )
                    ext.commit()
            return original(*args, **kwargs)

        monkeypatch.setattr(db, "activity_samples_page", _interleaved)
        p2 = q.get_activity_samples(day, day, granularity=granularity, limit=10, cursor=p1["next_cursor"])
        assert called == 1
        assert p2["count"] == 2
        assert p2["has_more"] is False
        assert p2["total_available"] == 3


@pytest.mark.parametrize("granularity", ["minute", "30m", "hour"])
def test_cached_page_total_updates_on_concurrent_external_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, granularity: str
) -> None:
    db_path = tmp_path / f"race_delete_{granularity}.db"
    day = "2026-12-20"
    with closing(Database(db_path)) as db:
        _seed_three_hours(db, day, hours=(8, 9, 10))
        q = AnalyticsService(db, UID)
        p1 = q.get_activity_samples(day, day, granularity=granularity, limit=1)
        assert p1["total_available"] == 3
        assert p1["has_more"] is True

        original = db.activity_samples_page

        def _interleaved(*args, **kwargs):
            with closing(sqlite3.connect(db_path)) as ext:
                ext.execute(
                    "DELETE FROM activity_samples WHERE user_id = ? AND timestamp = '2026-12-20T10:00:00+08:00'",
                    (UID,),
                )
                ext.commit()
            return original(*args, **kwargs)

        monkeypatch.setattr(db, "activity_samples_page", _interleaved)
        p2 = q.get_activity_samples(day, day, granularity=granularity, limit=10, cursor=p1["next_cursor"])
        assert p2["count"] == 1
        assert p2["has_more"] is False
        assert p2["total_available"] == 2


def test_cached_page_total_updates_on_same_process_database_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "race_same_proc.db"
    day = "2026-12-20"
    with closing(Database(db_path)) as db:
        _seed_three_hours(db, day, hours=(8, 9))
        q = AnalyticsService(db, UID)
        p1 = q.get_activity_samples(day, day, granularity="minute", limit=1)
        assert p1["total_available"] == 2

        original = db.activity_samples_page

        def _interleaved(*args, **kwargs):
            _seed_three_hours(db, day, hours=(8, 9, 10))
            return original(*args, **kwargs)

        monkeypatch.setattr(db, "activity_samples_page", _interleaved)
        p2 = q.get_activity_samples(day, day, granularity="minute", limit=10, cursor=p1["next_cursor"])
        assert p2["count"] == 2
        assert p2["total_available"] == 3


def test_cached_page_total_updates_on_cross_process_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "race_cross_proc.db"
    day = "2026-12-20"
    with closing(Database(db_path)) as db:
        _seed_three_hours(db, day, hours=(8, 9))
        q = AnalyticsService(db, UID)
        p1 = q.get_activity_samples(day, day, granularity="minute", limit=1)
        assert p1["total_available"] == 2

        original = db.activity_samples_page

        def _interleaved(*args, **kwargs):
            script = (
                "import sqlite3, sys; "
                "c = sqlite3.connect(sys.argv[1]); "
                "c.execute(\"INSERT INTO activity_samples "
                "(id, user_id, provider, source_type, date, timestamp, bucket_start, sid, steps, distance_m, active_kcal, calories_source) "
                "VALUES ('proc_extra', ?, 'mi_fitness', 'cloud_session', ?, '2026-12-20T10:00:00+08:00', '2026-12-20T10:00:00+08:00', 'band.1', 300, 210, 12, 'steps')\", "
                "(sys.argv[2], sys.argv[3])); c.commit(); c.close()"
            )
            proc = subprocess.run([sys.executable, "-c", script, str(db_path), UID, day], check=False)
            assert proc.returncode == 0
            return original(*args, **kwargs)

        monkeypatch.setattr(db, "activity_samples_page", _interleaved)
        p2 = q.get_activity_samples(day, day, granularity="minute", limit=10, cursor=p1["next_cursor"])
        assert p2["count"] == 2
        assert p2["total_available"] == 3


@pytest.mark.parametrize("granularity", ["minute", "30m", "hour"])
def test_cached_page_total_fast_path_skips_total_count_query_when_unchanged(
    tmp_path: Path, granularity: str
) -> None:
    db_path = tmp_path / f"fast_path_{granularity}.db"
    day = "2026-12-20"
    with closing(Database(db_path)) as db:
        _seed_three_hours(db, day, hours=(8, 9, 10))
        q = AnalyticsService(db, UID)
        p1 = q.get_activity_samples(day, day, granularity=granularity, limit=1)
        assert p1["total_available"] == 3

        traced_sql: list[str] = []
        with db._get_connection() as conn:
            conn.set_trace_callback(traced_sql.append)
        try:
            p2 = q.get_activity_samples(day, day, granularity=granularity, limit=1, cursor=p1["next_cursor"])
        finally:
            with db._get_connection() as conn:
                conn.set_trace_callback(None)

        assert p2["count"] == 1
        assert p2["total_available"] == 3
        assert p2["has_more"] is True
        # No total-count query (`SELECT COUNT(*) FROM ...`) may execute on an unchanged continuation page.
        assert not any(sql.lstrip().upper().startswith("SELECT COUNT(*)") for sql in traced_sql), traced_sql


def test_cached_page_total_consistent_under_pinned_cache_version(tmp_path: Path) -> None:
    db_path = tmp_path / "pinned_race.db"
    day = "2026-12-20"
    with closing(Database(db_path)) as db:
        _seed_three_hours(db, day, hours=(8, 9))
        q = AnalyticsService(db, UID)
        with q._pin_cache_version():
            p1 = q.get_activity_samples(day, day, granularity="minute", limit=1)
            assert p1["total_available"] == 2
            with closing(sqlite3.connect(db_path)) as ext:
                ext.execute(
                    "INSERT INTO activity_samples "
                    "(id, user_id, provider, source_type, date, timestamp, bucket_start, sid, steps, distance_m, active_kcal, calories_source) "
                    "VALUES ('pinned_extra', ?, 'mi_fitness', 'cloud_session', ?, '2026-12-20T10:00:00+08:00', '2026-12-20T10:00:00+08:00', 'band.1', 300, 210, 12, 'steps')",
                    (UID, day),
                )
                ext.commit()
            p2 = q.get_activity_samples(day, day, granularity="minute", limit=10, cursor=p1["next_cursor"])
            assert p2["count"] == 2
            assert p2["total_available"] == 3
