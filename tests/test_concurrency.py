"""Deterministic coverage of the cross-thread, cross-process and cancellation boundaries."""

import asyncio
import base64
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud
from mi_fitness_mcp.models import DailyActivity
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncInProgressError, SyncService
from mi_fitness_mcp.storage import Database

DAY = "2025-04-02"


def activity(steps=1000):
    return DailyActivity(
        id="a",
        user_id="u",
        provider="mi_fitness",
        source_type="cloud_session",
        date=DAY,
        steps=steps,
        distance_m=500,
        active_kcal=30,
    )


def child(code, path):
    return subprocess.run(
        [sys.executable, "-c", code, str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=12,
    ).stdout


def test_new_reader_thread_does_not_reuse_cache_after_external_process_commit(tmp_path):
    path = tmp_path / "shared.db"
    db = Database(path)
    db.upsert("daily_activity", [activity()])
    query = AnalyticsService(db, "u")

    def read():
        return query.get_daily_summaries(DAY, DAY)[0]["steps"]

    before = db.cache_token()
    assert read() == 1000
    child(
        "import sqlite3,sys;"
        "c=sqlite3.connect(sys.argv[1]);c.execute('UPDATE daily_activity SET steps=2000');c.commit()",
        path,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(read).result(timeout=5) == 2000
    after = db.cache_token()
    assert after[0] == before[0] and after[1] > before[1]
    db.close()


def test_cross_process_writer_between_implicit_begin_and_probe_is_classified_exactly(tmp_path):
    path = tmp_path / "writer.db"
    db = Database(path)
    results = []
    code = (
        "import json,sys;"
        "from mi_fitness_mcp.models import DailyActivity;"
        "from mi_fitness_mcp.storage import Database;"
        "d=Database(sys.argv[1]);"
        f"r=DailyActivity(id='a',user_id='u',provider='mi_fitness',source_type='cloud_session',"
        f"date='{DAY}',steps=1000,distance_m=500,active_kcal=30);"
        "print(json.dumps(d.upsert('daily_activity',[r])));d.close()"
    )

    def interleave(sql):
        if sql.startswith("BEGIN") and not results:
            try:
                results.append(json.loads(child(code, path)))
            except Exception as exc:
                results.append(exc)  # SQLite swallows exceptions raised in trace callbacks.

    with db._get_connection() as con:
        con.set_trace_callback(interleave)
        try:
            local = db.upsert("daily_activity", [activity()])
        finally:
            con.set_trace_callback(None)
    assert results == [{"added": 1, "updated": 0, "skipped": 0}]
    assert local == {"added": 0, "updated": 0, "skipped": 1}
    assert db.count("daily_activity", "u", DAY, DAY) == 1
    db.close()


def test_short_threads_release_connections_and_closed_database_cannot_reopen(tmp_path):
    db = Database(tmp_path / "threads.db")
    db.cache_token()
    initial = len(db._connections)
    for _ in range(12):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(db.count, "daily_activity", "u", DAY, DAY).result(timeout=5) == 0
    assert len(db._connections) == initial
    db.close()
    db.close()
    with pytest.raises(RuntimeError, match="closed"):
        db.cache_token()
    with pytest.raises(RuntimeError, match="closed"):
        db.query("daily_activity", "u", DAY, DAY)
    assert not db._connections


def test_db_close_waits_for_an_active_lease(tmp_path):
    db = Database(tmp_path / "lifecycle.db")
    entered, release = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=2) as workers:

        def reader():
            with db._get_connection() as conn:
                entered.set()
                assert release.wait(5)
                return conn.execute("SELECT 1").fetchone()[0]

        read = workers.submit(reader)
        assert entered.wait(5)
        close = workers.submit(db.close)
        try:
            with pytest.raises(TimeoutError):
                close.result(timeout=0.02)
        finally:
            release.set()
        assert read.result(timeout=5) == 1
        close.result(timeout=5)
    assert not db._connections


@pytest.mark.parametrize("many", [False, True])
async def test_repeat_cancel_drains_real_writer_before_releasing_sync(many, tmp_path, monkeypatch):
    adapter = SimpleNamespace(
        is_connected=lambda: True,
        get_user_id=lambda: "u",
        get_available_data_types=lambda: ["daily_activity"],
        iter_daily_activity=lambda *_: [
            activity().model_copy(update={"id": str(i)}) for i in range(50)
        ],
    )
    db = Database(tmp_path / "cancel.db")
    other_db = Database(db.db_path)
    service = SyncService(adapter, db)
    other = SyncService(adapter, other_db)
    enter = threading.Event()
    release = threading.Event()
    write = service._persist_chunk

    def paused(*args):
        enter.set()
        assert release.wait(5)
        return write(*args)

    monkeypatch.setattr(service, "_persist_chunk", paused)
    sync = service.sync_many if many else service.sync_data_type
    task = asyncio.create_task(sync(["daily_activity"] if many else "daily_activity", DAY, DAY))
    try:
        assert await asyncio.to_thread(enter.wait, 5)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        assert service.sync_in_progress and service._db_write_lock.locked()
        assert db.get_sync_state("u", "daily_activity") is None
        with pytest.raises(RuntimeError, match="already in progress"):
            await service.sync_data_type("daily_activity", DAY, DAY)
        with pytest.raises(SyncInProgressError, match="already in progress"):
            await other.sync_many(["daily_activity"], DAY, DAY)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert db.count("daily_activity", "u", DAY, DAY) == 50
    assert not service.sync_in_progress
    assert not service._db_write_lock.locked()
    assert (await other.sync_data_type("daily_activity", DAY, DAY))["skipped"] == 50
    other_db.close()
    db.close()


def test_database_sync_reservation_excludes_other_processes_only_for_matching_user(tmp_path):
    path = tmp_path / "shared.db"
    db = Database(path)
    probe = """
import sys
from mi_fitness_mcp.security import FileLockBusyError
from mi_fitness_mcp.storage import Database
db = Database(sys.argv[1])
try:
    with db.sync_lock("other"):
        print("other acquired")
    try:
        with db.sync_lock("u"):
            print("u acquired")
    except FileLockBusyError:
        print("u busy")
finally:
    db.close()
"""
    with db.sync_lock("u"):
        assert child(probe, path).splitlines() == ["other acquired", "u busy"]
    assert child(probe, path).splitlines() == ["other acquired", "u acquired"]
    db.close()


async def test_independent_sync_is_rejected_before_it_can_fetch_an_overlapping_snapshot(tmp_path):
    path = tmp_path / "shared.db"
    original_db, other_db = Database(path), Database(path)
    fetching, release = asyncio.Event(), asyncio.Event()
    other_reads = []

    async def earlier_rows(*_):
        fetching.set()
        await release.wait()
        yield activity(1000)

    def later_rows(*_):
        other_reads.append(True)
        return [activity(1800)]

    def service(db, rows):
        return SyncService(SimpleNamespace(
            is_connected=lambda: True, get_user_id=lambda: "u",
            get_available_data_types=lambda: ["daily_activity"], iter_daily_activity=rows,
        ), db)

    first, second = service(original_db, earlier_rows), service(other_db, later_rows)
    task = asyncio.create_task(first.sync_data_type("daily_activity", DAY, DAY))
    try:
        await asyncio.wait_for(fetching.wait(), 5)
        with pytest.raises(SyncInProgressError):
            await second.sync_many(["daily_activity"], DAY, DAY)
        assert not other_reads
        release.set()
        assert (await asyncio.wait_for(task, 5))["status"] == "ok"
        assert (await second.sync_many(["daily_activity"], DAY, DAY))["records_updated"] == 1
        assert original_db.query("daily_activity", "u", DAY, DAY, columns=("steps",)) == [{"steps": 1800}]
    finally:
        release.set()
        await task
        other_db.close()
        original_db.close()


async def test_late_401_uses_new_epoch_during_same_rate_limited_cohort(monkeypatch):
    a = cloud.MiFitnessCloudAdapter(user_id="u", pass_token="fixture")
    a._connected = True
    renewed = asyncio.Event()
    arrivals = set()
    all_arrived = asyncio.Event()
    requests = {}
    logins = []

    async def identity(_key, data):
        return data

    async def login(*_args):
        logins.append(1)
        a._cookies = "test=fresh"
        renewed.set()

    async def handle(request):
        name = asyncio.current_task().get_name()
        requests[name] = requests.get(name, 0) + 1
        if requests[name] == 1:
            arrivals.add(name)
            if len(arrivals) == 3:
                all_arrived.set()
            await all_arrived.wait()
            if name == "late":
                await renewed.wait()
            if name == "rate":
                return httpx.Response(429, headers={"Retry-After": "0.01"})
            return httpx.Response(401)
        return httpx.Response(200, content=base64.b64encode(b'{"code":0,"result":{"ok":true}}'))

    monkeypatch.setattr(cloud, "_rc4_crypt_async", identity)
    monkeypatch.setattr(a, "_login_with_token", login)
    monkeypatch.setattr(cloud.random, "uniform", lambda *_: 0.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        a._client = client
        tasks = [
            asyncio.create_task(a._request("https://hlth.io.mi.com", "/fixture", {}), name=name)
            for name in ("early", "late", "rate")
        ]
        assert await asyncio.wait_for(asyncio.gather(*tasks), 4) == [{"ok": True}] * 3
    assert logins == [1]
    assert a._auth_epoch == 1 and a.is_connected()


async def test_cooldown_wait_rechecks_extended_deadline(monkeypatch):
    a = cloud.MiFitnessCloudAdapter()
    t = 0.0
    delays = []

    async def sleep(seconds):
        nonlocal t
        delays.append(seconds)
        if len(delays) == 1:
            a._record_cooldown(3)
        t += seconds

    monkeypatch.setattr(cloud, "time", SimpleNamespace(monotonic=lambda: t))
    monkeypatch.setattr(cloud, "asyncio", SimpleNamespace(sleep=sleep))
    a._record_cooldown(1)
    await a._wait_for_cooldown()
    assert delays == [1.0, 2.0]


async def test_next_sync_type_waits_for_reauth_while_existing_type_finishes(tmp_path, monkeypatch):
    second_started = asyncio.Event()
    refresh_waiting = asyncio.Event()
    second_finished = asyncio.Event()
    release = asyncio.Event()
    third_started = False

    class Adapter(cloud.MiFitnessCloudAdapter):
        async def iter_daily_activity(self, *_):
            await second_started.wait()
            assert await self._refresh_auth(self._auth_epoch)
            for row in ():
                yield row

        async def iter_sleep_sessions(self, *_):
            second_started.set()
            await refresh_waiting.wait()
            second_finished.set()
            for row in ():
                yield row

        async def iter_body_measurements(self, *_):
            nonlocal third_started
            third_started = True
            for row in ():
                yield row

    async def pause():
        refresh_waiting.set()
        await release.wait()

    async def login(*_):
        pass

    a = Adapter(user_id="u", pass_token="fixture")
    a._connected, a._client = True, object()
    types = ["daily_activity", "sleep", "body_measurements"]
    a._available_types = types
    monkeypatch.setattr(a, "_wait_for_cooldown", pause)
    monkeypatch.setattr(a, "_login_with_token", login)
    db = Database(tmp_path / "reauth.db")
    service = SyncService(a, db, max_concurrency=2)
    job = asyncio.create_task(service.sync_many(types, DAY, DAY))
    try:
        await asyncio.wait_for(second_finished.wait(), 2)
        await asyncio.sleep(0)  # Let the third type acquire the freed slot.
        assert not third_started
    finally:
        release.set()
    try:
        result = await asyncio.wait_for(job, 2)
        assert result["status"] == "ok" and third_started
        assert result["data_types_synced"] == types
    finally:
        db.close()


async def test_cancelled_refresh_does_not_poison_epoch_for_follower(monkeypatch):
    a = cloud.MiFitnessCloudAdapter(user_id="u", pass_token="fixture")
    a._connected, a._client = True, object()
    entered = asyncio.Event()
    attempts = 0

    async def wait():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            await asyncio.Future()

    async def login(*_):
        pass

    monkeypatch.setattr(a, "_wait_for_cooldown", wait)
    monkeypatch.setattr(a, "_login_with_token", login)
    leader = asyncio.create_task(a._refresh_auth(0))
    await asyncio.wait_for(entered.wait(), 2)
    follower = asyncio.create_task(a._refresh_auth(0))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert await asyncio.wait_for(follower, 2)
    assert a._auth_epoch == 1 and attempts == 2 and a.is_connected()


@pytest.mark.parametrize(("data_type", "fast_key"), [("heart_rate", "heart_rate"), ("daily_activity", "steps")])
async def test_paired_fetch_error_drains_peer_before_sync_unlock(data_type, fast_key, tmp_path, monkeypatch):
    started, released, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    a = cloud.MiFitnessCloudAdapter(user_id="u", region="cn")
    a._connected, a._client = True, object()
    a._available_types = [data_type]

    async def fetch(_base, _path, payload):
        if payload["key"] == fast_key:
            await started.wait()
            raise RuntimeError("fixture failed")
        started.set()
        try:
            await released.wait()
            return {"data_list": [], "has_more": False}
        finally:
            finished.set()

    monkeypatch.setattr(a, "_request", fetch)
    db = Database(tmp_path / "paired.db")
    svc = SyncService(a, db)
    try:
        result = await asyncio.wait_for(svc.sync_many([data_type], DAY, DAY), 2)
        assert result["status"] == "error" and not svc.sync_in_progress
        assert result["results"][0]["error_code"] == "RuntimeError"
        assert result["results"][0]["error"] == "fixture failed"
        assert finished.is_set()
        assert a.cache_stats()["size"] == 0
    finally:
        released.set()
        if started.is_set():
            await asyncio.wait_for(finished.wait(), 2)
        db.close()


@pytest.mark.parametrize(("delay", "status"), [
    ("86400", 429), ("86400", 503), ("1e308", 429), ("Fri, 31 Dec 9999 23:59:59 GMT", 429), ("5", 429),
])
async def test_retry_after_fails_fast_or_waits(monkeypatch, delay, status):
    # The fake wait consumes no time. Avoid host uptime rounding across a float exponent boundary.
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: 1000.0))
    monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("fixture"))
    adapter = cloud.MiFitnessCloudAdapter(user_id="u", pass_token="fixture")
    adapter._connected = True
    adapter.request_retries = 2
    calls, waits = [], []

    async def handle(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(status, headers={"Retry-After": delay})
        return httpx.Response(200, content=base64.b64encode(b'{"code":0,"result":{"ok":true}}'))

    async def identity(_key, data):
        return data

    async def wait():
        if adapter._cooldown_until:
            waits.append(adapter._cooldown_until - cloud.time.monotonic())
            adapter._cooldown_until = 0

    monkeypatch.setattr(adapter, "_wait_for_cooldown", wait)
    monkeypatch.setattr(cloud, "_rc4_crypt_async", identity)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter._client = client
        request = adapter._request("https://hlth.io.mi.com", "/fixture", {})
        if delay == "5":
            assert await request == {"ok": True} and 4.9 <= waits[0] <= 6
        else:
            with pytest.raises(cloud.MiFitnessRateLimitError, match="retry no earlier than"):
                await request
            assert len(calls) == 1 and not waits
            next_sync = cloud.MiFitnessCloudAdapter(user_id="u")
            assert next_sync._cooldown_until == adapter._cooldown_until > 0
            assert cloud.MiFitnessCloudAdapter(user_id="other")._cooldown_until == 0
            assert await adapter._request("https://hlth.io.mi.com", "/fixture", {}) == {"ok": True}
            assert len(calls) == 2 and waits == [300.0]
