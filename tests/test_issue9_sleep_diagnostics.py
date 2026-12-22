"""Regression tests for Issue #9 sleep pipeline, unified sync diagnostics, and repository audit fixes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from mi_fitness_mcp import config as config_mod
from mi_fitness_mcp import main as cli_module
from mi_fitness_mcp import server
from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.models import SleepSession, Workout
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.query_service import decode_cursor
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database

CST = timezone(timedelta(hours=8))


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def _sleep_row(
    *,
    bedtime: object = None,
    wake_up_time: object = None,
    time_field: object = None,
    zone_offset: int = 28800,
    zone_name: str = "Asia/Shanghai",
    sid: str = "band9pro",
    extra: dict | None = None,
) -> dict:
    payload: dict = {}
    if bedtime is not None:
        payload["bedtime"] = bedtime
    if wake_up_time is not None:
        payload["wake_up_time"] = wake_up_time
    if extra:
        payload.update(extra)
    return {
        "key": "sleep",
        "sid": sid,
        "time": wake_up_time if time_field is None else time_field,
        "zone_offset": zone_offset,
        "zone_name": zone_name,
        "value": json.dumps(payload),
    }


def _wired_adapter(monkeypatch, handler, *, region: str = "cn", user_id: str = "u_issue9") -> MiFitnessCloudAdapter:
    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token="pt_secret_never_leak", region=region)
    adapter._connected = True
    adapter._client = object()
    adapter._available_types = list(DATA_TYPES)
    monkeypatch.setattr(adapter, "_request", handler)
    return adapter


@pytest.fixture
def db(tmp_path):
    with closing(Database(tmp_path / "issue9.db")) as database:
        yield database


# ------------------------------------------------------------------ 1. Sleep fields & invalid timestamps


@pytest.mark.asyncio
async def test_sleep_old_fields_alternate_fields_and_zero_score(db, monkeypatch):
    """Legacy fields, device_* / *_timestamp fallbacks, and sleep_score=0 all parse accurately."""
    s1 = _ts("2026-12-18T23:30:00+08:00")
    e1 = _ts("2026-12-19T07:10:00+08:00")
    s2 = _ts("2026-12-19T23:45:00+08:00")
    e2 = _ts("2026-12-20T07:25:00+08:00")

    rows = [
        _sleep_row(bedtime=s1, wake_up_time=e1, extra={"score": 0, "duration": 460}),
        {
            "key": "sleep",
            "sid": "band9pro",
            "time": e2,
            "zone_offset": 28800,
            "zone_name": "Asia/Shanghai",
            "value": json.dumps(
                {
                    "bed_timestamp": s2,
                    "out_bed_timestamp": e2,
                    "sleep_score": 0,
                    "sleep_deep_duration": 90,
                    "sleep_light_duration": 260,
                    "sleep_rem_duration": 110,
                    "sleep_awake_duration": 0,
                }
            ),
        },
    ]

    async def request(_base, _path, payload):
        assert payload["key"] == "sleep"
        return {
            "data_list": [r for r in rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    adapter = _wired_adapter(monkeypatch, request)
    result = await SyncService(adapter, db).sync_data_type("sleep", "2026-12-19", "2026-12-20")
    assert result["status"] == "ok" and result["added"] == 2
    stored = db.query("sleep", "u_issue9", "2026-12-19", "2026-12-20")
    assert [r["sleep_score"] for r in stored] == [0, 0]
    assert [r["end_at"][:10] for r in stored] == ["2026-12-19", "2026-12-20"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_value", "expected_reason"),
    [
        ({"duration": 420, "new_bed_field": 1766185200}, "missing_timestamp"),
        ({"bedtime": 0, "wake_up_time": _ts("2026-12-20T07:20:00+08:00")}, "invalid_timestamp"),
        ({"bedtime": -1, "wake_up_time": _ts("2026-12-20T07:20:00+08:00")}, "invalid_timestamp"),
        ({"bedtime": 1766185200000, "wake_up_time": 1766214000000}, "invalid_timestamp"),
        (
            {
                "bedtime": _ts("2026-12-20T07:20:00+08:00"),
                "wake_up_time": _ts("2026-12-19T23:30:00+08:00"),
            },
            "invalid_order",
        ),
    ],
)
async def test_sleep_missing_or_invalid_timestamp_is_not_empty_and_preserves_valid_rows(
    db, monkeypatch, bad_value, expected_reason
):
    """Cloud returns sleep rows that fail timestamp parsing: do NOT fake empty or advance cursor."""
    good_start = _ts("2026-12-18T23:30:00+08:00")
    good_end = _ts("2026-12-19T07:10:00+08:00")
    bad_time = _ts("2026-12-20T07:20:00+08:00")
    secret_marker = "private_sleep_payload_never_expose"
    bad_payload = {**bad_value, "note": secret_marker}
    rows = [
        _sleep_row(bedtime=good_start, wake_up_time=good_end, extra={"duration": 460}),
        {
            "key": "sleep",
            "sid": "band9pro",
            "time": bad_time,
            "zone_offset": 28800,
            "zone_name": "Asia/Shanghai",
            "value": json.dumps(bad_payload),
        },
    ]

    async def request(_base, _path, payload):
        return {
            "data_list": [r for r in rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    adapter = _wired_adapter(monkeypatch, request)
    result = await SyncService(adapter, db).sync_data_type("sleep", "2026-12-19", "2026-12-20")

    assert result["status"] == "incomplete"
    assert result["error_code"] == "skipped_invalid_records"
    assert result["added"] == 1  # Valid night in the same chunk is preserved!
    assert db.count("sleep", "u_issue9", "2026-12-19", "2026-12-20") == 1
    # Cursor and sync_days MUST NOT advance across the failed range.
    assert db.get_sync_state("u_issue9", "sleep") is None
    assert not db.synced_days("u_issue9", "sleep", "2026-12-19", "2026-12-20")

    diag = result["diagnostics"]
    assert diag["upstream_records"] == 2
    assert diag["parsed_records"] == 1
    assert diag["skipped_records"] == 1
    assert diag["reason_counts"][expected_reason] == 1
    assert diag["retryable"] is True
    assert secret_marker not in json.dumps(result, ensure_ascii=False)
    assert "pt_secret_never_leak" not in json.dumps(result, ensure_ascii=False)


# ------------------------------------------------------------------ 2. Cross-midnight wake-date fetch & query


@pytest.mark.asyncio
async def test_cross_midnight_sleep_indexed_by_bedtime_is_found_on_single_wake_day_sync(db, monkeypatch):
    """If Xiaomi Cloud indexes overnight sleep by bedtime (Dec 19 23:30), syncing Dec 20 alone still finds it."""
    bed = _ts("2026-12-19T23:30:00+08:00")
    wake = _ts("2026-12-20T07:30:00+08:00")
    row = _sleep_row(bedtime=bed, wake_up_time=wake, time_field=bed, extra={"duration": 480})

    async def request(_base, _path, payload):
        # Cloud filters by item["time"] which is bedtime (Dec 19).
        return {
            "data_list": [row] if payload["start_time"] <= row["time"] <= payload["end_time"] else [],
            "has_more": False,
        }

    adapter = _wired_adapter(monkeypatch, request, region="cn")
    res = await SyncService(adapter, db, chunk_days=1).sync_data_type("sleep", "2026-12-20", "2026-12-20")
    assert res["status"] == "ok" and res["added"] == 1
    with reporting_time("Asia/Shanghai"):
        svc = AnalyticsService(db, "u_issue9")
        overview = svc.get_overview("2026-12-20")
        assert overview["sleep_last_night"] is not None
        assert overview["sleep_last_night"]["end_at"].startswith("2026-12-20T07:30:00")


# ------------------------------------------------------------------ 3. Explicit empty followed by late upload


@pytest.mark.asyncio
async def test_sleep_explicit_empty_then_late_upload_is_picked_up(db, monkeypatch):
    """Explicit empty cloud response records upstream_empty; subsequent late upload is synced cleanly."""
    bed = _ts("2026-12-19T23:20:00+08:00")
    wake = _ts("2026-12-20T07:00:00+08:00")
    uploaded_late = _ts("2026-12-21T09:00:00+08:00")
    cloud_rows: list[dict] = []

    async def request(_base, _path, payload):
        return {
            "data_list": [r for r in cloud_rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    adapter = _wired_adapter(monkeypatch, request, region="cn")
    svc = SyncService(adapter, db)
    first = await svc.sync_data_type("sleep", "2026-12-20", "2026-12-20")
    assert first["status"] == "ok" and first["added"] == 0
    assert first["diagnostics"]["upstream_records"] == 0
    assert first["diagnostics"]["reason_counts"].get("upstream_empty", 0) >= 1

    # Band later uploads Dec 20 sleep on Dec 21 morning.
    cloud_rows.append(_sleep_row(bedtime=bed, wake_up_time=wake, time_field=uploaded_late, extra={"duration": 460}))
    second = await svc.sync_data_type("sleep", end_date="2026-12-21")
    assert second["status"] == "ok" and second["added"] == 1
    assert db.count("sleep", "u_issue9", "2026-12-20", "2026-12-20") == 1


# ------------------------------------------------------------------ 4. Pagination interrupted / cursor loop


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing_next_key", "cursor_loop"])
async def test_sleep_pagination_failure_reports_diagnostic_without_advancing_cursor(db, monkeypatch, mode):
    async def request(_base, _path, payload):
        if mode == "missing_next_key":
            return {"data_list": [], "has_more": 1}
        if not payload.get("next_key"):
            return {"data_list": [], "has_more": 1, "next_key": "tok1"}
        return {"data_list": [], "has_more": 1, "next_key": "tok1"}

    adapter = _wired_adapter(monkeypatch, request)
    res = await SyncService(adapter, db).sync_data_type("sleep", "2026-12-20", "2026-12-20")
    assert res["status"] == "incomplete" and res["error_code"] == "incomplete_page"
    assert res["diagnostics"]["reason_counts"].get("pagination_incomplete", 0) >= 1
    assert db.get_sync_state("u_issue9", "sleep") is None


# ------------------------------------------------------------------ 5. Overlapping sleep, devices, naps, idempotency


@pytest.mark.asyncio
async def test_sleep_overlapping_devices_naps_and_idempotent_resync(db, monkeypatch):
    bed = _ts("2026-12-19T23:30:00+08:00")
    wake = _ts("2026-12-20T07:30:00+08:00")
    nap_s = _ts("2026-12-20T13:15:00+08:00")
    nap_e = _ts("2026-12-20T13:50:00+08:00")
    rows = [
        _sleep_row(bedtime=bed, wake_up_time=wake, sid="phone_coarse", extra={"duration": 480}),
        _sleep_row(
            bedtime=bed,
            wake_up_time=wake,
            sid="band9pro",
            extra={
                "score": 84,
                "items": [
                    {"start_time": bed, "end_time": bed + 120 * 60, "state": 2},
                    {"start_time": bed + 120 * 60, "end_time": bed + 360 * 60, "state": 3},
                    {"start_time": bed + 360 * 60, "end_time": wake, "state": 4},
                ],
            },
        ),
        _sleep_row(
            bedtime=nap_s,
            wake_up_time=nap_e,
            sid="band9pro",
            extra={"duration": 35, "sleep_deep_duration": 0, "sleep_light_duration": 0, "sleep_rem_duration": 0},
        ),
    ]

    async def request(_base, _path, payload):
        return {
            "data_list": [r for r in rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    adapter = _wired_adapter(monkeypatch, request)
    svc = SyncService(adapter, db)
    first = await svc.sync_data_type("sleep", "2026-12-20", "2026-12-20")
    assert first["status"] == "ok" and first["added"] == 2  # 1 winning main sleep + 1 nap
    second = await svc.sync_data_type("sleep", "2026-12-20", "2026-12-20", force_full=True)
    assert second["status"] == "ok" and second["added"] == 0 and second["updated"] == 0
    assert db.count("sleep", "u_issue9", "2026-12-20", "2026-12-20") == 2
    with reporting_time("Asia/Shanghai"):
        night = AnalyticsService(db, "u_issue9").get_overview("2026-12-20")["sleep_last_night"]
        assert night is not None and night["sleep_score"] == 84 and night["is_nap"] == 0


# ------------------------------------------------------------------ 6. Steps OK while sleep fails independently


@pytest.mark.asyncio
async def test_steps_succeed_independently_when_sleep_has_parse_failure(db, monkeypatch):
    step_ts = _ts("2026-12-20T12:00:00+08:00")
    bad_sleep = _sleep_row(time_field=_ts("2026-12-20T07:30:00+08:00"), extra={"duration": 420})

    async def request(_base, _path, payload):
        key = payload["key"]
        if key == "steps":
            return {
                "data_list": [{"sid": "band9pro", "time": step_ts, "zone_offset": 28800, "value": '{"steps": 5432}'}],
                "has_more": False,
            }
        if key == "sleep":
            return {"data_list": [bad_sleep], "has_more": False}
        return {"data_list": [], "has_more": False}

    adapter = _wired_adapter(monkeypatch, request)
    res = await SyncService(adapter, db).sync_many(["daily_activity", "sleep"], "2026-12-20", "2026-12-20")
    by_type = {r["data_type"]: r for r in res["results"]}
    assert res["status"] == "partial"
    assert res["data_types_synced"] == ["daily_activity"]
    assert by_type["daily_activity"]["status"] == "ok" and by_type["daily_activity"]["added"] == 1
    assert by_type["sleep"]["status"] == "incomplete"
    assert by_type["sleep"]["diagnostics"]["reason_counts"]["missing_timestamp"] == 1
    assert db.get_sync_state("u_issue9", "daily_activity") is not None
    assert db.get_sync_state("u_issue9", "sleep") is None


# ------------------------------------------------------------------ 7. DB write failure rolls back & preserves cursor


@pytest.mark.asyncio
async def test_sleep_db_write_failure_does_not_report_success_or_advance_cursor(db, monkeypatch):
    bed = _ts("2026-12-19T23:30:00+08:00")
    wake = _ts("2026-12-20T07:30:00+08:00")
    row = _sleep_row(bedtime=bed, wake_up_time=wake, extra={"duration": 480})

    async def request(_base, _path, payload):
        return {"data_list": [row], "has_more": False}

    adapter = _wired_adapter(monkeypatch, request)
    with db._get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER abort_sleep_write BEFORE INSERT ON sleep_sessions "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    res = await SyncService(adapter, db).sync_data_type("sleep", "2026-12-20", "2026-12-20")
    assert res["status"] == "error" and res["added"] == 0
    assert db.count("sleep", "u_issue9", "2026-12-20", "2026-12-20") == 0
    assert db.get_sync_state("u_issue9", "sleep") is None


# ------------------------------------------------------------------ 8. SQLite has sleep rows, overview filters to None + doctor --diagnose sleep


def test_diagnose_sleep_detects_stored_but_filtered_naps_and_utc_timezone_skew(tmp_path, monkeypatch, capsys):
    """Reproduces SQLite having sleep rows while overview sleep_last_night is None (nap-only & UTC vs UTC+8)."""
    db_path = tmp_path / "diag.db"
    with closing(Database(db_path)) as database:
        # Case A: Only a nap stored on 2026-12-19
        nap = SleepSession(
            id="nap_1",
            sleep_id="nap_1",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="secret_uid_99999",
            start_at=datetime(2026, 12, 19, 13, 0, tzinfo=CST),
            end_at=datetime(2026, 12, 19, 13, 40, tzinfo=CST),
            duration_minutes=40,
            time_asleep_minutes=40,
            time_awake_minutes=0,
            is_nap=True,
        )
        # Case B: Main sleep waking on 2026-12-20 07:10+08:00 while reporting TZ is UTC (today = 2026-12-19!)
        morning = SleepSession(
            id="night_20",
            sleep_id="night_20",
            provider="mi_fitness",
            source_type="cloud_session",
            user_id="secret_uid_99999",
            start_at=datetime(2026, 12, 19, 23, 30, tzinfo=CST),
            end_at=datetime(2026, 12, 20, 7, 10, tzinfo=CST),
            duration_minutes=460,
            time_asleep_minutes=460,
            time_awake_minutes=0,
            is_nap=False,
        )
        database.upsert("sleep", [nap, morning])

    # Run doctor --diagnose sleep --offline --json under UTC where "today" is 2026-12-19!
    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    config_mod.save_config(config_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="UTC", database_path=db_path))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda **_: (config_mod.load_config(initialize=False), "secret_uid_99999", None))
    monkeypatch.setattr("mi_fitness_mcp.services.diagnostics.local_today_str", lambda: "2026-12-19")
    monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", lambda: "2026-12-19")
    monkeypatch.setattr("mi_fitness_mcp.services.query_service.local_today_str", lambda: "2026-12-19")

    cli_module.main(["doctor", "--offline", "--diagnose", "sleep", "--start-date", "2026-12-19", "--end-date", "2026-12-19", "--json"])
    raw = capsys.readouterr().out
    report = json.loads(raw)

    assert report["data_type"] == "sleep"
    assert report["local"]["total_records_in_range"] == 1
    assert report["local"]["nap_records_in_range"] == 1
    assert report["local"]["main_sleep_records_in_range"] == 0
    assert report["local"]["shifted_next_day_records"] == 1
    assert report["local"]["overview_sleep_last_night_present"] is False
    assert report["local"]["stored_but_filtered"] is True
    assert "only_naps_in_range" in report["local"]["filtered_reasons"]
    assert "next_day_records_present_check_timezone" in report["local"]["filtered_reasons"]
    # Strict privacy: account ID and secrets must never appear!
    assert "secret_uid_99999" not in raw
    assert "night_20" not in raw


def test_diagnose_sleep_online_probe_never_mutates_db_or_leaks_secrets(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "online_diag.db"
    with closing(Database(db_path)):
        pass
    before_bytes = db_path.read_bytes()
    bad_sleep = _sleep_row(time_field=_ts("2026-12-20T07:30:00+08:00"), extra={"duration": 420, "raw_secret": "do_not_leak_payload"})

    async def fake_connect(self):
        self._connected = True
        self._client = object()
        return True

    async def fake_request(self, _base, _path, payload):
        return {"data_list": [bad_sleep], "has_more": False}

    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    config_mod.save_config(config_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai", database_path=db_path))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda **_: (config_mod.load_config(initialize=False), "uid_99999", "pt_super_secret"))
    monkeypatch.setattr(MiFitnessCloudAdapter, "connect", fake_connect)
    monkeypatch.setattr(MiFitnessCloudAdapter, "_request", fake_request)

    cli_module.main(["doctor", "--diagnose", "sleep", "--start-date", "2026-12-20", "--end-date", "2026-12-20", "--json"])
    raw = capsys.readouterr().out
    report = json.loads(raw)

    assert report["cloud"]["checked"] is True
    assert report["cloud"]["upstream_records"] == 1
    assert report["cloud"]["parsed_records"] == 0
    assert report["cloud"]["skipped_records"] == 1
    assert report["cloud"]["reason_counts"]["missing_timestamp"] == 1
    assert report["diagnosis"] == "parse_skipped"
    assert "pt_super_secret" not in raw
    assert "uid_99999" not in raw
    assert "do_not_leak_payload" not in raw
    assert db_path.read_bytes() == before_bytes  # Read-only!


# ------------------------------------------------------------------ 9. Extended Audit Fixes (Non-UTC, zone_offset, Metadata, Analytics, MCP, Security, Migration)


@pytest.mark.asyncio
async def test_non_utc_overseas_region_does_not_drop_early_morning_records(db, monkeypatch):
    """Audit P1-1: region='sg' (UTC+8) queried via UTC must pad window so 06:30+08:00 isn't dropped."""
    morning = _ts("2026-04-01T06:30:00+08:00")  # 2026-03-31T22:30:00Z!
    row = {"sid": "band", "time": morning, "zone_offset": 28800, "zone_name": "Asia/Singapore", "value": '{"spo2": 98}'}

    async def request(_base, _path, payload):
        return {
            "data_list": [row] if payload["start_time"] <= row["time"] <= payload["end_time"] else [],
            "has_more": False,
        }

    adapter = _wired_adapter(monkeypatch, request, region="sg")
    res = await SyncService(adapter, db).sync_data_type("spo2", "2026-04-01", "2026-04-01")
    assert res["status"] == "ok" and res["added"] == 1
    assert db.count("spo2", "u_issue9", "2026-04-01", "2026-04-01") == 1


