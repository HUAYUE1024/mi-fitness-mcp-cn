"""End-to-end checks for the sync → storage → analytics path, run on deterministic demo data."""

import time
from datetime import date, timedelta

import pytest

from mi_fitness_mcp.demo import DEMO_USER_ID, generate_demo_data
from mi_fitness_mcp.models import DATA_TYPES, DailyActivity
from mi_fitness_mcp.services.analytics import AnalyticsService, _circular_mean_minutes
from mi_fitness_mcp.services.query_service import SERIES_METRICS
from mi_fitness_mcp.storage import Database

END = date(2025, 6, 30)
START = (END - timedelta(days=89)).isoformat()
LAST = END.isoformat()


def test_circular_mean_antipodal_fallback_is_deterministic():
    assert _circular_mean_minutes([22 * 60, 10 * 60]) == _circular_mean_minutes([10 * 60, 22 * 60]) == 960.0
    assert _circular_mean_minutes([22 * 60, 10 * 60, 4 * 60]) == pytest.approx(
        _circular_mean_minutes([4 * 60, 22 * 60, 10 * 60])
    )


@pytest.fixture(scope="module")
def svc(tmp_path_factory):
    db = Database(tmp_path_factory.mktemp("demo") / "demo.db")
    generate_demo_data(db, days=90, seed=7, end=END)
    return AnalyticsService(db, DEMO_USER_ID)


def test_demo_is_idempotent_and_deterministic(tmp_path):
    db = Database(tmp_path / "d.db")
    first = generate_demo_data(db, days=14, seed=1, end=END)
    again = generate_demo_data(db, days=14, seed=1, end=END)
    assert all(first[t]["added"] > 0 for t in ("daily_activity", "heart_rate", "sleep"))
    assert all(s["added"] == 0 and s["updated"] == 0 for s in again.values())


def test_every_data_type_has_demo_coverage(svc):
    covered = {c["data_type"] for c in svc.get_data_coverage()}
    assert covered >= set(DATA_TYPES) - {"abnormal_heart_beat"}  # 异常心跳是低概率事件


def test_gap_report_on_entire_calendar_returns_intervals_without_expanding_days(monkeypatch, svc):
    present = [LAST, START, LAST]  # Unsorted results with a duplicate.
    monkeypatch.setattr(svc.db, "distinct_dates", lambda *args: present)
    first = date.fromisoformat(START)
    start = time.perf_counter()
    (item,) = svc.find_data_gaps("0001-01-01", "9999-12-31", ["daily_activity"])
    assert time.perf_counter() - start < 0.5
    assert item["days_in_range"] == date.max.toordinal()
    assert item["days_with_data"] == 2
    assert item["missing_days"] == date.max.toordinal() - 2
    assert item["gaps"] == [
        {"start_date": "0001-01-01", "end_date": (first - timedelta(days=1)).isoformat(),
         "days": first.toordinal() - 1},
        {"start_date": (first + timedelta(days=1)).isoformat(),
         "end_date": (END - timedelta(days=1)).isoformat(), "days": (END - first).days - 1},
        {"start_date": (END + timedelta(days=1)).isoformat(), "end_date": "9999-12-31",
         "days": date.max.toordinal() - END.toordinal()},
    ]


def test_every_series_metric_returns_points(svc):
    for metric in SERIES_METRICS:
        series = svc.get_metric_series(metric, START, LAST)
        if metric == "nap_sleep_minutes":
            # Synthetic demo data has nightly main sleep only; nap_sleep_minutes is tested in test_sleep_total_v1045.py.
            assert isinstance(series, list)
            continue
        assert series, f"{metric} 没有数据点"
        assert all(isinstance(p["value"], (int, float)) for p in series)


def test_weekly_and_monthly_series_bucket_correctly(svc):
    weekly = svc.get_metric_series("steps", START, LAST, "week")
    assert all(date.fromisoformat(p["date"]).weekday() == 0 for p in weekly)  # 周一起算
    monthly = svc.get_metric_series("steps", START, LAST, "month")
    assert [p["date"][8:] for p in monthly] == ["01"] * len(monthly)
    assert sum(p["value"] for p in monthly) == sum(
        p["value"] for p in svc.get_metric_series("steps", START, LAST)
    )


def test_latest_aggregation_is_no_longer_silently_sum(svc):
    latest = svc.get_metric_series("weight_kg", START, LAST, "month", "latest")
    summed = svc.get_metric_series("weight_kg", START, LAST, "month", "sum")
    assert latest[0]["value"] < 100 < summed[0]["value"]  # 求和会得到上百公斤


def test_invalid_series_arguments_raise(svc):
    with pytest.raises(ValueError):
        svc.get_metric_series("nope", START, LAST)
    with pytest.raises(ValueError):
        svc.get_metric_series("steps", START, LAST, "year")
    with pytest.raises(ValueError):
        svc.get_metric_series("steps", START, LAST, "day", "median")


def test_period_report_compares_with_previous_equal_window(svc):
    week_start = (END - timedelta(days=6)).isoformat()
    report = svc.get_period_report(week_start, LAST)
    assert report["period"]["days"] == 7
    assert report["previous_period"]["end_date"] == (END - timedelta(days=7)).isoformat()
    assert report["metrics"]["total_steps"] > 0
    assert "total_steps" in report["change_pct"]
    assert report["coverage"]["current"]["heart_rate_samples"] > 0
    with pytest.raises(ValueError):
        svc.get_period_report(LAST, week_start)


def test_daily_comparison_aligns_windows_excludes_naps_and_preserves_gaps(tmp_path):
    from mi_fitness_mcp.models import SleepSession

    db = Database(tmp_path / "compare.db")
    try:
        svc = AnalyticsService(db, "u")

        def sleep(key, start, end, minutes, nap=False):
            return SleepSession(
                id=key, sleep_id=key, user_id="u", provider="mi_fitness", source_type="cloud_session",
                start_at=start, end_at=end, duration_minutes=minutes, time_asleep_minutes=minutes,
                time_awake_minutes=0, is_nap=nap,
            )

        db.upsert("sleep", [
            sleep("prior", "2024-02-28T23:00", "2024-02-29T06:00", 420),
            sleep("night", "2024-02-29T23:00", "2024-03-01T07:00", 480),
            sleep("second", "2024-03-01T07:30", "2024-03-01T09:30", 120),
            sleep("nap", "2024-03-02T12:00", "2024-03-02T12:30", 30, True),
        ])
        r = svc.get_period_report("2024-03-01", "2024-03-02", chart_metric="all")
        assert r["daily"]["sleep_minutes"]["current"] == [300, None]
        assert r["daily"]["sleep_minutes"]["previous"] == [None, 420]
        assert r["metrics"]["avg_sleep_minutes"] == 300
        assert r["sleep"]["avg_asleep_minutes"] == 300 and r["sleep"]["nights"] == 1
        assert r["daily"]["workout_minutes"]["current"] == [None, None]
        year = svc.get_period_report("2024-01-01", "2024-12-31", chart_metric="steps")
        assert len(year["daily"]["steps"]["current"]) == 366
        with pytest.raises(ValueError, match="366"):
            svc.get_period_report("2024-01-01", "2025-01-01", chart_metric="all")
        assert svc.get_period_report("2024-01-01", "2025-01-01")["period"]["days"] == 367
    finally:
        db.close()


