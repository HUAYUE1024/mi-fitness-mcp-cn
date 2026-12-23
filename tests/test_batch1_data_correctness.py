"""Regression tests for Batch 1: sleep dedup/validation, DB version/table guards, and diagnostics."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing

import pytest

from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import _discover_offline_user_id, diagnose_data_type
from mi_fitness_mcp.services.query_service import main_sleep_by_day
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days, summarize_sleep_days
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database, DatabaseNotReadyError
from mi_fitness_mcp.storage.sleep import select_main_sleep, usable_sleep_stages

UID = "u_batch1"


def _row(
    sid: str,
    start_at: str,
    end_at: str,
    *,
    asleep=480,
    awake=0,
    duration=None,
    is_nap=False,
    score=None,
    stages=None,
) -> dict:
    return {
        "sleep_id": sid,
        "start_at": start_at,
        "end_at": end_at,
        "time_asleep_minutes": asleep,
        "time_awake_minutes": awake,
        "duration_minutes": asleep + awake if duration is None and isinstance(asleep, int) and isinstance(awake, int) else duration,
        "is_nap": is_nap,
        "sleep_score": score,
        "stages": stages or [],
    }


# ------------------------------------------------------------------ Item 1: mixed naive + aware


def test_mixed_naive_and_aware_same_wall_clock_do_not_double_count():
    naive = _row("legacy_1", "2026-12-19T23:00:00", "2026-12-20T07:00:00", asleep=480, awake=0)
    aware = _row("cloud_1", "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00", asleep=480, awake=0)

    days = aggregate_sleep_days([naive, aware])
    assert len(days) == 1
    d = days[0]
    assert d["total_sleep_minutes"] == 480
    assert d["overlap_excluded"] == 1
    assert d["mixed_timezone_detected"] is True
    assert d["overlap_uncertain"] is True
    assert "无时区" in (d["overlap_note"] or "")
    # Order independent and keeps the aware session over the naive one.
    assert aggregate_sleep_days([aware, naive]) == days
    kept = [s for s in d["sessions"] if not s["excluded_as_duplicate"]]
    assert len(kept) == 1 and kept[0]["sleep_id"] == "cloud_1"
    # select_main_sleep also reconciles mixed naive/aware without double-returning.
    selected = select_main_sleep([naive, aware])
    assert [s["sleep_id"] for s in selected] == ["cloud_1"]


def test_mixed_naive_utc_exact_match_and_same_sleep_id_reconcile():
    naive_utc = _row("dup_utc", "2026-12-19T15:00:00", "2026-12-19T23:00:00", asleep=480, awake=0)
    aware_cst = _row("dup_cst", "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00", asleep=480, awake=0)
    days = aggregate_sleep_days([naive_utc, aware_cst])
    assert sum(d["total_sleep_minutes"] for d in days if d["has_sleep"]) == 480
    assert sum(d["overlap_excluded"] for d in days) == 1
    assert any(d["mixed_timezone_detected"] for d in days)

    # Same sleep_id reconciles even if offsets shifted display wall clocks.
    same_id_naive = _row("same_id", "2026-12-19T15:00:00", "2026-12-19T23:00:00", asleep=480, awake=0)
    same_id_aware = _row("same_id", "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00", asleep=480, awake=0)
    days_id = aggregate_sleep_days([same_id_naive, same_id_aware])
    assert sum(d["total_sleep_minutes"] for d in days_id if d["has_sleep"]) == 480


# ------------------------------------------------------------------ Item 2: window invariance & no 0-min excluded day


def test_sleep_aggregation_window_invariance_and_no_zero_excluded_day(tmp_path):
    db_path = tmp_path / "win.db"
    with closing(Database(db_path)) as db:
        with db._write_connection() as conn:
            conn.executemany(
                """INSERT INTO sleep_sessions (
                    user_id, id, provider, source_type, timezone, collected_at,
                    sleep_id, start_at, end_at, duration_minutes, time_asleep_minutes,
                    time_awake_minutes, sleep_score, is_nap, stages
                ) VALUES (?, ?, 'mi_fitness', 'cloud_session', 'UTC', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        UID, "s_cst", "2026-12-21T07:00:00+08:00", "s_cst",
                        "2026-12-20T23:00:00+08:00", "2026-12-21T07:00:00+08:00",
                        480, 480, 0, 88, 0, '[{"stage":"deep","minutes":120},{"stage":"light","minutes":360}]',
                    ),
                    # Same instant shifted into -12:00 wakes on 2026-12-20 (or two days apart vs +14:00)!
                    (
                        UID, "s_west", "2026-12-20T11:00:00-12:00", "s_west",
                        "2026-12-20T03:00:00-12:00", "2026-12-20T11:00:00-12:00",
                        480, 480, 0, 80, 0, "[]",
                    ),
                ],
            )
            conn.commit()
        svc = AnalyticsService(db, UID)
        with reporting_time("UTC"):
            combined = svc.get_sleep_summary("2026-12-20", "2026-12-21", include_daily=True)
            only_20 = svc.get_sleep_summary("2026-12-20", "2026-12-20", include_daily=True)
            only_21 = svc.get_sleep_summary("2026-12-21", "2026-12-21", include_daily=True)
            series_20 = svc.get_metric_series("sleep_minutes", "2026-12-20", "2026-12-20")
            series_both = svc.get_metric_series("sleep_minutes", "2026-12-20", "2026-12-21")

    assert combined["daily_total"] == [{"date": "2026-12-21", "value": 480}]
    assert only_20["daily_total"] == []
    assert only_20["daily_breakdown"][0]["has_sleep"] is False
    assert only_20["daily_breakdown"][0]["total_sleep_minutes"] is None
    assert only_21["daily_total"] == [{"date": "2026-12-21", "value": 480}]
    assert series_20 == []
    assert series_both == [{"date": "2026-12-21", "value": 480}]


