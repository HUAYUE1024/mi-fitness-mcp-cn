"""Deterministic model-based regressions for storage, sync and statistics."""

import asyncio
import json
import math
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import permutations, product
from random import Random
from types import SimpleNamespace

import pytest

from mi_fitness_mcp.adapters.base import IncompletePageError, InvalidRecordError
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.models import DailyActivity, HeartRateSample
from mi_fitness_mcp.services.analytics import AnalyticsService, _circular_mean_minutes
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database

META = {"provider": "mi_fitness", "source_type": "cloud_session"}


@pytest.fixture
def db(tmp_path):
    local = Database(tmp_path / "synthetic.db")
    try:
        yield local
    finally:
        local.close()


def sample(uid, key, timestamp, bpm=70, kind="passive"):
    return HeartRateSample(id=key, user_id=uid, timestamp=timestamp, bpm=bpm, sample_type=kind, **META)


@pytest.mark.parametrize("start", [date.min, date(2024, 2, 26), date.max - timedelta(days=8)])
@pytest.mark.parametrize("density", [1, 43])
def test_dates_partition_by_stored_civil_day_and_account(db, start, density):
    rng = Random(start.toordinal())
    days = [(start + timedelta(days=i)).isoformat() for i in range(9)]
    rows = [
        sample(uid, f"{i}-{n}", f"{day}T23:{n:02d}:00{rng.choice(('+14:00', '-10:00', '+00:00'))}",
               rng.randrange(50, 110), "resting" if n % 4 == 1 else "passive")
        for uid in ("a", "b")
        for i, day in enumerate(days) if rng.randrange(2)
        for n in range(density)
    ]
    rng.shuffle(rows)
    db.upsert("heart_rate", rows)
    first, last = days[0], days[-1]
    edges = (("low", 0, 80), ("high", 80, 200))

    for uid in ("a", "b", "absent"):
        scoped = [row for row in rows if row.user_id == uid]
        present = {row.timestamp.date().isoformat() for row in scoped}
        assert db.distinct_dates("heart_rate", uid, first, last) == sorted(present)
        result, = AnalyticsService(db, uid).find_data_gaps(first, last, ["heart_rate"])
        reported_missing = [
            (date.fromisoformat(gap["start_date"]) + timedelta(days=i)).isoformat()
            for gap in result["gaps"] for i in range(gap["days"])
        ]
        assert reported_missing == [day for day in days if day not in present]
        assert all(g["days"] == (date.fromisoformat(g["end_date"]) - date.fromisoformat(g["start_date"])).days + 1
                   for g in result["gaps"])
        assert result["days_with_data"] + result["missing_days"] == len(days)
        assert result["days_with_data"] == len(present)

        summary = db.heart_rate_summary_data(uid, first, last, edges)
        assert summary["overall"]["count"] == len(scoped)
        assert summary["zone_samples"] == {
            name: sum(low <= row.bpm < high for row in scoped if row.sample_type == "passive")
            for name, low, high in edges
        }
        assert [d["date"] for d in summary["days"]] == sorted(present)
        for daily in summary["days"]:
            group = [r for r in scoped if r.timestamp.date().isoformat() == daily["date"]]
            values = [r.bpm for r in group]
            resting = [r.bpm for r in group if r.sample_type == "resting"]
            expected_mean = (Decimal(sum(values)) / len(values)).quantize(Decimal(".1"), rounding=ROUND_HALF_UP)
            assert daily == {
                "date": daily["date"], "samples": len(values), "min_bpm": min(values), "max_bpm": max(values),
                "avg_bpm": float(expected_mean),
                "resting_bpm": round(sum(resting) / len(resting), 2) if resting else None,
            }


