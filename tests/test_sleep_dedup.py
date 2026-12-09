"""Storage regressions for duplicate versions of the same sleep session."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.models import SleepSession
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
        # The upstream adapter infers a nap from this short, phase-less payload.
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
    assert _rows(db)[-1]["is_nap"] == 1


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