# ------------------------------------------------------------------ Items 5, 6, 7: invalid rows, numeric crashes, conservation


def test_invalid_and_corrupt_sleep_records_are_isolated_without_crashing():
    rows = [
        _row("valid", "2026-12-20T00:00:00+08:00", "2026-12-20T06:00:00+08:00", asleep=360, awake=0),
        _row("reversed", "2026-12-20T08:00:00+08:00", "2026-12-20T07:00:00+08:00", asleep=60, awake=0),
        _row("bad_dt", "not-a-date", "2026-12-20T09:00:00+08:00", asleep=30, awake=0),
        _row("mixed_ep", "2026-12-20T10:00:00", "2026-12-20T11:00:00+08:00", asleep=60, awake=0),
        _row("too_long", "2026-12-19T00:00:00+08:00", "2026-12-20T02:00:00+08:00", asleep=1560, awake=0),
        _row("exceeds_span", "2026-12-20T12:00:00+08:00", "2026-12-20T13:00:00+08:00", asleep=120, awake=0),
        _row("text_asleep", "2026-12-20T14:00:00+08:00", "2026-12-20T15:00:00+08:00", asleep="bad", awake=0, duration=60),
        _row("nan_asleep", "2026-12-20T15:00:00+08:00", "2026-12-20T16:00:00+08:00", asleep=math.nan, awake=0, duration=60),
        _row("null_asleep", "2026-12-20T16:00:00+08:00", "2026-12-20T17:00:00+08:00", asleep=None, awake=None, duration=None),
        _row("bool_asleep", "2026-12-20T17:00:00+08:00", "2026-12-20T18:00:00+08:00", asleep=True, awake=0, duration=60),
        _row("conserv_bad", "2026-12-20T18:00:00+08:00", "2026-12-20T19:00:00+08:00", asleep=50, awake=30, duration=60),
    ]
    # None of these helpers may raise TypeError/ValueError.
    assert [s["sleep_id"] for s in select_main_sleep(rows)] == ["valid"]
    assert main_sleep_by_day(rows)["2026-12-20"] >= 0
    assert usable_sleep_stages('[{"stage":"light","minutes":30}]', "bad") is None  # type: ignore[arg-type]

    summary = summarize_sleep_days(rows, start_date="2026-12-20", end_date="2026-12-20", include_daily=True)
    assert summary["total_sleep_minutes_sum"] == 360
    assert summary["invalid_session_count"] == 10
    assert summary["invalid_reason_counts"]["end_before_or_equal_start"] == 1
    assert summary["invalid_reason_counts"]["invalid_datetime"] == 1
    assert summary["invalid_reason_counts"]["mixed_timezone_endpoints"] == 1
    assert summary["invalid_reason_counts"]["excessive_duration"] == 1
    assert summary["invalid_reason_counts"]["asleep_exceeds_span"] == 1
    assert summary["invalid_reason_counts"]["invalid_numeric_field"] == 4
    assert summary["invalid_reason_counts"]["conservation_violation"] == 1


