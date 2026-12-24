"""Formal v1.0.7 sleep stability, dedup counterexample, and MCP filter tests."""

from __future__ import annotations

import asyncio
import itertools
import json
from contextlib import closing

import pytest

from mi_fitness_mcp.constants import SERIES_METRICS
from mi_fitness_mcp.mcp_queries import register_query_tools
from mi_fitness_mcp.models import SleepSession, SleepStage
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.sleep_metrics import (
    aggregate_sleep_days,
    classify_sleep_session,
    summarize_sleep_days,
)
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.storage.sleep import select_main_sleep, usable_sleep_stages

DAY = "2026-12-21"
UID = "synthetic-user"
STAGES = [
    {"stage": "light", "minutes": 300},
    {"stage": "deep", "minutes": 120},
    {"stage": "awake", "minutes": 60},
]


@pytest.fixture
def db(tmp_path):
    with closing(Database(tmp_path / "synthetic.db")) as database:
        yield database


def _row(
    sid="a",
    s="2026-12-20T23:00:00+08:00",
    e="2026-12-21T07:00:00+08:00",
    net=480,
    awake=0,
    stages=None,
    nap=False,
    score=80,
    duration=None,
    device_id=None,
):
    d = {
        "sleep_id": sid,
        "start_at": s,
        "end_at": e,
        "duration_minutes": duration if duration is not None else net + (awake or 0),
        "time_asleep_minutes": net,
        "time_awake_minutes": awake,
        "stages": json.dumps(stages or []),
        "is_nap": nap,
        "sleep_score": score,
    }
    if device_id is not None:
        d["device_id"] = device_id
    return d


def _days(rows):
    return aggregate_sleep_days(rows, include_stages=True)


def _total(rows):
    return sum(d["total_sleep_minutes"] or 0 for d in _days(rows))


def _summary(db):
    return AnalyticsService(db, UID).get_sleep_summary(DAY, DAY, include_daily=True, include_timeline=True)


def _insert_sleep(
    db, *, net=420, awake=60, duration=480, score=80, stages=None, end="2026-12-21T08:00:00+00:00", nap=0
):
    with db._write_connection() as conn:
        conn.execute(
            """INSERT INTO sleep_sessions (
                user_id,id,provider,source_type,timezone,collected_at,sleep_id,start_at,end_at,
                duration_minutes,time_asleep_minutes,time_awake_minutes,sleep_score,is_nap,stages
            ) VALUES (?,?,'mi_fitness','cloud_session','UTC',?,?,?,?,?,?,?,?,?,?)""",
            (
                UID, "old", "2026-12-21T08:00:00+00:00", "S",
                "2026-12-21T00:00:00+00:00", end, duration, net, awake, score, nap,
                json.dumps(stages or []),
            ),
        )


def _rec(sid, s, e, net, awake=0, nap=False, stages=None):
    return SleepSession(
        id=sid, sleep_id=sid, user_id=UID, provider="mi_fitness", source_type="cloud_session",
        start_at=s, end_at=e, duration_minutes=net + awake, time_asleep_minutes=net,
        time_awake_minutes=awake, is_nap=nap, stages=stages or [],
        collected_at="2026-12-22T00:00:00+00:00",
    )


@pytest.mark.parametrize("kind", ["seconds", "rounding", "missing_awake"])
def test_stage_rounding_eligible(kind):
    r = _row(net=420, awake=60, stages=STAGES)
    if kind == "seconds":
        r.update(start_at="2026-12-20T23:00:20+08:00", end_at="2026-12-21T07:00:50+08:00")
    elif kind == "rounding":
        r["stages"] = json.dumps(
            [{"stage": "light", "minutes": 299}, {"stage": "deep", "minutes": 119}, {"stage": "awake", "minutes": 60}]
        )
    else:
        r["time_awake_minutes"] = None
    d = _days([r])[0]
    assert d["total_sleep_minutes"] == 420
    assert d["stage_minutes"].get("deep", 0) > 0, (kind, d["stage_minutes"], usable_sleep_stages(r["stages"], 480))


def test_real_stage_contradiction_remains_excluded():
    d = _days([_row(net=420, awake=60, stages=[{"stage": "light", "minutes": 480}])])[0]
    assert not d["stage_minutes"] and d["overlap_uncertain"]