@pytest.mark.asyncio
async def test_cloud_samples_reject_corrupt_zone_offset_instead_of_silently_skipping(monkeypatch):
    """Audit P1-4: malformed zone_offset raises InvalidRecordError rather than silent continue."""
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    adapter._connected, adapter._client = True, object()

    async def fetch(*_):
        return [{"time": 1775000000, "zone_offset": "UTC+8", "value": {"spo2": 98}}]

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    with pytest.raises(InvalidRecordError, match="invalid_timestamp"):
        _ = [item async for item in adapter.iter_spo2("2026-04-01", "2026-04-01")]


@pytest.mark.asyncio
async def test_body_measurement_populates_metadata_and_short_workout_preserves_duration(monkeypatch):
    """Audit P2-2: BodyMeasurement carries timezone/collected_at/source_record_id; <60s workout doesn't inflate."""
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    adapter._connected, adapter._client = True, object()
    t0 = _ts("2026-04-01T08:00:00+08:00")

    async def fetch_weight(*_):
        return [{"time": t0, "zone_offset": 28800, "zone_name": "Asia/Shanghai", "value": {"weight": 66.5}}]

    async def fetch_workout(*_):
        return [{"time": t0, "zone_offset": 28800, "value": {"start_time": t0, "end_time": t0 + 300, "duration": 45}}]

    monkeypatch.setattr(adapter, "_fetch_key", fetch_weight)
    monkeypatch.setattr(adapter, "_fetch_sport_records_by_time", fetch_workout)

    (weight,) = [w async for w in adapter.iter_body_measurements("2026-04-01", "2026-04-01")]
    assert weight.timezone == "Asia/Shanghai"
    assert weight.collected_at == weight.timestamp
    assert weight.source_record_id == str(t0)

    (workout,) = [w async for w in adapter.iter_workouts("2026-04-01", "2026-04-01")]
    assert workout.duration_minutes == 0  # Explicit 45s duration, not replaced by 5 min wall-clock span.