@pytest.mark.parametrize("compare", ["previous_period", "none"])
def test_steps_only_context_matches_full_without_unrelated_reads(svc, compare, monkeypatch):
    args = {"end_date": LAST, "days": 30, "metrics": ["steps"], "compare": compare, "force_refresh": True}
    full = svc.get_health_context(**args, detail="full")

    def unexpected(*args, **kwargs):
        pytest.fail("steps-only request read unrelated data")

    monkeypatch.setattr(svc.db, "period_workout_stats", unexpected)
    monkeypatch.setattr(svc.db, "period_heart_rate_totals", unexpected)
    monkeypatch.setattr(svc, "get_sleep_sessions", unexpected)
    monkeypatch.setattr(svc, "_daily_stats", unexpected)
    for detail in ("full", "compact", "summary"):
        result = svc.get_health_context(**args, detail=detail)
        for key in ("period", "metrics", "evidence", "highlights"):
            assert result[key] == full[key]
        assert result.get("previous_period") == full.get("previous_period")


def test_monthly_report_weights_samples_before_rounding_and_clips_chart_edges(tmp_path, monkeypatch):
    from mi_fitness_mcp.models import HeartRateSample, SpO2Sample, StressSample

    db = Database(tmp_path / "months.db")
    try:
        svc = AnalyticsService(db, "u")
        days = ("01-01", "02-29", "05-15", "05-16", "05-16", "07-31")
        samples = [
            {"id": str(i), "user_id": "u", "provider": "mi_fitness", "source_type": "cloud_session",
             "timestamp": f"2024-{day}T12:0{i}:00"} for i, day in enumerate(days)
        ]
        db.upsert("heart_rate", [
            HeartRateSample(**s, bpm=v, sample_type="resting")
            for s, v in zip(samples, (95, 61, 60, 60, 60, 95), strict=True)
        ])
        db.upsert("stress", [
            StressSample(**s, stress_score=v, level="low")
            for s, v in zip(samples, (90, 1, 0, 0, 0, 90), strict=True)
        ])
        db.upsert("spo2", [
            SpO2Sample(**s, spo2_pct=v) for s, v in zip(samples, (60, 97, 96, 96, 96, 60), strict=True)
        ])
        span = ("2024-01-02", "2024-07-30")
        report = svc.get_period_report(*span)
        metrics = report["metrics"]
        assert metrics["avg_heart_rate"] == 60.3 and metrics["avg_resting_heart_rate"] == 60.33
        assert metrics["avg_spo2"] == 96.3 and metrics["min_spo2"] == 96
        assert metrics["avg_stress"] == 0.3
        assert report["coverage"]["current"]["stress_samples"] == 4
        svc.clear_cache()
        assert svc.get_period_report(*span, for_dashboard=True) == report
        assert svc.get_dashboard_metrics(*span) == {
            "avg_daily_steps": None, "min_spo2": 96, "avg_stress": 0.3,
        }
        summary = svc.get_heart_rate_summary(*span)
        assert summary["overall"]["avg"] == 60.2  # Summary historically uses Python round, unlike SQL.
        monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
        assert svc.get_period_report(*span) == report
        assert svc.get_heart_rate_summary(*span) == summary
    finally:
        db.close()


def test_report_does_not_compare_partial_activity_periods(tmp_path):
    db = Database(tmp_path / "report.db")
    try:
        def row(day, steps):
            return DailyActivity(
                id=day, user_id="u", provider="mi_fitness", source_type="cloud_session",
                date=day, steps=steps, distance_m=0, active_kcal=0,
            )

        svc = AnalyticsService(db, "u")
        assert svc.get_period_report("2026-04-03", "2026-04-04")["metrics"]["total_steps"] is None
        db.upsert("daily_activity", [row("2026-04-01", 4000), row("2026-04-02", 5000), row("2026-04-03", 0)])
        report = svc.get_period_report("2026-04-03", "2026-04-04")
        assert report["coverage"]["current"]["activity_days"] == 1  # A recorded zero isn't missing.
        assert report["coverage"]["previous"]["activity_days"] == 2
        assert report["metrics"]["total_steps"] == 0
        assert report["metrics"]["avg_daily_steps"] == 0
        assert report["coverage"]["activity_comparable"] is False
        assert "total_steps" not in report["change_pct"]
        db.upsert("daily_activity", [row("2026-04-04", 2000)])
        complete = svc.get_period_report("2026-04-03", "2026-04-04")
        assert complete["coverage"]["activity_comparable"] is True
        assert complete["change_pct"]["total_steps"] == pytest.approx(-77.8, abs=0.05)
    finally:
        db.close()


def test_sleep_summary_handles_midnight_bedtimes(svc):
    summary = svc.get_sleep_summary(START, LAST)
    assert summary["nights"] > 50
    assert 5 * 60 < summary["avg_asleep_minutes"] < 9 * 60
    # 演示入睡时间在 22:20~00:50 之间；若直接对钟点取平均，跨零点会算出 ~12:00
    hour = int(summary["avg_bedtime"][:2])
    assert hour >= 22 or hour <= 1
    assert abs(sum(summary["stage_share_pct"].values()) - 100) < 1


def test_heart_rate_summary_zones_cover_all_passive_samples(svc):
    result = svc.get_heart_rate_summary(START, LAST)
    passive = svc.db.count("heart_rate", DEMO_USER_ID, START, LAST)
    assert sum(result["zone_samples"].values()) <= passive
    assert result["days"] and result["days"][0]["resting_bpm"]


def test_overview_and_records(svc):
    overview = svc.get_overview(LAST)
    assert overview["date"] == LAST and overview["last_7_days"]["days_with_data"] > 0
    records = svc.get_personal_records(step_goal=1)
    assert records["most_steps_day"]["steps"] >= records["step_goal"]
    assert records["longest_goal_streak_days"] >= 1


@pytest.mark.parametrize("scope", ["main", "total"])
def test_context_reuses_primary_days_for_gaps_without_a_second_scan(tmp_path, scope, monkeypatch):
    from contextlib import closing

    with closing(Database(tmp_path / "gaps.db")) as db:
        generate_demo_data(db, days=14, seed=7, end=END)
        db.record_sync_failure(DEMO_USER_ID, "sleep", LAST, LAST, "incomplete_page")
        q = AnalyticsService(db, DEMO_USER_ID)
        types = ["stress", "sleep", "heart_rate", "daily_activity", "spo2"]
        expected = q.find_data_gaps(START, LAST, types, primary_only=True, sleep_scope=scope)
        metrics = ["stress", "sleep", "heart_rate", "steps", "spo2"]
        args = {"start_date": START, "end_date": LAST, "metrics": metrics, "sleep_scope": scope}
        assert "gaps" not in q.get_period_report(**args, compare=False)
        reads = []
        fetch = q._sleep_inputs

        def count(start, end):
            reads.append((start, end))
            return fetch(start, end)

        monkeypatch.setattr(q, "_sleep_inputs", count)
        result = q.get_health_context(**args, compare="none", force_refresh=True)
        assert reads == [(START, LAST)]
        assert result["gaps"] == [
            {"data_type": g["data_type"], "missing_days": g["missing_days"], "ranges": g["gaps"]}
            for g in expected
        ]
        assert result["gaps"][1]["ranges"][-1]["end_date"] == LAST
        assert "gaps" not in q.get_period_report(**args, compare=False)
        assert "gaps" not in q.get_health_context(**args, compare="none", detail="summary")


def test_find_data_gaps_merges_consecutive_days(tmp_path):
    db = Database(tmp_path / "g.db")
    generate_demo_data(db, days=10, seed=3, end=END)
    svc = AnalyticsService(db, DEMO_USER_ID)
    (report,) = svc.find_data_gaps("2025-06-01", "2025-06-30", ["sleep"])
    # 睡眠归属起床当天：最近 10 晚是 6/21~6/30 入睡，6/22~7/1 醒来，所以 6/1~6/21 是一个缺口区间
    assert report["gaps"][0] == {"start_date": "2025-06-01", "end_date": "2025-06-21", "days": 21}
    with pytest.raises(ValueError):
        svc.find_data_gaps("2025-06-01", "2025-06-30", ["bogus"])


