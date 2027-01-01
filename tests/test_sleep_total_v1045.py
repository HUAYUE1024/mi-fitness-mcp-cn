"""Regression tests for v1.0.4.5 unified all-day sleep aggregation, classification, dedup, and cross-surface consistency."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import config as config_mod
from mi_fitness_mcp import main as cli_module
from mi_fitness_mcp import server
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.models import SleepSession, SleepStage
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days, summarize_sleep_days
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database

CST = timezone(timedelta(hours=8))
PST = timezone(timedelta(hours=-8))
UID = "u_v1045"


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def _sess(
    sid: str,
    start_iso: str,
    end_iso: str,
    *,
    asleep: int | None = None,
    awake: int = 0,
    is_nap: bool | None = False,
    score: int | None = None,
    stages: list[tuple[str, int]] | None = None,
    device_id: str | None = "band9pro",
    tz_name: str = "Asia/Shanghai",
) -> SleepSession:
    start_at = datetime.fromisoformat(start_iso)
    end_at = datetime.fromisoformat(end_iso)
    span = int((end_at - start_at).total_seconds() // 60)
    asleep_min = span - awake if asleep is None else asleep
    return SleepSession(
        id=f"s_{sid}",
        sleep_id=sid,
        user_id=UID,
        provider="mi_fitness",
        source_type="cloud_session",
        device_id=device_id,
        timezone=tz_name,
        collected_at=end_at,
        start_at=start_at,
        end_at=end_at,
        duration_minutes=asleep_min + awake,
        time_asleep_minutes=asleep_min,
        time_awake_minutes=awake,
        sleep_score=score,
        is_nap=is_nap,
        stages=[SleepStage(stage=st, minutes=m) for st, m in (stages or [])],
    )


def _cloud_item(
    bed_iso: str,
    wake_iso: str,
    *,
    extra: dict | None = None,
    sid: str = "band9pro",
    zone_offset: int = 28800,
    zone_name: str = "Asia/Shanghai",
) -> dict:
    bed = _ts(bed_iso)
    wake = _ts(wake_iso)
    payload: dict = {"bedtime": bed, "wake_up_time": wake, "duration": (wake - bed) // 60}
    if extra:
        payload.update(extra)
    return {
        "key": "sleep",
        "sid": sid,
        "time": wake,
        "zone_offset": zone_offset,
        "zone_name": zone_name,
        "value": json.dumps(payload),
    }


def _make_adapter(monkeypatch, rows: list[dict]) -> MiFitnessCloudAdapter:
    adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="pt_v1045_synthetic", region="cn")
    adapter._connected = True
    adapter._client = object()

    async def fake_fetch(key, _start, _end, region=None):
        return rows if key == "sleep" else []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    return adapter


# ------------------------------------------------------------------ 1. Main + independent short sleep = 269 min


def test_main_sleep_plus_short_sleep_sums_all_day_net_without_polluting_main(tmp_path):
    with closing(Database(tmp_path / "case1.db")) as db:
        db.upsert(
            "sleep",
            [
                _sess("main_1", "2026-12-20T01:00:00+08:00", "2026-12-20T05:00:00+08:00", is_nap=False, score=76),
                _sess("short_1", "2026-12-20T13:00:00+08:00", "2026-12-20T13:29:00+08:00", is_nap=True),
            ],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            ov = svc.get_overview("2026-12-20")
            ss = svc.get_sleep_summary("2026-12-20", "2026-12-20", include_daily=True)
            total_series = svc.get_metric_series("total_sleep_minutes", "2026-12-20", "2026-12-20")
            main_series = svc.get_metric_series("sleep_minutes", "2026-12-20", "2026-12-20")
            nap_series = svc.get_metric_series("nap_sleep_minutes", "2026-12-20", "2026-12-20")

        # Legacy main-sleep semantics stay strictly preserved.
        assert ov["sleep_last_night"]["time_asleep_minutes"] == 240
        assert ss["avg_asleep_minutes"] == 240
        assert ss["nights"] == 1
        assert main_series == [{"date": "2026-12-20", "value": 240}]

        # Unified all-day metrics include both segments (240 + 29 = 269).
        sd = ov["sleep_summary"]
        assert sd["has_sleep"] is True
        assert sd["total_sleep_minutes"] == 269
        assert sd["main_sleep_minutes"] == 240
        assert sd["nap_sleep_minutes"] == 29
        assert sd["nap_count"] == 1
        assert sd["unknown_sleep_minutes"] == 0
        assert sd["unknown_count"] == 0
        assert sd["overlap_uncertain"] is False

        assert ss["total_sleep_days"] == 1
        assert ss["avg_total_sleep_minutes"] == 269
        assert ss["total_sleep_minutes_sum"] == 269
        assert ss["nap_count"] == 1
        assert ss["total_nap_sleep_minutes"] == 29
        assert ss["daily_total"] == [{"date": "2026-12-20", "value": 269}]
        assert total_series == [{"date": "2026-12-20", "value": 269}]
        assert nap_series == [{"date": "2026-12-20", "value": 29}]


# ------------------------------------------------------------------ 2. Only two short/unknown sleeps = 245 min, main is None


@pytest.mark.parametrize("kind", [True, None])
def test_two_independent_short_sleeps_show_245_total_with_empty_main(tmp_path, kind):
    with closing(Database(tmp_path / f"case2_{kind}.db")) as db:
        db.upsert(
            "sleep",
            [
                _sess("seg1", "2026-12-22T05:00:00+08:00", "2026-12-22T07:00:00+08:00", is_nap=kind),
                _sess("seg2", "2026-12-22T07:30:00+08:00", "2026-12-22T09:35:00+08:00", is_nap=kind),
            ],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            ov = svc.get_overview("2026-12-22")
            ss = svc.get_sleep_summary("2026-12-22", "2026-12-22", include_daily=True)
            total_series = svc.get_metric_series("total_sleep_minutes", "2026-12-22", "2026-12-22")

        assert ov["sleep_last_night"] is None
        sd = ov["sleep_summary"]
        assert sd["has_sleep"] is True
        assert sd["total_sleep_minutes"] == 245
        assert sd["main_sleep_minutes"] is None
        assert sd["main_sleep_present"] is False
        if kind is True:
            assert sd["nap_sleep_minutes"] == 245 and sd["nap_count"] == 2
            assert sd["unknown_sleep_minutes"] == 0 and sd["unknown_count"] == 0
        else:
            assert sd["unknown_sleep_minutes"] == 245 and sd["unknown_count"] == 2
            assert sd["nap_sleep_minutes"] == 0 and sd["nap_count"] == 0
            assert sd["classification_status"] == "unknown_only"

        assert ss["nights"] == 0
        assert ss["avg_asleep_minutes"] is None
        assert ss["total_sleep_days"] == 1
        assert ss["avg_total_sleep_minutes"] == 245
        assert ss["daily"] == []
        assert ss["daily_total"] == [{"date": "2026-12-22", "value": 245}]
        assert total_series == [{"date": "2026-12-22", "value": 245}]


# ------------------------------------------------------------------ 3. Multi-device duplicates counted once


def test_multi_device_duplicate_sleep_counts_once_and_keeps_better_quality(tmp_path):
    with closing(Database(tmp_path / "case3.db")) as db:
        db.upsert(
            "sleep",
            [
                _sess(
                    "watch_full", "2026-12-19T23:30:00+08:00", "2026-12-20T06:30:00+08:00",
                    is_nap=False, score=84, device_id="watch_s4",
                    stages=[("deep", 90), ("light", 240), ("rem", 90)],
                ),
                # Slightly shifted second device duplicate covering the exact same night without stages.
                _sess(
                    "band_coarse", "2026-12-19T23:35:00+08:00", "2026-12-20T06:25:00+08:00",
                    is_nap=False, score=75, device_id="band9pro",
                ),
                # Short duplicate inside the main sleep from another device must also be excluded.
                _sess(
                    "dup_short", "2026-12-20T01:00:00+08:00", "2026-12-20T01:30:00+08:00",
                    is_nap=True, device_id="band9pro",
                ),
            ],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            sd = svc.get_overview("2026-12-20")["sleep_summary"]
            ss = svc.get_sleep_summary("2026-12-20", "2026-12-20", include_daily=True)

        assert sd["total_sleep_minutes"] == 420
        assert sd["main_sleep_minutes"] == 420
        assert sd["nap_sleep_minutes"] == 0
        assert sd["overlap_excluded"] == 2
        assert sd["kept_session_count"] == 1
        assert sd["stage_coverage_ratio"] == 1.0
        assert ss["total_overlap_excluded"] == 2
        assert ss["avg_total_sleep_minutes"] == 420


# ------------------------------------------------------------------ 4. Partial overlap (with stages vs without stages)


def _segments():
    return [
        _sess("a", "2024-03-01T01:00:00+08:00", "2024-03-01T03:00:00+08:00",
              awake=30, stages=[("light", 60), ("awake", 30), ("deep", 30)]).model_dump(mode="json"),
        _sess("b", "2024-03-01T02:00:00+08:00", "2024-03-01T04:00:00+08:00",
              awake=30, is_nap=True, stages=[("light", 30), ("awake", 30), ("rem", 60)]).model_dump(mode="json"),
    ]


def test_conflicting_wake_intervals_conserve_time_and_do_not_invent_stages():
    sessions = _segments()
    day, = aggregate_sleep_days(sessions, include_stages=True)
    assert day["total_sleep_minutes"] == 180  # device-reported asleep union, not stage consensus
    assert day["total_awake_minutes"] == 0
    assert day["total_duration_minutes"] == 180
    assert day["overlap_uncertain"] and day["stage_conflict_minutes"] == 60
    assert day["stage_minutes"] == {"light": 60, "rem": 60}
    assert day["stage_coverage_ratio"] == 0.667
    for row in day["sessions"]:
        assert row["contributed_duration_minutes"] == row["contributed_asleep_minutes"] + row["contributed_awake_minutes"]
    assert day["sessions"][0]["stages"] == sessions[0]["stages"]  # raw timeline is not rewritten
    assert aggregate_sleep_days(sessions[::-1], include_stages=True) == [day]
    summary = summarize_sleep_days(sessions, include_daily=True)
    assert summary["total_stage_share_pct"] == {"light": 50, "rem": 50}
    assert summary["stage_coverage_ratio"] == day["stage_coverage_ratio"]
    assert summary["daily_breakdown"][0]["stage_conflict_minutes"] == 60


@pytest.mark.parametrize("staged", [True, False])
def test_high_overlap_keeps_distinct_tail_and_counts_shared_minutes_once(staged):
    rows = [
        _sess(str(i), f"2024-03-01T01:{offset}:00+08:00", f"2024-03-01T03:{offset}:00+08:00",
              stages=[("light", 120)] if staged else []).model_dump(mode="json")
        for i, offset in enumerate(("00", "20"))
    ]
    day, = aggregate_sleep_days(rows)
    assert day["total_sleep_minutes"] == day["total_duration_minutes"] == 140
    assert day["total_awake_minutes"] == day["overlap_excluded"] == 0
    assert day["kept_session_count"] == 2
    assert day["stage_minutes"] == ({"light": 140} if staged else {})
    assert day["overlap_uncertain"] is not staged


def test_partial_unknown_overlap_is_an_estimate_not_a_guaranteed_minimum():
    a, b = _segments()
    b["stages"] = []
    day, = aggregate_sleep_days([a, b])
    assert day["total_sleep_minutes"] == 150
    assert day["total_awake_minutes"] == 30
    assert day["total_duration_minutes"] == 180
    assert day["stage_coverage_ratio"] == 0.667
    assert day["overlap_uncertain"] and "估计" in day["overlap_note"]
    assert day["stage_minutes"] == {"light": 60, "awake": 30, "deep": 30}


def test_fully_conflicting_stages_have_no_verified_stage_coverage():
    a, _ = _segments()
    b = {**a, "sleep_id": "other", "stages": [{"stage": "rem", "minutes": 120}],
         "time_awake_minutes": 0, "time_asleep_minutes": 120}
    day, = aggregate_sleep_days([a, b])
    assert day["total_sleep_minutes"] == day["total_duration_minutes"] == 120
    assert day["overlap_uncertain"] and day["stage_conflict_minutes"] == 120
    assert day["stage_minutes"] == {} and day["stage_coverage_ratio"] == 0
    assert day["stage_session_count"] == 0
    assert summarize_sleep_days([a, b])["total_stage_share_pct"] == {}


def test_duplicate_on_another_wake_date_does_not_create_a_zero_minute_day():
    a, _ = _segments()
    duplicate = {**a, "sleep_id": "pst", "stages": [],
                 "start_at": "2024-02-29T09:00:00-08:00", "end_at": "2024-02-29T11:00:00-08:00"}
    summary = summarize_sleep_days([a, duplicate], include_daily=True)
    assert summary["total_overlap_excluded"] == summary["total_sleep_days"] == 1
    assert summary["daily_total"] == [{"date": "2024-03-01", "value": 90}]
    assert summary["avg_total_sleep_minutes"] == 90
    assert summary["stage_coverage_ratio"] == 1


def test_partial_overlap_with_stages_uses_verified_asleep_interval_union(tmp_path):
    """Main 23:00-03:00 (240m) + short 02:00-04:00 (120m): overlapping hour has awake/asleep stages."""
    with closing(Database(tmp_path / "case4a.db")) as db:
        db.upsert(
            "sleep",
            [
                _sess(
                    "main_staged", "2026-12-19T23:00:00+08:00", "2026-12-20T03:00:00+08:00",
                    asleep=210, awake=30, is_nap=False,
                    # 23:00-02:00 light(180), 02:00-02:30 awake(30), 02:30-03:00 rem(30)
                    stages=[("light", 180), ("awake", 30), ("rem", 30)],
                ),
                _sess(
                    "short_staged", "2026-12-20T02:00:00+08:00", "2026-12-20T04:00:00+08:00",
                    asleep=90, awake=30, is_nap=True,
                    # 02:00-02:30 awake(30), 02:30-04:00 light(90)
                    stages=[("awake", 30), ("light", 90)],
                ),
            ],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            sd = svc.get_overview("2026-12-20")["sleep_summary"]

        # Union of verified asleep intervals: [23:00,02:00)=180 + [02:30,04:00)=90 -> 270 min!
        assert sd["total_sleep_minutes"] == 270
        assert sd["dedup_method"] == "stage_interval_union"
        # The devices agree on sleep vs awake but disagree on REM vs light for 30 minutes.
        assert sd["overlap_uncertain"] is True
        assert sd["stage_conflict_minutes"] == 30
        assert sd["stage_minutes"] == {"light": 240, "awake": 30}
        assert sd["total_sleep_minutes"] < 210 + 90


def test_partial_overlap_without_stages_applies_conservative_rule_and_marks_uncertainty(tmp_path):
    """Main 23:00-03:00 (240m, no stages) + short 02:30-03:29 (59m, no stages) -> conservative 269m + uncertain."""
    with closing(Database(tmp_path / "case4b.db")) as db:
        db.upsert(
            "sleep",
            [
                _sess("main_no_st", "2026-12-19T23:00:00+08:00", "2026-12-20T03:00:00+08:00", is_nap=False),
                _sess("short_no_st", "2026-12-20T02:30:00+08:00", "2026-12-20T03:29:00+08:00", is_nap=True),
            ],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            sd = svc.get_overview("2026-12-20")["sleep_summary"]
            ss = svc.get_sleep_summary("2026-12-20", "2026-12-20")

        # Never double-counts the 30-min overlap: 240 + (59 - 30) = 269
        assert sd["total_sleep_minutes"] == 269
        assert sd["overlap_uncertain"] is True
        assert sd["dedup_method"] == "conservative_non_overlapping_span"
        assert ss["overlap_uncertain_days"] == 1


# ------------------------------------------------------------------ 5. Missing stages never become 0 deep/light/rem


def test_missing_stages_keep_valid_total_sleep_and_do_not_invent_zero_stage_breakdown(tmp_path):
    with closing(Database(tmp_path / "case5.db")) as db:
        db.upsert(
            "sleep",
            [_sess("no_stages", "2026-12-22T05:00:00+08:00", "2026-12-22T09:35:00+08:00", awake=30, is_nap=None)],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            sd = svc.get_overview("2026-12-22")["sleep_summary"]
            ss = svc.get_sleep_summary("2026-12-22", "2026-12-22")

        assert sd["total_sleep_minutes"] == 245
        assert sd["total_awake_minutes"] == 30
        assert sd["stage_session_count"] == 0
        assert sd["stage_coverage_ratio"] == 0.0
        assert sd["stage_minutes"] == {}
        assert ss["stage_nights"] == 0
        assert ss["total_stage_days"] == 0
        assert ss["total_stage_share_pct"] == {}
        assert ss["stage_coverage_ratio"] == 0.0


# ------------------------------------------------------------------ 6. Cloud parser: no heuristic nap assertion + night shift / 5am / TZ


@pytest.mark.asyncio
async def test_cloud_parser_marks_ambiguous_short_sleep_unknown_instead_of_nap(monkeypatch):
    rows = [
        # Omitted is_nap + empty items + zeroed stage totals (<180m) -> MUST be unknown (None), NOT nap (True)!
        _cloud_item(
            "2026-12-22T05:00:00+08:00", "2026-12-22T07:00:00+08:00",
            extra={"sleep_deep_duration": 0, "sleep_light_duration": 0, "sleep_rem_duration": 0, "sleep_awake_duration": 0},
        ),
        _cloud_item(
            "2026-12-22T07:30:00+08:00", "2026-12-22T09:35:00+08:00",
            extra={"sleep_deep_duration": 0, "sleep_light_duration": 0, "sleep_rem_duration": 0, "sleep_awake_duration": 0},
        ),
        # Explicit is_nap=True stays True
        _cloud_item("2026-12-22T13:30:00+08:00", "2026-12-22T14:00:00+08:00", extra={"is_nap": True}),
        # Explicit is_nap=False stays False
        _cloud_item("2026-12-22T15:00:00+08:00", "2026-12-22T15:45:00+08:00", extra={"is_nap": False}),
    ]
    adapter = _make_adapter(monkeypatch, rows)
    parsed = [item async for item in adapter.iter_sleep_sessions("2026-12-22", "2026-12-22")]
    assert [p.is_nap for p in parsed] == [None, None, True, False]
    assert [p.time_asleep_minutes for p in parsed] == [120, 125, 30, 45]


def test_late_bedtime_night_shift_cross_midnight_and_cross_timezone(tmp_path):
    with closing(Database(tmp_path / "case6.db")) as db:
        db.upsert(
            "sleep",
            [
                # Night-shift daytime sleep waking on 2026-12-20 (+08:00)
                _sess("shift_am", "2026-12-20T05:00:00+08:00", "2026-12-20T11:00:00+08:00", awake=30, is_nap=False),
                # Cross-midnight sleep waking on 2026-12-21 (+08:00)
                _sess(
                    "overnight", "2026-12-20T23:30:00+08:00", "2026-12-21T06:30:00+08:00",
                    is_nap=False, stages=[("deep", 90), ("light", 240), ("rem", 90)],
                ),
                # Slightly shifted duplicate expressed in PST waking on 2026-12-20 local date (same night!).
                # Must be deduplicated at read time and MUST NOT count twice across wake dates!
                _sess(
                    "pst_dup", "2026-12-20T07:35:00-08:00", "2026-12-20T14:25:00-08:00",
                    is_nap=False, device_id="phone_pst", tz_name="America/Los_Angeles",
                ),
            ],
        )
        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            d20 = svc.get_overview("2026-12-20")["sleep_summary"]
            d21 = svc.get_overview("2026-12-21")["sleep_summary"]
            ss = svc.get_sleep_summary("2026-12-20", "2026-12-21", include_daily=True)

        # 2026-12-20 has night-shift sleep 330m (360-30). The PST duplicate loses to staged overnight on 2026-12-21!
        assert d20["total_sleep_minutes"] == 330
        assert d20["overlap_excluded"] == 1
        assert d21["total_sleep_minutes"] == 420
        assert ss["total_overlap_excluded"] == 1
        assert ss["total_sleep_minutes_sum"] == 750


# ------------------------------------------------------------------ 7. Empty vs upstream_empty vs unknown vs sync_failures


@pytest.mark.asyncio
async def test_diagnostics_distinguishes_empty_unknown_short_only_and_sync_failure(tmp_path, monkeypatch):
    # A) Truly empty DB + empty cloud
    empty_db = tmp_path / "empty.db"
    with closing(Database(empty_db)) as db:
        adapter = _make_adapter(monkeypatch, [])
        res_empty = await diagnose_data_type(
            data_type="sleep", start_date="2026-12-22", end_date="2026-12-22", db=db, user_id=UID, adapter=adapter
        )
    assert res_empty["diagnosis"] == "upstream_empty"
    assert res_empty["local"]["sleep_stat_status"] == "no_records"
    assert res_empty["local"]["overview_total_sleep_present"] is False

    # B) Unknown classification short-only sleep (245m, no main sleep)
    unk_db = tmp_path / "unk.db"
    with closing(Database(unk_db)) as db:
        db.upsert(
            "sleep",
            [
                _sess("u1", "2026-12-22T05:00:00+08:00", "2026-12-22T07:00:00+08:00", is_nap=None),
                _sess("u2", "2026-12-22T07:30:00+08:00", "2026-12-22T09:35:00+08:00", is_nap=None),
            ],
        )
        with reporting_time("Asia/Shanghai"):
            res_unk = await diagnose_data_type(
                data_type="sleep", start_date="2026-12-22", end_date="2026-12-22", db=db, user_id=UID
            )
    assert res_unk["local"]["unknown_classification_records_in_range"] == 2
    assert res_unk["local"]["main_sleep_records_in_range"] == 0
    assert res_unk["local"]["nap_records_in_range"] == 0
    assert res_unk["local"]["overview_sleep_last_night_present"] is False
    assert res_unk["local"]["overview_total_sleep_present"] is True
    assert res_unk["local"]["overview_total_sleep_minutes"] == 245
    assert res_unk["local"]["sleep_stat_status"] == "short_or_unknown_only"

    # C) Pending sync failure takes precedence and is distinct from empty or unknown
    fail_db = tmp_path / "fail.db"
    with closing(Database(fail_db)) as db:
        db.record_sync_failure(UID, "sleep", "2026-12-22", "2026-12-22", "missing_timestamp")
        res_fail = await diagnose_data_type(
            data_type="sleep", start_date="2026-12-22", end_date="2026-12-22", db=db, user_id=UID
        )
    assert res_fail["diagnosis"] == "pending_sync_failures"
    assert res_fail["local"]["sleep_stat_status"] == "pending_sync_failures"


# ------------------------------------------------------------------ 8. Old DB compatibility & no rewriting legacy is_nap


def test_legacy_v11_rows_are_not_rewritten_and_stay_compatible(tmp_path):
    db_path = tmp_path / "legacy.db"
    with closing(Database(db_path)) as db:
        with db._get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 14
        # Simulate legacy DB rows stored by v1.0.4: one main (is_nap=0) + one heuristic nap (is_nap=1).
        db.upsert(
            "sleep",
            [
                _sess("old_main", "2026-12-19T23:00:00+08:00", "2026-12-20T03:00:00+08:00", is_nap=False),
                _sess("old_nap", "2026-12-20T13:00:00+08:00", "2026-12-20T13:29:00+08:00", is_nap=True),
            ],
        )
    # Reopen and query -> stored is_nap values untouched, yet total sleep immediately reads 269!
    with closing(Database(db_path)) as db:
        with reporting_time("Asia/Shanghai"):
            ov = AnalyticsService(db, UID).get_overview("2026-12-20")
        assert ov["sleep_summary"]["total_sleep_minutes"] == 269
        assert ov["sleep_last_night"]["time_asleep_minutes"] == 240
        with closing(sqlite3.connect(db_path)) as conn:
            flags = dict(conn.execute("SELECT sleep_id, is_nap FROM sleep_sessions").fetchall())
        assert flags == {"old_main": 0, "old_nap": 1}


# ------------------------------------------------------------------ 9. REST, MCP, CLI, Web consistency on same dataset


@pytest.mark.asyncio
async def test_rest_mcp_cli_web_output_consistent_all_day_sleep(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "unified.db"
    with closing(Database(db_path)) as db:
        db.upsert(
            "sleep",
            [
                _sess(
                    "d20_main", "2026-12-20T01:00:00+08:00", "2026-12-20T05:00:00+08:00",
                    is_nap=False, score=80, stages=[("deep", 60), ("light", 140), ("rem", 40)],
                ),
                _sess("d20_short", "2026-12-20T13:00:00+08:00", "2026-12-20T13:29:00+08:00", is_nap=True),
                _sess("d22_u1", "2026-12-22T05:00:00+08:00", "2026-12-22T07:00:00+08:00", is_nap=None),
                _sess("d22_u2", "2026-12-22T07:30:00+08:00", "2026-12-22T09:35:00+08:00", is_nap=None),
            ],
        )

    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setenv("MI_FITNESS_TIMEZONE", "Asia/Shanghai")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    config_mod.save_config(config_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai", database_path=db_path))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda **_: (config_mod.load_config(), UID, None))
    monkeypatch.setattr(api_context, "demo_database", lambda: Database(db_path))
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")

    with reporting_time("Asia/Shanghai"), closing(Database(db_path)) as db:
        qs = AnalyticsService(db, UID)
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", False)

        # CLI overview --json
        monkeypatch.setattr(cli_module, "_open_service", lambda _args: (qs, "local"))
        cli_module.main(["overview", "--date", "2026-12-20", "--json"])
        cli_ov20 = json.loads(capsys.readouterr().out)
        cli_module.main(["overview", "--date", "2026-12-22", "--json"])
        cli_ov22 = json.loads(capsys.readouterr().out)

        # MCP tools
        async def call(name, args):
            out = await server._on_call_tool(None, SimpleNamespace(name=name, arguments=args))
            assert not out.is_error, out.content[0].text
            return out.structured_content["data"]

        mcp_ov20 = await call("get_health_overview", {"date": "2026-12-20"})
        mcp_ov22 = await call("get_health_overview", {"date": "2026-12-22"})
        mcp_sum = await call("get_sleep_summary", {"start_date": "2026-12-20", "end_date": "2026-12-22", "include_daily": True})
        mcp_rep_total = await call("get_period_report", {
            "start_date": "2026-12-20", "end_date": "2026-12-22", "metrics": ["sleep"], "sleep_scope": "total",
        })
        mcp_ctx_compact = await call("get_health_context", {
            "start_date": "2026-12-20", "end_date": "2026-12-22", "metrics": ["sleep"],
            "compare": "none", "detail": "compact", "sleep_scope": "total",
        })
        mcp_series_total = await call("query_metric_series", {
            "metric": "total_sleep_minutes", "start_date": "2026-12-20", "end_date": "2026-12-22",
        })

        # REST API
        with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            client.app.state.default_context = api_context.UserContext(UID, "cn", query_service=qs)
            client.headers["X-Admin-Key"] = "test-admin"

            async def _fake_resolve(_req):
                return client.app.state.default_context

            monkeypatch.setattr(api_context, "_resolve_context_async", _fake_resolve)
            rest_ov20 = client.get("/api/overview", params={"date": "2026-12-20"}).json()["data"]
            rest_ov22 = client.get("/api/overview", params={"date": "2026-12-22"}).json()["data"]
            rest_sum = client.get("/api/sleep-summary", params={"start_date": "2026-12-20", "end_date": "2026-12-22", "include_daily": True}).json()["data"]
            rest_series = client.get("/api/metric-series", params={"metric": "total_sleep_minutes", "start_date": "2026-12-20", "end_date": "2026-12-22"}).json()["data"]

        # Exact cross-surface agreement!
        assert cli_ov20["sleep_summary"]["total_sleep_minutes"] == mcp_ov20["sleep_summary"]["total_sleep_minutes"] == rest_ov20["sleep_summary"]["total_sleep_minutes"] == 269
        assert cli_ov22["sleep_summary"]["total_sleep_minutes"] == mcp_ov22["sleep_summary"]["total_sleep_minutes"] == rest_ov22["sleep_summary"]["total_sleep_minutes"] == 245
        assert mcp_ov22["sleep_last_night"] is None and rest_ov22["sleep_last_night"] is None
        assert mcp_sum["avg_total_sleep_minutes"] == rest_sum["avg_total_sleep_minutes"] == 257
        assert mcp_sum["daily_total"] == rest_sum["daily_total"] == mcp_series_total["series"] == rest_series == [
            {"date": "2026-12-20", "value": 269},
            {"date": "2026-12-22", "value": 245},
        ]
        assert mcp_rep_total["metrics"]["avg_sleep_minutes"] == 257
        assert mcp_rep_total["evidence"]["avg_sleep_minutes"]["sleep_scope"] == "total"
        # Compact context stays low-token (no raw stages list!)
        assert mcp_ctx_compact["metrics"]["sleep"]["value"] == 257
        assert "stages" not in json.dumps(mcp_ctx_compact)

        # Web sleep.js renders unknown-only days without showing "没有睡眠记录" empty state
        node = shutil.which("node")
        if node is not None:
            static_js = Path(__file__).resolve().parents[1] / "src" / "mi_fitness_mcp" / "web_assets" / "static" / "js"
            work = tmp_path / "web_js"
            shutil.copytree(static_js, work / "js")
            (work / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            script = """
                import assert from 'node:assert/strict';
                globalThis.localStorage = { getItem: () => '' };
                globalThis.document = {
                  addEventListener() {},
                  dispatchEvent() {},
                  createElement: () => ({ style: {}, setAttribute() {}, getContext: () => ({}) }),
                  body: { appendChild() {}, removeChild() {} },
                };
                globalThis.Chart = class { constructor() {} destroy() {} };
                globalThis.getComputedStyle = () => ({ color: '', backgroundColor: '', getPropertyValue: () => '' });
                const sleepData = JSON.parse(process.argv[1]);
                const sumData = JSON.parse(process.argv[2]);
                globalThis.fetch = async (url) => {
                  if (url.startsWith('/api/sleep?')) return new Response(JSON.stringify({ data: sleepData }));
                  if (url.startsWith('/api/sleep-summary?')) return new Response(JSON.stringify({ data: sumData }));
                  return new Response(JSON.stringify({ data: [] }));
                };
                const { default: sleep } = await import('./js/views/sleep.js');
                const canvasBox = { isConnected: true, innerHTML: '', querySelector: () => ({ getContext: () => ({}) }) };
                const root = { isConnected: true, innerHTML: '', querySelector: () => canvasBox, querySelectorAll: () => [] };
                await sleep.load(root);
                assert.match(root.innerHTML, /4 小时 05 分/);
                assert.match(root.innerHTML, /分类未知/);
                assert.doesNotMatch(root.innerHTML, /这段时间没有夜间主睡眠记录/);
            """
            d22_rows = qs.get_sleep_sessions("2026-12-22", "2026-12-22", include_naps=True)
            d22_sum = qs.get_sleep_summary("2026-12-22", "2026-12-22", include_daily=True)
            done = subprocess.run(
                [node, "--input-type=module", "-e", script, json.dumps(d22_rows), json.dumps(d22_sum)],
                cwd=work, capture_output=True, text=True,
            )
            assert done.returncode == 0, done.stderr


# ------------------------------------------------------------------ 10. 4-segment version regex & PEP 440 check


def test_four_segment_version_rules_in_publish_workflow():
    from packaging.version import Version

    v = Version("1.0.4.5")
    assert Version("1.0.4") < v < Version("1.0.5")
    assert not v.is_prerelease and not v.is_postrelease

    publish_yml = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "publish.yml").read_text("utf-8")
    assert "type=semver" not in publish_yml
    m_full = re.search(r"pattern=(\^v[^\s,]+).*group=1", publish_yml)
    assert m_full is not None, "Expected type=match regex supporting 4-segment tags in publish.yml"
    pat = m_full.group(1)
    assert re.match(pat, "v1.0.4.5").group(1) == "1.0.4.5"
    assert re.match(pat, "v1.0.4").group(1) == "1.0.4"


def test_conflicting_main_stage_never_reappears_in_agent_share(tmp_path):
    day = "2026-05-01"
    with closing(Database(tmp_path / "main_share.db")) as db:
        db.upsert("sleep", [
            _sess("one", day+"T00:00:00+08:00", day+"T01:00:00+08:00", asleep=60, awake=0,
                  is_nap=False, stages=[("light", 60)]),
            _sess("two", day+"T00:40:00+08:00", day+"T01:40:00+08:00", asleep=60, awake=0,
                  is_nap=False, stages=[("deep", 20), ("rem", 40)]),
            _sess("nap", day+"T15:00:00+08:00", day+"T15:20:00+08:00", asleep=20, awake=0,
                  is_nap=True, stages=[("deep", 20)]),
        ])
        s = AnalyticsService(db, UID).get_health_context(
            start_date=day, end_date=day, metrics=["sleep"], detail="full", compare="none",
        )["sleep"]
        assert s["total_sleep_minutes_sum"] == 120 and s["avg_asleep_minutes"] == 60
        assert s["stage_conflict_minutes"] == 20 and s["stage_nights"] == 1
        assert s["stage_share_pct"] == {"light": 50, "rem": 50}
        assert s["total_stage_share_pct"] == {"light": 40, "rem": 40, "deep": 20}
