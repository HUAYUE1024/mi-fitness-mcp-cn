"""Regression tests for the v1.1.5 real-account live audit & full-codebase deep review."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import subprocess
import threading
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mi_fitness_mcp import annual as annual_mod
from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import auth as auth_mod
from mi_fitness_mcp import config as cfg_mod
from mi_fitness_mcp import security as sec_mod
from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.adapters.mi_fitness_cloud import (
    MiFitnessAuthenticationError,
    MiFitnessCloudAdapter,
    MiFitnessRateLimitError,
)
from mi_fitness_mcp.annual.models import SPORT_LABELS_ZH, sport_label_zh
from mi_fitness_mcp.api import _context as ctx_mod
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.models import (
    MAX_SQLITE_LIMIT,
    ActivitySample,
    BodyMeasurement,
    DailyActivity,
    HeartRateSample,
    SleepSession,
    Workout,
)
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database, DatabaseNotReadyError
from mi_fitness_mcp.web import DEFAULT_ASSETS_DIR

UID = "u_deep_audit"
TZ8 = timezone(timedelta(hours=8))
STATIC = DEFAULT_ASSETS_DIR / "static"


def _base() -> dict:
    return {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": UID}


def _install_memory_secret_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    store: dict[str, str] = {}

    def _store_secrets(items: dict[str, str]) -> bool:
        store.update(items)
        return True

    def _load_secret(account: str, *, strict: bool = False):
        return store.get(account)

    def _load_secrets(accounts, *, strict: bool = False):
        return {a: store.get(a) for a in accounts}

    def _delete_secrets(accounts) -> None:
        for a in accounts:
            store.pop(a, None)

    monkeypatch.setattr(sec_mod, "store_secrets", _store_secrets)
    monkeypatch.setattr(sec_mod, "load_secret", _load_secret)
    monkeypatch.setattr(sec_mod, "load_secrets", _load_secrets)
    monkeypatch.setattr(sec_mod, "delete_secrets", _delete_secrets)
    monkeypatch.setattr(auth_mod, "store_secrets", _store_secrets)
    monkeypatch.setattr(auth_mod, "load_secret", _load_secret)
    monkeypatch.setattr(auth_mod, "load_secrets", _load_secrets)
    monkeypatch.setattr(auth_mod, "delete_secrets", _delete_secrets)
    monkeypatch.setattr(ctx_mod, "store_api_key_secret", lambda k, v: _store_secrets({f"apikey:{k}": v}))
    monkeypatch.setattr(ctx_mod, "load_api_key_secret", lambda k: store.get(f"apikey:{k}"))
    monkeypatch.setattr(ctx_mod, "delete_api_key_secret", lambda k: store.pop(f"apikey:{k}", None))
    return store


# ------------------------------------------------------------------ 1. Sleep stage_mismatch & untrimmed_exact


def test_sleep_stage_mismatch_parity_and_overview_strip(tmp_path: Path) -> None:
    """Real-DB shape: stored stages failing _stage_detail must still flag stage_mismatch across summary & diagnostics."""
    with closing(Database(tmp_path / "sleep_parity.db")) as db:
        db.upsert(
            "sleep",
            [
                # Shape 1: stage sum (600m) exceeds duration (450m) so _stage_detail rejects stages ->
                # _parse_usable_stages returns ([], pairs) and stage_mismatch must still be True everywhere.
                SleepSession(
                    id="s_corrupt_stage",
                    sleep_id="s_corrupt_stage",
                    start_at=datetime(2026, 11, 6, 23, 0, tzinfo=TZ8),
                    end_at=datetime(2026, 11, 7, 6, 30, tzinfo=TZ8),
                    duration_minutes=450,
                    time_asleep_minutes=0,
                    time_awake_minutes=0,
                    is_nap=False,
                    stages=[{"stage": "light", "minutes": 600}],
                    **_base(),
                ),
                # Shape 2: _stage_detail accepts stages (480 == 480) but stage_asleep (480) != time_asleep (300) ->
                # raw get_sleep_sessions keeps stages + stage_mismatch=True while get_overview strips stages.
                SleepSession(
                    id="s_conservation_mismatch",
                    sleep_id="s_conservation_mismatch",
                    start_at=datetime(2026, 11, 7, 23, 0, tzinfo=TZ8),
                    end_at=datetime(2026, 11, 8, 7, 0, tzinfo=TZ8),
                    duration_minutes=480,
                    time_asleep_minutes=300,
                    time_awake_minutes=180,
                    is_nap=False,
                    stages=[{"stage": "light", "minutes": 480}],
                    **_base(),
                ),
            ],
        )
        svc = AnalyticsService(db, UID)

        sess1 = svc.get_sleep_sessions("2026-11-07", "2026-11-07", include_naps=True)
        assert len(sess1) == 1
        assert sess1[0].get("stage_mismatch") is True
        assert not sess1[0].get("stages")

        summary = svc.get_sleep_summary("2026-11-07", "2026-11-07", include_daily=True)
        diag = asyncio.run(
            diagnose_data_type(data_type="sleep", start_date="2026-11-07", end_date="2026-11-07", db=db, user_id=UID)
        )
        assert summary["overlap_uncertain_days"] == 1
        assert diag["local"]["overlap_uncertain_days"] == summary["overlap_uncertain_days"]

        sess2 = svc.get_sleep_sessions("2026-11-08", "2026-11-08", include_naps=True)
        assert sess2[0].get("stage_mismatch") is True
        assert sess2[0]["stages"] == [{"stage": "light", "minutes": 480}]
        overview = svc.get_overview("2026-11-08")
        assert overview["sleep_last_night"] is not None
        assert overview["sleep_last_night"].get("stage_mismatch") is True
        assert not overview["sleep_last_night"].get("stages")


def test_sleep_untrimmed_exact_preserves_validated_totals_with_subminute_span(tmp_path: Path) -> None:
    """Real-account 2026-01-07 shape: 459m59s exact span with validated duration=460 must not yield total < main."""
    with closing(Database(tmp_path / "submin.db")) as db:
        db.upsert(
            "sleep",
            [
                SleepSession(
                    id="main_exact",
                    sleep_id="main_exact",
                    start_at=datetime(2026, 1, 6, 23, 20, 1, tzinfo=TZ8),
                    end_at=datetime(2026, 1, 7, 7, 0, 0, tzinfo=TZ8),
                    duration_minutes=460,
                    time_asleep_minutes=460,
                    time_awake_minutes=0,
                    is_nap=False,
                    stages=[{"stage": "light", "minutes": 300}, {"stage": "deep", "minutes": 160}],
                    **_base(),
                ),
                SleepSession(
                    id="dup_phone",
                    sleep_id="dup_phone",
                    start_at=datetime(2026, 1, 6, 23, 30, 0, tzinfo=TZ8),
                    end_at=datetime(2026, 1, 7, 6, 45, 0, tzinfo=TZ8),
                    duration_minutes=435,
                    time_asleep_minutes=435,
                    time_awake_minutes=0,
                    is_nap=False,
                    **_base(),
                ),
            ],
        )
        svc = AnalyticsService(db, UID)
        summary = svc.get_sleep_summary("2026-01-07", "2026-01-07", include_daily=True)
        day_total = summary["daily_total"][0]
        day_main = summary["daily"][0]
        assert day_main["value"] == 460
        assert day_total["value"] == 460
        assert day_total["value"] >= day_main["value"]
        assert summary["avg_total_sleep_minutes"] == 460
        assert summary["avg_asleep_minutes"] == 460


# ------------------------------------------------------------------ 2. Cloud activity, storage & hourly NULLs


def test_cloud_activity_rounds_float_noise_for_idempotent_resync_and_rejects_nonpositive_ts(tmp_path: Path) -> None:
    ts = int(datetime(2026, 12, 20, 9, 0, tzinfo=TZ8).timestamp())

    class _FloatNoiseAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, _s: str, _e: str, region: str | None = None) -> list[dict]:
            if key == "steps":
                return [
                    {
                        "time": ts,
                        "update_time": ts + 10,
                        "zone_offset": 8 * 3600,
                        "zone_name": "Asia/Shanghai",
                        "sid": "band.1",
                        "value": json.dumps(
                            {"time": ts, "steps": 120, "distance": 10.439999869999998, "calories": 3.1000000000000005}
                        ),
                    },
                    {
                        "time": ts + 60,
                        "update_time": ts + 70,
                        "zone_offset": 8 * 3600,
                        "zone_name": "Asia/Shanghai",
                        "sid": "band.1",
                        "value": json.dumps(
                            {"time": ts + 60, "steps": 80, "distance": 5.560000130000002, "calories": 1.8999999999999995}
                        ),
                    },
                ]
            return []

    with closing(Database(tmp_path / "float_noise.db")) as db:
        adapter = _FloatNoiseAdapter(user_id=UID, pass_token="fake", region="cn")
        r1 = asyncio.run(SyncService(adapter, db).sync_data_type("daily_activity", "2026-12-20", "2026-12-20", force_full=True))
        r2 = asyncio.run(SyncService(adapter, db).sync_data_type("daily_activity", "2026-12-20", "2026-12-20", force_full=True))
        assert r1["status"] == "ok"
        assert r2["status"] == "ok"
        assert r2["added"] == 0
        assert r2["updated"] == 0
        day = AnalyticsService(db, UID).get_daily_summaries("2026-12-20", "2026-12-20")[0]
        assert day["distance_m"] == 16.0
        assert day["active_kcal"] == 5.0

    class _ZeroTsAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, _s: str, _e: str, region: str | None = None) -> list[dict]:
            if key == "steps":
                return [{"time": 0, "zone_offset": 0, "value": json.dumps({"time": 0, "steps": 10})}]
            return []

    zero_adapter = _ZeroTsAdapter(user_id=UID, pass_token="fake", region="cn")
    with pytest.raises(InvalidRecordError, match="timestamp"):
        asyncio.run(zero_adapter.fetch_daily_activity_bundle("2026-12-20", "2026-12-20"))


def test_cloud_activity_late_uploaded_corrupt_in_range_record_not_swallowed() -> None:
    """If item['time'] is out of range (late upload) but payload['time'] is in-range and corrupt, do NOT skip as out_of_range."""
    in_range_ts = int(datetime(2026, 12, 20, 10, 0, tzinfo=TZ8).timestamp())
    late_upload_ts = int(datetime(2026, 12, 22, 10, 0, tzinfo=TZ8).timestamp())

    class _CorruptLateAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, _s: str, _e: str, region: str | None = None) -> list[dict]:
            if key == "steps":
                return [
                    {
                        "time": late_upload_ts,
                        "zone_offset": 8 * 3600,
                        "value": json.dumps({"time": in_range_ts, "steps": "corrupt_text"}),
                    }
                ]
            return []

    adapter = _CorruptLateAdapter(user_id=UID, pass_token="fake", region="cn")
    with pytest.raises(InvalidRecordError):
        asyncio.run(adapter.fetch_daily_activity_bundle("2026-12-20", "2026-12-20"))


def test_storage_full_authoritative_respects_cross_day_placement_rank(tmp_path: Path) -> None:
    """Lower-ranked cross-chunk duplicate must not steal a higher-ranked activity sample across calendar days."""
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    high_rank = ActivitySample(
        id=f"mi_fitness_act_{ts}",
        date="2026-12-21",
        timestamp=datetime.fromtimestamp(ts, tz=TZ8),
        bucket_start="2026-12-21T04:00:00+08:00",
        steps=250,
        distance_m=180.0,
        active_kcal=12.0,
        calories_source="steps",
        timezone="Asia/Shanghai",
        source_record_id=str(ts),
        **_base(),
    )
    low_rank = ActivitySample(
        id=f"mi_fitness_act_{ts}",
        date="2026-12-20",
        timestamp=datetime.fromtimestamp(ts, tz=UTC),
        bucket_start="2026-12-20T20:00:00+00:00",
        steps=None,
        distance_m=0.0,
        active_kcal=12.0,
        calories_source="calories",
        timezone="UTC",
        source_record_id=str(ts),
        **_base(),
    )
    with closing(Database(tmp_path / "rank.db")) as db:
        db.upsert_activity_bundle(
            [DailyActivity(id="mi_fitness_activity_2026-12-21", date="2026-12-21", steps=250, distance_m=180.0, active_kcal=12.0, **_base())],
            [high_rank],
            UID,
            {"2026-12-21": (True, True)},
        )
        db.upsert_activity_bundle(
            [DailyActivity(id="mi_fitness_activity_2026-12-20", date="2026-12-20", steps=0, distance_m=0.0, active_kcal=12.0, **_base())],
            [low_rank],
            UID,
            {"2026-12-20": (True, True)},
        )
        rows = AnalyticsService(db, UID).get_activity_sample_rows("2026-12-20", "2026-12-21")
        assert len(rows) == 1
        assert rows[0]["date"] == "2026-12-21"
        assert rows[0]["steps"] == 250


def test_hourly_activity_preserves_null_distance_and_kcal(tmp_path: Path) -> None:
    """SQL NULL in distance_m / active_kcal must stay None in hourly rollup instead of becoming 0.0."""
    with closing(Database(tmp_path / "hourly_null.db")) as db:
        with db._write_connection() as conn:
            conn.execute("DROP TABLE activity_samples")
            conn.execute(
                """
                CREATE TABLE activity_samples (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TEXT,
                    date TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    bucket_start TEXT NOT NULL,
                    sid TEXT DEFAULT '',
                    steps INTEGER,
                    distance_m REAL,
                    active_kcal REAL,
                    calories_source TEXT DEFAULT 'steps',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "INSERT INTO activity_samples (id, provider, source_type, user_id, date, timestamp, bucket_start, "
                "steps, distance_m, active_kcal, calories_source, sid, timezone) VALUES "
                "('act_null_1', 'mi_fitness', 'cloud_session', ?, '2026-12-20', '2026-12-20T08:15:00+08:00', "
                "'2026-12-20T08:00:00+08:00', 120, NULL, NULL, 'none', 'band.1', 'Asia/Shanghai')",
                (UID,),
            )
            conn.commit()
        page = db.activity_samples_page(UID, "2026-12-20", "2026-12-20", granularity="hour")
        rows = page["items"]
        assert len(rows) == 1
        assert rows[0]["steps"] == 120
        assert rows[0]["distance_m"] is None
        assert rows[0]["active_kcal"] is None