@pytest.mark.parametrize("bad", ["2024-02-30T00:10", "2024-03-00T00:00", "2024-03-0A"])
def test_legacy_day_prefix_never_hides_subsequent_days(db, bad):
    days = ("2024-02-29", "2024-03-01", "2024-03-11")
    db.upsert("heart_rate", [
        sample("a", f"{i}-{j}", f"{day}T00:00:00+08:00")
        for i, day in enumerate(days) for j in range(20)
    ])
    with db._get_connection() as conn:
        conn.execute("UPDATE heart_rate_samples SET timestamp = ? WHERE id = '0-0'", (bad,))
        conn.commit()
    assert db.distinct_dates("heart_rate", "a", days[0], days[-1]) == sorted((*days, bad[:10]))
    answer, = AnalyticsService(db, "a").find_data_gaps(days[0], days[-1], ["heart_rate"])
    assert answer["days_with_data"] == len(days)


def test_mixed_density_presence_does_not_scan_minute_samples(db):
    start = datetime(2023, 1, 1)
    later = "2026-12-01"
    with db._get_connection() as conn:
        conn.executemany(
            "INSERT INTO heart_rate_samples (id,provider,source_type,user_id,timestamp,bpm,sample_type) "
            "VALUES (?, 'mi_fitness', 'cloud_session', 'a', ?, 70, 'passive')",
            ((str(i), (start + timedelta(minutes=i)).isoformat()) for i in range(24 * 1440)),
        )
        conn.commit()
    db.upsert("heart_rate", [sample("a", "later", later + "T00:00:00+08:00")])
    ticks = 0

    def tick():
        nonlocal ticks
        ticks += 1
        return 0

    with db._get_connection() as conn:
        conn.set_progress_handler(tick, 1000)
        try:
            assert db.distinct_dates("heart_rate", "a", "2023-01-01", later) == [
                *((start.date() + timedelta(days=i)).isoformat() for i in range(24)), later,
            ]
        finally:
            conn.set_progress_handler(None, 0)
    assert ticks < 20  # A full DISTINCT scan of 34,561 samples exceeds this by an order of magnitude.


@pytest.mark.parametrize("missing_index", [False, True])
def test_latest_matches_instant_order_even_with_ties_and_offset_changes(db, missing_index):
    rng = Random(812)
    rows = [
        sample("a", f"{d}-{i}", f"2026-04-0{d}T{rng.randrange(24):02d}:{i:02d}:00+08:00", 65 + i)
        for d in (1, 2) for i in range(50)
    ]
    rows.extend([
        sample("a", "west", "2026-04-02T23:58:00.000001-23:59", 120),
        sample("a", "tie", "2026-04-02T23:58:00.000001-23:59", 121),
        sample("a", "east", "2026-04-04T00:01:00+23:59", 122),
        sample("b", "other", "2026-04-04T23:59:59-12:00", 130),
        sample("a", "outside", "2026-04-05T00:00:00+14:00", 140),
    ])
    db.upsert("heart_rate", rows)
    if missing_index:
        with db._get_connection() as conn:
            conn.execute("DROP INDEX idx_heart_rate_samples_user_timestamp")
    q = AnalyticsService(db, "a")
    first, last = "2026-04-01", "2026-04-04"
    scoped = [r for r in rows if r.user_id == "a" and r.timestamp.day <= 4]
    expected = {}
    for r in sorted(scoped, key=lambda r: (r.timestamp, r.timestamp.isoformat())):
        expected[r.timestamp.date().isoformat()] = r.bpm
    assert q.get_metric_series("avg_heart_rate", first, last, aggregation="latest") == [
        {"date": day, "value": value} for day, value in sorted(expected.items())
    ]
    assert q.get_overview(last)["latest_heart_rate"] == 121
    assert q.get_metric_series("avg_heart_rate", first, first, aggregation="latest")[0]["value"] == expected[first]