@pytest.mark.parametrize(
    ("sid", "s", "e", "net", "upper"),
    [
        ("b", "2026-12-20T15:00:00", "2026-12-20T23:01:00", 481, 481),
        ("b", "2026-12-20T15:00:00", "2026-12-20T22:00:00", 420, 480),
        ("a", "2026-12-20T15:00:00", "2026-12-20T23:01:00", 481, 481),
    ],
)
def test_near_utc_duplicate(sid, s, e, net, upper):
    rs = [_row(), _row(sid, s, e, net)]
    ds = _days(rs)
    assert _total(rs) <= upper
    assert any(d["mixed_timezone_detected"] and d["overlap_uncertain"] for d in ds)


def test_independent_50pct_utc_and_wall_overlap_different_ids_not_merged():
    # Two distinct 6h sleeps shifted by 3h with different IDs/devices must NOT be treated
    # as identical UTC or wall-clock duplicates solely because overlap equals 50%.
    aware_utc = _row(
        "watch_1", "2026-12-20T00:00:00+00:00", "2026-12-20T06:00:00+00:00", 360, device_id="watch"
    )
    naive_shifted = _row(
        "ring_2", "2026-12-20T03:00:00", "2026-12-20T09:00:00", 360, device_id="ring"
    )
    ds = _days([aware_utc, naive_shifted])
    # Never force-merged into one sleep (720m and 2 main records preserved),
    # while v1.0.8 flags suspected mixed-tz overlap as uncertain instead of silent.
    assert _total([aware_utc, naive_shifted]) == 720
    assert len(select_main_sleep([aware_utc, naive_shifted])) == 2
    assert all(d["overlap_uncertain"] and d["mixed_timezone_detected"] for d in ds)
    assert any(s.get("suspected_mixed_tz_duplicate") for d in ds for s in d["sessions"])


def test_adjacent_two_nights_and_cross_midnight_never_merge():
    n1 = _row("n1", "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00", 480)
    n2 = _row("n2", "2026-12-20T23:00:00", "2026-12-21T07:00:00", 480)
    ds = _days([n1, n2])
    assert len(ds) == 2
    assert _total([n1, n2]) == 960
    assert all(not d["mixed_timezone_detected"] for d in ds)


def test_same_id_wall_shift_uncertain():
    rs = [_row(), _row("a", "2026-12-21T00:00:00", "2026-12-21T08:00:00", 480)]
    ds = _days(rs)
    assert any(d["overlap_uncertain"] for d in ds)


def test_two_independent_naps_retained():
    rs = [
        _row("a", "2026-12-20T01:00:00+08:00", "2026-12-20T01:30:00+08:00", 30, nap=True),
        _row("a", "2026-12-20T11:00:00", "2026-12-20T11:30:00", 30, nap=True),
    ]
    assert _total(rs) == 60


def test_same_id_distant_naps_not_false_mixed():
    rs = [
        _row("a", "2026-12-20T01:00:00+08:00", "2026-12-20T01:30:00+08:00", 30, nap=True),
        _row("a", "2026-12-20T11:00:00", "2026-12-20T11:30:00", 30, nap=True),
    ]
    ds = _days(rs)
    assert _total(rs) == 60
    assert not any(d["mixed_timezone_detected"] for d in ds)


def test_input_permutation_invariance_across_mixed_tz_cluster():
    items = [
        _row("a", "2026-12-20T23:00:00+08:00", "2026-12-21T07:00:00+08:00", 480, score=85),
        _row("b", "2026-12-20T15:00:00", "2026-12-20T22:00:00", 420, score=70),
        _row("c", "2026-12-21T13:00:00+08:00", "2026-12-21T13:30:00+08:00", 30, nap=True),
    ]
    baseline = _days(items)
    for perm in itertools.permutations(items):
        assert _days(list(perm)) == baseline


def test_valid_resync_repairs_invalid_legacy(db):
    _insert_sleep(db, net=900, awake=0, stages=[{"stage": "deep", "minutes": 480}])
    assert _summary(db)["invalid_session_count"] == 1
    replacement = SleepSession(
        id="old", sleep_id="S", user_id=UID, provider="mi_fitness", source_type="cloud_session",
        start_at="2026-12-21T00:00:00+00:00", end_at="2026-12-21T08:00:00+00:00",
        duration_minutes=480, time_asleep_minutes=420, time_awake_minutes=60,
        collected_at="2026-12-22T00:00:00+00:00",
    )
    db.upsert("sleep", [replacement])
    after = _summary(db)
    assert after["invalid_session_count"] == 0
    assert after["total_sleep_minutes_sum"] == 420