def test_analytics_future_clamp_and_insights_workout_grace(db, monkeypatch):
    """Audit P1-2 & P1-5: heart_rate_summary excludes future samples; insights preserves workout grace & future suppression."""
    from mi_fitness_mcp.models import HeartRateSample
    from mi_fitness_mcp.services import analytics as analytics_mod
    from mi_fitness_mcp.services import query_service as qs_mod

    monkeypatch.setattr(analytics_mod, "local_today_str", lambda: "2026-04-10")
    monkeypatch.setattr(qs_mod, "local_today_str", lambda: "2026-04-10")
    monkeypatch.setattr("mi_fitness_mcp.storage.local_now", lambda: datetime(2026, 4, 10, 12, 0, tzinfo=CST))

    db.upsert(
        "heart_rate",
        [
            HeartRateSample(
                id="hr_past", provider="mi_fitness", source_type="cloud_session", user_id="u1",
                timestamp=datetime(2026, 4, 10, 9, 0, tzinfo=CST), bpm=70, sample_type="passive",
            ),
            HeartRateSample(
                id="hr_future", provider="mi_fitness", source_type="cloud_session", user_id="u1",
                timestamp=datetime(2026, 4, 11, 9, 0, tzinfo=CST), bpm=120, sample_type="passive",
            ),
        ],
    )
    svc = AnalyticsService(db, "u1")
    hr_summary = svc.get_heart_rate_summary("2026-04-10", "2026-04-11")
    assert [d["date"] for d in hr_summary["days"]] == ["2026-04-10"]
    assert hr_summary["overall"]["max"] == 70

    # Sync workouts across past 30 days through today (2026-04-10); 2026-04-08/09 are in 2-day grace period.
    db.upsert_with_cursor(
        "workouts",
        [
            Workout(
                id="w1", workout_id="w1", provider="mi_fitness", source_type="cloud_session", user_id="u1",
                activity_type="run", start_at="2026-04-01T08:00:00+08:00", end_at="2026-04-01T08:30:00+08:00",
                duration_minutes=30,
            )
        ],
        "u1",
        "2026-04-01T08:00:00+08:00",
        completed=("2026-03-11", "2026-04-10"),
    )
    ins_today = svc.get_personal_insights("2026-04-10", 30, selected=("workout_minutes",))
    assert ins_today["evidence"]["workout_minutes"]["coverage"]["grace_days"] == 2
    assert ins_today["evidence"]["workout_minutes"]["stale"] is False

    ins_future = svc.get_personal_insights("2026-04-12", 30, selected=("workout_minutes",))
    assert ins_future["baseline"]["workout_minutes"]["delta_suppressed"] == "future_days"


