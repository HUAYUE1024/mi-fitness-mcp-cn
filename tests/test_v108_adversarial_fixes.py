"""Formal regression tests for the v1.0.7 independent adversarial review findings (fixed in v1.0.8)."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud
from mi_fitness_mcp.api import _auth, _context
from mi_fitness_mcp.models import SleepSession
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days
from mi_fitness_mcp.storage import Database

UID = "review-synthetic"
DAY = "2026-12-21"
START = "2026-12-20T23:00:00+08:00"
END = "2026-12-21T07:00:00+08:00"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("MI_FITNESS_") or name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    async def deny_cloud(*args, **kwargs):
        raise AssertionError("Real upstream login forbidden in this test suite")

    monkeypatch.setattr(cloud.MiFitnessCloudAdapter, "_login_with_token", deny_cloud)


def _row(sid: str = "a", stages=None, **kwargs):
    return (
        {
            "sleep_id": sid,
            "start_at": START,
            "end_at": END,
            "duration_minutes": 480,
            "time_asleep_minutes": 420,
            "time_awake_minutes": 60,
            "is_nap": False,
            "sleep_score": 80,
            "stages": json.dumps(stages or []),
        }
        | kwargs
    )


def _day(*rows):
    return aggregate_sleep_days(list(rows), include_stages=True)[0]


def _rec(sid: str = "a", **kwargs):
    data = _row(sid, **kwargs)
    data.update(
        id=sid,
        user_id=UID,
        provider="mi_fitness",
        source_type="cloud_session",
        collected_at=data.pop("collected_at", "2026-12-21T09:00:00+08:00"),
        stages=json.loads(data["stages"]),
    )
    return SleepSession(**data)


# ---------------------------------------------------------------- P1-1: rounding gap + duplicate


def test_rounding_duplicate_does_not_invent_wake():
    stages = [{"stage": "light", "minutes": 299}, {"stage": "deep", "minutes": 119}, {"stage": "awake", "minutes": 60}]
    a = _row(stages=stages)
    b = _row("b", stages=stages)
    single = _day(a)
    duplicate = _day(a, b)
    assert single["total_sleep_minutes"] == 420
    assert (duplicate["total_sleep_minutes"], duplicate["total_awake_minutes"], duplicate["stage_minutes"]) == (
        420,
        60,
        {"light": 299, "deep": 119, "awake": 60},
    ), duplicate


def test_rounding_duplicate_does_not_invent_stage():
    stages = [{"stage": "awake", "minutes": 60}, {"stage": "light", "minutes": 299}, {"stage": "deep", "minutes": 119}]
    single = _day(_row(stages=stages))
    duplicate = _day(_row(stages=stages), _row("b", stages=stages))
    assert duplicate["stage_minutes"] == single["stage_minutes"], (single["stage_minutes"], duplicate["stage_minutes"])


def test_rounding_awake_gap_never_becomes_sleep():
    stages = [{"stage": "light", "minutes": 299}, {"stage": "deep", "minutes": 119}, {"stage": "awake", "minutes": 60}]
    a = _row(time_asleep_minutes=418, time_awake_minutes=62, stages=stages)
    b = _row("b", time_asleep_minutes=418, time_awake_minutes=62, stages=stages)
    duplicate = _day(a, b)
    assert (duplicate["total_sleep_minutes"], duplicate["total_awake_minutes"]) == (418, 62)
    assert duplicate["stage_minutes"] == {"light": 299, "deep": 119, "awake": 60}


def test_legacy_rounded_near_duplicate_persisted_records_not_lose_29_minutes(tmp_path):
    stages = [{"stage": "light" if i % 2 else "deep", "minutes": 13} for i in range(30)]
    stages.append({"stage": "awake", "minutes": 61})
    with closing(Database(tmp_path / "health.db")) as db:
        a = _rec("a", stages=stages, time_asleep_minutes=419, time_awake_minutes=61)
        b = _rec(
            "b",
            stages=stages,
            time_asleep_minutes=419,
            time_awake_minutes=61,
            start_at="2026-12-20T23:00:01+08:00",
            end_at="2026-12-21T07:00:01+08:00",
        )
        db.upsert("sleep", [a])
        before = AnalyticsService(db, UID).get_sleep_summary(DAY, DAY, include_daily=True)["avg_total_sleep_minutes"]
        db.upsert("sleep", [b])
        after = AnalyticsService(db, UID).get_sleep_summary(DAY, DAY, include_daily=True)["avg_total_sleep_minutes"]
        assert before == 419 and abs(after - before) <= 1, (before, after)


# ---------------------------------------------------------------- P2-1: storage candidate validation


def test_invalid_new_record_cannot_overwrite_valid_old(tmp_path):
    with closing(Database(tmp_path / "health.db")) as db:
        assert db.upsert("sleep", [_rec()])["added"] == 1
        db.upsert(
            "sleep",
            [
                _rec(
                    time_asleep_minutes=480,
                    time_awake_minutes=60,
                    duration_minutes=540,
                    collected_at="2026-12-21T10:00:00+08:00",
                )
            ],
        )
        data = AnalyticsService(db, UID).get_sleep_summary(DAY, DAY, include_daily=True, include_timeline=True)
        assert data["avg_total_sleep_minutes"] == 420, data


def test_valid_resync_can_repair_legacy_awake_corruption(tmp_path):
    with closing(Database(tmp_path / "health.db")) as db:
        db.upsert("sleep", [_rec()])
        with db._write_connection() as conn:
            conn.execute("UPDATE sleep_sessions SET time_awake_minutes=120 WHERE user_id=?", (UID,))
        db.upsert(
            "sleep",
            [_rec(time_asleep_minutes=400, time_awake_minutes=80, collected_at="2026-12-21T10:00:00+08:00")],
        )
        data = AnalyticsService(db, UID).get_sleep_summary(DAY, DAY, include_daily=True, include_timeline=True)
        assert data["avg_total_sleep_minutes"] == 400, data


# ---------------------------------------------------------------- P2-2: conflicting wake dates


def test_aware_duplicate_conflicting_wake_dates_are_marked_uncertain():
    a = _row("a")
    b = _row("b", start_at="2026-12-20T07:00:00-08:00", end_at="2026-12-20T15:00:00-08:00")
    first = aggregate_sleep_days([a, b])
    second = aggregate_sleep_days([dict(a, sleep_id="z"), b])
    first_observed = [d for d in first if d["has_sleep"]]
    second_observed = [d for d in second if d["has_sleep"]]
    assert sum(d["total_sleep_minutes"] for d in first_observed) == 420
    assert sum(d["total_sleep_minutes"] for d in second_observed) == 420
    assert first_observed[0]["date"] == second_observed[0]["date"]
    assert first_observed[0]["overlap_uncertain"] and second_observed[0]["overlap_uncertain"]


# ---------------------------------------------------------------- P2-3: tri-state is_nap


def test_legacy_text_nap_timeline_consistency():
    d = _day(_row(is_nap="false"))
    entry = d["sessions"][0]
    assert entry["sleep_type"] == "main" and entry["is_nap"] is False, entry


def test_legacy_text_nap_raw_and_main_query_agree(tmp_path):
    with closing(Database(tmp_path / "health.db")) as db:
        db.upsert("sleep", [_rec()])
        with db._write_connection() as conn:
            conn.execute("UPDATE sleep_sessions SET is_nap='false' WHERE user_id=?", (UID,))
        service = AnalyticsService(db, UID)
        raw = service.get_sleep_sessions(DAY, DAY, include_naps=True)
        mains = service.get_sleep_sessions(DAY, DAY, include_naps=False)
        assert raw[0]["sleep_type"] == "main" and raw[0]["is_nap"] is False and len(mains) == 1, (raw, mains)


# ---------------------------------------------------------------- P2-4: Retry-After preservation


def test_recent_sync_persistent_deadline_matches_reported_wait_and_never_shortens(tmp_path):
    with closing(Database(tmp_path / "health.db")) as db:
        db.finish_recent_sync(UID, False, retry_after_seconds=172800)
        remaining = db.recent_sync_wait(UID)
        assert 172798 <= remaining <= 172800, remaining
        # A subsequent shorter failure must not shorten the persisted longer cooldown.
        db.finish_recent_sync(UID, False, retry_after_seconds=120)
        remaining_after = db.recent_sync_wait(UID)
        assert 172798 <= remaining_after <= 172800, remaining_after


def test_upstream_long_retry_after_is_preserved_across_client_instances(monkeypatch):
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: 1000.0))
    monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("review"))

    async def probe():
        adapter = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
        adapter._connected = True
        adapter.request_retries = 1

        async def handler(request):
            return httpx.Response(429, headers={"Retry-After": "3600"})

        async def identity(_key, data):
            return data

        monkeypatch.setattr(cloud, "_rc4_crypt_async", identity)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter._client = client
            with pytest.raises(cloud.MiFitnessRateLimitError) as exc_info:
                await adapter._request("https://hlth.io.mi.com", "/fixture", {})
            assert exc_info.value.retry_after == 3600
            new = cloud.MiFitnessCloudAdapter(user_id=UID, region="cn")
            assert new.cooldown_remaining_seconds() >= 3599, new.cooldown_remaining_seconds()
            assert new._cooldown_until == 1300.0  # Blocking cap stays 300s.
            # Calling _request() on the new instance must fail fast without sleeping or hitting upstream.
            called = []

            async def fail_if_called(request):
                called.append(request)
                return httpx.Response(200)

            async with httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called)) as client2:
                new._connected = True
                new._client = client2
                with pytest.raises(cloud.MiFitnessRateLimitError) as exc2:
                    await new._request("https://hlth.io.mi.com", "/fixture", {})
                assert exc2.value.retry_after >= 3599
                assert called == []

    asyncio.run(probe())


def test_wait_for_cooldown_final_300s_blocks_until_real_deadline(monkeypatch):
    """At t=1000 Retry-After=3600 sets deadline=4600; advancing +3400s (t=4400) leaves 200s.
    Both original and new adapter instances must wait the remaining 200s and never hit upstream before t=4600."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: clock["now"]))
    monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("final300"))
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(cloud.asyncio, "sleep", fake_sleep)

    async def identity(_key, data):
        return data

    monkeypatch.setattr(cloud, "_rc4_crypt_async", identity)

    async def probe(use_new_instance: bool) -> None:
        clock["now"] = 1000.0
        sleeps.clear()
        cloud._LONG_COOLDOWNS.clear()
        adapter = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
        adapter._connected = True
        adapter.request_retries = 1
        call_times: list[float] = []

        async def handler_429(request):
            return httpx.Response(429, headers={"Retry-After": "3600"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as c1:
            adapter._client = c1
            with pytest.raises(cloud.MiFitnessRateLimitError) as exc:
                await adapter._request("https://hlth.io.mi.com", "/fixture", {})
            assert exc.value.retry_after == 3600

        target = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn") if use_new_instance else adapter
        target._connected = True

        # Still >300s left -> fails fast with zero sleep and zero upstream request.
        import base64

        async def handler_ok_b64(request):
            call_times.append(clock["now"])
            return httpx.Response(200, content=base64.b64encode(b'{"code":0,"result":{"ok":true}}'))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_ok_b64)) as c2:
            target._client = c2
            with pytest.raises(cloud.MiFitnessRateLimitError) as exc_fast:
                await target._request("https://hlth.io.mi.com", "/fixture", {})
            assert exc_fast.value.retry_after == 3600
            assert sleeps == [] and call_times == []

            # Advance +3400s -> t=4400 (200s remaining <= 300s): must sleep 200s before hitting upstream at t=4600.
            clock["now"] = 4400.0
            res = await target._request("https://hlth.io.mi.com", "/fixture", {})
            assert res == {"ok": True}
            assert sleeps == [200.0]
            assert call_times == [4600.0]

    asyncio.run(probe(use_new_instance=False))
    asyncio.run(probe(use_new_instance=True))


def test_extreme_retry_after_sets_truncated_flag(monkeypatch):
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: 1000.0))
    monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("review"))
    adapter = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
    adapter._record_cooldown(1e308)
    assert adapter.retry_after_truncated is True
    assert adapter.cooldown_remaining_seconds() == 30 * 86400.0


# ---------------------------------------------------------------- P3: orphan secret cleanup


def test_issue_key_failed_write_ack_does_not_orphan_secret(monkeypatch, tmp_path):
    fake: dict[str, str] = {}

    def store(k, v):
        fake[k] = v
        return False

    monkeypatch.setattr(_context, "store_api_key_secret", store)
    monkeypatch.setattr(_context, "load_api_key_secret", fake.get)
    monkeypatch.setattr(_context, "delete_api_key_secret", lambda k: fake.pop(k, None))
    with closing(Database(tmp_path / "health.db")) as db:
        with pytest.raises(HTTPException) as exc_info:
            _auth._create_key_record(db, UID, "fake", "cn", "test")
        assert exc_info.value.status_code == 503
        with db._get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0] == 0
        assert not fake, "Orphaned synthetic credential remains"