def test_mcp_query_sleep_summary_compact_full_consistency(db):
    db.upsert(
        "sleep",
        [
            _rec("main", DAY + "T00:00:00+00:00", DAY + "T07:00:00+00:00", 420),
            _rec("nap", DAY + "T12:00:00+00:00", DAY + "T13:00:00+00:00", 60, nap=True),
            _rec("unknown", DAY + "T15:00:00+00:00", DAY + "T15:30:00+00:00", 30, nap=None),
        ],
    )
    svc = AnalyticsService(db, UID)
    handlers = {}

    def tool(name, *args):
        def wrap(fn):
            handlers[name] = fn
            return fn
        return wrap

    register_query_tools(tool, lambda: svc, lambda d: d, lambda: 100)
    opts = {"start_date": DAY, "end_date": DAY, "include_naps": False, "include_unknown": False}
    full = handlers["query_sleep"]({**opts, "detail": "full"})
    compact = handlers["query_sleep"]({**opts, "detail": "compact"})
    summ = handlers["query_sleep"]({**opts, "detail": "summary"})
    assert full["count"] == compact["count"] == 1
    assert (summ["avg_total_sleep_minutes"], summ["nap_count"], summ["unknown_count"]) == (420, 0, 0)


def test_main_vs_nap_conflict_not_silent():
    d = _days([_row("main", net=420, awake=60), _row("nap", net=420, awake=60, stages=STAGES, nap=True)])[0]
    assert not (d["main_sleep_present"] and d["main_sleep_total_minutes"] is None and not d["overlap_uncertain"])


def test_dst_fallback_does_not_invent_awake():
    rs = [
        _row("a", "2026-11-01T00:00:00-04:00", "2026-11-01T08:00:00-05:00", 540),
        _row("b", "2026-11-01T00:00:00", "2026-11-01T08:00:00", 480, stages=[{"stage": "deep", "minutes": 480}]),
    ]
    d = _days(rs)[0]
    assert d["total_sleep_minutes"] == 540 and d["total_awake_minutes"] == 0


def test_score_selection_order_independent():
    rs = [_row(score=30), _row(score=99)]
    a, b = _days(rs)[0], _days(rs[::-1])[0]
    assert a["main_sleep_score"] == b["main_sleep_score"] == 99


def test_invalid_end_date_reported_globally_without_fake_day_bucket(db):
    """Contract: unparseable end_at must never invent a fake date bucket in aggregate_sleep_days;
    summarize_sleep_days and diagnostics count it globally in invalid_session_count."""
    bad = _row(e="2026-13-21T07:00:00")
    assert _days([bad]) == []
    summ = summarize_sleep_days([bad])
    assert summ["invalid_session_count"] == 1
    assert summ["invalid_reason_counts"]["invalid_datetime"] == 1

    _insert_sleep(db, end="2026-13-21T07:00:00")
    diag = asyncio.run(
        diagnose_data_type(data_type="sleep", db=db, user_id=UID, start_date=DAY, end_date=DAY)
    )
    assert diag["local"]["invalid_session_count"] == 1
    assert diag["local"]["invalid_reason_counts"]["invalid_datetime"] == 1
    assert diag["local"]["sleep_stat_status"] == "invalid_records"


def test_raw_stages_flagged_when_mismatching_net_sleep(db):
    db.upsert(
        "sleep",
        [_rec("s", DAY + "T00:00:00+00:00", DAY + "T08:00:00+00:00", 420, 60, stages=[SleepStage(stage="light", minutes=480)])],
    )
    raw = AnalyticsService(db, UID).get_sleep_sessions(DAY, DAY)[0]
    assert raw.get("stage_mismatch") is True


def test_invalid_score_excluded(db):
    _insert_sleep(db, score=999)
    assert _summary(db)["avg_score"] is None


def test_text_is_nap_not_truthy():
    assert classify_sleep_session({"is_nap": "false"}) == "main"
    assert classify_sleep_session({"is_nap": "0"}) == "main"
    assert classify_sleep_session({"is_nap": "true"}) == "nap"
    assert classify_sleep_session({"is_nap": "invalid"}) == "unknown"


def test_metric_catalog_includes_total_and_nap():
    assert {"sleep_minutes", "total_sleep_minutes", "nap_sleep_minutes"} <= set(SERIES_METRICS)
    assert len(SERIES_METRICS) >= 16