def test_decode_cursor_rejects_omitted_scope_and_ttlcache_respects_ignore_env_disable(monkeypatch):
    """Audit P2-3: crafted cursor without 's' cannot bypass scope; get_or_set_async honors ignore_env_disable."""
    import base64

    crafted = base64.urlsafe_b64encode(
        json.dumps({"v": 1, "dt": "heart_rate", "t": "2026-04-01T00:00:00+08:00", "r": 1}).encode()
    ).decode().rstrip("=")
    with pytest.raises(ValueError, match="cursor"):
        decode_cursor(crafted, "heart_rate", expected_scope="expected_scope_hash")

    monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
    cache = TTLCache("cooldown", ignore_env_disable=True)
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return "value"

    import asyncio

    async def run():
        assert await cache.get_or_set_async("k", load, 60) == "value"
        assert await cache.get_or_set_async("k", load, 60) == "value"
        assert calls == 1

    asyncio.run(run())


@pytest.mark.asyncio
async def test_mcp_connection_status_and_profile_separate_local_snapshot_from_cloud(db, monkeypatch):
    """Audit P1-2: get_connection_status exposes local readability & UTC last_sync_at; get_profile works locally."""
    db.upsert_with_cursor(
        "sleep",
        [
            SleepSession(
                id="s1", sleep_id="s1", provider="mi_fitness", source_type="cloud_session", user_id="u_local",
                start_at=datetime(2026, 4, 1, 23, 0, tzinfo=CST),
                end_at=datetime(2026, 4, 2, 7, 0, tzinfo=CST),
                duration_minutes=480, time_asleep_minutes=480, time_awake_minutes=0,
            )
        ],
        "u_local",
        "2026-04-01T23:00:00+08:00",
        completed=("2026-04-02", "2026-04-02"),
    )
    cfg = config_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai")
    qs = AnalyticsService(db, "u_local")
    monkeypatch.setattr(server, "demo_mode", False)
    monkeypatch.setattr(server, "config", cfg)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "query_service", qs)
    monkeypatch.setattr(server, "adapter", None)
    monkeypatch.setattr(server, "sync_service", None)
    monkeypatch.setattr(server, "_lazy_credentials", None)
    monkeypatch.setattr(server, "sync_active", False)

    status = await server._handle_get_connection_status({})
    assert status["status"] == "ok"
    assert status["connected"] is False
    assert status["local_db_readable"] is True
    assert status["local_synced_types"] == ["sleep"]
    assert status["local_data_through"] == "2026-04-02"
    assert status["last_sync_at"].endswith("+00:00")

    profile = await server._handle_get_profile({})
    assert profile["status"] == "ok"
    assert profile["source"] == "local"
    assert profile["data"]["profile"]["user_id"] == "u_local"


def test_defer_wal_cleanup_prevents_startup_crash_under_active_reader(tmp_path):
    """Audit P1-3: Database(..., defer_wal_cleanup=True) survives active WAL reader without aborting startup."""
    db_path = tmp_path / "wal_busy.db"
    with closing(Database(db_path)) as initial, initial._write_connection() as conn:
        conn.execute("INSERT OR REPLACE INTO secret_cleanup VALUES (1, randomblob(16))")
    # Hold an open WAL read transaction from another connection.
    reader = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM sleep_sessions").fetchone()
        with closing(Database(db_path, defer_wal_cleanup=True)) as reopened:
            assert reopened.count("sleep", "u1", "2026-01-01", "2026-01-01") == 0
    finally:
        reader.close()