def test_multi_device_steps_are_not_double_counted(tmp_path):
    from mi_fitness_mcp.models import DailyActivity

    db = Database(tmp_path / "m.db")
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u", "date": "2025-04-01"}
    db.upsert(
        "daily_activity",
        [
            DailyActivity(id="a", device_id="band", steps=1000, distance_m=700, active_kcal=40, **base),
            DailyActivity(id="b", device_id="watch", steps=1200, distance_m=800, active_kcal=45, **base),
        ],
    )
    (day,) = AnalyticsService(db, "u").get_daily_summaries("2025-04-01", "2025-04-01")
    assert day["steps"] == 1200


@pytest.mark.parametrize("seed", range(40))
def test_demo_generation_never_violates_model_constraints(tmp_path, seed):
    """回归：随机值（如活动卡路里）曾在步数很少的日子里算出负数，导致 API 启动即崩溃。"""
    generate_demo_data(Database(tmp_path / f"{seed}.db"), days=120, seed=seed, end=END)


def test_sleep_is_filed_under_the_day_you_wake_up(tmp_path):
    """回归：按入睡日归属时，0:08 入睡与 23:21 入睡的两晚落在同一天，被加成 16 小时。"""
    from datetime import datetime, timedelta, timezone

    from mi_fitness_mcp.models import SleepSession

    tz = timezone(timedelta(hours=8))
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u"}

    def night(sid, bed, wake):
        asleep = int((wake - bed).total_seconds() // 60)
        return SleepSession(id=sid, sleep_id=sid, start_at=bed, end_at=wake, duration_minutes=asleep,
                            time_asleep_minutes=asleep, time_awake_minutes=0, **base)

    db = Database(tmp_path / "s.db")
    db.upsert("sleep", [
        night("a", datetime(2026, 11, 2, 0, 8, tzinfo=tz), datetime(2026, 11, 2, 9, 12, tzinfo=tz)),
        night("b", datetime(2026, 11, 2, 23, 21, tzinfo=tz), datetime(2026, 11, 3, 7, 14, tzinfo=tz)),
    ])
    series = AnalyticsService(db, "u").get_metric_series("sleep_minutes", "2026-11-02", "2026-11-03")
    assert [(p["date"], p["value"]) for p in series] == [("2026-11-02", 544), ("2026-11-03", 473)]
    db.close()


def test_personal_records_keeps_ongoing_streak_with_partial_today_and_validates_goal(tmp_path, monkeypatch):
    from mi_fitness_mcp.models import DailyActivity
    from mi_fitness_mcp.services import analytics as analytics_mod

    monkeypatch.setattr(analytics_mod, "local_today_str", lambda: "2026-04-10")
    db = Database(tmp_path / "streak.db")
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u"}
    db.upsert(
        "daily_activity",
        [
            DailyActivity(id="d1", date="2026-04-08", steps=9000, distance_m=6000, active_kcal=300, **base),
            DailyActivity(id="d2", date="2026-04-09", steps=8500, distance_m=5800, active_kcal=280, **base),
            # Morning partial steps today (< 8000) must NOT wipe yesterday's active 2-day streak.
            DailyActivity(id="d3", date="2026-04-10", steps=2500, distance_m=1700, active_kcal=90, **base),
        ],
    )
    svc = AnalyticsService(db, "u")
    rec = svc.get_personal_records(step_goal=8000)
    assert rec["current_goal_streak_days"] == 2
    assert rec["longest_goal_streak_days"] == 2

    with pytest.raises(ValueError, match="step_goal"):
        svc.get_personal_records(step_goal=0)

    # A device clock ahead of the reporting day must neither break nor extend a streak.
    db.upsert(
        "daily_activity",
        [DailyActivity(id=d, date=d, steps=12000, distance_m=8000, active_kcal=400, **base)
         for d in ("2026-04-11", "2026-04-12", "2026-04-13", "2099-01-01")],
    )
    rec2 = svc.get_personal_records(step_goal=8000, force_refresh=True)
    assert rec2 == rec
    monkeypatch.setattr(analytics_mod, "local_today_str", lambda: "2026-04-11")
    rec3 = svc.get_personal_records(step_goal=8000)
    assert rec3["current_goal_streak_days"] == 1 and rec3["longest_goal_streak_days"] == 2
    assert rec3["most_steps_day"]["date"] == "2026-04-11"
    db.close()


def test_metric_series_respects_day_and_week_aggregation(tmp_path):
    from datetime import datetime, timedelta, timezone

    from mi_fitness_mcp.models import HeartRateSample, SpO2Sample

    tz = timezone(timedelta(hours=8))
    db = Database(tmp_path / "series.db")
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u"}
    db.upsert(
        "spo2",
        [
            SpO2Sample(id="s1", timestamp=datetime(2026, 4, 6, 8, 0, tzinfo=tz), spo2_pct=99, **base),
            SpO2Sample(id="s2", timestamp=datetime(2026, 4, 6, 9, 0, tzinfo=tz), spo2_pct=88, **base),
            SpO2Sample(id="s3", timestamp=datetime(2026, 4, 7, 8, 0, tzinfo=tz), spo2_pct=98, **base),
        ],
    )
    db.upsert(
        "heart_rate",
        [
            HeartRateSample(id="h1", timestamp=datetime(2026, 4, 6, 6, 0, tzinfo=tz), bpm=58, sample_type="resting", **base),
            HeartRateSample(id="h2", timestamp=datetime(2026, 4, 6, 12, 0, tzinfo=tz), bpm=52, sample_type="passive", **base),
            HeartRateSample(id="h3", timestamp=datetime(2026, 4, 6, 18, 0, tzinfo=tz), bpm=110, sample_type="passive", **base),
        ],
    )
    svc = AnalyticsService(db, "u")
    day_min = svc.get_metric_series("spo2", "2026-04-06", "2026-04-07", "day", "min")
    assert day_min == [{"date": "2026-04-06", "value": 88}, {"date": "2026-04-07", "value": 98}]

    week_min = svc.get_metric_series("spo2", "2026-04-06", "2026-04-07", "week", "min")
    assert week_min == [{"date": "2026-04-06", "value": 88, "observed_days": 2,
                         "start_date": "2026-04-06", "end_date": "2026-04-07"}]

    # avg_heart_rate with aggregation='min' must NOT secretly filter to sample_type='resting'.
    hr_min = svc.get_metric_series("avg_heart_rate", "2026-04-06", "2026-04-06", "day", "min")
    assert hr_min == [{"date": "2026-04-06", "value": 52}]
    rhr = svc.get_metric_series("resting_heart_rate", "2026-04-06", "2026-04-06", "day", "avg")
    assert rhr == [{"date": "2026-04-06", "value": 58}]
    db.close()


def test_latest_survives_a_repeated_hour_with_more_than_eight_samples(tmp_path):
    from mi_fitness_mcp.models import BodyMeasurement, HeartRateSample

    day = "2026-11-01"
    times = [day + "T01:05:00-05:00", *(day + f"T01:{i}:00-04:00" for i in range(50, 60))]
    meta = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "a"}
    db = Database(tmp_path / "repeated-hour.db")
    try:
        db.upsert("heart_rate", [
            HeartRateSample(id=str(i), timestamp=t, bpm=60 + i, sample_type="resting", **meta)
            for i, t in enumerate(times)
        ])
        db.upsert("body_measurements", [
            BodyMeasurement(id=str(i), timestamp=t, weight_kg=60 + i,
                            bmi=24 if i else None, **meta)
            for i, t in enumerate(times)
        ])
        q = AnalyticsService(db, "a")
        overview = q.get_overview(day)
        assert overview["latest_heart_rate"] == overview["resting_heart_rate"] == 60
        assert overview["latest_weight"]["timestamp"] == times[0]
        assert q.get_body_measurements(day, day, latest_only=True) == [
            {"timestamp": times[0], "weight_kg": 60}
        ]
        assert q.get_period_report(day, day)["metrics"]["weight_kg_end"] == 60
        for metric, value in (("avg_heart_rate", 60), ("weight_kg", 60), ("bmi", 24)):
            assert q.get_metric_series(metric, day, day, aggregation="latest") == [
                {"date": day, "value": value}
            ]
    finally:
        db.close()


