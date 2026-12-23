"""Storage regressions for duplicate versions of the same sleep session."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import pytest

from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.models import SleepSession
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import TABLES, Database

DAY = "2026-04-02"
NEXT_DAY = "2026-04-03"
ZONE = timezone(timedelta(hours=8))
BED = int(datetime(2026, 4, 2, 1, tzinfo=ZONE).timestamp())
LATE_BED = int(datetime(2026, 4, 2, 23, 30, tzinfo=ZONE).timestamp())
FULL_STAGES = [(2, 40), (3, 100), (2, 30), (4, 70), (5, 8)]


def _cloud_sleep(*, start=BED, stages=(), duration=30, sid="wearable", collected=None, score=None):
    end = start
    items = []
    for state, minutes in stages:
        next_end = end + minutes * 60
        items.append({"start_time": end, "end_time": next_end, "state": state})
        end = next_end
    if not items:
        end += duration * 60
    value = {"bedtime": start, "wake_up_time": end, "items": items, "sleep_score": score}
    if not stages:
        # Upstream omitted is_nap with zeroed stage totals; v1.0.4.5 keeps classification unknown (None)
        # instead of asserting nap purely from duration < 180 min.
        value.update(sleep_deep_duration=0, sleep_light_duration=0, sleep_rem_duration=0)
    return {
        "key": "sleep",
        "sid": sid,
        "time": end if collected is None else collected,
        "zone_offset": 28800,
        "value": json.dumps(value),
    }


def _sleep_id(record):
    return f"{record['sid']}_{record['time']}"


def _sync(monkeypatch, db, records):
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    adapter._connected, adapter._client = True, object()

    async def fetch(key, start, end):
        assert key == "sleep"
        return records

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    return SyncService(adapter, db)


def _rows(db, day=DAY):
    return db.query("sleep", "fixture", day, day)


def _session(key, start, minutes, stages=(), *, user="fixture"):
    return SleepSession(
        id=key, sleep_id=key, provider="mi_fitness", source_type="cloud_session", user_id=user,
        start_at=start, end_at=start + timedelta(minutes=minutes), duration_minutes=minutes,
        time_asleep_minutes=minutes, time_awake_minutes=0,
        stages=[{"stage": name, "minutes": length} for name, length in stages],
    )


@pytest.mark.parametrize("full_first", [False, True])
def test_review_matches_same_instant_with_disjoint_local_date_windows(db, full_first):
    original = datetime.fromisoformat("2026-04-01T23:30:00-12:00")
    shifted = original.astimezone(timezone(timedelta(hours=14)))
    assert (shifted.date() - original.date()).days == 2
    short = _session("short", original, 25)
    full = _session("full", shifted, 480, [("deep", 180), ("light", 300)])
    first, second = (full, short) if full_first else (short, full)
    assert db.upsert("sleep", [first])["added"] == 1
    assert db.upsert("sleep", [second]) == {"added": 0, "updated": int(not full_first), "skipped": int(full_first)}
    assert db.query("sleep", "fixture", "2026-04-01", "2026-04-03", columns=("id",)) == [{"id": "full"}]
    assert db.upsert("sleep", [short, full]) == {"added": 0, "updated": 0, "skipped": 2}


def test_review_long_span_replay_matches_by_bedtime_not_wake_window(db):
    start = datetime(2026, 4, 2, 23, 30, tzinfo=ZONE)
    full = _session("full", start, 48 * 60)
    short = _session("short", start, 20)
    db.upsert("sleep", [full])
    assert db.upsert("sleep", [short]) == {"added": 0, "updated": 0, "skipped": 1}
    assert db.count("sleep", "fixture", DAY, "2026-04-05") == 1


def test_review_distinct_instants_in_a_repeated_wall_clock_hour_are_not_merged(db):
    class FoldZone(tzinfo):
        def utcoffset(self, stamp):
            return timedelta(hours=-4 - stamp.fold)

    zone = FoldZone()
    one = datetime(2026, 11, 1, 1, 30, tzinfo=zone)
    two = one.replace(fold=1)
    assert one == two and one.astimezone(UTC) != two.astimezone(UTC)
    rows = [
        _session(key, stamp, 40).model_copy(update={"end_at": stamp.astimezone(UTC) + timedelta(minutes=40)})
        for key, stamp in [("first", one), ("second", two)]
    ]
    assert db.upsert("sleep", rows)["added"] == 2
    assert db.count("sleep", "fixture", "2026-11-01", "2026-11-01") == 2


@pytest.mark.parametrize("weak_minutes", [1, 481])
def test_review_rem_does_not_replace_nearly_complete_stages_with_inconsistent_totals(db, weak_minutes):
    start = datetime(2026, 4, 2, 1, tzinfo=ZONE)
    # Independently displayed stage lengths are rounded down to minutes.
    full = _session("full", start, 480, [("deep", 180), ("light", 299)])
    weak = _session("rem-only", start, 480, [("rem", weak_minutes)])
    db.upsert("sleep", [full])
    assert db.upsert("sleep", [weak]) == {"added": 0, "updated": 0, "skipped": 1}
    assert _rows(db)[0]["id"] == "full"


def test_review_invalid_legacy_time_preserves_unrelated_rows_and_exact_id_can_repair(db):
    start = datetime(2026, 4, 2, 1, tzinfo=ZONE)
    old = _session("legacy", start, 50, [("deep", 20), ("light", 20), ("rem", 10)])
    db.upsert("sleep", [old])
    with db._get_connection() as conn:
        conn.execute("UPDATE sleep_sessions SET start_at = ? WHERE id = ?", (f"{DAY}Tfixture-only", old.id))
        conn.commit()

    assert db.upsert("sleep", [_session("unrelated", start + timedelta(hours=5), 30)])["added"] == 1
    entries = {period["id"]: period["start_at"] for period in _rows(db)}
    assert entries["legacy"] == f"{DAY}Tfixture-only"
    repaired = _session("legacy", start, 50)
    assert db.upsert("sleep", [repaired]) == {"added": 0, "updated": 1, "skipped": 0}
    assert {period["id"]: period["start_at"] for period in _rows(db)}["legacy"] == start.isoformat()


def test_review_inverted_interval_never_beats_existing_valid_id(db):
    start = datetime(2026, 4, 2, 1, tzinfo=ZONE)
    valid = _session("same", start, 60)
    reversed_end = _session("same", start, 60, [("rem", 60)]).model_copy(update={
        "end_at": start - timedelta(seconds=1),
    })
    assert db.upsert("sleep", [valid])["added"] == 1
    assert db.upsert("sleep", [reversed_end]) == {"added": 0, "updated": 0, "skipped": 1}
    assert _rows(db)[0]["end_at"] == valid.end_at.isoformat()


def test_review_weak_id_correction_does_not_link_two_independent_bedtimes(db):
    first = datetime(2026, 4, 2, 1, tzinfo=ZONE)
    second = first + timedelta(days=1)
    db.upsert("sleep", [_session("a", first, 420)])
    bridge = _session("a", second, 20)
    full = _session("b", second, 480, [("deep", 180), ("light", 300)])
    assert db.upsert("sleep", [bridge, full]) == {"added": 1, "updated": 0, "skipped": 1}
    assert db.upsert("sleep", [full, bridge]) == {"added": 0, "updated": 0, "skipped": 2}
    assert db.query("sleep", "fixture", DAY, NEXT_DAY, columns=("id",)) == [{"id": "a"}, {"id": "b"}]


@pytest.mark.parametrize("cursor", [None, "2026-04-03"])
def test_review_mixed_account_sleep_chunk_is_atomic_even_without_checkpoint(db, cursor):
    start = datetime(2026, 4, 2, 1, tzinfo=ZONE)
    first = _session("ours", start, 60)
    second = _session("other", start, 60, user="other")
    db.update_sync_state("fixture", "sleep", start)
    saved = db.get_sync_state("fixture", "sleep")
    version = db.cache_token()
    for records in ((first, second), (second, first)):
        with pytest.raises(ValueError, match="cursor's account"):
            db.upsert_with_cursor("sleep", iter(records), "fixture", cursor)
        assert db.get_sync_state("fixture", "sleep") == saved
        assert db.get_sync_state("other", "sleep") is None
        assert _rows(db) == [] and db.count("sleep", "other", DAY, DAY) == 0
        assert db.cache_token() == version


@pytest.fixture
def db(tmp_path):
    with closing(Database(tmp_path / "sleep.db")) as db:
        yield db


@pytest.mark.parametrize("reverse", [False, True])
async def test_sleep_sync_deduplicates_in_any_order(db, monkeypatch, reverse):
    rich = _cloud_sleep(stages=FULL_STAGES)
    short = _cloud_sleep(collected=BED + 30_000)
    deep_light_only = _cloud_sleep(stages=[(2, 100), (3, 250)], collected=BED + 31_000)
    records = [short, rich, deep_light_only]
    if reverse:
        records.reverse()

    result = await _sync(monkeypatch, db, records).sync_data_type("sleep", DAY, DAY, force_full=True)
    assert (result["status"], result["added"], result["updated"], result["skipped"]) == (
        "ok", 1, 0, 2,
    )
    night, = _rows(db)
    assert night["sleep_id"] == _sleep_id(rich)
    assert night["is_nap"] == 0
    assert json.loads(night["stages"]) == [
        {"stage": stage, "minutes": minutes}
        for stage, minutes in [("deep", 40), ("light", 100), ("deep", 30), ("rem", 70), ("awake", 8)]
    ]


async def test_sleep_resync_skips_weaker_versions(db, monkeypatch):
    rich = _cloud_sleep(stages=FULL_STAGES)
    short = _cloud_sleep(collected=BED + 30_000)
    same_id_short = {**short, "time": rich["time"]}
    records = [rich]
    sync = _sync(monkeypatch, db, records)
    assert (await sync.sync_data_type("sleep", DAY, DAY))["added"] == 1
    before = _rows(db)

    records[:] = [short, same_id_short]
    result = await sync.sync_data_type("sleep", DAY, DAY, force_full=True)
    assert (result["status"], result["added"], result["updated"], result["skipped"]) == (
        "ok", 0, 0, 2,
    )
    assert _rows(db) == before


@pytest.mark.parametrize(("short_sid", "long_sid"), [("phone", "wearable"), (None, "wearable"), (None, None)])
async def test_sleep_resync_deduplicates_across_sources(db, monkeypatch, short_sid, long_sid):
    short = _cloud_sleep(sid=short_sid)
    rich = _cloud_sleep(stages=FULL_STAGES, sid=long_sid)
    records = [short]
    sync = _sync(monkeypatch, db, records)
    assert (await sync.sync_data_type("sleep", DAY, DAY))["added"] == 1
    assert _rows(db)[0]["device_id"] is None

    records[:] = [rich]
    result = await sync.sync_data_type("sleep", DAY, DAY, force_full=True)
    assert (result["added"], result["updated"], result["skipped"]) == (0, 1, 0)
    night, = _rows(db)
    assert night["sleep_id"] == _sleep_id(rich)
    assert night["device_id"] is None


async def test_sleep_resync_replaces_previous_day_with_overnight_extension(db, monkeypatch):
    short = _cloud_sleep(start=LATE_BED, duration=25)
    overnight = _cloud_sleep(start=LATE_BED, stages=[(2, 150), (3, 200), (4, 130)])
    records = [short]
    sync = _sync(monkeypatch, db, records)
    assert (await sync.sync_data_type("sleep", DAY, DAY))["added"] == 1
    assert _rows(db)[0]["end_at"] == f"{DAY}T23:55:00+08:00"

    records[:] = [overnight]
    result = await sync.sync_data_type("sleep", NEXT_DAY, NEXT_DAY)
    assert (result["added"], result["updated"], result["skipped"]) == (0, 1, 0)
    assert _rows(db) == []
    night, = _rows(db, NEXT_DAY)
    assert night["end_at"] == f"{NEXT_DAY}T07:30:00+08:00"

    records[:] = [short]
    result = await sync.sync_data_type("sleep", DAY, DAY, force_full=True)
    assert (result["added"], result["updated"], result["skipped"]) == (0, 0, 1)
    assert _rows(db) == []
    assert _rows(db, NEXT_DAY) == [night]


async def test_sleep_resync_keeps_independent_records_with_distinct_starts(db, monkeypatch):
    night = _cloud_sleep(stages=FULL_STAGES)
    overlap = _cloud_sleep(start=BED + 20 * 60)
    nap = _cloud_sleep(start=BED + 12 * 3600)
    records = [night]
    sync = _sync(monkeypatch, db, records)
    assert (await sync.sync_data_type("sleep", DAY, DAY))["added"] == 1

    records[:] = [overlap, nap]
    result = await sync.sync_data_type("sleep", DAY, DAY)
    assert (result["added"], result["updated"], result["skipped"]) == (2, 0, 0)
    assert {row["sleep_id"] for row in _rows(db)} == {
        _sleep_id(record) for record in (night, overlap, nap)
    }
    assert _rows(db)[-1]["is_nap"] is None


async def test_sleep_priority_persists_and_uses_collection_time_then_score(tmp_path, monkeypatch):
    path = tmp_path / "sleep.db"
    latest = _cloud_sleep(stages=FULL_STAGES, collected=BED + 25_000)
    earlier = _cloud_sleep(stages=FULL_STAGES, collected=BED + 24_000, score=80)
    shorter = _cloud_sleep(stages=[(2, 50), (3, 50), (4, 50)], collected=BED + 26_000)
    scored = _cloud_sleep(stages=FULL_STAGES, collected=latest["time"], sid="band", score=80)
    later_revision = _cloud_sleep(stages=FULL_STAGES, collected=latest["time"], sid="band", score=83)
    with closing(Database(path)) as db:
        assert (await _sync(monkeypatch, db, [latest]).sync_data_type("sleep", DAY, DAY))["added"] == 1
    with closing(Database(path)) as db:
        records = [shorter, earlier]
        sync = _sync(monkeypatch, db, records)
        result = await sync.sync_data_type("sleep", DAY, DAY)
        assert (result["added"], result["updated"], result["skipped"]) == (0, 0, 2)
        assert _rows(db)[0]["sleep_id"] == _sleep_id(latest)

        records[:] = [scored, later_revision]
        result = await sync.sync_data_type("sleep", DAY, DAY)
        assert (result["added"], result["updated"], result["skipped"]) == (0, 1, 1)
        night, = _rows(db)
        assert (night["sleep_id"], night["sleep_score"]) == (_sleep_id(scored), 83)


def test_sleep_mixed_offset_interval_is_safe_and_accounts_are_isolated(db):
    start = datetime(2026, 4, 2, 1, tzinfo=ZONE)
    model = SleepSession(
        id="aware", sleep_id="aware", provider="mi_fitness", source_type="cloud_session",
        user_id="fixture", start_at=start, end_at=start + timedelta(hours=1),
        duration_minutes=60, time_asleep_minutes=60, time_awake_minutes=0,
    )
    mixed = model.model_copy(update={
        "id": "mixed", "sleep_id": "mixed", "end_at": model.end_at.replace(tzinfo=None),
    })
    another_account = model.model_copy(update={"user_id": "another-fixture"})
    assert db.upsert("sleep", [mixed, model, another_account])["added"] == 3
    assert {row["id"] for row in _rows(db)} == {"aware", "mixed"}


async def test_sleep_replacement_rolls_back_if_cursor_write_fails(db, monkeypatch):
    short = _cloud_sleep()
    rich = _cloud_sleep(stages=FULL_STAGES)
    records = [short]
    sync = _sync(monkeypatch, db, records)
    assert (await sync.sync_data_type("sleep", DAY, DAY))["added"] == 1
    before = _rows(db)
    saved_cursor = db.get_sync_state("fixture", "sleep")
    records[:] = [rich]

    def fail_cursor(*_):
        raise sqlite3.OperationalError("fixture cursor write failed")

    with monkeypatch.context() as patch:
        patch.setattr(db, "_write_sync_cursor", fail_cursor)
        result = await sync.sync_data_type("sleep", DAY, DAY)
    assert result["status"] == "error"
    assert _rows(db) == before
    assert db.get_sync_state("fixture", "sleep") == saved_cursor

    result = await sync.sync_data_type("sleep", DAY, DAY)
    assert (result["status"], result["added"], result["updated"]) == ("ok", 0, 1)
    night, = _rows(db)
    assert night["sleep_id"] == _sleep_id(rich)


async def test_sleep_resync_reconciles_duplicates_in_existing_schema(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    rich = _cloud_sleep(stages=FULL_STAGES)
    short = _cloud_sleep(sid=None)
    with closing(Database(path)):
        pass
    with closing(sqlite3.connect(path)) as conn:
        for record in (rich, short):
            sleep_id = _sleep_id(record)
            minutes = (record["time"] - BED) // 60
            end = datetime.fromtimestamp(record["time"], ZONE).isoformat()
            conn.execute(
                "INSERT INTO sleep_sessions "
                "(id, provider, source_type, user_id, sleep_id, start_at, end_at, "
                "duration_minutes, time_asleep_minutes, time_awake_minutes, stages) "
                "VALUES (?, 'mi_fitness', 'cloud_session', 'fixture', ?, ?, ?, ?, ?, 0, '[]')",
                (f"mi_fitness_sleep_{sleep_id}", sleep_id, f"{DAY}T01:00:00+08:00", end, minutes, minutes),
            )
        conn.commit()

    with closing(Database(path)) as db:
        assert len(_rows(db)) == 2
        result = await _sync(monkeypatch, db, [rich]).sync_data_type("sleep", DAY, DAY, force_full=True)
        assert (result["added"], result["updated"], result["skipped"]) == (0, 1, 0)
        night, = _rows(db)
        assert night["sleep_id"] == _sleep_id(rich)
        with db._get_connection() as conn:
            assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'sleep_sessions'").fetchone()[0] == (
                TABLES["sleep"].ddl().replace("IF NOT EXISTS ", "", 1)
            )


@pytest.mark.parametrize("old_stages,legacy_minutes", [
    ([("light", 90), ("awake", 10)], 100),
    ([("light", 60), ("rem", 40)], 65),
])
async def test_resync_unclassified_sleep_replaces_legacy_estimates(db, monkeypatch, old_stages, legacy_minutes):
    # The legacy mapper guessed light/REM; neither is supported by the new payload.
    sample = _cloud_sleep(stages=[(6, 40), (5, 10), (6, 50)])
    value = json.loads(sample["value"])
    value.update(sleep_deep_duration=0, sleep_light_duration=0, sleep_awake_duration=10, duration=90)
    sample["value"] = value
    key = "mi_fitness_sleep_" + _sleep_id(sample)
    stale = _session(key, datetime.fromtimestamp(BED, ZONE), 100, old_stages).model_copy(update={
        "duration_minutes": legacy_minutes, "time_asleep_minutes": legacy_minutes - 10, "time_awake_minutes": 10,
    })
    db.upsert("sleep", [stale])
    sync = _sync(monkeypatch, db, [sample])
    result = await sync.sync_data_type("sleep", DAY, DAY)
    assert (result["updated"], result["added"]) == (1, 0)
    row, = _rows(db)
    assert (row["duration_minutes"], row["time_asleep_minutes"], row["time_awake_minutes"]) == (100, 90, 10)
    assert not row["is_nap"] and not json.loads(row["stages"])
    assert (await sync.sync_data_type("sleep", DAY, DAY))["skipped"] == 1
    assert db.get_sync_state("fixture", "sleep")["completed_through"] == DAY
    summary = AnalyticsService(db, "fixture").get_sleep_summary(DAY, DAY)
    assert summary["nights"] == 1 and summary["stage_nights"] == 0 and summary["stage_share_pct"] == {}


@pytest.mark.parametrize("reverse", [True, False])
def test_overlapping_main_sleep_counts_once_without_erasing_sources(db, reverse):
    start = datetime.fromtimestamp(BED, ZONE)
    full = _session("wearable", start, 360, [("deep", 80), ("rem", 80), ("light", 200)])
    coarse = _session("coarse", start + timedelta(minutes=100), 420)
    nap = _session("nap", start + timedelta(minutes=30), 30).model_copy(update={"is_nap": True})
    later = _session("separate", start + timedelta(days=1), 240)
    rows = [full, coarse, nap, later]
    db.upsert("sleep", rows[::-1] if reverse else rows)
    q = AnalyticsService(db, "fixture")
    assert len(q.get_sleep_sessions(DAY, NEXT_DAY)) == 4
    assert q.get_sleep_summary(DAY, NEXT_DAY, include_daily=True)["daily"] == [
        {"date": DAY, "value": 360}, {"date": NEXT_DAY, "value": 240},
    ]
    assert q.get_overview(DAY)["sleep_last_night"]["sleep_id"] == "wearable"
    s = q.get_sleep_summary(DAY, NEXT_DAY)
    assert s["nights"] == 2 and s["avg_asleep_minutes"] == s["avg_duration_minutes"] == 300
    assert s["stage_nights"] == 1 and s["overlap_excluded"] == 1
    report = q.get_period_report(DAY, NEXT_DAY, chart_metric="sleep_minutes")
    assert report["metrics"]["avg_sleep_minutes"] == 300
    assert report["daily"]["sleep_minutes"]["current"] == [360, 240]
    for detail in ("summary", "compact", "full"):
        result = q.get_health_context(start_date=DAY, end_date=NEXT_DAY, metrics=["sleep"],
                                      detail=detail, compare="none", include_baseline=False)
        assert result["metrics"]["sleep"]["value"] == 300
        assert result["evidence"]["sleep"]["stage_nights"] == 1
    assert db.count("sleep", "fixture", DAY, NEXT_DAY) == 4


def test_short_intersection_is_not_evidence_of_duplicate_sleep(db):
    start = datetime.fromtimestamp(BED, ZONE)
    db.upsert("sleep", [_session("first", start, 240), _session("next", start + timedelta(minutes=220), 120)])
    s = AnalyticsService(db, "fixture").get_sleep_summary(DAY, DAY)
    assert s["avg_asleep_minutes"] == 180 and s["overlap_excluded"] == 0


async def test_coarse_replay_does_not_erase_consistent_verified_stages(db, monkeypatch):
    records = [_cloud_sleep(stages=FULL_STAGES)]
    sync = _sync(monkeypatch, db, records)
    await sync.sync_data_type("sleep", DAY, DAY)
    before = _rows(db)
    records[:] = [_cloud_sleep(stages=[(6, sum(m for _, m in FULL_STAGES))])]
    assert (await sync.sync_data_type("sleep", DAY, DAY))["skipped"] == 1
    assert _rows(db) == before


@pytest.mark.parametrize("bad", [
    [{"stage": "deep", "minutes": "240"}],
    [{"stage": "light", "minutes": 10}, {"stage": "other", "minutes": 230}],
    [{"stage": "deep", "minutes": 15}],
])
def test_legacy_stage_damage_does_not_invent_coverage_or_lose_duration(db, bad):
    db.upsert("sleep", [_session("legacy", datetime.fromtimestamp(BED, ZONE), 240)])
    encoded = json.dumps(bad)
    with db._write_connection() as conn:
        conn.execute("UPDATE sleep_sessions SET stages=? WHERE id='legacy'", (encoded,))
    svc = AnalyticsService(db, "fixture")
    report = svc.get_period_report(DAY, DAY, metrics=["sleep"])
    assert report["metrics"]["avg_sleep_minutes"] == 240
    assert report["evidence"]["avg_sleep_minutes"]["stage_nights"] == 0
    assert report["sleep"]["stage_share_pct"] == {} and report["sleep"]["stage_nights"] == 0
    assert not svc.get_overview(DAY)["sleep_last_night"].get("stages")
    assert _rows(db)[0]["stages"] == encoded


def test_cross_day_overlap_uses_same_winner_among_unrelated_nights():
    from mi_fitness_mcp.storage.sleep import select_main_sleep

    def night(key, start, minutes):
        end = start + timedelta(minutes=minutes)
        return {"sleep_id": key, "start_at": start.isoformat(), "end_at": end.isoformat(),
                "time_asleep_minutes": minutes, "duration_minutes": minutes}

    base = datetime(2026, 4, 1, 21, tzinfo=ZONE)
    most = night("full", base, 240)
    fragment = night("part", base + timedelta(minutes=10), 70)
    other = night("other", base + timedelta(hours=4), 120)
    naive = night("naive", base.replace(tzinfo=None), 240)
    rows = [night(str(i), base + timedelta(days=i), 420) for i in range(1, 401)]
    for seq in ([fragment, naive, other, most, *rows], [*rows, most, naive, fragment, other]):
        # Mixed naive/aware with identical display wall clock reconciles to the aware record (no double-count).
        assert select_main_sleep(seq) == [row for row in seq if row not in (fragment, naive)]
