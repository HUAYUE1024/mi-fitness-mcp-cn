import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from mi_fitness_mcp.services.sync_service import SyncService


class FakeAdapter:
    def is_connected(self):
        return True

    def get_user_id(self):
        return "u1"

    async def iter_daily_activity(self, start_date, end_date):
        if False:
            yield None


class FakeDatabase:
    def get_sync_state(self, user_id, data_type):
        return None

    def update_sync_state(self, user_id, data_type, timestamp):
        raise AssertionError("empty sync must not advance cursor")

    def upsert(self, data_type, records):
        return {"added": 0, "updated": 0, "skipped": 0}


def test_nonempty_chunk_can_still_use_legacy_storage_stub(monkeypatch):
    db = FakeDatabase()
    events = []
    stamps = [datetime(2026, 4, day, tzinfo=UTC) for day in (3, 1)]
    rows = [SimpleNamespace(collected_at=ts) for ts in stamps]

    def upsert(data_type, records):
        events.append((data_type, records))
        return {"added": len(records), "updated": 0, "skipped": 0}

    def update_cursor(user_id, data_type, last):
        events.append((user_id, data_type, last))

    monkeypatch.setattr(db, "upsert", upsert)
    monkeypatch.setattr(db, "update_sync_state", update_cursor)
    assert SyncService(FakeAdapter(), db)._persist_chunk("daily_activity", rows, "collected_at")["added"] == 2
    assert events == [("daily_activity", rows), ("u1", "daily_activity", max(stamps))]


@pytest.mark.asyncio
async def test_default_lookback_and_date_validation():
    service = SyncService(FakeAdapter(), FakeDatabase(), default_lookback_days=7)
    result = await service.sync_data_type("daily_activity", end_date="2026-07-12")
    assert result["start_date"] == "2026-07-06"
    assert result["end_date"] == "2026-07-12"

    with pytest.raises(ValueError, match="start_date"):
        await service.sync_data_type(
            "daily_activity", start_date="2026-07-13", end_date="2026-07-12"
        )


@pytest.mark.asyncio
async def test_sync_lock_rejects_overlap():
    service = SyncService(FakeAdapter(), FakeDatabase())
    await service._sync_lock.acquire()
    try:
        assert service.sync_in_progress is True
        with pytest.raises(RuntimeError, match="already in progress"):
            await service.sync_data_type(
                "daily_activity", start_date="2026-07-12", end_date="2026-07-12"
            )
    finally:
        service._sync_lock.release()
    assert service.sync_in_progress is False


@pytest.mark.asyncio
async def test_sync_splits_date_range_into_chunks(monkeypatch):
    service = SyncService(FakeAdapter(), FakeDatabase(), chunk_days=3)
    calls = []

    async def fake_range(data_type, start_date, end_date, _timeout, *, gaps_only):
        assert not gaps_only
        calls.append((start_date, end_date))
        return {
            "data_type": data_type,
            "added": 1,
            "updated": 0,
            "skipped": 0,
            "start_date": start_date,
            "end_date": end_date,
        }

    monkeypatch.setattr(service, "_sync_range", fake_range)
    result = await service.sync_data_type(
        "daily_activity", start_date="2026-07-06", end_date="2026-07-12"
    )
    assert calls == [
        ("2026-07-06", "2026-07-08"),
        ("2026-07-09", "2026-07-11"),
        ("2026-07-12", "2026-07-12"),
    ]
    assert result["added"] == 3
    assert len(result["chunks"]) == 3


@pytest.mark.asyncio
async def test_chunk_failure_returns_partial_statistics(monkeypatch):
    service = SyncService(FakeAdapter(), FakeDatabase(), chunk_days=2)
    calls = 0

    async def fake_range(data_type, start_date, end_date, _timeout, *, gaps_only):
        assert not gaps_only
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("cloud unavailable")
        return {
            "data_type": data_type,
            "added": 2,
            "updated": 0,
            "skipped": 0,
            "start_date": start_date,
            "end_date": end_date,
        }

    monkeypatch.setattr(service, "_sync_range", fake_range)
    result = await service.sync_data_type(
        "daily_activity", start_date="2026-07-06", end_date="2026-07-09"
    )
    assert result["status"] == "partial"
    assert result["added"] == 2
    assert result["chunks"][0]["status"] == "ok"
    assert result["chunks"][1]["status"] == "error"


@pytest.mark.asyncio
async def test_concurrent_sync_is_rejected_instead_of_queued(monkeypatch):
    service = SyncService(FakeAdapter(), FakeDatabase())
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_range(data_type, start_date, end_date, _timeout, *, gaps_only):
        assert not gaps_only
        entered.set()
        await release.wait()
        return {"data_type": data_type, "added": 0, "updated": 0, "skipped": 0}

    monkeypatch.setattr(service, "_sync_range", blocked_range)
    first = asyncio.create_task(
        service.sync_data_type("daily_activity", "2026-07-12", "2026-07-12")
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    with pytest.raises(RuntimeError, match="already in progress"):
        await service.sync_data_type(
            "daily_activity", "2026-07-12", "2026-07-12"
        )
    release.set()
    await first


async def test_failed_refresh_suspends_empty_workout_proof_until_success(tmp_path, monkeypatch):
    from contextlib import closing

    from mi_fitness_mcp import server
    from mi_fitness_mcp.adapters.base import InvalidRecordError
    from mi_fitness_mcp.services.analytics import AnalyticsService
    from mi_fitness_mcp.storage import Database

    day = "2026-05-01"

    class Adapter(FakeAdapter):
        def iter_workouts(self, start, end):
            if self.bad:
                raise InvalidRecordError("invalid_duration", field="duration", expected="int", received="bad")
            return []

    with closing(Database(tmp_path / "refresh.db")) as db:
        adapter = Adapter()
        sync = SyncService(adapter, db)
        q = AnalyticsService(db, "u1")
        monkeypatch.setattr(server, "query_service", q)
        monkeypatch.setattr(server, "agent_mode", True)
        db.upsert_with_cursor("workouts", [], "other", completed=(day, day))
        for bad in (False, True, False):
            adapter.bad = bad
            result = await sync.sync_data_type("workouts", day, day, force_full=True)
            assert result["status"] == ("incomplete" if bad else "ok")
            assert db.failed_sync_days("u1", "workouts", day, day) == ([day] if bad else [])
            assert db.get_sync_state("u1", "workouts")["completed_through"] == (None if bad else day)
            assert db.synced_days("other", "workouts", day, day) == [day]
            cov = q.get_data_coverage(["workouts"], start_date=day, end_date=day)[0]["sync"]
            assert cov["status"] == ("partial" if bad else "complete")
            assert cov["closed_days"] == cov["synced_days"] == int(not bad)
            report = q.get_period_report(day, day, metrics=["workouts"], compare=False)
            assert set(report["metrics"].values()) == {None if bad else 0}
            series = q.get_metric_series("workout_minutes", day, day)
            assert series == ([] if bad else [{"date": day, "value": 0}])
            payload, text = await server._call_tool_payload(
                "get_health_context", {"start_date": day, "end_date": day, "metrics": ["workouts"], "compare": "none"},
                for_agent_wire=True,
            )
            assert payload["data"]["metrics"]["workouts"]["value"] == (None if bad else 0)
            assert ("同步未完成" in text) == bad