# ------------------------------------------------------------------ 3. Cloud sleep code=6, null time IDs & sport labels


def test_cloud_sleep_code6_uses_debug_and_null_time_ids_do_not_collide(caplog: pytest.LogCaptureFixture) -> None:
    bed1 = int(datetime(2026, 12, 19, 23, 0, tzinfo=TZ8).timestamp())
    wake1 = bed1 + 7 * 3600
    bed2 = int(datetime(2026, 12, 20, 23, 0, tzinfo=TZ8).timestamp())
    wake2 = bed2 + 7 * 3600

    class _SleepMockAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, _s: str, _e: str, region: str | None = None) -> list[dict]:
            if key == "sleep":
                return [
                    {
                        "time": None,
                        "sid": "hlth.gen_phone",
                        "zone_offset": 8 * 3600,
                        "zone_name": "Asia/Shanghai",
                        "value": json.dumps(
                            {
                                "bedtime": bed1,
                                "wake_up_time": wake1,
                                "duration": 420,
                                "sleep_trace_duration": 390,
                                "sleep_awake_duration": 30,
                                "items": [
                                    {"start_time": bed1, "end_time": bed1 + 390 * 60, "state": 6},
                                    {"start_time": bed1 + 390 * 60, "end_time": wake1, "state": 5},
                                ],
                            }
                        ),
                    },
                    {
                        "time": None,
                        "sid": "hlth.gen_phone",
                        "zone_offset": 8 * 3600,
                        "zone_name": "Asia/Shanghai",
                        "value": json.dumps(
                            {
                                "bedtime": bed2,
                                "wake_up_time": wake2,
                                "duration": 420,
                                "sleep_trace_duration": 400,
                                "sleep_awake_duration": 20,
                            }
                        ),
                    },
                ]
            return []

        async def _fetch_sport_records_by_time(self, _s: str, _e: str) -> list[dict]:
            return [
                {
                    "time": None,
                    "sid": "band.1",
                    "key": "outdoor_riding",
                    "category": "outdoor_riding",
                    "zone_offset": 8 * 3600,
                    "value": json.dumps({"start_time": bed1, "end_time": bed1 + 1800, "duration": 1800}),
                },
                {
                    "time": None,
                    "sid": "band.1",
                    "key": "outdoor_riding",
                    "category": "outdoor_riding",
                    "zone_offset": 8 * 3600,
                    "value": json.dumps({"start_time": bed2, "end_time": bed2 + 1800, "duration": 1800}),
                },
            ]

    adapter = _SleepMockAdapter(user_id=UID, pass_token="fake", region="cn")

    async def _collect():
        sleeps = [s async for s in adapter.iter_sleep_sessions("2026-12-20", "2026-12-21")]
        workouts = [w async for w in adapter.iter_workouts("2026-12-19", "2026-12-21")]
        return sleeps, workouts

    with caplog.at_level(logging.WARNING, logger="mi_fitness_mcp.adapters.cloud_sleep"):
        sleeps, workouts = asyncio.run(_collect())

    assert not caplog.records
    assert len(sleeps) == 2
    assert sleeps[0].sleep_id != sleeps[1].sleep_id
    assert "None" not in sleeps[0].sleep_id
    assert sleeps[0].stages == []
    assert len(workouts) == 2
    assert workouts[0].workout_id != workouts[1].workout_id
    assert "None" not in workouts[0].workout_id
    assert SPORT_LABELS_ZH["outdoor_riding"] == "户外骑行"
    assert SPORT_LABELS_ZH["indoor_running"] == "室内跑"
    assert SPORT_LABELS_ZH["free_exercise"] == "自由训练"
    assert sport_label_zh("custom_riding_pro") == "骑行"


