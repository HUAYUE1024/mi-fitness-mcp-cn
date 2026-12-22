from datetime import datetime

import pytest

from mi_fitness_mcp.models import BodyMeasurement, DailyActivity, HeartRateSample
from mi_fitness_mcp.services.query_service import QueryService
from mi_fitness_mcp.storage import Database


def test_storage_and_query_roundtrip(tmp_path):
    db = Database(tmp_path / "test.db")

    activity = DailyActivity(
        id="a1",
        provider="mi_fitness",
        source_type="cloud_session",
        user_id="u1",
        date="2025-04-01",
        steps=1000,
        distance_m=800,
        active_kcal=50,
    )
    hr = HeartRateSample(
        id="hr1",
        provider="mi_fitness",
        source_type="cloud_session",
        user_id="u1",
        timestamp=datetime(2025, 4, 1, 12, 0, 0),
        bpm=70,
        sample_type="passive",
    )
    body = BodyMeasurement(
        id="w1",
        provider="mi_fitness",
        source_type="cloud_session",
        user_id="u1",
        timestamp=datetime(2025, 4, 1, 7, 0, 0),
        weight_kg=101.5,
        bmi=28.0,
    )

    db.upsert("daily_activity", [activity])
    db.upsert("heart_rate", [hr])
    db.upsert("body_measurements", [body])

    query = QueryService(db, "u1")
    assert len(query.get_daily_summaries("2025-04-01", "2025-04-01")) == 1
    assert len(query.get_heart_rate_samples("2025-04-01", "2025-04-01")) == 1
    assert len(query.get_body_measurements("2025-04-01", "2025-04-01")) == 1
    assert len(query.get_heart_rate_samples("2025-04-01", "2025-04-01", limit=(1 << 63) - 1)) == 1
    with pytest.raises(ValueError, match="limit"):
        query.get_heart_rate_samples("2025-04-01", "2025-04-01", limit=1 << 63)


def hr(ident, timestamp, bpm=70, sample_type="passive"):
    return HeartRateSample(
        id=ident, provider="mi_fitness", source_type="cloud_session", user_id="u1",
        timestamp=datetime.fromisoformat(timestamp), bpm=bpm, sample_type=sample_type,
    )


def test_filtered_index_missing_falls_back_without_data_loss(tmp_path):
    db = Database(tmp_path / "copied.db")
    db.upsert("heart_rate", [
        hr("r", "2025-04-01T20:00:00+08:00", 50, "resting"),
        hr("p", "2025-04-01T20:00:00+08:00", 80),
    ])
    args = ("heart_rate", "u1", "2025-04-01", "2025-04-01")
    filters = {"where": {"sample_type": "resting"}, "columns": ("bpm",), "descending": True}
    assert db.query(*args, **filters) == [{"bpm": 50}]
    with db._get_connection() as c:
        c.execute("DROP INDEX idx_heart_rate_samples_user_type_ts")
    assert db.query(*args, **filters) == [{"bpm": 50}]
    assert db.get_data_coverage("u1", ["sleep"]) == []
    db.close()