def test_circular_sleep_times_null_stages_and_extreme_date_bounds(tmp_path):
    from datetime import datetime, timedelta, timezone

    from mi_fitness_mcp.models import SleepSession

    tz = timezone(timedelta(hours=8))
    db = Database(tmp_path / "circ.db")
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u"}
    db.upsert(
        "sleep",
        [
            SleepSession(
                id="n1", sleep_id="n1",
                start_at=datetime(2026, 4, 1, 17, 30, tzinfo=tz),
                end_at=datetime(2026, 4, 1, 23, 30, tzinfo=tz),
                duration_minutes=360, time_asleep_minutes=360, time_awake_minutes=0, **base,
            ),
            SleepSession(
                id="n2", sleep_id="n2",
                start_at=datetime(2026, 4, 2, 18, 30, tzinfo=tz),
                end_at=datetime(2026, 4, 3, 0, 30, tzinfo=tz),
                duration_minutes=360, time_asleep_minutes=360, time_awake_minutes=0, **base,
            ),
        ],
    )
    # Inject legacy stages="null" directly into SQLite and ensure neither reader crashes.
    with db._get_connection() as conn:
        conn.execute("UPDATE sleep_sessions SET stages = 'null' WHERE id = 'n1'")
        conn.commit()

    svc = AnalyticsService(db, "u")
    sessions = svc.get_sleep_sessions("2026-04-01", "2026-04-03", compact_stages=True)
    assert len(sessions) == 2 and "stages" not in sessions[0]

    summary = svc.get_sleep_summary("2026-04-01", "2026-04-03")
    assert summary["avg_bedtime"] == "18:00"
    assert summary["avg_wake_time"] == "00:00"
    assert summary["bedtime_variability_minutes"] == 30

    with pytest.raises(ValueError, match="bounds"):
        svc.get_period_report("0001-01-01", "0001-01-07")
    with pytest.raises(ValueError, match="bounds"):
        svc.get_overview("0001-01-01")
    db.close()


def test_demo_generates_today_resting_hr_and_survives_large_day_span(tmp_path):
    from datetime import date

    db = Database(tmp_path / "demo_today.db")
    generate_demo_data(db, days=5, seed=42)
    from mi_fitness_mcp.reporting import local_today_str

    today = local_today_str()
    today_worn = db.count("daily_activity", DEMO_USER_ID, today, today)
    assert db.count("heart_rate", DEMO_USER_ID, today, today, where={"sample_type": "resting"}) == today_worn

    db_big = Database(tmp_path / "demo_big.db")
    generate_demo_data(db_big, days=2000, seed=42, end=date(2026, 4, 1))
    assert db_big.count("body_measurements", DEMO_USER_ID, "2020-01-01", "2026-04-01") > 0
    db.close()
    db_big.close()


def test_personal_baseline_excludes_target_and_pairs_only_shared_days(tmp_path):
    from mi_fitness_mcp.models import StressSample

    db = Database(tmp_path / "baseline.db")
    svc = AnalyticsService(db, "test")
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "test"}
    db.upsert("daily_activity", [
        DailyActivity(id=str(i), date=f"2025-06-{i:02}", steps=(i - 1) * 100, distance_m=0, active_kcal=0, **base)
        for i in (*range(1, 9), 30)
    ])
    db.upsert("stress", [
        StressSample(id=str(i), timestamp=f"2025-06-{i:02}T12:00:00", stress_score=85 - i, level="high", **base)
        for i in range(2, 10)
    ])
    result = svc.get_personal_insights(LAST)
    assert result["baseline"]["steps"] == {"value": 2900, "mean": 350, "std": 244.95, "delta": 2550}
    assert {k: result["evidence"]["steps"][k] for k in ("start_date", "end_date", "data_through", "unit", "coverage")} == {
        "start_date": "2025-05-31", "end_date": "2025-06-29", "data_through": "2025-06-08",
        "unit": "steps", "coverage": {"days_in_range": 30, "observed_days": 8, "missing_days": 22, "ratio": 8 / 30},
    }
    assert result["baseline"]["stress"]["delta"] is None
    sleep, steps, workout = result["associations"]
    assert steps["pairs"] == 7 and steps["pearson_r"] is None
    assert result["min_pairs"] == 14 and steps["reason"] == "too_few_pairs"
    assert sleep["pearson_r"] is None and workout["reason"] == "too_few_pairs"
    assert svc.get_personal_insights("2025-06-07")["baseline"]["steps"]["mean"] is None
    db.close()


def test_personal_insights_pair_exercise_with_next_wake_day(svc):
    result = svc.get_personal_insights(LAST, 90)
    workouts = svc.get_metric_series("workout_minutes", START, "2025-06-29")
    sleep = svc.get_metric_series("sleep_minutes", START, "2025-06-29")
    wakes = {row["date"] for row in sleep}
    expected = sum((date.fromisoformat(r["date"]) + timedelta(days=1)).isoformat() in wakes for r in workouts)
    assert result["associations"][2]["pairs"] == expected > 0



def test_workout_zero_requires_all_days_and_same_account(tmp_path):
    db = Database(tmp_path / "proof.db")
    try:
        svc = AnalyticsService(db, "a")
        first, last = "2025-06-01", "2025-06-02"
        for uid, day, source, value in (
            ("b", first, "no_sync_evidence", None),
            ("a", first, "partial_sync", None),
            ("a", last, "synced_empty", 0),
        ):
            db.upsert_with_cursor("workouts", [], uid, completed=(day, day))
            report = svc.get_period_report(first, last, chart_metric="workout_minutes")
            assert report["evidence"]["workout_count"]["source"] == source
            assert report["metrics"] == dict.fromkeys(("workout_count", "workout_minutes", "workout_kcal"), value)
            ctx = svc.get_health_context(start_date=first, end_date=last, compare="none", metrics=["workouts"])
            assert ctx["metrics"]["workouts"]["value"] == value
        assert report["daily"]["workout_minutes"]["current"] == [0, 0]
    finally:
        db.close()


def test_context_history_is_disjoint_opt_in_and_scoped(svc):
    args = {"start_date": "2025-06-01", "end_date": LAST, "compare": "none", "metrics": ["steps", "sleep"], "detail": "full"}
    plain = svc.get_health_context(**args)
    assert not ({"baseline_period", "associations", "previous_period"} & plain.keys())
    assert "heart_rate_samples" not in plain["coverage"]["current"]
    result = svc.get_health_context(**args, include_baseline=True)
    assert result["baseline_period"]["start_date"] == "2025-05-02"
    assert result["baseline_period"]["end_date"] == "2025-05-31"
    assert not result["associations"]
    for name, metric in [("steps", "steps"), ("sleep", "sleep_minutes")]:
        prior = svc.get_metric_series(metric, "2025-05-02", "2025-05-31")
        assert result["metrics"][name]["baseline_mean"] == pytest.approx(
            sum(p["value"] for p in prior) / len(prior), abs=0.051
        )
    assert result["metrics"]["sleep"]["aggregation"] == "mean_main_sleep_by_wake_date"