# ------------------------------------------------------------------ 4. Cloud adapter auth/protocol hardening


def test_cloud_adapter_null_ssecurity_bool_code_and_typed_http_errors() -> None:
    async def _run() -> None:
        # (a) Null ssecurity must raise KeyError (not TypeError from b64decode).
        async def _null_ssec(request: httpx.Request) -> httpx.Response:
            payload = {"userId": UID, "passToken": "tok-1", "ssecurity": None, "location": "https://account.xiaomi.com/sts"}
            return httpx.Response(200, text="&&&START&&&" + json.dumps(payload), request=request)

        adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="tok-0", region="cn")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(_null_ssec))
        try:
            with pytest.raises(KeyError):
                await adapter._login_with_token(UID, "tok-0")
        finally:
            await adapter._close_client()

        # (b) body.get("code") == False must be rejected (False == 0 in Python!).
        from mi_fitness_mcp.adapters.mi_fitness_cloud import _gen_signed_nonce, _rc4_crypt

        async def _bool_code(request: httpx.Request) -> httpx.Response:
            form = parse_qs(request.content.decode("utf-8"))
            nonce = base64.b64decode(form["_nonce"][0])
            signed_nonce = _gen_signed_nonce(b"1234567890abcdef", nonce)
            raw = json.dumps({"code": False, "message": "not ok", "result": {}}).encode("utf-8")
            enc = base64.b64encode(_rc4_crypt(signed_nonce, raw)).decode("ascii")
            return httpx.Response(200, text=enc, request=request)

        adapter2 = MiFitnessCloudAdapter(user_id=UID, pass_token="tok-0", region="cn")
        adapter2.request_retries = 1
        adapter2._connected = True
        adapter2._ssecurity = b"1234567890abcdef"
        adapter2._cookies = "serviceToken=abc"
        adapter2._client = httpx.AsyncClient(transport=httpx.MockTransport(_bool_code))
        try:
            with pytest.raises(RuntimeError, match="Mi Fitness request failed"):
                await adapter2._request("https://hlth.io.mi.com", "/test", {})
        finally:
            await adapter2._close_client()

        # (c) HTTP 429 retry exhaustion must raise typed MiFitnessRateLimitError with retry_after.
        async def _http_429(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "120"}, text="rate limited", request=request)

        adapter3 = MiFitnessCloudAdapter(user_id=UID, pass_token="tok-0", region="cn")
        adapter3.request_retries = 1
        adapter3._connected = True
        adapter3._ssecurity = b"1234567890abcdef"
        adapter3._cookies = "serviceToken=abc"
        adapter3._client = httpx.AsyncClient(transport=httpx.MockTransport(_http_429))
        try:
            with pytest.raises(MiFitnessRateLimitError) as exc_info:
                await adapter3._request("https://hlth.io.mi.com", "/test", {})
            assert exc_info.value.retry_after == 120
        finally:
            await adapter3._close_client()

        # (d) HTTP 401 retry exhaustion must raise typed MiFitnessAuthenticationError.
        async def _http_401(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="unauthorized", request=request)

        adapter4 = MiFitnessCloudAdapter(user_id=UID, pass_token="tok-0", region="cn")
        adapter4.request_retries = 1
        adapter4._connected = True
        adapter4._ssecurity = b"1234567890abcdef"
        adapter4._cookies = "serviceToken=abc"
        adapter4._client = httpx.AsyncClient(transport=httpx.MockTransport(_http_401))
        try:
            with pytest.raises(MiFitnessAuthenticationError):
                await adapter4._request("https://hlth.io.mi.com", "/test", {})
        finally:
            await adapter4._close_client()

    asyncio.run(_run())