def test_missing_days_local_prefix_and_static_resting_rule(tmp_path):
    db = Database(tmp_path / "day.db")
    first, last = "2024-02-29", "2024-03-02"
    assert db.get_data_coverage("u1") == []
    assert db.distinct_dates("heart_rate", "u1", first, last) == []
    db.upsert("heart_rate", [
        hr("a", "2024-02-29T00:00:00+08:00", 72),
        hr("b", "2024-02-29T23:59:59-10:00", 65),
        hr("c", "2024-03-02T00:00:00+14:00", 74),
        hr("d", "2024-03-03T00:00:00+08:00", 88),
        hr("far", "9999-12-31T23:59:59+08:00", 68),
    ])
    assert db.distinct_dates("heart_rate", "u1", first, last) == [first, last]
    assert db.distinct_dates("heart_rate", "u1", "9999-12-31", "9999-12-31") == ["9999-12-31"]
    assert db.aggregate("heart_rate", "u1", "9999-12-31", "9999-12-31", "bpm", group="day")[0]["min"] == 68
    qc = QueryService(db, "u1")
    assert qc.get_metric_series("avg_heart_rate", first, last, aggregation="min") == [
        {"date": first, "value": 65}, {"date": last, "value": 74},
    ]
    for aggregation in (None, "min", "avg", "latest"):
        points, evidence = qc.get_metric_series_with_evidence(
            "resting_heart_rate", first, last, aggregation=aggregation,
        )
        assert points == [] and evidence["source"] == "none"
    db.upsert("heart_rate", [hr("r", "2024-02-29T09:00:00+08:00", 55, "resting")])
    values, evidence = qc.get_metric_series_with_evidence("resting_heart_rate", first, last)
    assert values == [{"date": first, "value": 55}]
    assert evidence["source"] == "resting"
    assert evidence["coverage"]["observed_days"] == 1
    assert qc.get_metric_series("resting_heart_rate", last, last) == []
    db.close()


def test_series_reuses_only_matching_day_stats_and_respects_refresh(tmp_path, monkeypatch):
    db = Database(tmp_path / "trend.db")
    day = "2026-04-06"
    db.upsert("heart_rate", [hr("a", day + "T08:00:00", 65), hr("b", day + "T10:00:00", 91)])
    q = QueryService(db, "u1")
    calls = []
    aggregate = db.aggregate

    def counted(*args, **kwargs):
        calls.append(kwargs["where"])
        return aggregate(*args, **kwargs)

    monkeypatch.setattr(db, "aggregate", counted)
    try:
        assert q.get_metric_series("avg_heart_rate", day, day)[0]["value"] == 78
        assert q.get_metric_series("max_heart_rate", day, day, "week")[0]["value"] == 91
        assert q.get_metric_series("avg_heart_rate", day, day, "month", "min")[0]["value"] == 65
        assert calls == [None]
        assert not q.get_metric_series("resting_heart_rate", day, day)
        assert calls == [None, {"sample_type": "resting"}]
        q.get_metric_series("avg_heart_rate", day, day, force_refresh=True)
        assert len(calls) == 3
        db.upsert("heart_rate", [hr("c", day + "T15:00:00", 99)])
        assert q.get_metric_series("max_heart_rate", day, day, "week")[0]["value"] == 99
        assert len(calls) == 4
        monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
        q.get_metric_series("avg_heart_rate", day, day)
        q.get_metric_series("avg_heart_rate", day, day)
        assert len(calls) == 6
    finally:
        db.close()


def test_day_seeks_and_export_count_use_one_read_snapshot(tmp_path, monkeypatch):
    p = tmp_path / "snapshot.db"
    db, writer = Database(p), Database(p)
    day1, day2 = "2025-04-01", "2025-04-02"
    db.upsert("heart_rate", [hr("a", day1 + "T01:00:00+08:00", 70)])
    original = db._indexed_days

    def interrupted(*args, **kwargs):
        days = original(*args, **kwargs)
        writer.upsert("heart_rate", [
            hr("a", day1 + "T01:00:00+08:00", 95), hr("b", day2 + "T01:00:00+08:00", 82),
        ])
        return days

    monkeypatch.setattr(db, "_indexed_days", interrupted)
    before = db.aggregate("heart_rate", "u1", day1, day2, "bpm", group="day")
    assert [(r["bucket"], r["max"]) for r in before] == [(day1, 70)]
    after = db.aggregate("heart_rate", "u1", day1, day2, "bpm", group="day")
    assert [(r["bucket"], r["max"]) for r in after] == [(day1, 95), (day2, 82)]
    with db.export_rows("heart_rate", "u1", day1, day2, ("bpm",), include_count=True) as (count, cursor):
        writer.upsert("heart_rate", [hr("c", day2 + "T02:00:00+08:00", 85)])
        assert cursor.fetchall() == [(95,), (82,)]
    assert count == 2 and db.count("heart_rate", "u1", day1, day2) == 3
    writer.close()
    db.close()