def test_conservation_mismatch_flags_uncertainty():
    # Duration (60) != asleep (45) + awake (5) while both fit inside the 60-min span.
    row = _row("mismatch", "2026-12-20T01:00:00+08:00", "2026-12-20T02:00:00+08:00", asleep=45, awake=5, duration=60)
    day, = aggregate_sleep_days([row])
    assert day["conservation_warning_count"] == 1
    assert day["overlap_uncertain"] is True
    assert day["overlap_note"] is not None


# ------------------------------------------------------------------ Item 8: staged vs unstaged conflict


def test_unstaged_overlapping_staged_with_conflicting_asleep_marks_uncertain():
    staged = _row(
        "staged", "2026-12-20T22:00:00+08:00", "2026-12-20T23:00:00+08:00",
        asleep=40, awake=20, duration=60,
        stages=[{"stage": "light", "minutes": 40}, {"stage": "awake", "minutes": 20}],
    )
    unstaged = _row(
        "unstaged", "2026-12-20T22:00:00+08:00", "2026-12-20T23:00:00+08:00",
        asleep=59, awake=1, duration=60, is_nap=True, stages=[],
    )
    day, = aggregate_sleep_days([staged, unstaged])
    assert day["total_sleep_minutes"] == 40
    assert day["overlap_excluded"] == 1
    assert day["overlap_uncertain"] is True
    assert "未分期" in (day["overlap_note"] or "")


def test_unstaged_overlapping_staged_with_matching_asleep_stays_certain():
    staged = _row(
        "staged", "2026-12-20T22:00:00+08:00", "2026-12-20T23:00:00+08:00",
        asleep=40, awake=20, duration=60,
        stages=[{"stage": "light", "minutes": 40}, {"stage": "awake", "minutes": 20}],
    )
    unstaged = _row(
        "unstaged", "2026-12-20T22:00:00+08:00", "2026-12-20T23:00:00+08:00",
        asleep=40, awake=20, duration=60, is_nap=True, stages=[],
    )
    day, = aggregate_sleep_days([staged, unstaged])
    assert day["total_sleep_minutes"] == 40
    assert day["overlap_uncertain"] is False


# ------------------------------------------------------------------ Item 23: sub-minute boundary rounding


def test_sub_minute_overlap_boundaries_do_not_inflate_duration():
    # Two sessions spanning 1m50s total (110s -> 1 minute floored, never inflated to 2m).
    a = _row("a", "2026-12-20T01:00:00+08:00", "2026-12-20T01:01:20+08:00", asleep=1, awake=0, duration=1)
    b = _row("b", "2026-12-20T01:00:40+08:00", "2026-12-20T01:01:50+08:00", asleep=1, awake=0, duration=1, is_nap=True)
    day, = aggregate_sleep_days([a, b])
    assert day["total_duration_minutes"] == 1
    assert day["total_sleep_minutes"] == 1


# ------------------------------------------------------------------ Item 9 & 21: cache_token + v11 missing tables


def test_cache_token_checks_schema_version_on_first_call(tmp_path):
    db_path = tmp_path / "ext_upgrade.db"
    with closing(Database(db_path)) as db:
        with closing(sqlite3.connect(db_path)) as ext:
            ext.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            ext.commit()
        with pytest.raises(ValueError, match="高于当前支持"):
            db.cache_token()

    ro_path = tmp_path / "ro_upgrade.db"
    with closing(Database(ro_path)):
        pass
    with closing(Database(ro_path, read_only=True)) as ro:
        with closing(sqlite3.connect(ro_path)) as ext:
            ext.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            ext.commit()
        with pytest.raises(DatabaseNotReadyError):
            ro.cache_token()