def test_notify_token_rotated_updates_persisted_token_even_when_outer_task_cancelled() -> None:
    """_persisted_token must advance inside the shielded worker callback so cancellation never wedges CAS."""
    started = threading.Event()
    release = threading.Event()
    calls: list[tuple[str, str | None, str]] = []

    def _on_rotate(uid: str, new_tok: str, *, expected_old_token: str | None = None) -> bool:
        started.set()
        release.wait(timeout=2.0)
        calls.append((uid, expected_old_token, new_tok))
        return True

    async def _run() -> None:
        adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="tok-old", region="cn", on_token_rotated=_on_rotate)
        task = asyncio.create_task(adapter._notify_token_rotated(UID, "tok-old", "tok-new"))
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(100):
            if adapter._persisted_token == "tok-new":
                break
            await asyncio.sleep(0.01)
        assert calls == [(UID, "tok-old", "tok-new")]
        assert adapter._persisted_token == "tok-new"
        assert adapter.last_token_persist_error is None

    asyncio.run(_run())


# ------------------------------------------------------------------ 5. Sync rewind, sibling rotation, cache & models


def test_ancient_sync_failure_does_not_mask_recent_failure_inside_rewind_window(tmp_path: Path) -> None:
    """An unresolved failure older than MAX_AUTO_REWIND_DAYS must not hide a recent failure inside the window."""
    fetched_windows: list[tuple[str, str]] = []

    class _WindowRecorder(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, start_date: str, end_date: str, region: str | None = None) -> list[dict]:
            if key == "weight":
                fetched_windows.append((start_date, end_date))
            return []

    with closing(Database(tmp_path / "rewind.db")) as db:
        db.update_sync_state(UID, "body_measurements", "2026-12-25")
        db.record_sync_failure(UID, "body_measurements", "2024-01-01", "2024-01-01", "ancient_failure")
        db.record_sync_failure(UID, "body_measurements", "2026-12-20", "2026-12-20", "recent_failure")
        assert db.earliest_failed_sync_day(UID, "body_measurements") == "2024-01-01"
        assert db.earliest_failed_sync_day(UID, "body_measurements", since="2026-12-01") == "2026-12-20"

        adapter = _WindowRecorder(user_id=UID, pass_token="fake", region="cn")
        # Pass start_date=None so _resolve_range computes incremental rewind window!
        res = asyncio.run(SyncService(adapter, db).sync_data_type("body_measurements", None, "2026-12-26"))
        assert res["status"] == "ok"
        assert fetched_windows
        assert fetched_windows[0][0] <= "2026-12-20"