@pytest.mark.parametrize("seed", [0, 23, 808])
def test_upsert_matches_last_write_wins_map_and_replay(db, seed):
    rng = Random(seed)
    stamp = "2024-03-01T13:00:00+08:00"
    stored = {}
    for size in range(1, 19):
        rows = [sample(rng.choice("ab"), str(rng.randrange(5)), stamp, rng.randrange(69, 74)) for _ in range(size)]
        incoming = {(r.user_id, r.id): r.bpm for r in rows}
        added = len(incoming.keys() - stored.keys())
        updated = sum(stored[k] != incoming[k] for k in incoming.keys() & stored.keys())
        assert db.upsert("heart_rate", rows) == {"added": added, "updated": updated, "skipped": size - added - updated}
        stored.update(incoming)
        assert db.upsert("heart_rate", rows) == {"added": 0, "updated": 0, "skipped": size}
        for uid in "ab":
            result = db.query("heart_rate", uid, stamp[:10], stamp[:10], columns=("id", "bpm"))
            assert {r["id"]: r["bpm"] for r in result} == {k: v for (u, k), v in stored.items() if u == uid}


@pytest.mark.parametrize("next_cursor", [None, "2024-03-02T12:00:00+08:00"])
def test_synchronized_chunk_has_one_owner_even_without_a_cursor(db, next_cursor):
    stamp = "2024-03-01T12:00:00+08:00"
    db.upsert_with_cursor("heart_rate", [sample("a", "original", stamp)], "a", stamp)
    checkpoints = db.get_all_sync_states("a"), db.get_all_sync_states("b")
    for rows in permutations([sample("a", "new", stamp), sample("b", "original", stamp)]):
        version = db.cache_token()
        with pytest.raises(ValueError, match="cursor's account"):
            db.upsert_with_cursor("heart_rate", iter(rows), "a", next_cursor)
        assert (db.get_all_sync_states("a"), db.get_all_sync_states("b")) == checkpoints
        assert db.cache_token() == version
        assert db.count("heart_rate", "a", stamp[:10], stamp[:10]) == 1
        assert db.count("heart_rate", "b", stamp[:10], stamp[:10]) == 0


def test_checkpoint_monotone_by_civil_day_not_by_utc(db):
    early_local = datetime.fromisoformat("2024-03-01T23:00:00-08:00")
    late_local = datetime.fromisoformat("2024-03-02T01:00:00+14:00")
    assert early_local > late_local
    for i, order in enumerate(permutations([early_local, late_local, None])):
        uid = str(i)
        for cursor in order:
            db.update_sync_state(uid, "heart_rate", cursor)
        assert db.get_sync_state(uid, "heart_rate")["last_record_timestamp"] == late_local.isoformat()


@pytest.mark.parametrize("n", [0, -1, -7])
def test_sync_rejects_nonprogressing_chunk_size(n):
    with pytest.raises(ValueError, match="chunk_days"):
        SyncService(None, None, chunk_days=n)