def test_v11_init_rejects_missing_required_tables(tmp_path):
    db_path = tmp_path / "missing_tbl.db"
    with closing(Database(db_path)):
        pass
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE sync_failures")
        conn.commit()
    with pytest.raises(sqlite3.DatabaseError, match="sync_failures"):
        Database(db_path)


# ------------------------------------------------------------------ Items 10, 13, 22, 24: diagnostics


@pytest.mark.asyncio
async def test_diagnostics_classifies_incompatible_corrupted_missing_tables_and_invalid_region(tmp_path):
    # v10
    v10 = tmp_path / "v10.db"
    with closing(sqlite3.connect(v10)) as conn:
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
    res_v10 = await diagnose_data_type(data_type="sleep", db_path=v10)
    assert res_v10["diagnosis"] == "schema_incompatible"
    assert res_v10["local"]["schema_version"] == 10

    # v12
    v12 = tmp_path / "v12.db"
    with closing(sqlite3.connect(v12)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
    res_v12 = await diagnose_data_type(data_type="sleep", db_path=v12)
    assert res_v12["diagnosis"] == "schema_incompatible"
    assert res_v12["local"]["schema_version"] == SCHEMA_VERSION + 1

    # Corrupted file
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is definitely not a sqlite database file")
    res_bad = await diagnose_data_type(data_type="sleep", db_path=bad)
    assert res_bad["diagnosis"] == "database_corrupted"

    # v11 missing table
    miss = tmp_path / "miss.db"
    with closing(Database(miss)):
        pass
    with closing(sqlite3.connect(miss)) as conn:
        conn.execute("DROP TABLE sync_failures")
        conn.commit()
    res_miss = await diagnose_data_type(data_type="sleep", db_path=miss)
    assert res_miss["diagnosis"] == "missing_tables"
    assert "sync_failures" in res_miss["local"]["missing_tables"]

    # Invalid region format
    with pytest.raises(ValueError, match="region"):
        await diagnose_data_type(data_type="sleep", region="cn\nFAKE_LOG")


@pytest.mark.asyncio
async def test_diagnostics_unknown_cloud_exception_is_cloud_error_not_upstream_empty(tmp_path, monkeypatch):
    db_path = tmp_path / "ok.db"
    adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="pt_synth", region="cn")
    adapter._connected = True
    adapter._client = object()

    async def boom(_key, _start, _end, region=None):
        raise RuntimeError("upstream gateway exploded")

    monkeypatch.setattr(adapter, "_fetch_key", boom)
    with closing(Database(db_path)) as db:
        res = await diagnose_data_type(
            data_type="sleep",
            start_date="2026-12-20",
            end_date="2026-12-20",
            db=db,
            user_id=UID,
            adapter=adapter,
        )
    assert res["diagnosis"] == "cloud_error"
    assert res["cloud"]["error_code"] == "RuntimeError"


def test_discover_offline_user_id_scans_sync_failures_and_api_keys(tmp_path):
    p1 = tmp_path / "multi_fail.db"
    with closing(Database(p1)) as db:
        db.record_sync_failure("u_a", "sleep", "2026-12-20", "2026-12-20", "err")
        db.record_sync_failure("u_b", "sleep", "2026-12-20", "2026-12-20", "err")
        uid, ambig = _discover_offline_user_id(db)
    assert uid is None and ambig is True

    p2 = tmp_path / "multi_keys.db"
    with closing(Database(p2)) as db:
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked) "
                "VALUES ('k1:sha256:aaa', 'a', 'u_a', '', 'cn', '2026-12-20', 0)"
            )
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked) "
                "VALUES ('k2:sha256:bbb', 'b', 'u_b', '', 'cn', '2026-12-20', 0)"
            )
            conn.commit()
        uid, ambig = _discover_offline_user_id(db)
    assert uid is None and ambig is True


# ------------------------------------------------------------------ Item 30: realistic legacy DB regression