def test_sibling_key_rotation_updates_live_default_context_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a key-scoped context rotates passToken for the default account, default_context.adapter must also update."""
    store = _install_memory_secret_store(monkeypatch)
    db_path = tmp_path / "data" / "mi_fitness.db"
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: tmp_path / "cfg" / "config.json")
    cfg_mod.save_config(cfg_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai", database_path=db_path))
    auth_mod.save_mi_fitness_token(UID, "tok-old")

    raw_key = "mfk_sibling_rotation_test_key"
    kid = sec_mod.api_key_id(raw_key)
    store[f"apikey:{kid}"] = "tok-old"

    with closing(Database(db_path)) as db:
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, scopes, created_at) "
                "VALUES (?, 'sib', ?, '', 'cn', '[\"read\",\"sync\"]', '2026-12-20T00:00:00+00:00')",
                (kid, UID),
            )
            conn.commit()
        default_adapter = SimpleNamespace(pass_token="tok-old", _persisted_token="tok-old")
        default_ctx = SimpleNamespace(user_id=UID, region="cn", adapter=default_adapter, retired=False, bound_key_ids=set())
        key_ctx = SimpleNamespace(user_id=UID, region="cn", adapter=SimpleNamespace(pass_token="tok-new"), retired=False, bound_key_ids={kid})
        state = SimpleNamespace(
            default_credentials=ctx_mod._context_cache_key(UID, "tok-old", "cn"),
            default_context=default_ctx,
            context_lock=threading.RLock(),
            db=db,
            config_db=db,
            key_contexts={kid: key_ctx},
        )
        handler = ctx_mod._make_rotation_handler(
            state,
            db,
            key_ctx,
            is_default=False,
        )
        handler(UID, "tok-new", expected_old_token="tok-old")
        assert default_adapter.pass_token == "tok-new"
        assert default_adapter._persisted_token == "tok-new"


def test_cache_force_refresh_with_zero_ttl_evicts_stale_entry() -> None:
    cache = TTLCache("test", max_entries=16, ignore_env_disable=True)

    async def _run() -> None:
        async def _stale() -> str:
            return "stale"

        async def _fresh() -> str:
            return "fresh"

        v1 = await cache.get_or_set_async("k1", _stale, 300.0)
        assert v1 == "stale"
        v2 = await cache.get_or_set_async("k1", _fresh, 0.0, force_refresh=True, coalesce_refresh=False)
        assert v2 == "fresh"
        hit, _ = cache.get("k1")
        assert hit is False

    asyncio.run(_run())


def test_model_integer_fields_reject_sqlite_overflow() -> None:
    too_big = MAX_SQLITE_LIMIT + 1
    now = datetime(2026, 12, 20, 8, 0, tzinfo=TZ8)
    with pytest.raises(ValidationError):
        Workout(
            id="w1",
            workout_id="w1",
            activity_type="running",
            start_at=now,
            end_at=now + timedelta(minutes=30),
            duration_minutes=too_big,
            **_base(),
        )
    with pytest.raises(ValidationError):
        BodyMeasurement(id="b1", timestamp=now, weight_kg=65.0, basal_metabolism_kcal=too_big, **_base())
    with pytest.raises(ValidationError):
        HeartRateSample(id="h1", timestamp=now, bpm=too_big, source_record_id="1", **_base(), collected_at=now)
    w_ok = Workout(
        id="w_ok",
        workout_id="w_ok",
        activity_type="running",
        start_at=now,
        end_at=now + timedelta(minutes=30),
        duration_minutes=30,
        **_base(),
    )
    assert w_ok.duration_minutes == 30


# ------------------------------------------------------------------ 6. Analytics hardening


def test_analytics_distance_kcal_null_coverage_future_isolation_and_invalid_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", lambda: "2026-12-20")
    monkeypatch.setattr("mi_fitness_mcp.services.query_service.local_today_str", lambda: "2026-12-20")

    with closing(Database(tmp_path / "analytics_audit.db")) as db:
        db.upsert(
            "daily_activity",
            [
                DailyActivity(id="da1", date="2026-12-18", steps=5000, distance_m=3500.0, active_kcal=200.0, **_base()),
                DailyActivity(id="da_today", date="2026-12-20", steps=99999, distance_m=70000.0, active_kcal=4000.0, **_base()),
                DailyActivity(id="da_future", date="2026-12-25", steps=88888, distance_m=60000.0, active_kcal=3000.0, **_base()),
            ],
        )
        for offset in range(10, 18):
            d = f"2026-12-{offset:02d}"
            db.upsert(
                "daily_activity",
                [DailyActivity(id=f"da_{offset}", date=d, steps=4000, distance_m=2800.0, active_kcal=160.0, **_base())],
            )
        # Insert sleep/stress/HR test rows + test NULL distance/kcal coverage via mocked partial daily summary.
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO sleep_sessions (id, provider, source_type, user_id, sleep_id, start_at, end_at, "
                "duration_minutes, time_asleep_minutes, time_awake_minutes, sleep_score, is_nap) VALUES "
                "(?, 'mi_fitness', 'cloud_session', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("sl_no", UID, "sl_no", "2026-12-18T23:00:00+08:00", "2026-12-19T07:00:00+08:00", 480, 460, 20, 88, "no"),
            )
            conn.execute(
                "INSERT INTO sleep_sessions (id, provider, source_type, user_id, sleep_id, start_at, end_at, "
                "duration_minutes, time_asleep_minutes, time_awake_minutes, sleep_score, is_nap) VALUES "
                "(?, 'mi_fitness', 'cloud_session', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("sl_future", UID, "sl_future", "2026-12-24T23:00:00+08:00", "2026-12-25T07:00:00+08:00", 480, 460, 20, 99, 0),
            )
            conn.execute(
                "INSERT INTO stress_samples (id, provider, source_type, user_id, timestamp, stress_score, level) "
                "VALUES ('bad_st', 'mi_fitness', 'cloud_session', ?, '2026-02-30T10:00:00+08:00', 45, 'medium')",
                (UID,),
            )
            conn.execute(
                "INSERT INTO heart_rate_samples (id, provider, source_type, user_id, timestamp, bpm, sample_type) "
                "VALUES ('bad_hr', 'mi_fitness', 'cloud_session', ?, '2026-02-30T10:00:00+08:00', 60, 'resting')",
                (UID,),
            )
            conn.commit()

        svc = AnalyticsService(db, UID)

        # Simulate a day with steps recorded but NULL distance_m / active_kcal (e.g. legacy/partial row).
        orig_daily = svc.get_daily_summaries
        monkeypatch.setattr(
            svc,
            "get_daily_summaries",
            lambda s, e, **kw: (
                [
                    {"date": "2026-12-18", "steps": 5000, "steps_recorded": True, "distance_m": 3500.0, "active_kcal": 200.0},
                    {"date": "2026-12-19", "steps": 6000, "steps_recorded": True, "distance_m": None, "active_kcal": None},
                ]
                if (s, e) == ("2026-12-18", "2026-12-19")
                else orig_daily(s, e, **kw)
            ),
        )
        rep = svc.get_period_report("2026-12-18", "2026-12-19", compare=False)
        assert rep["evidence"]["avg_daily_steps"]["coverage"]["observed_days"] == 2
        assert rep["evidence"]["total_distance_km"]["coverage"]["observed_days"] == 1
        assert rep["evidence"]["total_active_kcal"]["coverage"]["observed_days"] == 1
        monkeypatch.setattr(svc, "get_daily_summaries", orig_daily)

        ins = svc.get_personal_insights("2026-12-22", window=30, selected=("steps",), include_associations=False)
        assert ins["baseline"]["steps"]["mean"] is not None
        assert ins["baseline"]["steps"]["mean"] < 10000

        recs = svc.get_personal_records(step_goal=8000)
        assert recs["most_steps_day"] == {"date": "2026-12-20", "steps": 99999}
        assert recs["best_sleep_score"] is not None
        assert recs["best_sleep_score"]["sleep_score"] == 88

        ctx = svc.get_health_context(end_date="2026-12-20", days=1, metrics=["steps"], compare="none", include_baseline=True)
        assert ctx["metrics"]["steps"]["baseline_delta_suppressed"] == "day_not_closed"
        assert "baseline_delta" not in ctx["metrics"]["steps"]

        assert svc.get_metric_series("stress", "2026-02-01", "2026-03-05") == []
        assert svc.get_metric_series("resting_heart_rate", "2026-02-01", "2026-03-05") == []


def test_health_context_compare_none_caps_workouts_at_workout_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", lambda: "2026-12-20")
    monkeypatch.setattr("mi_fitness_mcp.services.query_service.local_today_str", lambda: "2026-12-20")
    monkeypatch.setattr("mi_fitness_mcp.services.analytics.workout_cutoff", lambda: date(2026, 12, 18))

    with closing(Database(tmp_path / "wk_cut.db")) as db:
        for day in ("2026-12-17", "2026-12-18", "2026-12-19"):
            st = datetime.fromisoformat(f"{day}T08:00:00+08:00")
            db.upsert(
                "workouts",
                [
                    Workout(
                        id=f"w_{day}",
                        workout_id=f"w_{day}",
                        activity_type="running",
                        start_at=st,
                        end_at=st + timedelta(minutes=30),
                        duration_minutes=30,
                        calories_kcal=250.0,
                        **_base(),
                    )
                ],
            )
        svc = AnalyticsService(db, UID)
        ctx = svc.get_health_context(
            end_date="2026-12-20", days=4, metrics=["workouts"], compare="none", include_baseline=True
        )
        assert ctx["comparison"]["metric_periods"]["workouts"]["period"]["end_date"] == "2026-12-18"
        assert ctx["metrics"]["workouts"]["value"] == 3
        assert ctx["metrics"]["workouts"]["comparison_value"] == 2


# ------------------------------------------------------------------ 7. API error handlers, zero-scope keys & diagnostics


def test_api_timeout_db_not_ready_and_zero_scope_key_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _install_memory_secret_store(monkeypatch)
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_LOCAL_UNLOCK_DISABLED", "1")
    db_path = tmp_path / "zero_scope.db"
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: tmp_path / "config.json")
    cfg = cfg_mod.Config(mode="mi_fitness_cloud", region="cn", database_path=db_path)
    cfg_mod.save_config(cfg)
    monkeypatch.setattr(ctx_mod, "load_default_account", lambda: (cfg, UID, "pt_default"))

    with TestClient(api_module.app, base_url="http://127.0.0.1:8321", raise_server_exceptions=False) as client:
        db = api_module.app.state.db
        assert db.db_path.resolve() == db_path.resolve()
        raw_key = "mfk_zero_scope_test_token"
        kid = sec_mod.api_key_id(raw_key)
        store[f"apikey:{kid}"] = "tok"
        valid_key = "mfk_valid_read_scope_token"
        valid_kid = sec_mod.api_key_id(valid_key)
        store[f"apikey:{valid_kid}"] = "tok"
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, scopes, created_at) "
                "VALUES (?, 'zero', ?, '', 'cn', '[]', '2026-12-20T00:00:00+00:00')",
                (kid, UID),
            )
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, scopes, created_at) "
                "VALUES (?, 'valid', ?, '', 'cn', '[\"read\"]', '2026-12-20T00:00:00+00:00')",
                (valid_kid, UID),
            )
            conn.commit()

        r_info = client.get("/api/info", headers={"X-API-Key": raw_key})
        r_status = client.get("/api/status", headers={"X-API-Key": raw_key})
        assert r_info.status_code == 403 and "scope" in r_info.json()["detail"].lower()
        assert r_status.status_code == 403 and "scope" in r_status.json()["detail"].lower()
        assert client.get("/api/info", headers={"X-API-Key": valid_key}).status_code == 200

        r_504 = asyncio.run(api_module._timeout_error(None, TimeoutError("slow query")))
        r_503 = asyncio.run(api_module._db_not_ready_error(None, DatabaseNotReadyError("schema newer")))
        assert r_504.status_code == 504
        assert r_503.status_code == 503


def test_annual_report_html_skips_cache_write_when_db_mutates_mid_compute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If DB data_version changes while build_annual_report is computing, do not poison raw report cache."""
    store = _install_memory_secret_store(monkeypatch)
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_LOCAL_UNLOCK_DISABLED", "1")
    db_path = tmp_path / "annual_drift.db"
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: tmp_path / "config.json")
    cfg = cfg_mod.Config(mode="mi_fitness_cloud", region="cn", database_path=db_path)
    cfg_mod.save_config(cfg)
    monkeypatch.setattr(ctx_mod, "load_default_account", lambda: (cfg, UID, "pt_default"))

    orig_build = annual_mod.build_annual_report
    mutated = {"done": False}

    def _mutating_build(qs, *args, **kwargs):
        out = orig_build(qs, *args, **kwargs)
        if not mutated["done"]:
            mutated["done"] = True
            qs.db.upsert(
                "daily_activity",
                [
                    DailyActivity(
                        id="drift_row",
                        date="2026-06-01",
                        steps=4321,
                        distance_m=3000.0,
                        active_kcal=150.0,
                        provider="mi_fitness",
                        source_type="cloud_session",
                        user_id=qs.user_id,
                    )
                ],
            )
        return out

    monkeypatch.setattr(annual_mod, "build_annual_report", _mutating_build)

    with TestClient(api_module.app, base_url="http://127.0.0.1:8321", raise_server_exceptions=False) as client:
        db = api_module.app.state.db
        assert db.db_path.resolve() == db_path.resolve()
        raw_key = "mfk_annual_drift_test_token"
        kid = sec_mod.api_key_id(raw_key)
        store[f"apikey:{kid}"] = "tok"
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, scopes, created_at) "
                "VALUES (?, 'annual', ?, '', 'cn', '[\"read\"]', '2026-12-20T00:00:00+00:00')",
                (kid, UID),
            )
            conn.commit()
        cache = api_module.app.state.response_cache
        cache.clear()
        r = client.get("/api/annual-report/html?year=2026", headers={"X-API-Key": raw_key})
        assert r.status_code == 200
        assert mutated["done"] is True
        assert not any("api_annual_report_raw" in str(k) for k in cache._entries)