@pytest.mark.parametrize("n", [1, 2, 7, 90])
async def test_chunks_are_a_disjoint_partition_at_calendar_maximum(n, monkeypatch):
    sync = SyncService(SimpleNamespace(is_connected=lambda: True), None, chunk_days=n)
    days = [(date.max - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    partitions = [(part[0], part[-1]) for i in range(0, len(days), n) if (part := days[i:i + n])]
    actual = []

    async def fetch(_kind, first, last, _timeout, *, gaps_only):
        assert not gaps_only
        actual.append((first, last))
        assert actual == partitions[:len(actual)]
        return {"added": 0, "updated": 0, "skipped": 0}

    monkeypatch.setattr(sync, "_sync_range", fetch)
    result = await sync._sync_data_type_unlocked("heart_rate", days[0], days[-1], False, None)
    assert result["status"] == "ok" and actual == partitions


@pytest.mark.parametrize("field", ["data_list", "sport_records"])
@pytest.mark.parametrize("page_count", [1, 2, 5])
async def test_pagination_requires_a_terminal_page_and_cursor_progress(field, page_count, monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    adapter.max_pages = page_count
    rows = [{"time": i, "value": {"steps": i}} for i in range(page_count)]
    for ending in ("data", "empty", "missing_marker", "missing_list", "bad_row", "missing_cursor", "repeat", "cap"):
        calls = []

        async def request(_base, _path, params, calls=calls, ending=ending):
            i = len(calls)
            calls.append(params.get("next_key"))
            if i < page_count - 1:
                return {field: [rows[i]], "has_more": True, "next_key": i}
            return {
                "data": {field: [rows[i]], "has_more": False},
                "empty": {field: [], "has_more": False},
                "missing_marker": {field: []},
                "missing_list": {"has_more": False},
                "bad_row": {field: [{"time": 5}], "has_more": False},
                "missing_cursor": {field: [], "has_more": True, "next_key": " "},
                "repeat": {field: [], "has_more": True, "next_key": str(i - 1)},
                "cap": {field: [], "has_more": True, "next_key": i},
            }[ending]

        monkeypatch.setattr(adapter, "_request", request)
        if ending in {"data", "empty"}:
            assert await adapter._fetch_pages("fixture", "/", {}, field) == (rows if ending == "data" else rows[:-1])
        else:
            match = {
                "missing_marker": "has_more", "missing_list": "array", "bad_row": "array",
                "missing_cursor": "no next cursor", "cap": "page limit",
                "repeat": "loop" if page_count > 1 else "page limit",
            }[ending]
            with pytest.raises(IncompletePageError, match=match):
                await adapter._fetch_pages("fixture", "/", {}, field)
        assert calls == [None, *(str(i) for i in range(page_count - 1))]


def test_cloud_value_decoding_distinguishes_missing_zero_and_corruption():
    decode = MiFitnessCloudAdapter._parse_value
    for raw in (None, "", "null", "{}", {}):
        assert decode({"value": raw}) == {}
    for steps, note in product([0, 1, 6000], ["", "测试"]):
        record = {"steps": steps, "note": note}
        assert decode({"value": json.dumps(record)}) == decode({"value": record}) == record
    for raw in ([], 0, False, "[]", '"fixture-marker"', '{"fixture-marker":'):
        with pytest.raises(InvalidRecordError) as error:
            decode({"value": raw})
        assert "fixture-marker" not in str(error.value) + error.value.diagnostic


def test_step_evidence_matches_model_across_reports_and_calorie_only_updates(db):
    kinds = {  # (stored number, marker, observed value); None record means no sample.
        "absent": None, "legacy_zero": (0, None, None), "legacy_count": (6000, None, 6000),
        "zero": (0, True, 0), "count": (2000, True, 2000), "calorie": (0, False, None),
    }
    days = ["2024-02-26", "2024-02-29"]
    for i, (a, b) in enumerate(product(kinds, repeat=2)):
        uid = str(i)

        def write(day, steps, marker, uid=uid):
            return DailyActivity(id=day, date=day, user_id=uid, steps=steps, steps_recorded=marker,
                                 active_kcal=25, distance_m=0, **META)

        known = []
        for day, key in zip(days, (a, b), strict=True):
            if kinds[key] is not None:
                count, marker, evidence = kinds[key]
                db.upsert("daily_activity", [write(day, count, marker is not False)])
                if marker is None:
                    with db._get_connection() as conn:
                        conn.execute("UPDATE daily_activity SET steps_recorded=NULL WHERE user_id=? AND id=?", (uid, day))
                        conn.commit()
                db.upsert("daily_activity", [write(day, 0, False)])
                if evidence is not None:
                    known.append((day, evidence))

        svc = AnalyticsService(db, uid)
        start, end = "2024-02-25", "2024-03-02"
        overview = svc.get_overview(end)["last_7_days"]
        report = svc.get_period_report(start, end, chart_metric="steps")
        series = report["daily"]["steps"]
        assert series["current"] == [None, dict(known).get(days[0]), None, None, dict(known).get(days[1]), None, None]
        assert series["previous"] == [None] * 7
        assert "daily" not in svc.get_period_report(start, end)
        coverage = svc.get_data_coverage(include_fields=True)
        if coverage:
            assert coverage[0]["field_counts"]["steps"] == len(known)
            assert "steps_recorded" not in coverage[0]["field_counts"]
            assert "field_counts" not in svc.get_data_coverage()[0]
        avg = round(sum(v for _, v in known) / len(known)) if known else None
        assert overview["avg_steps"] == report["metrics"]["avg_daily_steps"] == avg
        assert overview["days_with_data"] == report["coverage"]["current"]["steps_days"] == len(known)
        assert overview["missing_days"] == report["coverage"]["current"]["steps_missing_days"] == 7 - len(known)
        assert overview["data_through"] == (known[-1][0] if known else None)


async def test_sleep_partition_duration_and_order_invariance(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    monkeypatch.setattr(adapter, "is_connected", lambda: True)
    start = 1709164800
    lengths = (120, 179, 43)
    ends = (start, start + lengths[0], start + sum(lengths[:2]), start + sum(lengths))
    stages = [{"start_time": a, "end_time": b, "state": i}
              for a, b, i in zip(ends[:-1], ends[1:], (2, 5, 4), strict=True)]
    for delta in (-1, 0, 1):  # Overlap, complete partition, one-second gap.
        variant = [stages[0], {**stages[1], "start_time": ends[1] + delta}, stages[2]]
        for order in permutations(variant):
            async def pages(*_args, order=order):
                return [{"time": ends[-1], "value": {"bedtime": start, "wake_up_time": ends[-1],
                         "duration": 800, "awake_duration": 1, "items": list(order)}}]

            monkeypatch.setattr(adapter, "_fetch_key", pages)
            rec, = [row async for row in adapter.iter_sleep_sessions("2024-02-29", "2024-02-29")]
            asleep = (lengths[0] + lengths[2]) // 60 if delta == 0 else sum(lengths) // 60 - 1
            assert rec.time_asleep_minutes == asleep
            assert rec.duration_minutes == sum(lengths) // 60 == rec.time_asleep_minutes + rec.time_awake_minutes
            if delta:
                assert not rec.stages
            else:
                assert sum(stage.minutes for stage in rec.stages) == rec.duration_minutes
                assert sum(stage.minutes for stage in rec.stages if stage.stage == "awake") == rec.time_awake_minutes


def test_circular_mean_is_permutation_invariant_including_zero_resultant():
    for minute in range(0, 720, 23):
        for order in permutations([minute, minute + 720, (minute + 171) % 1440, (minute + 891) % 1440]):
            middle = sorted(order)[1:3]
            assert _circular_mean_minutes(list(order)) == sum(middle) / 2
        around_midnight = [(minute + delta) % 1440 for delta in (-15, 0, 15)]
        for order in permutations(around_midnight):
            error = (_circular_mean_minutes(list(order)) - minute + 720) % 1440 - 720
            assert math.isclose(error, 0, abs_tol=1e-8)


@pytest.mark.parametrize("invalidate", ["clear", "delete", "prefix", "refresh"])
async def test_stale_flight_cannot_repopulate_new_cache_epoch(invalidate):
    cache = TTLCache("property")
    started, release = asyncio.Event(), asyncio.Event()
    key = "user:metric"

    async def stale():
        started.set()
        await release.wait()
        return {"values": ["stale"]}

    async def fresh():
        return {"values": ["fresh"]}

    task = asyncio.create_task(cache.get_or_set_async(key, stale, 60))
    try:
        await started.wait()
        if invalidate == "clear":
            cache.clear()
        elif invalidate == "delete":
            cache.delete(key)
        elif invalidate == "prefix":
            cache.invalidate_prefix("user:")
        data = await cache.get_or_set_async(key, fresh, 60, force_refresh=invalidate == "refresh")
        data["values"].append("mutation")
    finally:
        release.set()
        assert await task == {"values": ["stale"]}
    assert cache.get(key) == (True, {"values": ["fresh"]})