@pytest.mark.asyncio
async def test_legacy_db_mixed_tz_multisource_and_corrupt_fields_end_to_end(tmp_path):
    db_path = tmp_path / "legacy_mix.db"
    with closing(Database(db_path)) as db:
        with db._write_connection() as conn:
            conn.executemany(
                """INSERT INTO sleep_sessions (
                    user_id, id, provider, source_type, timezone, collected_at,
                    sleep_id, start_at, end_at, duration_minutes, time_asleep_minutes,
                    time_awake_minutes, sleep_score, is_nap, stages
                ) VALUES (?, ?, 'mi_fitness', 'cloud_session', 'Asia/Shanghai', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        UID, "leg_naive", "2026-12-20T07:00:00", "leg_naive",
                        "2026-12-19T23:00:00", "2026-12-20T07:00:00",
                        480, 480, 0, 82, 0, "[]",
                    ),
                    (
                        UID, "new_aware", "2026-12-20T07:00:00+08:00", "new_aware",
                        "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00",
                        480, 450, 30, 86, 0, '[{"stage":"deep","minutes":90},{"stage":"light","minutes":270},{"stage":"rem","minutes":90},{"stage":"awake","minutes":30}]',
                    ),
                    (
                        UID, "corrupt_row", "2026-12-20T12:00:00+08:00", "corrupt_row",
                        "2026-12-20T11:00:00+08:00", "2026-12-20T12:00:00+08:00",
                        60, "corrupt_text", "corrupt_awake", None, None, "[]",
                    ),
                ],
            )
            conn.commit()
        with reporting_time("Asia/Shanghai"):
            ov = AnalyticsService(db, UID).get_overview("2026-12-20")
            diag = await diagnose_data_type(
                data_type="sleep", start_date="2026-12-20", end_date="2026-12-20", db=db, user_id=UID
            )
    sd = ov["sleep_summary"]
    assert sd["total_sleep_minutes"] == 450
    assert sd["mixed_timezone_detected"] is True
    assert sd["invalid_session_count"] == 1
    assert diag["local"]["readable"] is True
    assert diag["local"]["invalid_session_count"] == 1
    assert diag["local"]["mixed_timezone_days"] == 1


def _write_legacy_sleep(db, *, duration, asleep=420, awake=60, stages="[]"):
    with db._write_connection() as conn:
        conn.execute(
            """INSERT INTO sleep_sessions (
                user_id, id, provider, source_type, timezone, collected_at, sleep_id,
                start_at, end_at, duration_minutes, time_asleep_minutes, time_awake_minutes, is_nap, stages
            ) VALUES (?, 'legacy', 'mi_fitness', 'cloud_session', 'UTC', '2024-03-01T08:00:00Z', 'legacy',
                      '2024-03-01T00:00:00Z', '2024-03-01T08:00:00Z', ?, ?, ?, 0, ?)""",
            (UID, duration, asleep, awake, stages),
        )


def test_legacy_sleep_conserves_minutes_across_aggregates_without_rewriting_sqlite(tmp_path):
    date = "2024-03-01"
    with closing(Database(tmp_path / "conserve.db")) as db:
        _write_legacy_sleep(db, duration=360)
        svc = AnalyticsService(db, UID)
        day = svc.get_overview(date)["sleep_summary"]
        assert (day["total_sleep_minutes"], day["total_awake_minutes"], day["total_duration_minutes"]) == (300, 60, 360)
        assert day["overlap_uncertain"] and day["conservation_warning_count"] == 1
        assert day["main_sleep_total_minutes"] == 300
        summary = svc.get_sleep_summary(date, date, include_daily=True)
        assert summary["avg_asleep_minutes"] == summary["avg_total_sleep_minutes"] == 300
        assert summary["avg_duration_minutes"] == 360
        raw, = svc.get_sleep_sessions(date, date)
        assert (raw["time_asleep_minutes"], raw["time_awake_minutes"], raw["duration_minutes"]) == (420, 60, 360)


def test_zero_accounted_span_is_unknown_but_measured_awake_only_is_valid():
    empty = _row("missing", "2024-03-01T01:00", "2024-03-01T02:00", asleep=0)
    awake = _row("awake", "2024-03-02T01:00", "2024-03-02T02:00", asleep=0, awake=60)
    missing, measured = aggregate_sleep_days([empty, awake])
    assert not missing["has_sleep"] and missing["total_sleep_minutes"] is None
    assert missing["invalid_reason_counts"] == {"conservation_violation": 1}
    assert measured["has_sleep"] and measured["total_sleep_minutes"] == 0
    assert measured["total_awake_minutes"] == measured["total_duration_minutes"] == 60


def test_single_stage_mismatch_excluded_from_both_distributions(tmp_path):
    date = "2024-03-01"
    with closing(Database(tmp_path / "stage.db")) as db:
        _write_legacy_sleep(db, duration=480, stages='[{"stage":"light","minutes":480}]')
        svc = AnalyticsService(db, UID)
        summary = svc.get_sleep_summary(date, date, include_daily=True, include_timeline=True)
        day, = summary["daily_breakdown"]
        assert day["overlap_uncertain"] and "分期" in day["overlap_note"]
        assert (day["total_sleep_minutes"], day["total_awake_minutes"]) == (420, 60)
        assert day["stage_minutes"] == {} and not day["sessions"][0]["has_stages"]
        assert summary["stage_coverage_ratio"] == 0 and summary["stage_nights"] == 0
        assert summary["stage_share_pct"] == summary["total_stage_share_pct"] == {}
        assert not svc.get_overview(date)["sleep_last_night"].get("stages")
        assert svc.get_sleep_sessions(date, date)[0]["stages"] == [{"stage": "light", "minutes": 480}]


def test_contradictory_duplicate_cannot_hide_behind_a_consistent_stage_timeline():
    row = _row("bad", "2024-03-01T00:00", "2024-03-01T08:00", asleep=420, awake=60,
               stages=[{"stage": "rem", "minutes": 480}])
    good = {**row, "sleep_id": "good", "stages": [
        {"stage": "light", "minutes": 420}, {"stage": "awake", "minutes": 60},
    ]}
    day, = aggregate_sleep_days([row, good])
    assert day["overlap_uncertain"] and "分期" in day["overlap_note"]
    assert day["stage_minutes"] == {"light": 420, "awake": 60}
    assert day["total_sleep_minutes"] == 420 and day["stage_coverage_ratio"] == 1
    assert day["sessions"][0]["stage_mismatch"] and day["sessions"][0]["excluded_as_duplicate"]


def test_partial_main_overlap_uses_contributions_not_legacy_mean_inputs():
    sessions = [
        _row("first", "2024-03-01T01:00:00", "2024-03-01T02:00:00", asleep=60),
        _row("second", "2024-03-01T01:43:00", "2024-03-01T02:43:00", asleep=60),
    ]
    day, = aggregate_sleep_days(sessions)
    assert day["main_sleep_minutes"] == day["main_sleep_mean_minutes"] == 60
    assert day["main_sleep_total_minutes"] == day["total_sleep_minutes"] == 103
    assert sum(s["contributed_asleep_minutes"] for s in day["sessions"]) == 103


@pytest.mark.asyncio
async def test_doctor_invalid_records_take_priority_over_no_main_sleep(tmp_path):
    with closing(Database(tmp_path / "invalid.db")) as db:
        _write_legacy_sleep(db, duration=480, asleep="not-a-minute")
        result = await diagnose_data_type(
            data_type="sleep", start_date="2024-03-01", end_date="2024-03-01", db=db, user_id=UID
        )
    local = result["local"]
    assert result["diagnosis"] == local["sleep_stat_status"] == "invalid_records"
    assert not local["stored_but_filtered"] and not local["filtered_reasons"]
    assert local["invalid_reason_counts"] == {"invalid_numeric_field": 1}
    assert "not-a-minute" not in str(result)


def test_mixed_timezone_candidate_search_skips_distant_days_even_for_reused_ids(monkeypatch):
    from datetime import datetime, timedelta

    from mi_fitness_mcp.storage import sleep as storage_sleep

    calls = 0
    match = storage_sleep._intervals_match_mixed

    def counted(*args):
        nonlocal calls
        calls += 1
        return match(*args)

    monkeypatch.setattr(storage_sleep, "_intervals_match_mixed", counted)
    rows = []
    for i in range(100):
        start = datetime(2024, 1, 1) + timedelta(days=i)
        end = start + timedelta(hours=8)
        for suffix in ("", "+08:00"):
            rows.append(_row("0", start.isoformat() + suffix, end.isoformat() + suffix))
    days = aggregate_sleep_days(rows[::-1])
    assert len(days) == 100 and all(d["total_sleep_minutes"] == 480 for d in days)
    assert calls < 10 * len(rows)  # Bound candidate comparisons, not machine-dependent elapsed time.