def test_ongoing_future_and_partial_month(svc, monkeypatch):
    from mi_fitness_mcp.services import query_service

    monkeypatch.setattr(query_service, "local_today_str", lambda: LAST)
    points, ev = svc.get_metric_series_with_evidence("steps", "2025-06-29", "2025-07-02", "month", force_refresh=True)
    assert points[0]["start_date"] == "2025-06-29" and points[0]["end_date"] == LAST
    cov = ev["coverage"]
    assert cov["complete_days"] == cov["denominator_days"] == cov["in_progress_days"] == 1
    assert cov["missing_days"] == 0 and cov["future_days"] == 2
    today = svc.get_health_context(days=1, end_date=LAST, metrics=["steps"], force_refresh=True)
    assert today["metrics"]["steps"]["quality"] == "in_progress"
    assert "change_pct" not in today["metrics"]["steps"]


def test_partial_prior_never_produces_changes_or_highlights(svc):
    last = (date.fromisoformat(START) + timedelta(days=30)).isoformat()
    result = svc.get_health_context(end_date=last, days=30, include_baseline=False)
    assert all("change_pct" not in e for e in result["metrics"].values())
    assert not result["highlights"] and "baseline_period" not in result


def test_latest_workout_does_not_require_a_session_on_a_synced_rest_day(tmp_path):
    db = Database(tmp_path / "empty.db")
    try:
        svc = AnalyticsService(db, "u")
        first, next_day = "2025-06-01", "2025-06-02"
        db.upsert_with_cursor("workouts", [], "u", completed=(first, first))
        for metric in ("workout_minutes", "workout_kcal"):
            assert svc.get_metric_series(metric, first, first) == [{"date": first, "value": 0}]
            for end, missing in ((first, 0), (next_day, 1)):
                pts, ev = svc.get_metric_series_with_evidence(metric, first, end, aggregation="latest")
                assert not pts and ev["data_through"] is None
                cov = ev["coverage"]
                assert cov["observed_days"] == 0 and cov["missing_days"] == missing
                assert cov["synced_empty_days"] == cov["not_applicable_days"] == 1
                assert cov["denominator_days"] == missing
    finally:
        db.close()


@pytest.mark.parametrize(("end", "quality"), [("2025-06-02", "complete"), ("2025-06-03", "partial")])
def test_latest_workout_excludes_rest_day_exactly_once(tmp_path, end, quality):
    from mi_fitness_mcp.models import Workout

    db = Database(tmp_path / "workouts.db")
    try:
        start, active = "2025-06-01", "2025-06-02"
        db.upsert_with_cursor("workouts", [
            Workout(id="w", workout_id="w", user_id="u", provider="mi_fitness", source_type="cloud_session",
                    activity_type="run", duration_minutes=60, start_at=active+"T09:00:00", end_at=active+"T10:00:00")
        ], "u", completed=(start, active))
        points, ev = AnalyticsService(db, "u").get_metric_series_with_evidence(
            "workout_minutes", start, end, aggregation="latest",
        )
        assert points == [{"date": active, "value": 60}]
        assert ev["coverage"]["not_applicable_days"] == 1
        assert ev["coverage"]["denominator_days"] == (1 if end == active else 2)
        assert ev["completeness"] == ev["quality"] == quality
    finally:
        db.close()


def test_resting_average_identifies_sample_and_day_weights(tmp_path):
    from mi_fitness_mcp.models import HeartRateSample

    db = Database(tmp_path / "hr.db")
    first, last = "2025-06-02", "2025-06-03"
    try:
        db.upsert("heart_rate", [
            HeartRateSample(id=str(i), user_id="u", provider="mi_fitness", source_type="cloud_session",
                            timestamp=f"{day}T0{i}:00:00+08:00", bpm=bpm, sample_type="resting")
            for i, (day, bpm) in enumerate([(first, 58), (first, 60), (first, 62), (last, 100)])
        ])
        svc = AnalyticsService(db, "u")
        rep = svc.get_period_report(first, last, metrics=["heart_rate"])
        assert rep["metrics"]["avg_heart_rate"] == 70
        assert rep["metrics"]["avg_resting_heart_rate"] == 80
        assert rep["evidence"]["avg_heart_rate"]["weighting"] == "sample"
        assert rep["evidence"]["avg_resting_heart_rate"]["weighting"] == "day"
        assert [r["resting_bpm"] for r in svc.get_heart_rate_summary(first, last)["days"]] == [60, 100]
        for gran in ("week", "month"):
            for agg in (None, "avg"):
                pts, ev = svc.get_metric_series_with_evidence("resting_heart_rate", first, last, gran, agg)
                assert pts[0]["value"] == 80 and pts[0]["observed_days"] == 2
                assert (ev["aggregation"], ev["weighting"]) == ("mean_of_daily_means", "day")
        assert svc.get_metric_series("resting_heart_rate", first, last, aggregation="min")[0]["value"] == 58
    finally:
        db.close()


def test_today_comparison_and_metric_specific_coverage(tmp_path, monkeypatch):
    from mi_fitness_mcp.models import BodyMeasurement, SleepSession
    from mi_fitness_mcp.services import query_service

    monkeypatch.setattr(query_service, "local_today_str", lambda: LAST)
    monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", lambda: LAST)
    db = Database(tmp_path / "comparison.db")
    svc = AnalyticsService(db, "u")
    base = {"user_id": "u", "provider": "mi_fitness", "source_type": "cloud_session"}
    dates = [(END - timedelta(days=i)).isoformat() for i in range(60)]

    def nights(indices):
        return [SleepSession(id=d, sleep_id=d, start_at=d+"T00:00:00", end_at=d+"T08:00:00",
                             duration_minutes=480, time_asleep_minutes=400 if i < 30 else 320,
                             time_awake_minutes=0, **base) for i in indices for d in [dates[i]]]

    try:
        rows = [DailyActivity(id=d, date=d, steps=200 if i < 30 else 100,
                              active_kcal=1, distance_m=1, **base) for i, d in enumerate(dates)]
        db.upsert("daily_activity", rows[:4] + rows[5:])
        db.upsert("sleep", nights(range(1, 31)))
        db.upsert("body_measurements", [
            BodyMeasurement(id=d, timestamp=d+"T08:00:00", weight_kg=w, **base)
            for d, w in ((dates[2], 63), (dates[44], 60))
        ])
        report = svc.get_period_report(dates[29], LAST)
        assert report["change_pct_suppressed"]["avg_sleep_minutes"] == "insufficient_coverage"
        assert report["change_pct"]["weight_kg_end"] == 5
        db.upsert("sleep", nights(range(31, 40)))
        result = svc.get_health_context(days=30, end_date=LAST, metrics=["steps", "sleep"])
        assert result["metrics"]["sleep"]["change_pct"] == 25
        assert result["change_pct_suppressed"]["avg_daily_steps"] == "insufficient_coverage"
        assert [h["metric"] for h in result["highlights"]] == ["sleep"]
        db.upsert("daily_activity", [rows[4]])
        ctx = svc.get_health_context(days=30, end_date=LAST, metrics=["steps"])
        assert ctx["metrics"]["steps"]["change_pct"] == ctx["highlights"][0]["change_pct"] == 100
        assert ctx["evidence"]["steps"]["includes_in_progress_day"]
        assert ctx["evidence"]["steps"]["quality"] == "in_progress"
    finally:
        db.close()