def test_diagnostics_date_max_and_normal_missing_end_date_sleep(tmp_path: Path) -> None:
    with closing(Database(tmp_path / "diag.db")) as db:
        db.upsert(
            "sleep",
            [
                SleepSession(
                    id="sl_prev",
                    sleep_id="sl_prev",
                    start_at=datetime(2026, 12, 18, 23, 0, tzinfo=TZ8),
                    end_at=datetime(2026, 12, 19, 7, 0, tzinfo=TZ8),
                    duration_minutes=480,
                    time_asleep_minutes=460,
                    time_awake_minutes=20,
                    is_nap=False,
                    **_base(),
                ),
                SleepSession(
                    id="sl_max",
                    sleep_id="sl_max",
                    start_at=datetime(9999, 12, 30, 23, 0, tzinfo=TZ8),
                    end_at=datetime(9999, 12, 31, 7, 0, tzinfo=TZ8),
                    duration_minutes=480,
                    time_asleep_minutes=460,
                    time_awake_minutes=20,
                    is_nap=False,
                    **_base(),
                ),
            ],
        )
        d1 = asyncio.run(
            diagnose_data_type(data_type="sleep", start_date="2026-12-19", end_date="2026-12-20", db=db, user_id=UID)
        )
        assert d1["local"]["sleep_stat_status"] == "ok"

        d2 = asyncio.run(
            diagnose_data_type(data_type="sleep", start_date="9999-12-31", end_date="9999-12-31", db=db, user_id=UID)
        )
        assert d2["local"]["total_records_in_range"] >= 1


