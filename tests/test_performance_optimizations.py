"""Tests for caching, Singleflight, controlled concurrency, retry/backoff, and payload compaction."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from mi_fitness_mcp import server
from mi_fitness_mcp.adapters.mi_fitness_cloud import (
    MiFitnessCloudAdapter,
    _is_rate_limit_error,
    _parse_retry_after,
    _rc4_crypt,
    _rc4_crypt_async,
)
from mi_fitness_mcp.cache import TTLCache, make_cache_key, ttl_for_date_range
from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database, generate_demo_data
from mi_fitness_mcp.models import DailyActivity, HeartRateSample, SleepSession, SleepStage
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database


async def test_ttlcache_eager_sync_factory_does_not_hold_cache_lock(monkeypatch):
    eager = getattr(asyncio, "eager_task_factory", None)
    if eager is None:
        pytest.skip("asyncio.eager_task_factory requires Python 3.12+")
    cache = TTLCache("eager")
    store = cache._store

    def guarded_store(*args, **kwargs):
        # Turn a synchronous lock reentry into a test failure instead of a hung runner.
        assert not cache._lock.locked()
        return store(*args, **kwargs)

    async def instant():
        return "answer"

    monkeypatch.setattr(cache, "_store", guarded_store)
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(eager)
    try:
        assert await cache.get_or_set_async("key", instant, 60) == "answer"
        assert cache.get("key") == (True, "answer")
    finally:
        loop.set_task_factory(previous)


@pytest.mark.parametrize("clear", [False, True])
async def test_force_refresh_drop_stale_sync_and_async_results(clear):
    cache = TTLCache("refresh")
    expected = (False, None) if clear else (True, "fresh")

    def supersede():
        if clear:
            cache.clear()
        else:
            cache.get_or_set("key", lambda: "fresh", 60, force_refresh=True)
        return "slow"

    assert cache.get_or_set("key", supersede, 60, force_refresh=True) == "slow"
    assert cache.get("key") == expected

    started, finish = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await finish.wait()
        return "slow"

    task = asyncio.create_task(cache.get_or_set_async("key", slow, 60, force_refresh=True))
    await asyncio.wait_for(started.wait(), 3)
    if clear:
        cache.clear()
    else:
        await cache.get_or_set_async("key", lambda: asyncio.sleep(0, "fresh"), 60, force_refresh=True)
    finish.set()
    assert await asyncio.wait_for(task, 3) == "slow"
    assert cache.get("key") == expected


@pytest.mark.asyncio
async def test_ttl_cache_singleflight_coalesces_concurrent_misses():
    cache = TTLCache("test_sf")
    calls = 0

    async def expensive():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return {"answer": 42, "items": [1, 2, 3]}

    results = await asyncio.gather(
        *(cache.get_or_set_async("k1", expensive, ttl_seconds=60.0) for _ in range(6))
    )
    assert calls == 1
    assert all(r == {"answer": 42, "items": [1, 2, 3]} for r in results)
    # Caller mutation must not corrupt cached copy
    results[0]["items"].append(999)
    hit, fresh = cache.get("k1")
    assert hit and fresh["items"] == [1, 2, 3]
    stats = cache.stats()
    assert stats["coalesced"] == 5 and stats["hits"] >= 1


def test_ttl_cache_env_switch_and_ttl_tiers(monkeypatch):
    past_ttl = ttl_for_date_range("2020-01-01", today="2026-12-04")
    today_ttl = ttl_for_date_range("2026-12-04", today="2026-12-04")
    assert past_ttl > today_ttl

    cache = TTLCache("test_env")
    key = make_cache_key("query", "u1", 1, "overview", {"d": "2026-12-04"})
    cache.set(key, {"x": 1}, 60.0)
    assert cache.get(key)[0] is True

    monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
    assert cache.get(key)[0] is False


@pytest.mark.parametrize("read_only", [False, True])
def test_query_cache_invalidates_immediately_on_upsert(tmp_path, read_only):
    db = Database(tmp_path / "coh.db")
    reader = Database(db.db_path, read_only=True) if read_only else db
    svc = AnalyticsService(reader, "u1")
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": "u1"}

    db.upsert(
        "daily_activity",
        [DailyActivity(id="a1", date="2025-04-01", steps=1000, distance_m=700, active_kcal=40, **base)],
    )
    first = svc.get_daily_summaries("2025-04-01", "2025-04-01")
    second = svc.get_daily_summaries("2025-04-01", "2025-04-01")
    assert first[0]["steps"] == 1000 and second[0]["steps"] == 1000
    assert svc.cache_stats()["hits"] >= 1

    # Write updated steps -> cache_token advances -> next read must reflect 2500 immediately
    db.upsert(
        "daily_activity",
        [DailyActivity(id="a1", date="2025-04-01", steps=2500, distance_m=1700, active_kcal=90, **base)],
    )
    updated = svc.get_daily_summaries("2025-04-01", "2025-04-01")
    assert updated[0]["steps"] == 2500
    if read_only:
        reader.close()
    db.close()


def test_schema_version_and_composite_indexes_created(tmp_path):
    path = tmp_path / "idx.db"
    db = Database(path)
    with db._get_connection() as conn:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
    assert ver == SCHEMA_VERSION
    assert "idx_heart_rate_samples_user_type_ts" in indexes
    assert "idx_heart_rate_samples_user_type_bpm" in indexes
    assert "idx_stress_samples_user_level_ts" in indexes
    assert "idx_sleep_sessions_user_nap_end" in indexes
    db.close()


@pytest.mark.asyncio
async def test_rc4_crypt_and_async_offload_roundtrip():
    key = b"secret_key_12345"
    payload = b"hello xiaomi fitness payload " * 1500  # > 32KB to exercise offload
    cipher = await _rc4_crypt_async(key, payload)
    assert cipher == _rc4_crypt(key, payload)
    plain = await _rc4_crypt_async(key, cipher)
    assert plain == payload


@pytest.mark.asyncio
async def test_concurrent_connect_uses_double_checked_locking(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    logins = 0

    async def fake_login(uid, pt):
        nonlocal logins
        logins += 1
        await asyncio.sleep(0.02)
        adapter._ssecurity = b"0123456789abcdef"
        adapter._cookies = "serviceToken=ok"

    monkeypatch.setattr(adapter, "_login_with_token", fake_login)
    results = await asyncio.gather(*(adapter.connect() for _ in range(5)))
    assert results == [True] * 5
    assert logins == 1
    await adapter.close()


@pytest.mark.asyncio
async def test_health_check_ttl_cache_and_force_refresh(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    adapter._connected = True
    adapter._client = object()
    probes = 0

    async def fake_fetch(key, start_date, end_date, region=None):
        nonlocal probes
        probes += 1
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    assert await adapter.health_check() is True
    assert await adapter.health_check() is True
    assert await adapter.health_check() is True
    assert probes == 1

    assert await adapter.health_check(force=True) is True
    assert probes == 2


@pytest.mark.asyncio
async def test_rate_limit_detection_and_retry_after_parsing(monkeypatch):
    assert _is_rate_limit_error(429, "denied")
    assert _is_rate_limit_error(0, "Too many requests, try again later")
    assert not _is_rate_limit_error(0, "invalid param")
    assert _parse_retry_after("5") == 5.0
    import time

    assert _parse_retry_after("999") == 999.0
    assert _parse_retry_after("inf") is None
    adapter = MiFitnessCloudAdapter(user_id="u", region="cn")
    monkeypatch.setattr(time, "monotonic", lambda: 2041.671)
    adapter._record_cooldown(999)
    adapter._record_cooldown(1)
    assert adapter._cooldown_until == time.monotonic() + 300
    assert all(_parse_retry_after(s) is None for s in ("-1", "NaN", "bad"))
    assert _parse_retry_after(None) is None


@pytest.mark.asyncio
async def test_sync_many_respects_concurrency_limit(tmp_path):
    active = 0
    peak = 0

    class SlowAdapter:
        def is_connected(self):
            return True

        def get_user_id(self):
            return "u1"

        def get_available_data_types(self):
            return ["daily_activity", "sleep", "workouts", "spo2", "stress", "heart_rate"]

        async def _slow_empty(self, *_args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.03)
            finally:
                active -= 1
            if False:
                yield None

        iter_daily_activity = _slow_empty
        iter_sleep_sessions = _slow_empty
        iter_workouts = _slow_empty
        iter_spo2 = _slow_empty
        iter_stress = _slow_empty
        iter_heart_rate = _slow_empty

    db = Database(tmp_path / "conc.db")
    svc = SyncService(SlowAdapter(), db, max_concurrency=2)
    result = await svc.sync_many(start_date="2025-04-01", end_date="2025-04-01")
    assert result["status"] == "ok"
    assert len(result["data_types_synced"]) == 6
    assert peak == 2
    db.close()


@pytest.mark.asyncio
async def test_mcp_sample_safety_limit_and_sleep_compaction(tmp_path, monkeypatch):
    db = Database(tmp_path / "mcp_opt.db")
    tz = timezone(timedelta(hours=8))
    base_dt = datetime(2025, 4, 1, tzinfo=tz)
    base = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": DEMO_USER_ID}

    # Insert 650 HR samples (> default safety cap of 500)
    db.upsert(
        "heart_rate",
        [
            HeartRateSample(
                id=f"hr_{i}",
                timestamp=base_dt + timedelta(minutes=i),
                bpm=65 + (i % 10),
                sample_type="passive",
                **base,
            )
            for i in range(650)
        ],
    )
    # Insert 1 sleep session with 40 fragmented stages
    stages = [SleepStage(stage=("deep", "light", "rem", "awake")[i % 4], minutes=10) for i in range(40)]
    db.upsert(
        "sleep",
        [
            SleepSession(
                id="slp_1",
                sleep_id="slp_1",
                start_at=base_dt,
                end_at=base_dt + timedelta(minutes=400),
                duration_minutes=400,
                time_asleep_minutes=300,
                time_awake_minutes=100,
                sleep_score=85,
                stages=stages,
                **base,
            )
        ],
    )

    monkeypatch.setattr(server, "query_service", AnalyticsService(db, DEMO_USER_ID))
    monkeypatch.setattr(server, "demo_mode", True)
    server.clear_caches()

    # 1) Unbounded query_heart_rate applies default safety cap (500) + metadata
    (hr_content,) = await server.call_tool(
        "query_heart_rate", {"start_date": "2025-04-01", "end_date": "2025-04-01"}
    )
    assert ": " not in hr_content.text  # compact JSON separators
    hr_payload = json.loads(hr_content.text)
    assert hr_payload["data"]["count"] == 500
    assert hr_payload["data"]["truncated"] is True
    assert hr_payload["data"]["total_available"] == 650

    # 2) Explicit limit overrides default cap
    (hr_all,) = await server.call_tool(
        "query_heart_rate", {"start_date": "2025-04-01", "end_date": "2025-04-01", "limit": 650}
    )
    assert json.loads(hr_all.text)["data"]["count"] == 650
    assert "truncated" not in json.loads(hr_all.text)["data"]

    # 3) query_sleep compacts 40 fragmented segments into 4 stage totals by default
    (sleep_compact,) = await server.call_tool(
        "query_sleep", {"start_date": "2025-04-01", "end_date": "2025-04-01"}
    )
    compact_stages = json.loads(sleep_compact.text)["data"]["sessions"][0]["stages"]
    assert len(compact_stages) == 4
    assert sum(s["minutes"] for s in compact_stages) == 400

    # 4) raw_stages=True returns all 40 original segments
    (sleep_raw,) = await server.call_tool(
        "query_sleep", {"start_date": "2025-04-01", "end_date": "2025-04-01", "raw_stages": True}
    )
    assert len(json.loads(sleep_raw.text)["data"]["sessions"][0]["stages"]) == 40

    # 5) Cache stats are observable
    stats = server.get_cache_stats()
    assert stats["mcp_response"]["size"] >= 1
    db.close()


def test_demo_database_skips_regeneration_when_fresh(tmp_path, monkeypatch):
    path = tmp_path / "demo_fresh.db"
    db1 = demo_database(path, days=14)
    db1.close()

    called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("demo_database should reuse fresh demo.db")

    from mi_fitness_mcp import demo as demo_module

    monkeypatch.setattr(demo_module, "generate_demo_data", fail_if_called)
    db2 = demo_database(path, days=14)
    assert not called
    db2.close()


@pytest.mark.asyncio
async def test_401_reauth_coalesces_concurrent_requests(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    adapter._connected = True
    adapter._client = object()
    adapter._ssecurity = b"0123456789abcdef"
    adapter._cookies = "serviceToken=old"
    adapter._auth_epoch = 1

    relogins = 0

    async def fake_login(uid, pt):
        nonlocal relogins
        relogins += 1
        await asyncio.sleep(0.02)
        adapter._cookies = "serviceToken=fresh"

    monkeypatch.setattr(adapter, "_login_with_token", fake_login)
    ok_list = await asyncio.gather(*(adapter._refresh_auth(1) for _ in range(5)))
    assert ok_list == [True] * 5
    assert relogins == 1
    assert adapter._auth_epoch == 2


def test_demo_data_still_works_with_refactored_storage(tmp_path):
    db = Database(tmp_path / "d.db")
    generate_demo_data(db, days=7, seed=1)
    assert db.count("daily_activity", DEMO_USER_ID, "1970-01-01", "2100-01-01") > 0
    db.close()


@pytest.mark.asyncio
async def test_ttlcache_leader_cancellation_does_not_cancel_coalesced_follower():
    cache = TTLCache("sf_cancel")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"ok": True}

    leader = asyncio.create_task(cache.get_or_set_async("k", slow, 60.0))
    await started.wait()
    follower = asyncio.create_task(cache.get_or_set_async("k", slow, 60.0))
    await asyncio.sleep(0)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    release.set()
    assert await follower == {"ok": True}
    assert calls == 1


@pytest.mark.asyncio
async def test_ttlcache_clear_and_force_refresh_do_not_repopulate_stale_inflight(monkeypatch):
    cache = TTLCache("sf_epoch")
    started = asyncio.Event()
    release = asyncio.Event()

    async def stale():
        started.set()
        await release.wait()
        return "stale"

    t = asyncio.create_task(cache.get_or_set_async("k", stale, 60.0))
    await started.wait()
    cache.clear()
    # A force_refresh write also advances epoch and must not be overwritten by the stale flight.
    fresh = await cache.get_or_set_async("k", lambda: asyncio.sleep(0, result="fresh"), 60.0, force_refresh=True)
    assert fresh == "fresh"
    release.set()
    assert await t == "stale"
    assert cache.get("k") == (True, "fresh")

    # MI_FITNESS_CACHE_ENABLED=0 bypasses singleflight and increments bypasses.
    monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
    before = cache.bypasses
    assert await cache.get_or_set_async("k2", lambda: asyncio.sleep(0, result=42), 60.0) == 42
    assert cache.bypasses == before + 1