def test_metric_staleness_and_baseline_deviations(tmp_path, monkeypatch):
    from mi_fitness_mcp.models import SleepSession
    from mi_fitness_mcp.services import query_service

    monkeypatch.setattr(query_service, "local_today_str", lambda: LAST)
    for through, age, stale in [(LAST, 0, False), ("2025-06-27", 3, True), (None, None, True)]:
        ev = query_service.metric_evidence("2025-06-27", LAST, "min", int(through is not None), through)
        assert (ev["staleness_days"], ev["stale"]) == (age, stale)

    past = query_service.metric_evidence("2025-05-01", "2025-05-31", "steps", 31, "2025-05-31")
    assert past["staleness_days"] == 0 and not past["stale"]
    past = query_service.metric_evidence("2025-05-01", "2025-05-31", "steps", 1, "2025-05-28")
    assert past["staleness_days"] == 3 and not past["stale"] and past["quality"] == "partial"
    db = Database(tmp_path / "deviations.db")
    svc = AnalyticsService(db, "u")

    def nights(indices, minutes):
        return [SleepSession(id=d, sleep_id=d, start_at=d+"T00:00:00", end_at=d+"T08:00:00",
                             duration_minutes=480, time_asleep_minutes=minutes, time_awake_minutes=0,
                             user_id="u", provider="mi_fitness", source_type="cloud_session")
                for i in indices for d in [(END - timedelta(days=i)).isoformat()]]

    def check():
        return svc.get_anomalies(days=3, end_date=LAST, metrics=["sleep"])

    try:
        db.upsert("sleep", nights(range(3, 33), 480) + nights([0], 300))
        sparse = check()
        assert sparse["anomalies"] == [] and sparse["metrics"]["sleep"]["reason"] == "insufficient_observations"
        assert sparse["metrics"]["sleep"]["deviation_pct"] is None
        db.upsert("sleep", nights([1, 2], 300))
        out = check()
        item, = out["anomalies"]
        assert (item["metric"], item["observed_days"], item["baseline_days"]) == ("sleep", 3, 30)
        assert (item["value"], item["baseline_mean"], item["deviation_pct"]) == (300, 480, -37.5)
        assert out["evidence"]["sleep"]["baseline"]["end_date"] < out["period"]["start_date"]
        db.upsert("sleep", nights(range(3), 480))
        assert check()["anomalies"] == [] and check()["metrics"]["sleep"]["reason"] is None
    finally:
        db.close()