def test_dense_coverage_keeps_exact_count_and_slow_path_for_legacy_prefix(tmp_path):
    db = Database(tmp_path / "coverage.db")
    base = hr("a", "2024-02-29T00:00:00+08:00")
    db.upsert("heart_rate", [base.model_copy(update={"id": str(i)}) for i in range(4096)])
    d = db.get_data_coverage("u1")
    assert d == [{
        "data_type": "heart_rate", "first_date": "2024-02-29", "last_date": "2024-02-29",
        "days_with_data": 1, "record_count": 4096,
    }]
    with db._get_connection() as c:
        c.execute("UPDATE heart_rate_samples SET timestamp = '2024-02-30T00:00:00+08:00' WHERE id = '0'")
        c.commit()
    assert db.get_data_coverage("u1")[0] == {
        **d[0], "last_date": "2024-02-30", "days_with_data": 2,
    }
    db.close()


def test_sparse_and_missing_index_use_single_scan_but_dense_keeps_seeks(tmp_path):
    from datetime import timedelta

    day = "2024-03-01"
    args = ("heart_rate", "u1", day, "2024-03-03")

    for case, per_day in (("sparse", 1), ("missing", 64), ("dense", 64)):
        db = Database(tmp_path / f"{case}.db")
        start = datetime.fromisoformat(day)
        db.upsert("heart_rate", [
            hr(f"{case}-{d}-{m}", (start + timedelta(days=d, minutes=m)).isoformat())
            for d in range(3) for m in range(per_day)
        ])
        trace = []
        with db._get_connection() as conn:
            if case == "missing":
                conn.execute("DROP INDEX idx_heart_rate_samples_user_timestamp")
            conn.set_trace_callback(trace.append)
            try:
                assert db.distinct_dates(*args) == [day, "2024-03-02", "2024-03-03"]
                days = db.aggregate(*args, "bpm", group="day")
            finally:
                conn.set_trace_callback(None)
        assert [r["count"] for r in days] == [per_day] * 3
        assert any("SELECT DISTINCT" in q for q in trace) == (case != "dense")
        assert any("GROUP BY bucket" in q for q in trace) == (case != "dense")
        db.close()


def test_dense_range_seeks_use_the_moving_lower_bound(tmp_path):
    from datetime import timedelta

    start = datetime(2024, 1, 1)
    expected = [(start + timedelta(days=d)).date().isoformat() for d in range(60)]
    db = Database(tmp_path / "dense.db")
    try:
        db.upsert("heart_rate", [
            hr(f"{d}-{m}", (start + timedelta(days=d, minutes=m)).isoformat())
            for d in range(len(expected)) for m in range(64)
        ])
        ticks = 0

        def count_steps():
            nonlocal ticks
            ticks += 1
            return 0

        with db._get_connection() as conn:
            conn.set_progress_handler(count_steps, 1_000)
            try:
                assert db.distinct_dates("heart_rate", "u1", expected[0], expected[-1]) == expected
            finally:
                conn.set_progress_handler(None, 0)
        # Allow a bounded density probe, but not retraversing the whole prefix on every day.
        assert ticks < 12
    finally:
        db.close()


def test_long_ranges_reuse_rollup_without_leaking_boundary_days(tmp_path, monkeypatch):
    db = Database(tmp_path / "long.db")
    db.upsert("heart_rate", [
        hr("leap", "2024-02-29T08:00:00", 62), hr("other", "2024-05-31T09:00:00", 52, "resting"),
    ])
    q, aggregate, calls = QueryService(db, "u1"), db.aggregate, []

    def counted(*args, **kwargs):
        calls.append(args[2:4])
        return aggregate(*args, **kwargs)

    monkeypatch.setattr(db, "aggregate", counted)
    assert len(q.get_metric_series("avg_heart_rate", "2024-02-01", "2024-05-31")) == 2
    span = ("2024-02-02", "2024-05-30")
    assert q.get_metric_series("max_heart_rate", *span) == [{"date": "2024-02-29", "value": 62}]
    assert calls == [("2024-02-01", "2024-05-31")]
    assert q.get_metric_series_with_evidence("resting_heart_rate", *span)[1]["source"] == "none"
    db.upsert("heart_rate", [hr("new", "2024-03-31T09:00:00", 55, "resting")])
    assert q.get_metric_series("resting_heart_rate", *span) == [{"date": "2024-03-31", "value": 55}]
    db.close()