# ------------------------------------------------------------------ 8. Frontend JS behavioral regressions


def test_frontend_sport_labels_sleep_stage_mismatch_and_sync_account_switch(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute frontend ES module tests")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        import fs from 'node:fs';
        import { sportName } from './js/lib/format.js';

        assert.equal(sportName('outdoor_riding'), '户外骑行');
        assert.equal(sportName('indoor_riding'), '室内骑行');
        assert.equal(sportName('indoor_running'), '室内跑');
        assert.equal(sportName('free_exercise'), '自由训练');
        assert.equal(sportName('cycling'), '骑行');

        const fakeCharts = `
          export function chart() {}
          export function destroyChartsIn() {}
          export function hypnogram() { globalThis.__hypCalls = (globalThis.__hypCalls || 0) + 1; }
          export function stack(parts) { return '<div class="stack">' + parts.length + '</div>'; }
        `;
        const fakeApi = `
          export async function get(path) {
            if (path === '/api/sleep') {
              return { ok: true, data: [{
                sleep_id: 's_bad', start_at: '2026-11-06T23:00:00+08:00', end_at: '2026-11-07T07:00:00+08:00',
                duration_minutes: 480, time_asleep_minutes: 480, time_awake_minutes: 60,
                is_nap: false, sleep_type: 'main', stage_mismatch: true,
                stages: [{ stage: 'light', minutes: 480 }],
              }] };
            }
            return { ok: true, data: { nights: 1, avg_asleep_minutes: 480, avg_total_sleep_minutes: 480, daily_total: [], daily: [] } };
          }
        `;
        fs.writeFileSync('./js/lib/charts.js', fakeCharts);
        fs.writeFileSync('./js/lib/api.js', fakeApi);
        globalThis.__hypCalls = 0;
        const { state } = await import('./js/state.js');
        state.range = { start: '2026-11-07', end: '2026-11-07' };
        const sleepMod = (await import('./js/views/sleep.js')).default;
        const tbody = { innerHTML: '' };
        const foot = { innerHTML: '' };
        const root = {
          isConnected: true,
          innerHTML: '',
          querySelector(sel) {
            if (sel === '#sleep-timeline-body') return tbody;
            if (sel === '#sleep-timeline-foot') return foot;
            return {};
          },
        };
        await sleepMod.load(root);
        assert.equal(globalThis.__hypCalls, 0);
        assert.match(root.innerHTML, /这一晚分期与总时长不一致/);
        assert.match(tbody.innerHTML, /分期异常 · 已忽略/);

        const syncSrc = fs.readFileSync('./js/views/sync.js', 'utf8');
        assert.match(syncSrc, /ui\\.userId/);
        const appSrc = fs.readFileSync('./js/app.js', 'utf8');
        assert.match(appSrc, /return paintStatus\\(\\);/);
    """
    res = subprocess.run([node, "--input-type=module", "-e", script], cwd=tmp_path, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr or res.stdout
