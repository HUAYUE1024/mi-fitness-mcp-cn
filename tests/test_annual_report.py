"""Comprehensive tests for the v1.0.24 Annual Health Report across metrics, persona, HTML, CLI, MCP, and REST."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from html import escape
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import mi_fitness_mcp
from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import server
from mi_fitness_mcp.annual import (
    ANNUAL_REPORT_SCHEMA,
    MAX_STEP_GOAL,
    _validate_html_output_path,
    build_annual_report,
    compact_report_for_mcp,
    export_annual_html,
    format_annual_terminal,
    list_themes,
    render_annual_html,
    resolve_target_year,
)
from mi_fitness_mcp.annual.renderer import _safe_json_for_script
from mi_fitness_mcp.demo import DEMO_USER_ID, annual_demo_database, generate_annual_demo_data
from mi_fitness_mcp.main import main as cli_main
from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    BodyMeasurement,
    DailyActivity,
    HeartRateSample,
    SleepSession,
    SleepStage,
    SpO2Sample,
    StressSample,
    Workout,
)
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.storage import Database

TZ_SH = timezone(timedelta(hours=8))
BASE = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u1", "timezone": "Asia/Shanghai"}


def _sleep(
    sid: str,
    start_at: datetime,
    end_at: datetime,
    *,
    asleep: int | None = None,
    awake: int = 20,
    score: int | None = 82,
    is_nap: bool | None = False,
    with_stages: bool = True,
) -> SleepSession:
    dur = max(1, int((end_at - start_at).total_seconds() // 60))
    net = asleep if asleep is not None else max(1, dur - awake)
    rem_awake = max(0, dur - net)
    stages = []
    if with_stages and net >= 30:
        deep = max(1, int(net * 0.22))
        rem = max(1, int(net * 0.20))
        light = max(0, net - deep - rem)
        stages = [
            SleepStage(stage="deep", minutes=deep),
            SleepStage(stage="rem", minutes=rem),
            SleepStage(stage="light", minutes=light),
            *([] if rem_awake == 0 else [SleepStage(stage="awake", minutes=rem_awake)]),
        ]
    return SleepSession(
        id=sid,
        sleep_id=sid,
        start_at=start_at,
        end_at=end_at,
        duration_minutes=dur,
        time_asleep_minutes=net,
        time_awake_minutes=rem_awake,
        sleep_score=score,
        is_nap=is_nap,
        stages=stages,
        collected_at=end_at,
        **BASE,
    )


def _activity(day: str, steps: int, *, steps_recorded: bool = True) -> DailyActivity:
    return DailyActivity(
        id=f"act_{day}",
        date=day,
        steps=steps,
        steps_recorded=steps_recorded,
        distance_m=round(steps * 0.7, 1),
        active_kcal=round(steps * 0.04, 1),
        **BASE,
    )


def test_special_edition_version_and_themes():
    assert mi_fitness_mcp.__version__ == "1.1.7"
    assert set(list_themes()) >= {"moonlight", "paper"}


def test_cross_midnight_and_cross_year_sleep_boundaries(tmp_path, monkeypatch):
    db = Database(tmp_path / "sleep_bounds.db")
    try:
        db.upsert(
            "sleep",
            [
                # Cross-year: falls asleep on 2025-12-31 23:30, wakes 2026-01-01 07:10 -> belongs to 2026!
                _sleep("nye_in", datetime(2025, 12, 31, 23, 30, tzinfo=TZ_SH), datetime(2026, 1, 1, 7, 10, tzinfo=TZ_SH)),
                # Regular late night before midnight: 23:45 -> 07:20
                _sleep("late_pre", datetime(2026, 3, 10, 23, 45, tzinfo=TZ_SH), datetime(2026, 3, 11, 7, 20, tzinfo=TZ_SH)),
                # True latest bedtime AFTER midnight: 02:18 -> 08:50 (must beat 23:45!)
                _sleep("late_post", datetime(2026, 8, 19, 2, 18, tzinfo=TZ_SH), datetime(2026, 8, 19, 8, 50, tzinfo=TZ_SH)),
                # Early morning wake: 22:30 -> 05:35
                _sleep("early_wake", datetime(2026, 5, 1, 22, 30, tzinfo=TZ_SH), datetime(2026, 5, 2, 5, 35, tzinfo=TZ_SH)),
                # Shift-worker daytime sleep (10:30..16:30): must NOT be treated as latest midnight staying-up!
                _sleep("day_shift", datetime(2026, 6, 10, 10, 30, tzinfo=TZ_SH), datetime(2026, 6, 10, 16, 30, tzinfo=TZ_SH)),
                # Late-night nap waking at 00:25: must NOT hijack earliest morning wake!
                _sleep("late_nap", datetime(2026, 7, 4, 23, 40, tzinfo=TZ_SH), datetime(2026, 7, 5, 0, 25, tzinfo=TZ_SH), is_nap=True, with_stages=False),
                # Cross-year into 2027: falls asleep 2026-12-31 23:40, wakes 2027-01-01 07:10 -> belongs to 2027, NOT 2026!
                _sleep("nye_out", datetime(2026, 12, 31, 23, 40, tzinfo=TZ_SH), datetime(2027, 1, 1, 7, 10, tzinfo=TZ_SH)),
            ],
        )
        svc = AnalyticsService(db, "u1")
        now = datetime(2026, 12, 31, 23, 59, tzinfo=TZ_SH)
        monkeypatch.setattr("mi_fitness_mcp.reporting._now", lambda _: now)
        with reporting_time("Asia/Shanghai"):
            report_2026 = build_annual_report(svc, year=2026)
            report_2027 = build_annual_report(svc, year=2027)

        slp = report_2026["sleep"]
        assert slp["has_data"] is True
        # 6 wake dates in 2026 (2026-01-01, 03-11, 05-02, 06-10, 07-05 nap, 08-19); 2027-01-01 excluded.
        assert slp["total_sleep_days"] == 6
        assert slp["main_sleep_nights"] == 5
        assert slp["nap_count"] == 1
        assert slp["latest_bedtime_night"]["bed_clock"] == "02:18"
        assert slp["latest_bedtime_night"]["wake_date"] == "2026-08-19"
        assert slp["after_midnight_nights"] == 1
        assert slp["earliest_wake_day"]["wake_clock"] == "05:35"
        assert slp["earliest_wake_day"]["wake_date"] == "2026-05-02"
        # 2027 catches the 2026-12-31 -> 2027-01-01 cross-year session once today reaches 2027.
        assert report_2027["period"]["is_future_year"] is True
        assert not report_2027["sleep"]["has_data"]
        now = datetime(2027, 1, 1, 8, tzinfo=TZ_SH)
        with reporting_time("Asia/Shanghai"):
            new_year = build_annual_report(svc)
        assert new_year["year"] == 2027 and not new_year["period"]["is_future_year"]
        assert new_year["sleep"]["main_sleep_nights"] == 1
        assert new_year["sleep"]["latest_bedtime_night"]["wake_date"] == "2027-01-01"
    finally:
        db.close()


def test_timezone_switch_preserves_device_wall_clock_and_updates_reporting_zone(tmp_path):
    db = Database(tmp_path / "tz.db")
    try:
        db.upsert(
            "sleep",
            [_sleep("s1", datetime(2025, 4, 5, 1, 42, tzinfo=TZ_SH), datetime(2025, 4, 5, 8, 15, tzinfo=TZ_SH))],
        )
        svc = AnalyticsService(db, "u1")
        with reporting_time("UTC"):
            r_utc = build_annual_report(svc, year=2025)
        with reporting_time("Asia/Shanghai"):
            r_sh = build_annual_report(svc, year=2025)

        assert r_utc["timezone"] == "UTC"
        assert r_sh["timezone"] == "Asia/Shanghai"
        # Device wall clock (+08:00) stays 01:42 regardless of host/reporting timezone.
        assert r_utc["sleep"]["latest_bedtime_night"]["bed_clock"] == "01:42"
        assert r_sh["sleep"]["latest_bedtime_night"]["bed_clock"] == "01:42"
    finally:
        db.close()


def test_empty_future_sparse_and_steps_zero_vs_missing_degradation(tmp_path):
    db = Database(tmp_path / "empty_sparse.db")
    try:
        svc = AnalyticsService(db, "u1")
        with reporting_time("Asia/Shanghai"):
            empty_rep = build_annual_report(svc, year=2025)
            future_rep = build_annual_report(svc, year=2099)

        assert empty_rep["schema"] == ANNUAL_REPORT_SCHEMA
        assert empty_rep["overview"]["data_richness"] == "empty"
        assert empty_rep["overview"]["companion_days"] == 0
        assert empty_rep["persona"]["id"] == "quiet_seed"
        assert [c["id"] for c in empty_rep["chapters"]] == ["opening", "persona"]
        empty_html = render_annual_html(empty_rep)
        assert "<!doctype html>" in empty_html and "NaN" not in empty_html and "undefined" not in empty_html

        assert future_rep["period"]["is_future_year"] is True
        assert future_rep["overview"]["data_richness"] == "empty"
        future_html = render_annual_html(future_rep)
        assert "尚未开始" in future_html and "记录覆盖 · 0 / 0 天" in future_html
        assert 'href="#chapter-persona"' in future_html
        assert 'class="orbit-fill"' not in future_html

        # Add only 3 activity rows: one recorded 0, one positive, one unrecorded steps_recorded=False.
        db.upsert(
            "daily_activity",
            [
                _activity("2025-02-01", 0, steps_recorded=True),
                _activity("2025-02-02", 6000, steps_recorded=True),
                _activity("2025-02-03", 0, steps_recorded=False),
            ],
        )
        with reporting_time("Asia/Shanghai"):
            sparse = build_annual_report(svc, year=2025)
        assert sparse["overview"]["data_richness"] == "sparse"
        assert sparse["activity"]["recorded_days"] == 2
        assert sparse["activity"]["avg_daily_steps"] == 3000
        assert sparse["activity"]["total_steps"] == 6000
        assert sparse["activity"]["quietest_day"] == {"date": "2025-02-01", "steps": 0}
        assert sparse["sleep"]["has_data"] is False
        assert sparse["workouts"]["has_data"] is False
        # Missing dimensions never spawn bogus chapters.
        chapter_ids = [c["id"] for c in sparse["chapters"]]
        assert "activity" in chapter_ids
        assert "sleep" not in chapter_ids and "workouts" not in chapter_ids and "vitals" not in chapter_ids
    finally:
        db.close()


def test_2026_sleep_wake_days_not_sessions_or_naps(tmp_path, monkeypatch):
    monkeypatch.setattr("mi_fitness_mcp.annual.metrics.local_today_str", lambda: "2026-12-27")
    db = Database(tmp_path / "wake.db")
    try:
        svc = AnalyticsService(db, "u1")
        start = datetime(2026, 1, 1, 0, 15, tzinfo=TZ_SH)
        db.upsert("sleep", [
            _sleep("nap", start + timedelta(hours=13), start + timedelta(hours=15),
                   is_nap=True, awake=0, with_stages=False),
        ])
        naps = build_annual_report(svc, year=2026)["sleep"]
        assert naps["total_sleep_minutes"] == 120
        assert naps["longest_sleep_night"] is None and naps["avg_main_sleep_minutes"] is None
        db.upsert("sleep", [
            _sleep("first", start, start + timedelta(hours=4), awake=0, score=94),
            _sleep("second", start + timedelta(hours=5), start + timedelta(hours=7), awake=0),
            _sleep("next", start + timedelta(days=1), start + timedelta(days=1, hours=7), awake=0),
        ])
        report = build_annual_report(svc, year=2026)
        sleep = report["sleep"]
        assert sleep["total_sleep_minutes"] == 900 and sleep["avg_total_sleep_minutes"] == 450
        assert sleep["main_sleep_nights"] == sleep["after_midnight_nights"] == 2
        assert sleep["avg_main_sleep_minutes"] == sleep["monthly"][0]["avg_main_sleep_minutes"] == 390
        assert sleep["longest_good_sleep_streak_days"] == 1 and sleep["short_nights_under_6h"] == 0
        assert sleep["best_sleep_night"]["asleep_minutes"] == 360
        assert sleep["longest_sleep_night"]["asleep_minutes"] == 420
        assert sleep["longest_sleep_night"]["wake_date"] == "2026-01-02"
        assert sleep["stage_coverage_ratio"] == round(780 / 900, 3)
        assert "覆盖记录时长 86.7%" in render_annual_html(report)
    finally:
        db.close()


def test_annual_workouts_require_evidence_for_zero(tmp_path):
    db = Database(tmp_path / "workouts.db")
    try:
        svc = AnalyticsService(db, "u1")
        year = 2024  # fully closed leap year
        report = build_annual_report(svc, year=year)
        assert report["workouts"]["total_sessions"] is None
        assert report["evidence"]["workouts"]["source"] == "no_sync_evidence"
        assert all(s["workout_sessions"] is None for s in report["seasons"])
        db.upsert_with_cursor("workouts", [], "u1", completed=("2024-01-01", "2024-02-28"))
        partial = build_annual_report(svc, year=year)["workouts"]
        assert partial["total_sessions"] is None
        assert partial["monthly"][0]["sessions"] == 0
        assert partial["monthly"][1]["sessions"] is None
        db.upsert_with_cursor("workouts", [], "u1", completed=("2024-02-29", "2024-12-31"))
        empty = build_annual_report(svc, year=year)
        assert empty["evidence"]["workouts"]["source"] == "synced_empty"
        assert empty["workouts"]["total_sessions"] == empty["workouts"]["total_minutes"] == 0
        assert all(s["workout_sessions"] == 0 for s in empty["seasons"])
        start = datetime(2024, 3, 1, 8, tzinfo=TZ_SH)
        db.upsert("workouts", [
            Workout(id="w", workout_id="w", activity_type="walk", start_at=start,
                    end_at=start + timedelta(minutes=13), duration_minutes=13, distance_m=0, calories_kcal=0.3, **BASE),
        ])
        wk = build_annual_report(svc, year=year)["workouts"]
        assert wk["total_distance_km"] == wk["longest_workout"]["distance_km"] == 0
        assert wk["total_calories_kcal"] == 0.3 and wk["monthly"][2]["sessions"] == 1
    finally:
        db.close()


def test_annual_vitals_and_seasons_without_rounding_months_twice(tmp_path):
    db = Database(tmp_path / "seasons.db")
    try:
        svc = AnalyticsService(db, "u1")
        day = datetime(2025, 1, 1, 0, tzinfo=TZ_SH)
        db.upsert("heart_rate", [HeartRateSample(id="h", timestamp=day, bpm=88, sample_type="passive", **BASE)])
        report = build_annual_report(svc, year=2025)
        chapter = next(c for c in report["chapters"] if c["id"] == "vitals")
        assert chapter["hero_value"] == "88.0" and "样本" in chapter["hero_unit"]
        assert report["evidence"]["heart_rate"]["coverage"]["observed_days"] == 1
        assert report["evidence"]["resting_heart_rate"]["coverage"]["observed_days"] == 0
        for i, minutes in enumerate([420, 421, 421]):
            d = day + timedelta(days=[0, 1, 31][i])
            db.upsert("sleep", [_sleep(str(i), d, d + timedelta(minutes=minutes), awake=0)])
        # January daily mean 60 + 1/3, February 60: raw winter mean 60.166..., not 60.15.
        for i, bpm in enumerate([60, 60, 61, 60]):
            d = day + timedelta(days=31 if i == 3 else 0, minutes=i + 1)
            db.upsert("heart_rate", [HeartRateSample(id=f"r{i}", timestamp=d, bpm=bpm, sample_type="resting", **BASE)])
        report = build_annual_report(svc, year=2025)
        winter = next(s for s in report["seasons"] if s["id"] == "winter")
        assert winter["avg_sleep_minutes"] == report["sleep"]["avg_total_sleep_minutes"] == 421
        assert winter["avg_resting_bpm"] == 60.2
        assert report["vitals"]["heart_rate"]["avg_resting_bpm"] == 60.17
    finally:
        db.close()


def test_annual_agrees_with_agent_on_uneven_samples_offsets_and_distances(tmp_path):
    db = Database(tmp_path / "weights.db")
    try:
        svc = AnalyticsService(db, "u1")
        db.upsert("daily_activity", [
            _activity("2025-01-01", 1000),
            _activity("2025-01-02", 1000, steps_recorded=False),
        ])
        start = datetime(2025, 1, 1, 10, tzinfo=TZ_SH)
        for i, pct in enumerate((96, 96, 96, 100)):
            ts = start + timedelta(days=int(i == 3), minutes=i)
            db.upsert("spo2", [SpO2Sample(id=str(i), timestamp=ts, spo2_pct=pct, **BASE)])
            db.upsert("heart_rate", [
                HeartRateSample(id=str(i), timestamp=ts, bpm=60 + int(i == 3), sample_type="passive", **BASE),
            ])
        db.upsert("body_measurements", [
            BodyMeasurement(id="a", timestamp=datetime.fromisoformat("2025-01-01T11:00:00+08:00"), weight_kg=65.25, **BASE),
            BodyMeasurement(id="b", timestamp=datetime.fromisoformat("2025-01-01T09:00:00+00:00"), weight_kg=65.78, **BASE),
        ])
        annual = build_annual_report(svc, year=2025)
        period = svc.get_period_report("2025-01-01", "2025-12-31", compare=False)["metrics"]
        v = annual["vitals"]
        assert annual["activity"]["total_steps"] == period["total_steps"] == 1000
        assert annual["activity"]["total_distance_km"] == period["total_distance_km"] == 1.4
        assert v["spo2"]["avg_spo2"] == period["avg_spo2"] == 97
        assert annual["evidence"]["spo2"]["sample_count"] == 4
        assert v["heart_rate"]["avg_all_bpm"] == period["avg_heart_rate"] == 60.3
        assert v["body"]["weight_delta_kg"] == period["weight_kg_change"] == 0.53
        assert v["body"]["end_weight_kg"] == period["weight_kg_end"] == 65.78
    finally:
        db.close()


def test_annual_theme_reuses_metrics_without_changing_cached_theme(tmp_path, monkeypatch):
    import mi_fitness_mcp.annual as annual

    db = Database(tmp_path / "theme.db")
    try:
        svc = AnalyticsService(db, "u1")
        first = build_annual_report(svc, year=2025, theme="paper")
        monkeypatch.setattr(annual, "extract_annual_metrics", lambda *a, **k: pytest.fail("unexpected recompute"))
        second = build_annual_report(svc, year=2025, theme="moonlight")
        assert second["theme"] == "moonlight" and first["theme"] == "paper"
        assert second["generated_at"] == first["generated_at"]
    finally:
        db.close()


def test_month_picker_distinguishes_zero_missing_future_and_peak(tmp_path, monkeypatch):
    monkeypatch.setattr("mi_fitness_mcp.annual.metrics.local_today_str", lambda: "2025-03-05")
    db = Database(tmp_path / "months.db")
    try:
        db.upsert("daily_activity", [_activity("2025-01-05", 0)])
        with reporting_time("Asia/Shanghai"):
            only_zero = build_annual_report(AnalyticsService(db, "u1"), year=2025)
            db.upsert("daily_activity", [_activity("2025-03-02", 4000), _activity("2025-03-03", 0)])
            mixed = build_annual_report(AnalyticsService(db, "u1"), year=2025)
    finally:
        db.close()

    assert 'value="1" checked><span>1 月 · 0 步 · 1 天有记录' in render_annual_html(only_zero)
    plot = render_annual_html(mixed).split('class="month-plot">', 1)[1].split("</div>", 1)[0]
    assert plot.count('name="step-month"') == 12
    assert plot.count(" checked") == 1
    assert '1 月 · 0 步 · 1 天有记录</span><i class="zero"' in plot
    assert "2 月 · 未记录</span><i></i>" in plot
    assert 'value="3" checked><span>3 月 · 4,000 步 · 2 天有记录' in plot
    assert "4 月 · 尚未到来</span><i></i>" in plot


def test_persona_derivation_for_nocturnal_and_runner_profiles(tmp_path):
    # Profile A: Midnight Stargazer (20 late nights after 01:00)
    db_night = Database(tmp_path / "night.db")
    try:
        sessions = [
            _sleep(
                f"n_{i}",
                datetime(2025, 5, 1, 1, 25, tzinfo=TZ_SH) + timedelta(days=i),
                datetime(2025, 5, 1, 8, 10, tzinfo=TZ_SH) + timedelta(days=i),
            )
            for i in range(25)
        ]
        db_night.upsert("sleep", sessions)
        rep_night = build_annual_report(AnalyticsService(db_night, "u1"), year=2025)
        assert rep_night["persona"]["id"] == "midnight_stargazer"
        assert rep_night["persona"]["title"] == "守夜观星人"
        assert rep_night["persona"]["evidence_reasons"]
    finally:
        db_night.close()

    # Profile B: Wind Chaser (frequent workouts)
    db_run = Database(tmp_path / "run.db")
    try:
        workouts = [
            Workout(
                id=f"w_{i}",
                workout_id=f"w_{i}",
                activity_type="running",
                start_at=datetime(2025, 4, 1, 18, 30, tzinfo=TZ_SH) + timedelta(days=i * 2),
                end_at=datetime(2025, 4, 1, 19, 25, tzinfo=TZ_SH) + timedelta(days=i * 2),
                duration_minutes=55,
                distance_m=9500.0,
                calories_kcal=520.0,
                avg_heart_rate_bpm=148,
                max_heart_rate_bpm=176,
                **BASE,
            )
            for i in range(20)
        ]
        db_run.upsert("workouts", workouts)
        rep_run = build_annual_report(AnalyticsService(db_run, "u1"), year=2025)
        assert rep_run["persona"]["id"] == "wind_chaser"
        assert rep_run["persona"]["title"] == "踏风远行者"
    finally:
        db_run.close()


def test_html_renderer_security_offline_escaping_and_atomic_export(tmp_path):
    db = Database(tmp_path / "xss.db")
    try:
        evil_sport = '</script><img src=x onerror="alert(1)">'
        db.upsert(
            "workouts",
            [
                Workout(
                    id="w_xss",
                    workout_id="w_xss",
                    activity_type=evil_sport,
                    start_at=datetime(2025, 7, 1, 19, 0, tzinfo=TZ_SH),
                    end_at=datetime(2025, 7, 1, 19, 45, tzinfo=TZ_SH),
                    duration_minutes=45,
                    distance_m=5000.0,
                    calories_kcal=300.0,
                    **BASE,
                )
            ],
        )
        db.upsert(
            "heart_rate",
            [HeartRateSample(id="hr1", timestamp=datetime(2025, 7, 1, 6, 0, tzinfo=TZ_SH), bpm=56, sample_type="resting", **BASE)],
        )
        db.upsert(
            "stress",
            [StressSample(id="st1", timestamp=datetime(2025, 7, 1, 12, 0, tzinfo=TZ_SH), stress_score=32, level="medium", **BASE)],
        )
        db.upsert(
            "spo2",
            [SpO2Sample(id="sp1", timestamp=datetime(2025, 7, 1, 8, 0, tzinfo=TZ_SH), spo2_pct=98, **BASE)],
        )
        db.upsert(
            "body_measurements",
            [BodyMeasurement(id="bm1", timestamp=datetime(2025, 7, 1, 7, 0, tzinfo=TZ_SH), weight_kg=68.5, bmi=21.8, **BASE)],
        )
        report = build_annual_report(AnalyticsService(db, "u1"), year=2025)
        for theme in ("moonlight", "paper"):
            doc = render_annual_html(report, theme=theme, csp_nonce="nonce-test-123")
            assert f'data-theme="{theme}"' in doc
            assert 'nonce="nonce-test-123"' in doc
            # Zero external network URLs and zero raw unescaped tags or inline handlers.
            assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', doc, re.I)
            assert "<img src=x onerror=" not in doc
            assert "</script><img" not in doc
            assert not re.search(r"\son[a-z]+\s*=\s*['\"]", doc, re.I)

        out_file = tmp_path / "out" / "annual-2025.html"
        written = export_annual_html(report, out_file, theme="paper")
        assert written == out_file.resolve() and written.is_file()
        assert 'data-theme="paper"' in written.read_text(encoding="utf-8")

        with pytest.raises(ValueError, match=r"\.html"):
            export_annual_html(report, tmp_path / "bad.txt")
        dir_target = tmp_path / "dir.html"
        dir_target.mkdir()
        with pytest.raises(ValueError, match="directory"):
            export_annual_html(report, dir_target)
    finally:
        db.close()


def test_annual_demo_refreshes_when_calendar_advances_not_by_row_count(tmp_path, monkeypatch):
    now = datetime(2026, 5, 20, 18, tzinfo=TZ_SH)
    monkeypatch.setattr("mi_fitness_mcp.demo.local_now", lambda: now)
    path = tmp_path / "demo.db"
    for day in (20, 21):
        now = now.replace(day=day)
        db = annual_demo_database(year=2026, path=path)
        try:
            state = db.get_sync_state(DEMO_USER_ID, "daily_activity")
            assert state["completed_through"] == now.date().isoformat()
        finally:
            db.close()
    db = annual_demo_database(year=2027, path=tmp_path / "future.db")
    try:
        assert db.get_sync_state(DEMO_USER_ID, "daily_activity") is None
    finally:
        db.close()


def test_annual_demo_and_cli_flows(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "demo_annual.db"
    db = annual_demo_database(year=2025, path=db_path)
    try:
        svc = AnalyticsService(db, DEMO_USER_ID)
        report = build_annual_report(svc, year=2025, source="demo")
        assert report["overview"]["data_richness"] == "rich"
        assert report["overview"]["companion_days"] >= 300
        assert report["activity"]["has_data"] is True
        assert report["sleep"]["has_data"] is True
        assert report["workouts"]["has_data"] is True
        assert report["vitals"]["has_data"] is True
        assert report["vitals"]["stress"]["level_pct"]
        assert report["activity"]["most_active_weekday"] is not None
        assert len([s for s in report["seasons"] if s["has_data"]]) == 4
        assert len(report["milestones"]) >= 4
        html_doc = render_annual_html(report)
        assert "glass-dock" in html_doc and "dial-svg" in html_doc and "season-grid" in html_doc
        # The extra motion and adaptive navigation are still bounded in the offline demo.
        assert len(html_doc.encode("utf-8")) < 84_000
        # The cover describes record coverage, not a synthetic health score.
        overview = report["overview"]
        assert f"记录覆盖 · {overview['companion_days']:,} / {overview['days_elapsed']:,} 天" in html_doc
        assert "任一健康维度有记录的日期" in html_doc
        main = html_doc.split("<main>", 1)[1].split("</main>", 1)[0]
        assert main.count("<h1 ") == 1
        for chapter in report["chapters"]:
            assert f'id="chapter-{chapter["id"]}"' in main
            assert f'href="#chapter-{chapter["id"]}"' in html_doc
        # Detail charts precede the longer editorial notes, including on narrow screens.
        sleep_chapter = main.split('id="chapter-sleep"', 1)[1].split("</section>", 1)[0]
        sleep_notes = next(c for c in report["chapters"] if c["id"] == "sleep")["prose"]
        assert sleep_chapter.index('class="sleep-bento"') < sleep_chapter.index('class="chapter-notes"')
        assert all(escape(p) in sleep_chapter for p in sleep_notes)
        # Matching clock readings don't define a duration. Keep the recorded stats, not a made-up arc.
        same_clock = {**report["sleep"], "avg_wake_time": report["sleep"]["avg_bedtime"]}
        no_arc = render_annual_html({**report, "sleep": same_clock})
        assert 'class="dial-svg"' not in no_arc and 'class="rhythm bedtime"' in no_arc
        assert 'id="hm-index" type="range"' in html_doc
        assert 'id="motion-toggle"' in html_doc and "prefers-reduced-motion" in html_doc
        assert 'class="dock-indicator" aria-hidden="true"' in html_doc
        # Repeated call hits AnalyticsService cache and returns identical structured payload.
        assert build_annual_report(svc, year=2025, source="demo")["persona"] == report["persona"]
        terminal = format_annual_terminal(report)
        assert "2025 · 年度健康报告" in terminal and report["persona"]["title"] in terminal
    finally:
        db.close()

    # Exercise CLI `annual --demo --json` and `annual --demo -o <path>` with isolated demo db.
    monkeypatch.setattr("mi_fitness_mcp.demo.annual_demo_database", lambda year=None: annual_demo_database(year=year or 2025, path=db_path))
    cli_main(["annual", "--demo", "--year", "2025", "--json"])
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["year"] == 2025 and parsed["source"] == "demo" and parsed["persona"]["title"]

    exported = tmp_path / "cli-2025.html"
    cli_main(["annual", "--demo", "--year", "2025", "--theme", "paper", "-o", str(exported)])
    cli_out = capsys.readouterr().out
    assert exported.is_file() and str(exported.resolve()) in cli_out


@pytest.mark.asyncio
async def test_mcp_get_annual_report_and_prompt(tmp_path, monkeypatch):
    db = annual_demo_database(year=2025, path=tmp_path / "mcp_annual.db")
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "query_service", AnalyticsService(db, DEMO_USER_ID))
    monkeypatch.setattr(server, "demo_mode", True)
    monkeypatch.setattr(server, "agent_mode", False)
    server.clear_caches()
    try:
        tools = await server.list_tools()
        spec = next((t for t in tools if t.name == "get_annual_report"), None)
        assert spec is not None
        assert not spec.annotations.read_only_hint and spec.annotations.destructive_hint
        assert not spec.annotations.idempotent_hint and not spec.annotations.open_world_hint
        assert spec.output_schema is not None
        # Pure English tool description & properties (compatible with existing bilingual contract).
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in (spec.description or ""))

        res = await server._on_call_tool(
            None,
            SimpleNamespace(name="get_annual_report", arguments={"year": 2025, "detail": "summary"}),
        )
        assert not res.is_error
        payload = res.structured_content
        assert payload["status"] == "ok"
        assert payload["data"]["year"] == 2025
        # Compact MCP payload must never embed raw HTML or the 365-day heatmap array.
        raw_text = res.content[0].text
        assert "<!doctype html>" not in raw_text.lower()
        assert "heatmap" not in payload["data"]["activity"]
        assert len(raw_text.encode("utf-8")) < 16_000

        # save_html=True writes standalone file inside the confined local reports dir and returns metadata only.
        reports_dir = tmp_path / "reports"
        monkeypatch.setattr(server, "_annual_reports_dir", lambda: reports_dir)
        res_save = await server._on_call_tool(
            None,
            SimpleNamespace(
                name="get_annual_report",
                arguments={"year": 2025, "save_html": True, "output_path": "mcp-2025.html", "theme": "paper"},
            ),
        )
        assert not res_save.is_error
        out_html = reports_dir / "mcp-2025.html"
        assert out_html.is_file()
        export_meta = res_save.structured_content["data"]["html_export"]
        assert export_meta["filename"] == "mcp-2025.html"
        assert export_meta["path"] == str(out_html.resolve())
        assert export_meta["theme"] == "paper"
        assert "<!doctype html>" not in res_save.content[0].text.lower()

        # P0-1: MCP must reject traversal, outside absolute paths, and Windows UNC/network paths.
        outside_path = tmp_path / "outside.html"
        for bad_path in (
            str(outside_path),
            "../outside.html",
            r"\\attacker.invalid\share\report.html",
            "//attacker.invalid/share/report.html",
        ):
            bad_res = await server._on_call_tool(
                None,
                SimpleNamespace(
                    name="get_annual_report",
                    arguments={"year": 2025, "save_html": True, "output_path": bad_path},
                ),
            )
            assert bad_res.is_error
            assert bad_res.structured_content["error_code"] == "invalid_argument"
        assert not outside_path.exists()

        # P1-3: Unbounded step_goal must fail cleanly as invalid_argument rather than OverflowError.
        huge_goal = await server._on_call_tool(
            None,
            SimpleNamespace(name="get_annual_report", arguments={"year": 2025, "step_goal": 10**400}),
        )
        assert huge_goal.is_error
        assert huge_goal.structured_content["error_code"] == "invalid_argument"

        # annual_review prompt validates year and returns instructions.
        prompt = await server._on_get_prompt(None, SimpleNamespace(name="annual_review", arguments={"year": "2025"}))
        assert "get_annual_report(year=2025" in prompt.messages[0].content.text
        with pytest.raises(ValueError):
            await server._on_get_prompt(None, SimpleNamespace(name="annual_review", arguments={"year": "20"}))

        # Compact helper keeps payload tight and omits duplicated activity.seasons in summary mode.
        compact_summary = compact_report_for_mcp(build_annual_report(AnalyticsService(db, DEMO_USER_ID), year=2025), detail="summary")
        assert "monthly" not in compact_summary["activity"]
        assert "seasons" not in compact_summary["activity"]
        assert len(compact_summary["seasons"]) == 4
    finally:
        server.clear_caches()
        db.close()


@pytest.mark.asyncio
async def test_agent_annual_review_only_recommends_available_tools(monkeypatch):
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.setattr(server, "local_today_str", lambda: "2026-03-05")
    tools = {t.name for t in await server.list_tools()}
    assert {"get_period_report", "query_metric_series"} <= tools and "get_annual_report" not in tools

    async def prompt(args):
        result = await server._on_get_prompt(None, SimpleNamespace(name="annual_review", arguments=args))
        return result.messages[0].content.text

    text = await prompt({})
    assert 'get_period_report(start_date="2026-01-01", end_date="2026-03-05"' in text
    assert "get_annual_report" not in text and "save_html" not in text
    assert 'end_date="2024-12-31"' in await prompt({"year": "2024"})
    assert "尚未开始" in await prompt({"year": "2027"})


def test_rest_annual_report_json_and_nonce_csp_html(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        r_json = client.get("/api/annual-report", params={"theme": "moonlight", "detail": "summary"})
        assert r_json.status_code == 200
        body = r_json.json()
        assert body["status"] == "ok" and body["data"]["persona"]["title"]

        r_html = client.get("/api/annual-report/html", params={"theme": "paper", "download": "true"})
        assert r_html.status_code == 200
        assert r_html.headers["content-type"].startswith("text/html")
        assert 'attachment; filename="mi-fitness-annual-' in r_html.headers.get("content-disposition", "")
        csp = r_html.headers.get("content-security-policy", "")
        nonce_match = re.search(r"script-src 'nonce-([^']+)'", csp)
        assert nonce_match is not None
        script = re.search(r'<script nonce="([^"]+)">(.*?)</script>', r_html.text, re.S)
        assert script and script[1] == nonce_match[1]
        digest = base64.b64encode(hashlib.sha256(script[2].encode()).digest()).decode()
        dashboard_csp = client.get("/dashboard").headers["content-security-policy"]
        assert f"'sha256-{digest}'" in dashboard_csp and f"'sha256-{digest}'" in r_html.text
        assert "'unsafe-inline'" not in dashboard_csp.split("script-src")[1].split(";")[0]
        assert 'data-theme="paper"' in r_html.text

        bad = client.get("/api/annual-report", params={"theme": "unknown"})
        assert bad.status_code == 400
        # P1-3: huge step_goal returns 422 rather than OverflowError HTTP 500.
        for endpoint in ("/api/annual-report", "/api/annual-report/html", "/api/records"):
            ov = client.get(endpoint, params={"step_goal": str(10**400)})
            assert ov.status_code == 422


def test_export_html_blocks_dangling_and_default_symlinks_and_unc(tmp_path):
    db = Database(tmp_path / "empty.db")
    try:
        report = build_annual_report(AnalyticsService(db, "u1"), year=2025)
    finally:
        db.close()

    for unc in (r"\\nonexistent.invalid\share\report.html", "//nonexistent.invalid/share/report.html"):
        with pytest.raises(ValueError, match="network or device"):
            _validate_html_output_path(unc)

    dangling_target = tmp_path / "escaped.txt"
    dangling_link = tmp_path / "dangling.html"
    try:
        dangling_link.symlink_to(dangling_target)
    except OSError:
        pytest.skip("OS does not permit creating symlinks in this environment")

    with pytest.raises(ValueError, match="symlink"):
        export_annual_html(report, dangling_link)
    assert not dangling_target.exists()

    # Default output path inside data_dir/reports must also refuse a dangling symlink.
    data_dir = tmp_path / "data"
    reports_dir = data_dir / "reports"
    reports_dir.mkdir(parents=True)
    default_link = reports_dir / "mi-fitness-annual-2025.html"
    default_target = tmp_path / "default_escaped.txt"
    default_link.symlink_to(default_target)
    with pytest.raises(ValueError, match="symlink"):
        export_annual_html(report, None, data_dir=data_dir)
    assert not default_target.exists()


def test_cli_annual_handles_missing_or_outdated_db_cleanly(tmp_path, monkeypatch, capsys):
    old_db = tmp_path / "v5.db"
    conn = sqlite3.connect(old_db)
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()
    cfg = SimpleNamespace(database_path=old_db, timezone="Asia/Shanghai")
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda local_only=True: (cfg, "u1", None))
    with pytest.raises(SystemExit) as exc:
        cli_main(["annual", "--year", "2025"])
    assert exc.value.code == 1
    assert "doctor --offline" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc2:
        cli_main(["annual", "--demo", "--year", "2025", "--step-goal", str(MAX_STEP_GOAL + 1)])
    assert exc2.value.code == 1


def test_resolve_target_year_ignores_future_records_and_malformed_legacy_dates(tmp_path, monkeypatch):
    db = Database(tmp_path / "years.db")
    try:
        db.upsert("daily_activity", [
            DailyActivity(id="a24", date="2024-06-01", steps=6000, distance_m=4000, active_kcal=200, **BASE),
            DailyActivity(id="a26", date="2026-06-01", steps=7000, distance_m=4800, active_kcal=230, **BASE),
            DailyActivity(id="a27", date="2027-01-01", steps=8000, distance_m=5400, active_kcal=260, **BASE),
        ])
        # Inject malformed calendar dates directly into SQLite to simulate legacy corruption.
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO daily_activity (id, user_id, provider, source_type, date, steps, distance_m, active_kcal, steps_recorded) "
                "VALUES ('bad_act', 'u1', 'mi_fitness', 'cloud_session', '2026-02-30', 5000, 3200, 180, 1)"
            )
            conn.execute(
                "INSERT INTO workouts (id, user_id, provider, source_type, workout_id, activity_type, start_at, end_at, duration_minutes) "
                "VALUES ('bad_wk', 'u1', 'mi_fitness', 'cloud_session', 'bad_wk', 'running', '2026-02-30T08:00:00+08:00', '2026-02-30T08:30:00+08:00', 30)"
            )
            conn.execute(
                "INSERT INTO body_measurements (id, user_id, provider, source_type, timestamp, weight_kg) "
                "VALUES ('bad_bm', 'u1', 'mi_fitness', 'cloud_session', '2026-02-30T07:00:00+08:00', 70.0)"
            )
            conn.commit()
        svc = AnalyticsService(db, "u1")
        monkeypatch.setattr("mi_fitness_mcp.annual.metrics.local_today_str", lambda: "2026-12-27")
        year, resolution = resolve_target_year(svc, None)
        assert year == 2026 and resolution == "current_year"
        report = build_annual_report(svc, year=2026)
        assert report["activity"]["recorded_days"] == 1
        assert report["activity"]["total_steps"] == 7000
        assert report["workouts"]["has_data"] is False
        assert report["vitals"]["body"]["has_data"] is False
    finally:
        db.close()


def test_annual_demo_data_dst_safe_under_america_los_angeles(tmp_path):
    db = Database(tmp_path / "dst.db")
    try:
        with reporting_time("America/Los_Angeles"):
            generate_annual_demo_data(db, year=2025, seed=1024)
            svc = AnalyticsService(db, DEMO_USER_ID)
            report = build_annual_report(svc, year=2025, source="demo")
            assert report["sleep"]["overlap_uncertain_days"] == 0
            assert report["sleep"]["total_sleep_days"] >= 300
    finally:
        db.close()


def test_persona_thresholds_terminal_bed_date_and_zero_step_consistency(tmp_path):
    # 1. Short regular sleeper (4h/night) must NOT win deep_tide_sleeper; late riser (22:00->10:30) must NOT win dawn_walker.
    db1 = Database(tmp_path / "short_sleep.db")
    try:
        sessions = []
        for i in range(1, 21):
            bed = datetime(2025, 3, i, 23, 30, tzinfo=TZ_SH)
            wake = bed + timedelta(minutes=260)
            sessions.append(_sleep(f"s{i}", bed, wake, asleep=240, awake=20, score=88))
        db1.upsert("sleep", sessions)
        with reporting_time("Asia/Shanghai"):
            rep = build_annual_report(AnalyticsService(db1, "u1"), year=2025)
            assert rep["persona"]["id"] != "deep_tide_sleeper"
            # Format terminal uses bed_date (2025-03-20), not wake_date (2025-03-21).
            term = format_annual_terminal(rep)
            assert "最晚合眼 2025-03-20 · 23:30" in term
            # Single-season data should not advertise "1 季流年".
            ms_ch = next((c for c in rep["chapters"] if c["id"] == "milestones"), None)
            if ms_ch is not None:
                assert ms_ch["hero_unit"] != "季流年"
    finally:
        db1.close()

    db2 = Database(tmp_path / "late_wake.db")
    try:
        sessions = []
        for i in range(1, 21):
            bed = datetime(2025, 4, i, 22, 0, tzinfo=TZ_SH)
            wake = bed + timedelta(hours=12, minutes=30)
            sessions.append(_sleep(f"w{i}", bed, wake, asleep=400, awake=350, score=75, with_stages=False))
        db2.upsert("sleep", sessions)
        with reporting_time("Asia/Shanghai"):
            rep = build_annual_report(AnalyticsService(db2, "u1"), year=2025)
            assert rep["persona"]["id"] != "dawn_walker"
    finally:
        db2.close()

    # 2. Recorded 0-step days must not produce peak_steps=0 milestone or "共 0 步" persona reason;
    # abnormal-HR-only data must not produce companion_days > 0 with 0 available_dimensions.
    db3 = Database(tmp_path / "zeros.db")
    try:
        db3.upsert("daily_activity", [
            DailyActivity(id=f"z{i}", date=f"2025-05-{i:02d}", steps=0, distance_m=0, active_kcal=0, **BASE) for i in range(1, 16)
        ])
        rep = build_annual_report(AnalyticsService(db3, "u1"), year=2025)
        assert all(m["id"] != "peak_steps" for m in rep["milestones"])
        assert not any("共 0 步" in r for r in rep["persona"]["evidence_reasons"])
    finally:
        db3.close()

    db4 = Database(tmp_path / "abn_only.db")
    try:
        ts = datetime(2025, 6, 1, 12, 0, tzinfo=TZ_SH)
        db4.upsert("abnormal_heart_beat", [
            AbnormalHeartBeatEvent(id="ab1", event_id="ab1", start_at=ts, end_at=ts + timedelta(seconds=30), duration_seconds=30, **BASE)
        ])
        rep = build_annual_report(AnalyticsService(db4, "u1"), year=2025)
        assert rep["overview"]["companion_days"] == 0 and rep["overview"]["available_dimensions"] == []
    finally:
        db4.close()


def test_renderer_light_contrast_all_emblems_and_nan_rejection(tmp_path):
    with pytest.raises(ValueError):
        _safe_json_for_script({"bad": float("nan")})

    db = annual_demo_database(year=2025, path=tmp_path / "r_demo.db")
    try:
        rep = build_annual_report(AnalyticsService(db, DEMO_USER_ID), year=2025, source="demo")
        html_doc = render_annual_html(rep, theme="paper")
        assert 'html[data-theme="paper"] .persona-shell' in html_doc
        for kind in ("crescent", "sunrise", "wind", "compass", "tide", "ripple"):
            assert f"kind==='{kind}'" in html_doc or f"kind === '{kind}'" in html_doc
        assert "540,692,860" in html_doc or "540, 692, 860" in html_doc
    finally:
        db.close()


def test_rest_annual_report_scope_enforcement_and_account_isolation(tmp_path, monkeypatch):
    from mi_fitness_mcp import config as config_module
    from mi_fitness_mcp.api import _context as ctx_mod
    from mi_fitness_mcp.security import api_key_id

    db_path = tmp_path / "multi.db"
    cfg_path = tmp_path / "config.json"
    alice_narrow = "mif_sk_" + "a1" * 20
    alice_read = "mif_sk_" + "a2" * 20
    bob_read = "mif_sk_" + "b1" * 20
    db = Database(db_path)
    try:
        db.upsert("daily_activity", [
            DailyActivity(id="a1", date="2025-07-01", steps=11111, distance_m=7800, active_kcal=360, provider="mi_fitness", source_type="cloud_session", user_id="alice"),
            DailyActivity(id="b1", date="2025-07-01", steps=22222, distance_m=15000, active_kcal=680, provider="mi_fitness", source_type="cloud_session", user_id="bob"),
        ])
        with db._write_connection() as conn:
            for key_val, uid, scopes in (
                (alice_narrow, "alice", '["read:daily_activity"]'),
                (alice_read, "alice", '["read"]'),
                (bob_read, "bob", '["read"]'),
            ):
                conn.execute(
                    "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, scopes) "
                    "VALUES (?, 'test', ?, '', 'cn', '2025-01-01T00:00:00+00:00', ?)",
                    (api_key_id(key_val), uid, scopes),
                )
            conn.commit()
    finally:
        db.close()

    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "static-master-key-123456")
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.setattr(config_module, "get_config_path", lambda: cfg_path)
    config_module.save_config(config_module.Config(database_path=db_path))
    secrets_map = {
        api_key_id(alice_narrow): "tok_a",
        api_key_id(alice_read): "tok_a",
        api_key_id(bob_read): "tok_b",
    }
    monkeypatch.setattr(ctx_mod, "load_api_key_secret", lambda k: secrets_map.get(k))

    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        # Narrow read:daily_activity key must receive 403 even with invalid theme param.
        assert client.get("/api/annual-report", params={"year": 2025, "theme": "bad"}, headers={"X-API-Key": alice_narrow}).status_code == 403
        assert client.get("/api/annual-report/html", params={"year": 2025}, headers={"X-API-Key": alice_narrow}).status_code == 403

        ra = client.get("/api/annual-report", params={"year": 2025}, headers={"X-API-Key": alice_read})
        rb = client.get("/api/annual-report", params={"year": 2025}, headers={"X-API-Key": bob_read})
        assert ra.status_code == 200 and rb.status_code == 200
        assert ra.json()["data"]["activity"]["total_steps"] == 11111
        assert rb.json()["data"]["activity"]["total_steps"] == 22222

        ha = client.get("/api/annual-report/html", params={"year": 2025}, headers={"X-API-Key": alice_read})
        hb = client.get("/api/annual-report/html", params={"year": 2025}, headers={"X-API-Key": bob_read})
        assert ha.status_code == 200 and hb.status_code == 200
        assert "11,111" in ha.text and "22,222" not in ha.text
        assert "22,222" in hb.text and "11,111" not in hb.text


@pytest.mark.parametrize("annual", [True, False])
def test_annual_and_overview_use_one_snapshot(tmp_path, monkeypatch, annual):
    from contextlib import closing

    path = tmp_path / "compound.db"
    day = "2025-06-02"
    with closing(Database(path)) as db, closing(Database(path)) as writer:
        svc = AnalyticsService(db, "u1")
        db.upsert("daily_activity", [_activity(day, 100)])
        original = db.daily_activity_days

        def interrupt(*args, **kwargs):
            rows = original(*args, **kwargs)
            monkeypatch.setattr(db, "daily_activity_days", original)
            writer.upsert("daily_activity", [_activity(day, 200)])
            writer.upsert("sleep", [_sleep(
                "late", datetime(2025, 6, 1, 22, tzinfo=TZ_SH), datetime(2025, 6, 2, 6, tzinfo=TZ_SH),
            )])
            return rows

        def read():
            if annual:
                r = build_annual_report(svc, year=2025)
                return r["activity"]["total_steps"], r["sleep"]["has_data"]
            r = svc.get_overview(day)
            return r["today"]["steps"], r["sleep_last_night"] is not None

        monkeypatch.setattr(db, "daily_activity_days", interrupt)
        assert read() == (100, False)
        assert read() == (200, True)