def test_closed_comparison_keeps_today_for_display_not_deltas(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from mi_fitness_mcp import reporting
    from mi_fitness_mcp.models import HeartRateSample

    db = Database(tmp_path / "closed.db")
    svc = AnalyticsService(db, "u")
    dates = [(END - timedelta(days=i)).isoformat() for i in range(39)]
    now = datetime(2025, 6, 30, 12, tzinfo=UTC)
    monkeypatch.setattr(reporting, "_now", lambda zone: now)

    def row(i, value):
        return DailyActivity(id=dates[i], date=dates[i], user_id="u", provider="mi_fitness",
                             source_type="cloud_session", steps=value, active_kcal=value, distance_m=value)

    def report():
        return svc.get_period_report(dates[1], LAST, chart_metric="all")

    try:
        db.upsert("daily_activity", [row(i, 100) for i in range(1, 39)])
        # A missing observation today must not turn sums into a 1-day vs 2-day comparison.
        assert report()["change_pct"]["total_steps"] == 0
        db.upsert("daily_activity", [row(0, 1)])
        r = report()
        assert r["metrics"]["total_steps"] == 101 and r["metrics"]["avg_daily_steps"] == 50
        assert r["daily"]["steps"]["current"] == [100, 1]
        assert r["evidence"]["avg_daily_steps"]["includes_in_progress_day"]
        for key in ("total_steps", "avg_daily_steps", "total_active_kcal", "total_distance_km"):
            assert r["change_pct"][key] == 0
        comp = r["comparison"]
        assert comp["period"] == {"start_date": dates[1], "end_date": dates[1], "days": 1}
        assert comp["previous_period"] == {"start_date": dates[3], "end_date": dates[3], "days": 1}
        ctx = svc.get_health_context(days=2, metrics=["steps"])
        item = ctx["metrics"]["steps"]
        assert (item["value"], item["comparison_value"], item["comparison_previous_value"]) == (50, 100, 100)
        assert item["change_pct"] == item["baseline_delta"] == 0 and ctx["highlights"] == []
        just_base = svc.get_health_context(days=2, metrics=["steps"], compare="none", include_baseline=True)
        assert just_base["metrics"]["steps"]["baseline_delta"] == 0
        assert "previous_period" not in just_base["comparison"]
        today = svc.get_health_context(days=1, metrics=["steps"])
        assert today["metrics"]["steps"]["change_pct_suppressed"] == "no_closed_days"
        assert "baseline_delta" not in today["metrics"]["steps"]
        assert svc.get_personal_insights(LAST)["baseline"]["steps"]["delta"] is None
        assert svc.get_personal_insights(LAST, steps_only=True)["baseline"]["steps"]["value"] == 1
        db.upsert("heart_rate", [
            HeartRateSample(id=d, user_id="u", provider="mi_fitness", source_type="cloud_session",
                            timestamp=d + "T08:00:00Z", bpm=120 if i == 0 else 60, sample_type="resting")
            for i, d in enumerate(dates)
        ])
        for days in (1, 2):
            check = svc.get_anomalies(days=days, end_date=LAST, metrics=["steps", "heart_rate"])
            assert check["anomalies"] == []
            for item in check["metrics"].values():
                assert item["reason"] == ("day_not_closed" if days == 1 else None)
                assert item["deviation_pct"] == (None if days == 1 else 0)
            hr = check["evidence"]["heart_rate"]
            assert hr["day_mean"] == (None if days == 1 else 60)
            assert hr["data_through"] == (None if days == 1 else dates[1])
        future = svc.get_health_context(days=3, end_date="2025-07-01", metrics=["steps"])
        assert "baseline_delta" not in future["metrics"]["steps"] and not future["highlights"]

        # A real change should survive, ignoring the unmatched last day of both periods.
        db.upsert("daily_activity", [row(2, 0), row(1, 120)])
        ctx = svc.get_health_context(days=2, metrics=["steps"])
        alert, = ctx["highlights"]
        assert (alert["current"], alert["previous"], alert["change_pct"]) == (120, 100, 20)
        assert ctx["metrics"]["steps"]["previous_value"] == 50
        db.upsert("daily_activity", [row(3, 0)])
        assert report()["change_pct_suppressed"]["avg_daily_steps"] == "zero_baseline"

        now += timedelta(days=1)
        assert "comparison" not in report()
        assert svc.get_personal_insights(LAST)["baseline"]["steps"]["delta"] is not None
    finally:
        db.close()


@pytest.mark.parametrize(("days", "prior", "current", "expected"), [(7, 1000, 1000, 0), (30, 100, 200, 100)])
def test_closed_totals_ignore_partial_today(tmp_path, monkeypatch, days, prior, current, expected):
    from datetime import UTC, datetime

    from mi_fitness_mcp import reporting

    monkeypatch.setattr(reporting, "_now", lambda _: datetime(2025, 6, 30, 8, tzinfo=UTC))
    db = Database(tmp_path / "aligned.db")
    svc = AnalyticsService(db, "u")
    try:
        rows = []
        for i in range(2 * days):
            day = (END - timedelta(days=i)).isoformat()
            value = 10 if not i else current if i < days else prior
            rows.append(DailyActivity(id=day, date=day, user_id="u", provider="mi_fitness",
                                      source_type="cloud_session", steps=value, distance_m=value, active_kcal=value))
        db.upsert("daily_activity", rows)
        report = svc.get_period_report(rows[days - 1].date, LAST)
        assert report["metrics"]["total_steps"] == current * (days - 1) + 10
        comparison = report["comparison"]
        assert comparison["period"]["days"] == comparison["previous_period"]["days"] == days - 1
        assert comparison["metrics"]["total_steps"] == current * (days - 1)
        for key in ("avg_daily_steps", "total_steps", "total_distance_km", "total_active_kcal"):
            assert report["change_pct"][key] == expected
        assert report["change_pct"]["days_with_activity"] == 0
        ctx = svc.get_health_context(days=days, metrics=["steps"])
        assert [item["change_pct"] for item in ctx["highlights"]] == ([expected] if expected else [])
    finally:
        db.close()


def test_workouts_compare_matched_mature_days_only(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from mi_fitness_mcp import reporting
    from mi_fitness_mcp.models import Workout

    monkeypatch.setattr(reporting, "_now", lambda _: datetime(2025, 6, 30, 8, tzinfo=UTC))
    db = Database(tmp_path / "grace.db")
    svc = AnalyticsService(db, "u")
    dates = [(END - timedelta(days=i)).isoformat() for i in range(60)]
    try:
        db.upsert_with_cursor("workouts", [], "u", completed=(dates[-1], LAST))
        report = svc.get_period_report(dates[29], LAST, metrics=["workouts"])
        for key in ("workout_count", "workout_minutes", "workout_kcal"):
            assert report["metrics"][key] == 0 and report["change_pct_suppressed"][key] == "zero_baseline"
            ev = report["evidence"][key]
            assert not ev["stale"] and ev["data_through"] == dates[3]
            assert ev["coverage"]["grace_days"] == 2
            assert ev["coverage"]["denominator_days"] == ev["coverage"]["observed_days"] == 27
            assert ev["coverage"]["missing_days"] == 0 and ev["note"]
        assert report["comparison"]["previous_period"]["days"] == 27
        assert not svc.get_metric_series("workout_minutes", dates[2], LAST)
        recent = svc.get_period_report(dates[2], LAST, metrics=["workouts"])
        assert recent["metrics"]["workout_count"] is None
        assert recent["change_pct_suppressed"]["workout_count"] == "upload_grace"
        assert not recent["evidence"]["workout_count"]["stale"]
        overview = svc.get_overview(LAST)
        assert overview["last_7_days"]["workouts"] == 0
        assert overview["evidence"]["workouts"]["note"] == ev["note"]
        db.upsert("workouts", [
            Workout(id=d, workout_id=d, user_id="u", provider="mi_fitness", source_type="cloud_session",
                    activity_type="run", duration_minutes=60, start_at=d+"T09:00:00", end_at=d+"T10:00:00")
            for d in (dates[1], dates[5], dates[30], dates[35])
        ])
        mixed = svc.get_period_report(dates[29], LAST, metrics=["workouts", "steps"])
        assert mixed["metrics"]["workout_count"] == 2 and mixed["change_pct"]["workout_count"] == 0
        assert mixed["comparison"]["metrics"]["workout_count"] == 1
        assert mixed["comparison"]["metric_periods"]["workouts"]["period"]["days"] == 27
    finally:
        db.close()


@pytest.mark.parametrize(("metric", "prior", "current", "expected"), [
    ("steps", 1000, [730, 730], None), ("steps", 1000, [600], None),
    ("heart_rate", 58, [69], "large"), ("heart_rate", 58, [63], None),
    ("heart_rate", 58, [63, 63], "repeated"), ("heart_rate", 58, [70, 52], None),
    ("sleep", 180, [140, 140], None), ("sleep", 400, [320, 320], "repeated"),
    ("spo2", 98, [96, 96], "repeated"), ("stress", 40, [50, 50], "repeated"),
    ("weight", 50, [51, 51], "repeated"),
])
def test_personal_deviation_thresholds(tmp_path, monkeypatch, metric, prior, current, expected):
    from mi_fitness_mcp.services.query_service import metric_evidence

    def series(name, start, end, **kwargs):
        span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        vals = [prior] * span if span >= 28 else current
        points = [{"date": (date.fromisoformat(start) + timedelta(days=i)).isoformat(), "value": v}
                  for i, v in enumerate(vals)]
        return points, metric_evidence(start, end, "unit", len(vals), end)

    db = Database(tmp_path / "deviations.db")
    try:
        svc = AnalyticsService(db, "u")
        monkeypatch.setattr(svc, "get_metric_series_with_evidence", series)
        result = svc.get_anomalies(end_date=LAST, days=len(current), metrics=[metric])
    finally:
        db.close()
    item = result["metrics"][metric]
    assert item["level"] == expected and bool(result["anomalies"]) == bool(expected)
    assert item["observed_days"] == len(current) and item["threshold"]
    if len(current) == 1 and not expected:
        assert item["reason"] == "needs_repeated_deviation"


def test_closed_thresholds_for_sleep_weight_oxygen_and_stress(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from mi_fitness_mcp import reporting
    from mi_fitness_mcp.models import BodyMeasurement, SleepSession, SpO2Sample, StressSample

    monkeypatch.setattr(reporting, "_now", lambda _: datetime(2025, 6, 30, 12, tzinfo=UTC))
    db = Database(tmp_path / "thresholds.db")
    svc = AnalyticsService(db, "u")
    base = {"user_id": "u", "provider": "mi_fitness", "source_type": "cloud_session"}
    dates = [(END - timedelta(days=i)).isoformat() for i in range(33)]
    try:
        db.upsert("sleep", [
            SleepSession(id=d, sleep_id=d, start_at=d+"T00:00:00", end_at=d+"T08:00:00",
                         duration_minutes=480, time_asleep_minutes=420 if i < 3 else 360,
                         time_awake_minutes=0, **base) for i, d in enumerate(dates[:6])
        ])
        db.upsert("body_measurements", [
            BodyMeasurement(id=d, timestamp=d+"T08:00:00", weight_kg=w, **base)
            for d, w in ((LAST, 63), (dates[4], 60))
        ])
        report = svc.get_period_report(dates[2], LAST, metrics=["sleep", "steps", "weight"])
        assert report["change_pct"]["avg_sleep_minutes"] == pytest.approx(16.67, abs=0.05)
        assert report["change_pct"]["weight_kg_end"] == 5
        assert report["comparison"]["metric_periods"]["sleep"]["period"]["days"] == 3
        empty = report["evidence"]["avg_daily_steps"]
        assert empty["quality"] == "empty" and empty["source"] == "none"
        ctx = svc.get_health_context(days=1, end_date=LAST, metrics=["steps", "sleep"], compare="none",
                                     include_baseline=True)
        assert ctx["metrics"]["sleep"]["value"] == 420
        db.upsert("spo2", [
            SpO2Sample(id=d, timestamp=d+"T10:00:00", spo2_pct=95 if i <= 14 else 96, **base)
            for i, d in enumerate(dates[1:22], 1)
        ])
        oxygen = svc.get_period_report(dates[14], dates[1], metrics=["spo2"])
        assert "avg_spo2" in oxygen["change_pct"] and "min_spo2" not in oxygen["change_pct"]
        assert oxygen["change_pct_suppressed"]["min_spo2"] == "unequal_observation_days"
        db.upsert("stress", [
            StressSample(id=f"{d}-{h}", timestamp=f"{d}T{h}:00:00", level="low", **base,
                         stress_score=30 if i == 1 else 70 if i == 2 else 50)
            for i, d in enumerate(dates[1:], 1) for h in range(10, 13 if i == 1 else 11)
        ])
        stress = svc.get_health_context(days=2, end_date=dates[1], metrics=["stress"],
                                        compare="none", include_baseline=True)["metrics"]["stress"]
        assert stress["value"] == 50 and stress["baseline_delta"] == 0 and stress["weighting"] == "day"
    finally:
        db.close()


def test_future_rows_do_not_enter_display_values_charts_or_evidence(svc, monkeypatch):
    from mi_fitness_mcp.services import analytics, query_service

    today = "2025-06-29"
    for module in (analytics, query_service):
        monkeypatch.setattr(module, "local_today_str", lambda: today)
    first = "2025-06-23"
    assert svc.db.count("daily_activity", DEMO_USER_ID, LAST, LAST) == 1
    current = svc.get_period_report(first, today, chart_metric="all")
    mixed = svc.get_period_report(first, LAST, chart_metric="all")
    assert mixed["metrics"] == current["metrics"] and mixed["period"]["end_date"] == LAST
    for ev in mixed["evidence"].values():
        assert ev["coverage"]["future_days"] == 1
        assert not ev["data_through"] or ev["data_through"] <= today
    for metric, series in mixed["daily"].items():
        assert series["current"] == [*current["daily"][metric]["current"], None]
    bucket, = svc.get_metric_series("steps", first, LAST, "month")
    assert bucket["end_date"] == today and bucket["value"] == current["metrics"]["total_steps"]
    future = svc.get_period_report(LAST, LAST)
    assert set(future["metrics"].values()) == {None}
    for metric in SERIES_METRICS:
        points, ev = svc.get_metric_series_with_evidence(metric, LAST, LAST)
        assert not points and ev["quality"] == "future" and ev["data_through"] is None, metric
    assert svc.get_sleep_summary(LAST, LAST)["nights"] == 0
    assert svc.get_overview(LAST)["today"] is None
    assert svc.get_health_context(days=1, end_date=LAST, metrics=["steps"])["metrics"]["steps"]["value"] is None


def test_day_only_sync_proof_is_not_intraday_evidence(tmp_path):
    from contextlib import closing

    with closing(Database(tmp_path / "legacy.db")) as db:
        svc = AnalyticsService(db, "u")
        first, second = "2025-06-01", "2025-06-02"
        row = DailyActivity(id="legacy", date=first, steps=0, user_id="u", provider="mi_fitness", source_type="cloud_session")
        db.upsert_with_cursor("daily_activity", [row], "u", completed=(first, second))
        db.upsert_with_cursor("daily_activity", [], "other", completed=(first, second))
        daily, detail = svc.get_data_coverage(["daily_activity", "activity_samples"], start_date=first, end_date=first)
        assert daily["sync"]["status"] == "complete"
        assert detail["sync"]["status"] == "unknown"
        assert detail["sync"]["last_synced_date"] is None
        mixed, = svc.get_data_coverage(["activity_samples"], start_date=first, end_date=second)
        assert mixed["sync"]["status"] == "partial"
        assert mixed["sync"]["synced_days"] == mixed["sync"]["closed_days"] == 1
        assert mixed["sync"]["last_synced_date"] == second  # Confirmed empty, no day row or samples.
        other, = AnalyticsService(db, "other").get_data_coverage(["activity_samples"], start_date=first, end_date=second)
        assert other["sync"]["status"] == "complete"


def test_fresh_wide_report_skips_month_partitions_without_changing_values(svc, monkeypatch):
    period = ("2024-07-01", LAST)
    params = {"metrics": ["heart_rate", "stress", "spo2"], "compare": False}
    expected = svc.get_period_report(*period, **params)
    original = svc.db.aggregate
    reads = []

    def count(kind, account, start, end, *args, **kwargs):
        reads.append((kind, start, end))
        return original(kind, account, start, end, *args, **kwargs)

    monkeypatch.setattr(svc.db, "aggregate", count)
    assert svc.get_period_report(*period, force_refresh=True, **params) == expected
    assert reads and all((a, b) == period for _, a, b in reads)
    assert len(reads) == len({kind for kind, *_ in reads})


@pytest.mark.parametrize("granularity", ["week", "month"])
def test_workout_duration_bucket_does_not_require_calories(tmp_path, granularity):
    from contextlib import closing

    from mi_fitness_mcp.models import Workout

    day = "2025-06-02"
    with closing(Database(tmp_path / "duration.db")) as db:
        q = AnalyticsService(db, "u")
        db.upsert("workouts", [Workout(
            provider="mi_fitness", source_type="cloud_session", user_id="u",
            id="w", workout_id="w", activity_type="running", duration_minutes=60, calories_kcal=None,
            start_at=day + "T10:00:00+00:00", end_at=day + "T11:00:00+00:00",
        )])
        for agg in ("sum", "avg", "min", "max", "latest"):
            points, ev = q.get_metric_series_with_evidence("workout_minutes", day, day, granularity, agg)
            assert [p["value"] for p in points] == [60]
            assert ev["field_coverage"]["observed_records"] == 1
            assert not q.get_metric_series("workout_kcal", day, day, granularity, agg)


@pytest.mark.parametrize("granularity", ["week", "month"])
def test_partial_empty_days_do_not_prove_a_zero_workout_bucket(tmp_path, granularity):
    from contextlib import closing

    from mi_fitness_mcp.models import Workout

    first, last = "2025-06-02", "2025-06-08"
    with closing(Database(tmp_path / "weekly.db")) as db:
        q = AnalyticsService(db, "u")
        db.upsert_with_cursor("workouts", [], "u", completed=(first, last))
        db.record_sync_failure("u", "workouts", last, last, "incomplete_page")
        for metric in ("workout_minutes", "workout_kcal"):
            assert len(q.get_metric_series(metric, first, last)) == 6
            pts, ev = q.get_metric_series_with_evidence(metric, first, last, granularity)
            assert not pts and ev["coverage"]["failed_sync_days"] == 1
        db.upsert_with_cursor("workouts", [], "u", completed=(last, last))
        point, = q.get_metric_series("workout_minutes", first, last, granularity)
        assert point["value"] == 0 and point["observed_days"] == 7

        # A measured zero is a real record, including in a partial interval.
        db.upsert("workouts", [Workout(
            provider="mi_fitness", source_type="cloud_session", user_id="u",
            id="w", workout_id="w", activity_type="running", duration_minutes=20, calories_kcal=0,
            start_at=first + "T10:00:00+00:00", end_at=first + "T10:20:00+00:00",
        )])
        db.record_sync_failure("u", "workouts", last, last, "incomplete_page")
        point, = q.get_metric_series("workout_kcal", first, last, granularity)
        assert point["value"] == 0 and point["observed_days"] == 6


@pytest.mark.parametrize("scope", ["main", "total"])
def test_report_reuses_daily_values_for_charts_and_isolates_variants(svc, scope, monkeypatch):
    args = {"metrics": ["sleep", "steps", "workouts"], "sleep_scope": scope}
    start = "2025-06-15"
    expected_sleep = svc.get_metric_series("sleep_minutes" if scope == "main" else "total_sleep_minutes", start, LAST)
    expected = {p["date"]: p["value"] for p in expected_sleep}

    def redundant(*args, **kwargs):
        pytest.fail("report already computed the chart values")

    monkeypatch.setattr(svc, "get_metric_series_with_evidence", redundant)
    report = svc.get_period_report(start, LAST, chart_metric="all", force_refresh=True, **args)
    assert set(report["daily"]) == {"steps", "sleep_minutes", "workout_minutes"}
    points = report["daily"]["sleep_minutes"]["current"]
    assert points == [expected.get(f"2025-06-{day}") for day in range(15, 31)]
    points.clear()
    assert svc.get_period_report(start, LAST, chart_metric="all", **args)["daily"]["sleep_minutes"]["current"]
    assert "daily" not in svc.get_period_report(start, LAST, **args)
    assert set(svc.get_period_report(start, LAST, chart_metric="steps", **args)["daily"]) == {"steps"}