def test_sliding_summaries_only_rescan_edges_and_skip_partition_without_index(tmp_path, monkeypatch):
    from mi_fitness_mcp.constants import HEART_RATE_ZONES

    db = Database(tmp_path / "windows.db")
    try:
        db.upsert("heart_rate", [
            hr("edge", "2024-01-02T00:00:00", 200), hr("leap", "2024-02-29T08:00:00", 60),
            hr("rest", "2024-02-29T09:00:00", 50, "resting"), hr("end", "2024-07-31T23:59:59", 99),
        ])
        q, read, calls = QueryService(db, "u1"), db.heart_rate_summary_data, []

        def counted(uid, first, last, zones):
            calls.append((first, last))
            return read(uid, first, last, zones)

        monkeypatch.setattr(db, "heart_rate_summary_data", counted)
        q.get_heart_rate_summary("2024-01-02", "2024-07-30")["days"].clear()
        calls.clear()
        span = ("2024-01-03", "2024-07-31")
        expected = read("u1", *span, HEART_RATE_ZONES)
        assert q.get_heart_rate_summary(*span) == expected
        assert calls == [("2024-01-03", "2024-01-31"), ("2024-07-01", "2024-07-31")]
        calls.clear()
        assert q.get_heart_rate_summary(*span, force_refresh=True) == expected
        assert ("2024-02-01", "2024-02-29") in calls
        assert q.get_heart_rate_summary("9999-01-01", "9999-12-31")["overall"]["sum"] is None
        calls.clear()
        with db._get_connection() as conn:
            conn.execute("DROP INDEX idx_heart_rate_samples_user_timestamp")
        assert q.get_heart_rate_summary(*span) == expected
        assert calls == [span]
    finally:
        db.close()


def test_monthly_rollup_retries_one_read_when_another_connection_writes(tmp_path, monkeypatch):
    path = tmp_path / "changed.db"
    db, writer = Database(path), Database(path)
    try:
        db.upsert("heart_rate", [hr("a", "2024-01-12T12:00:00", 60)])
        q, read = QueryService(db, "u1"), db.aggregate

        def interrupted(*args, **kwargs):
            rows = read(*args, **kwargs)
            if args[3] == "2024-01-31":
                writer.upsert("heart_rate", [
                    hr("a", "2024-01-12T12:00:00", 80), hr("b", "2024-02-29T12:00:00", 90),
                ])
            return rows

        monkeypatch.setattr(db, "aggregate", interrupted)
        result = q.get_metric_series("avg_heart_rate", "2024-01-01", "2024-12-31")
        assert result == [{"date": "2024-01-12", "value": 80}, {"date": "2024-02-29", "value": 90}]
        assert q.get_metric_series("max_heart_rate", "2024-01-02", "2024-12-30") == result
    finally:
        writer.close()
        db.close()


def test_dense_coverage_stays_within_requested_range(tmp_path):
    db = Database(tmp_path / "coverage-window.db")
    try:
        day = "2024-02-29"
        base = hr("inside", day + "T00:00:00+08:00")
        db.upsert("heart_rate", [
            hr("first", "2024-02-28T23:59:59+08:00"),
            hr("last", "2024-03-01T00:00:00+08:00"),
            *(base.model_copy(update={"id": str(i)}) for i in range(4096)),
        ])
        row, = db.get_data_coverage("u1", ["heart_rate"], window=(day, day), include_fields=True)
        assert row["first_date"] == row["last_date"] == day
        assert row["days_with_data"] == 1 and row["record_count"] == row["field_counts"]["bpm"] == 4096
    finally:
        db.close()
