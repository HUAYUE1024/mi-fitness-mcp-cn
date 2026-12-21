"""Sync-service behaviour that used to be wrong: cursor semantics and same-day incremental syncs."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from mi_fitness_mcp.adapters.base import IncompletePageError
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.models import HeartRateSample
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database

TZ = timezone(timedelta(hours=8))


class CloudStub:
    def __init__(self, samples):
        self.samples = samples
        self.calls = []

    def is_connected(self):
        return True

    def get_user_id(self):
        return "u1"

    def get_available_data_types(self):
        return ["heart_rate", "spo2"]

    async def iter_heart_rate(self, start_date, end_date):
        self.calls.append((start_date, end_date))
        for sample in self.samples:
            if start_date <= sample.timestamp.strftime("%Y-%m-%d") <= end_date:
                yield sample


def sample(ts: datetime, bpm: int = 70) -> HeartRateSample:
    return HeartRateSample(
        id=f"hr_{int(ts.timestamp())}", provider="mi_fitness", source_type="cloud_session",
        user_id="u1", timestamp=ts, bpm=bpm, sample_type="passive",
    )


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "s.db")


def activity_upload(measured, uploaded, offset, **payload):
    tz = timezone(timedelta(hours=offset))
    return {
        "sid": "band", "zone_offset": offset * 3600,
        "time": int(datetime.fromisoformat(uploaded).replace(tzinfo=tz).timestamp()),
        "value": {"time": int(datetime.fromisoformat(measured).replace(tzinfo=tz).timestamp()), **payload},
    }


def activity_adapter(monkeypatch, region, steps, calories=()):
    adapter = MiFitnessCloudAdapter(user_id="u1", region=region)
    adapter._connected, adapter._client = True, object()
    adapter._available_types = ["daily_activity"]

    async def request(_base_url, _path, payload):
        records = steps if payload["key"] == "steps" else calories
        return {
            "data_list": [item for item in records if payload["start_time"] <= item["time"] <= payload["end_time"]],
            "has_more": False,
        }

    monkeypatch.setattr(adapter, "_request", request)
    return adapter


@pytest.mark.parametrize(("region", "offset"), [("cn", 8), ("sg", 8), ("us", -8)])
@pytest.mark.parametrize("chunk_days", [1, 2])
async def test_activity_windows_cover_device_day_and_late_uploads(db, monkeypatch, chunk_days, region, offset):
    first, second, third = "2026-04-01", "2026-04-02", "2026-04-03"
    steps = [
        activity_upload(f"{first}T00:10", f"{first}T00:15", offset, steps=3000, distance=1800),
        activity_upload(f"{first}T23:45", f"{second}T18:05", offset, steps=200, distance=120),
        activity_upload(f"{second}T00:10", f"{second}T00:15", offset, steps=1500, distance=900),
    ]
    calories = [
        {**item, "value": {"time": item["value"]["time"], "calories": kcal}}
        for item, kcal in zip(steps, (100, 8, 50), strict=True)
    ]
    calories.append(activity_upload(f"{third}T12:00", f"{third}T12:05", offset, calories=60))
    adapter = activity_adapter(monkeypatch, region, steps, calories)
    service = SyncService(adapter, db, chunk_days=chunk_days)
    expected = [
        {"date": first, "steps": 3200, "distance_m": 1920.0, "active_kcal": 108.0},
        {"date": second, "steps": 1500, "distance_m": 900.0, "active_kcal": 50.0},
    ]

    def stored():
        return db.query("daily_activity", "u1", first, third, columns=("date", "steps", "distance_m", "active_kcal"))

    initial = await service.sync_many(["daily_activity"], first, second)
    assert initial["status"] == "ok" and initial["records_added"] == 2
    assert stored() == expected

    retry = await service.sync_many(["daily_activity"], second, second, force_full=True)
    assert retry["status"] == "ok"
    assert (retry["records_added"], retry["records_updated"], retry["records_skipped"]) == (0, 0, 1)
    assert stored() == expected


@pytest.mark.parametrize("legacy_cursor", [False, True])
async def test_incremental_activity_revisits_unfinished_days_without_reusing_raw_cache(db, monkeypatch, legacy_cursor):
    first, second = "2026-04-01", "2026-04-02"
    steps = [
        activity_upload(f"{first}T12:00", f"{first}T12:05", 8, steps=3000),
        activity_upload(f"{first}T23:45", f"{second}T00:05", 8, steps=200),
    ]
    service = SyncService(activity_adapter(monkeypatch, "cn", steps), db)

    def total():
        return db.query("daily_activity", "u1", first, first, columns=("steps",))[0]["steps"]

    assert (await service.sync_data_type("daily_activity", first, first))["status"] == "ok"
    assert total() == 3200
    assert db.get_sync_state("u1", "daily_activity")["last_record_timestamp"] == first
    if legacy_cursor:
        db.update_sync_state("u1", "daily_activity", f"{second}T00:05:00+08:00")
    steps.extend([
        activity_upload(f"{first}T23:20", f"{second}T18:00", 8, steps=300),
        activity_upload(f"{second}T12:00", f"{second}T12:05", 8, steps=1500),
    ])

    assert (await service.sync_data_type("daily_activity", end_date=second))["status"] == "ok"
    assert total() == 3500
    steps.append(activity_upload(f"{first}T23:20", f"{second}T19:00", 8, steps=100))
    repeated = await service.sync_data_type("daily_activity", end_date=second)
    assert repeated["start_date"] == "2026-03-30" and repeated["status"] == "ok"
    assert total() == 3600


async def test_sync_rolls_back_records_if_cursor_write_fails(db):
    stamp = datetime(2025, 4, 2, 9, tzinfo=TZ)
    service = SyncService(CloudStub([sample(stamp)]), db)
    with db._get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_cursor BEFORE INSERT ON sync_cursor "
            "BEGIN SELECT RAISE(ABORT, 'cursor fail'); END"
        )
    original_version = db.cache_token()
    day = stamp.date().isoformat()

    failed = await service.sync_data_type("heart_rate", day, day)
    assert failed["status"] == "error" and failed["added"] == 0
    assert failed["error_code"] == "IntegrityError" and failed["chunks"][0]["error"] == "cursor fail"
    assert db.count("heart_rate", "u1", day, day) == 0
    assert db.get_sync_state("u1", "heart_rate") is None
    assert db.cache_token() == original_version

    with db._get_connection() as conn:
        conn.execute("DROP TRIGGER reject_cursor")
    write_seq = db.cache_token()[0]
    retried = await service.sync_data_type("heart_rate", day, day)
    assert retried["status"] == "ok" and retried["added"] == 1
    assert db.count("heart_rate", "u1", day, day) == 1
    assert db.get_sync_state("u1", "heart_rate")["last_record_timestamp"] == stamp.isoformat()
    assert db.cache_token()[0] == write_seq + 1


@pytest.mark.parametrize(("kind", "field"), [("spo2", "data_list"), ("workouts", "sport_records")])
@pytest.mark.parametrize("failure", ["no_cursor", "cycle", "missing_records", "missing_marker"])
async def test_incomplete_page_does_not_publish_a_chunk_and_retry_deduplicates(db, monkeypatch, kind, field, failure):
    first, second = "2026-04-06", "2026-04-07"
    adapter = MiFitnessCloudAdapter(user_id="u1", region="cn")
    adapter._connected, adapter._client = True, object()
    adapter._available_types = [kind]
    repaired = False

    def sample_at(day, hour):
        stamp = int(datetime.fromisoformat(f"{day}T{hour}:00:00+08:00").timestamp())
        value = {"spo2": 97} if kind == "spo2" else {"start_time": stamp, "duration": 1200}
        return {"time": stamp, "zone_offset": 28_800, "sid": "fixture", "value": value}

    async def request(_base, path, payload):
        expected = "get_fitness_data_by_time" if kind == "spo2" else "get_sport_records_by_time"
        assert path.endswith(expected)
        day = datetime.fromtimestamp(payload["start_time"], TZ).date().isoformat()
        assert day in (first, second)
        if day == first:
            if not payload.get("next_key"):
                return {field: [sample_at(first, "10")], "has_more": True, "next_key": "first-page"}
            assert payload["next_key"] == "first-page"
            return {field: [sample_at(first, "11")], "has_more": False}
        if not payload.get("next_key"):
            page = {field: [sample_at(second, "10")], "has_more": True}
            if repaired or failure != "no_cursor":
                page["next_key"] = "second-page"
            return page
        assert payload["next_key"] == "second-page"
        if repaired:
            return {field: [], "has_more": False}  # Explicit empty terminal page.
        defects = {
            "cycle": {field: [], "has_more": True, "next_key": "second-page"},
            "missing_records": {"renamed_records": [], "has_more": False},
            "missing_marker": {field: []},
        }
        return defects[failure]

    monkeypatch.setattr(adapter, "_request", request)
    service = SyncService(adapter, db, chunk_days=1)
    failed = await service.sync_many([kind], first, second)
    assert failed["status"] == "partial" and failed["records_added"] == 2
    chunks = failed["results"][0]["chunks"]
    assert [c["status"] for c in chunks] == ["ok", "incomplete"]
    assert chunks[1]["error_code"] == "incomplete_page"
    assert db.count(kind, "u1", first, second) == 2
    cursor = db.get_sync_state("u1", kind)["last_record_timestamp"]
    assert cursor == f"{first}T11:00:00+08:00"
    isolated = await service.sync_many([kind], second, second)
    assert isolated["status"] == "incomplete" and isolated["records_added"] == 0
    assert db.count(kind, "u1", second, second) == 0
    assert db.get_sync_state("u1", kind)["last_record_timestamp"] == cursor

    repaired = True
    result = await service.sync_many([kind], first, second, force_full=True)
    assert result["status"] == "ok"
    assert (result["records_added"], result["records_updated"], result["records_skipped"]) == (1, 0, 2)
    assert db.count(kind, "u1", first, second) == 3
    assert db.get_sync_state("u1", kind)["last_record_timestamp"] == f"{second}T10:00:00+08:00"


@pytest.mark.parametrize(("kind", "field"), [("spo2", "data_list"), ("workouts", "sport_records")])
async def test_explicit_empty_page_is_success_without_inventing_records(db, monkeypatch, kind, field):
    adapter = MiFitnessCloudAdapter(user_id="u1", region="cn")
    adapter._connected, adapter._client = True, object()
    adapter._available_types = [kind]

    async def empty(*_):
        return {field: [], "has_more": False}

    monkeypatch.setattr(adapter, "_request", empty)
    day = "2026-04-06"
    result = await SyncService(adapter, db).sync_many([kind], day, day)
    assert result["status"] == "ok" and result["records_added"] == 0
    assert result["results"][0]["chunks"][0]["status"] == "ok"
    assert db.count(kind, "u1", day, day) == 0
    state = db.get_sync_state("u1", kind)
    assert state["completed_through"] == day and state["last_record_timestamp"] is None


@pytest.mark.parametrize("values", [[], [None, "", "null", {}, "{}", {"steps": None, "distance": -1}]])
async def test_absent_activity_values_are_success_without_inventing_records(db, monkeypatch, values):
    day = "2026-04-06"
    records = [
        {**activity_upload(f"{day}T12:00", f"{day}T12:00", 8), "value": value} for value in values
    ]
    service = SyncService(activity_adapter(monkeypatch, "cn", records), db)
    result = await service.sync_data_type("daily_activity", day, day)
    assert result["status"] == "ok" and result["added"] == 0
    assert db.count("daily_activity", "u1", day, day) == 0
    assert db.get_sync_state("u1", "daily_activity")["completed_through"] == day


async def test_corrupt_steps_block_whole_chunk_but_keep_previous_chunk_and_independent_type(db, monkeypatch, caplog):
    first, second, good_day, bad_day, calorie_only, end = (
        "2026-04-06", "2026-04-13", "2026-04-16", "2026-04-17", "2026-04-18", "2026-04-19",
    )
    secret = "synthetic-private-marker"
    adapter = MiFitnessCloudAdapter(user_id="u1", region="cn")
    adapter._connected, adapter._client = True, object()
    adapter._available_types = ["daily_activity", "stress"]
    repaired = False

    def row(day, **payload):
        return activity_upload(f"{day}T12:00", f"{day}T12:00", 8, **payload)

    async def request(_base, _path, payload):
        bad = row(bad_day, steps=2400)
        if not repaired:
            bad["value"] = f'{{"{secret}":'
        records = {
            "steps": [row(first, steps=0), row(good_day, steps=6000), bad],
            "calories": [row(bad_day, calories=45), row(calorie_only, calories=60)],
            "stress": [row(bad_day, stress=0)],
        }[payload["key"]]
        return {"data_list": [r for r in records if payload["start_time"] <= r["time"] <= payload["end_time"]],
                "has_more": False}

    monkeypatch.setattr(adapter, "_request", request)
    service = SyncService(adapter, db)

    def activity_rows():
        return db.query("daily_activity", "u1", first, end, columns=("date", "steps", "steps_recorded"))

    result = await service.sync_many(["daily_activity", "stress"], first, end)
    activity, stress = result["results"]
    assert result["status"] == activity["status"] == "partial"
    assert [c["status"] for c in activity["chunks"]] == ["ok", "incomplete"]
    assert activity["chunks"][1] == {
        "start_date": second, "end_date": end, "status": "incomplete", "error_code": "invalid_record",
        "error": f"daily_activity {second}..{end}: invalid_json (field=value, expected=JSON object, got=str)",
    }
    assert stress["status"] == "ok" and db.count("stress", "u1", first, end) == 1
    assert db.get_sync_state("u1", "stress")["last_record_timestamp"] == f"{bad_day}T12:00:00+08:00"
    assert activity_rows() == [{"date": first, "steps": 0, "steps_recorded": 1}]
    checkpoint = db.get_sync_state("u1", "daily_activity")
    assert checkpoint["last_record_timestamp"] == first
    isolated = await service.sync_data_type("daily_activity", second, end)
    assert isolated["status"] == "incomplete" and isolated["added"] == 0
    assert db.count("daily_activity", "u1", second, end) == 0
    assert db.get_sync_state("u1", "daily_activity") == checkpoint
    assert secret not in str(result) + str(isolated) + caplog.text

    repaired = True
    retry = await service.sync_data_type("daily_activity", first, end, force_full=True)
    assert (retry["status"], retry["added"], retry["updated"], retry["skipped"]) == ("ok", 3, 0, 1)
    assert activity_rows() == [
        {"date": first, "steps": 0, "steps_recorded": 1},
        {"date": good_day, "steps": 6000, "steps_recorded": 1},
        {"date": bad_day, "steps": 2400, "steps_recorded": 1},
        {"date": calorie_only, "steps": 0, "steps_recorded": 0},
    ]
    assert db.get_sync_state("u1", "daily_activity")["last_record_timestamp"] == calorie_only
    again = await service.sync_data_type("daily_activity", second, end, force_full=True)
    assert (again["status"], again["added"], again["updated"], again["skipped"]) == ("ok", 0, 0, 3)
    assert db.count("daily_activity", "u1", first, end) == 4
    assert db.get_sync_state("u1", "daily_activity")["last_record_timestamp"] == calorie_only


@pytest.mark.parametrize(("kind", "key", "value", "category"), [
    ("daily_activity", "steps", {"steps": []}, "invalid_field_type"),
    ("daily_activity", "calories", {"calories": "not-a-number"}, "invalid_field_type"),
    ("heart_rate", "heart_rate", '[1, 2]', "invalid_value_type"),
    ("heart_rate", "resting_heart_rate", '{"bpm":', "invalid_json"),
    ("sleep", "sleep", '{"bedtime":', "invalid_json"),
    ("workouts", None, 0, "invalid_value_type"),
    ("body_measurements", "weight", {"weight": True}, "invalid_field_type"),
    ("spo2", "spo2", {"spo2": []}, "invalid_field_type"),
    ("stress", "stress", '{"stress":', "invalid_json"),
    ("abnormal_heart_beat", "abnormal_heart_beat", '{"event":', "invalid_json"),
])
async def test_record_corruption_is_not_a_successful_empty_result(db, monkeypatch, kind, key, value, category):
    day = "2026-04-06"
    adapter = MiFitnessCloudAdapter(user_id="u1", region="cn")
    adapter._connected, adapter._client = True, object()
    adapter._available_types = [kind]
    row = {**activity_upload(f"{day}T12:00", f"{day}T12:00", 8), "value": value}

    async def request(_base, _path, payload):
        field = "sport_records" if "key" not in payload else "data_list"
        return {field: [row] if payload.get("key") == key else [], "has_more": False}

    monkeypatch.setattr(adapter, "_request", request)
    result = await SyncService(adapter, db).sync_data_type(kind, day, day)
    assert (result["status"], result["added"], result["error_code"]) == ("incomplete", 0, "invalid_record")
    assert result["error"].startswith(f"{kind} {day}..{day}: {category} (field=")
    assert db.count(kind, "u1", day, day) == 0
    assert db.get_sync_state("u1", kind) is None


@pytest.mark.parametrize(("kind", "key", "field", "value", "got"), [
    ("daily_activity", "steps", "steps", "synthetic-secret-marker", "str"),
    ("sleep", "sleep", "is_nap", 2, "int"),
])
async def test_invalid_record_has_safe_field_diagnostic_once(db, monkeypatch, caplog, kind, key, field, value, got):
    day = "2026-04-15"
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    adapter._connected, adapter._client = True, object()
    row = activity_upload(f"{day}T12:00", f"{day}T12:00", 8, **{field: value})
    if key == "sleep":
        row["value"]["bedtime"] = row["time"] - 3600

    async def request(_base, _path, body):
        return {"data_list": [row] if body["key"] == key else [], "has_more": False}

    monkeypatch.setattr(adapter, "_request", request)
    result = await SyncService(adapter, db).sync_data_type(kind, day, day)
    assert result["status"] == "incomplete" and result["error_code"] == "invalid_record"
    assert f"field={field}, expected=" in result["error"] and f"got={got}" in result["error"]
    assert [r.message for r in caplog.records if r.levelname == "WARNING"] == [result["error"]]
    assert "synthetic-secret-marker" not in str(result) + caplog.text
    assert db.count(kind, "fixture", day, day) == 0 and db.get_sync_state("fixture", kind) is None


async def test_resume_from_third_of_seven_days_processes_the_unattempted_tail(db, monkeypatch):
    base = datetime(2026, 4, 6, 12, tzinfo=TZ)
    stamps = [base + timedelta(days=i) for i in range(7)]
    days = [ts.date().isoformat() for ts in stamps]
    adapter = CloudStub([sample(ts) for ts in stamps])
    pull = adapter.iter_heart_rate
    broken = True

    async def fetch(start, end):
        if broken and start == days[2]:
            raise IncompletePageError("fixture incomplete")
        async for row in pull(start, end):
            yield row

    monkeypatch.setattr(adapter, "iter_heart_rate", fetch)
    service = SyncService(adapter, db, chunk_days=1)
    job = await service.sync_many(["heart_rate"], days[0], days[-1])
    result = job["results"][0]
    assert job["status"] == result["status"] == "partial"
    assert result["chunks"][-1]["status"] == "incomplete"
    assert result["unprocessed_range"] == {"start_date": days[3], "end_date": days[-1]}
    assert db.count("heart_rate", "u1", days[0], days[-1]) == 2
    assert db.get_sync_state("u1", "heart_rate")["last_record_timestamp"] == stamps[1].isoformat()
    broken = False
    resumed = await service.sync_data_type("heart_rate", result["chunks"][-1]["start_date"], result["unprocessed_range"]["end_date"])
    assert resumed["status"] == "ok" and resumed["added"] == 5 and "unprocessed_range" not in resumed
    assert [c["start_date"] for c in resumed["chunks"]] == days[2:]
    assert db.count("heart_rate", "u1", days[0], days[-1]) == 7
    assert db.get_sync_state("u1", "heart_rate")["last_record_timestamp"] == stamps[-1].isoformat()


async def test_sync_many_rejects_empty_selection_before_connection(db, monkeypatch):
    service = SyncService(CloudStub([]), db)

    def unexpected(*_):
        pytest.fail("empty selection attempted adapter discovery or connection")

    monkeypatch.setattr(service.adapter, "get_available_data_types", unexpected)
    monkeypatch.setattr(service, "_require_connection", unexpected)
    with pytest.raises(ValueError, match="data_types must not be empty"):
        await service.sync_many([])
    assert not service.sync_in_progress


@pytest.mark.asyncio
async def test_incremental_sync_after_same_day_record_does_not_crash(db):
    """回归：游标落在今天时，旧实现 start=游标时刻 > end=今天 00:00，抛 start_date > end_date。"""
    from mi_fitness_mcp.reporting import local_now

    today = local_now().date()
    now = datetime(today.year, today.month, today.day, 13, 45, tzinfo=TZ)
    stub = CloudStub([sample(now)])
    service = SyncService(stub, db)

    first = await service.sync_data_type("heart_rate")
    assert first["status"] == "ok" and first["added"] == 1

    later = sample(now + timedelta(minutes=30))
    stub.samples.append(later)
    second = await service.sync_data_type("heart_rate")
    assert second["status"] == "ok"
    assert second["added"] == 1 and second["skipped"] == 1  # 当天被重拉，旧样本只跳过不重复


@pytest.mark.asyncio
async def test_incremental_sync_rechecks_three_days_before_cursor(db):
    from mi_fitness_mcp.reporting import local_now

    today = local_now().date()
    now = datetime(today.year, today.month, today.day, 12, 0, tzinfo=TZ)
    day = now - timedelta(days=3)
    stub = CloudStub([sample(day)])
    service = SyncService(stub, db, default_lookback_days=30, chunk_days=30)
    await service.sync_data_type("heart_rate", start_date=(now - timedelta(days=10)).strftime("%Y-%m-%d"))
    stub.calls.clear()
    await service.sync_data_type("heart_rate")
    assert stub.calls[0][0] == (today - timedelta(days=3)).isoformat()
    assert db.get_sync_state("u1", "heart_rate")["last_record_timestamp"] == day.isoformat()


@pytest.mark.asyncio
async def test_failed_chunk_does_not_advance_cursor_past_unsaved_data(db):
    class Flaky(CloudStub):
        async def iter_heart_rate(self, start_date, end_date):
            if start_date >= "2025-04-08":
                raise RuntimeError("cloud down")
            async for s in super().iter_heart_rate(start_date, end_date):
                yield s

    ok = sample(datetime(2025, 4, 2, 9, tzinfo=TZ))
    service = SyncService(Flaky([ok]), db, chunk_days=7)
    result = await service.sync_data_type("heart_rate", "2025-04-01", "2025-04-14")
    assert result["status"] == "partial"
    cursor = db.get_sync_state("u1", "heart_rate")["last_record_timestamp"]
    assert cursor.startswith("2025-04-02")


@pytest.mark.asyncio
async def test_sync_many_isolates_failures_and_validates_types(db):
    class Mixed(CloudStub):
        async def iter_spo2(self, start_date, end_date):
            raise RuntimeError("spo2 endpoint broke")
            yield

    service = SyncService(Mixed([]), db)
    result = await service.sync_many(["heart_rate", "spo2"], "2025-04-01", "2025-04-01")
    assert result["status"] == "partial"
    assert result["data_types_synced"] == ["heart_rate"]
    assert any(d["data_type"] == "spo2" and d["status"] != "ok" for d in result["results"])
    with pytest.raises(ValueError, match="Unsupported"):
        await service.sync_many(["steps"], "2025-04-01", "2025-04-01")


async def test_sync_timeout_preserves_previously_committed_chunk(db):
    class Slow(CloudStub):
        async def iter_heart_rate(self, start_date, end_date):
            if start_date == "2025-04-08":
                await asyncio.Future()
            async for record in super().iter_heart_rate(start_date, end_date):
                yield record

    stub = Slow([sample(datetime(2025, 4, 2, 9, tzinfo=TZ))])
    progress = []
    result = await SyncService(stub, db).sync_many(
        ["heart_rate"], "2025-04-01", "2025-04-14", timeout_seconds=0.2, on_progress=progress.append,
    )
    (item,) = result["results"]
    assert result["status"] == item["status"] == "partial"
    assert result["records_added"] == item["added"] == 1
    assert [c["status"] for c in item["chunks"]] == ["ok", "error"]
    assert item["chunks"][1] == {
        "start_date": "2025-04-08", "end_date": "2025-04-14", "status": "error",
        "error_code": "timeout", "error": "Data type synchronization timed out",
    }
    assert progress[-1] == {"data_type": "heart_rate", **item["chunks"][1]}
    assert item["duration_seconds"] >= 0
    assert db.get_sync_state("u1", "heart_rate")["last_record_timestamp"].startswith("2025-04-02")


async def test_sync_many_rechecks_types_and_deduplicates_at_max_date(db):
    class NotReady(CloudStub):
        ready = False

        def is_connected(self):
            return self.ready

        async def wait_for_connection(self):
            self.ready = True
            return True

        def get_available_data_types(self):
            return ["heart_rate"] if self.ready else []

    stub = NotReady([])
    result = await SyncService(stub, db).sync_many(
        ["heart_rate", "heart_rate"], "9999-12-30", "9999-12-31",
    )
    assert result["status"] == "ok" and result["data_types_synced"] == ["heart_rate"]
    assert stub.calls == [("9999-12-30", "9999-12-31")]


async def test_sync_timeout_counts_a_chunk_already_being_committed(db, monkeypatch):
    import time

    start = datetime(2025, 4, 2, 9, tzinfo=TZ)
    stub = CloudStub([sample(start + timedelta(seconds=i)) for i in range(50)])
    service = SyncService(stub, db)
    persist = service._persist_chunk

    def slow_commit(*args):
        time.sleep(0.23)
        return persist(*args)

    monkeypatch.setattr(service, "_persist_chunk", slow_commit)
    result = await service.sync_many(["heart_rate"], "2025-04-01", "2025-04-14", timeout_seconds=0.2)
    (item,) = result["results"]
    assert result["status"] == item["status"] == "partial"
    assert result["records_added"] == item["added"] == 50
    assert [chunk["status"] for chunk in item["chunks"]] == ["ok", "error"]
    assert item["chunks"][1]["error_code"] == "timeout"
    assert stub.calls == [("2025-04-01", "2025-04-07")]


async def test_sync_many_reports_no_types_instead_of_success(db, monkeypatch):
    stub = CloudStub([])
    monkeypatch.setattr(stub, "get_available_data_types", list)
    with pytest.raises(ValueError, match="No data types available"):
        await SyncService(stub, db).sync_many()


async def test_gap_repair_skips_present_days_and_never_moves_cursor(db):
    class Flaky(CloudStub):
        fail = True

        async def iter_heart_rate(self, start_date, end_date):
            if start_date == "2025-04-04" and self.fail:
                self.fail = False
                raise IncompletePageError("incomplete")
            async for row in super().iter_heart_rate(start_date, end_date):
                yield row

    rows = [sample(datetime(2025, 4, i, 9, tzinfo=TZ)) for i in range(1, 6)]
    db.upsert_with_cursor("heart_rate", [rows[0], rows[2]], "u1", rows[0].timestamp)
    cursor = db.get_sync_state("u1", "heart_rate")
    stub = Flaky(rows)
    service = SyncService(stub, db)
    args = (["heart_rate"], "2025-04-01", "2025-04-05")
    failed = await service.sync_many(*args, gaps_only=True)
    assert failed["status"] == "partial" and failed["results"][0]["chunks"][-1]["status"] == "incomplete"
    assert db.count("heart_rate", "u1", *args[1:]) == 3
    retry = await service.sync_many(*args, gaps_only=True)
    assert retry["status"] == "ok" and retry["records_added"] == 2
    assert db.count("heart_rate", "u1", *args[1:]) == 5
    done = await service.sync_many(*args, gaps_only=True)
    assert done["status"] == "ok" and done["results"][0]["chunks"] == []
    assert stub.calls == [("2025-04-02", "2025-04-02"), ("2025-04-04", "2025-04-05")]
    assert db.get_sync_state("u1", "heart_rate") == cursor



async def test_empty_month_resumes_from_boundary_without_faking_samples(db):
    cloud = CloudStub([])
    service = SyncService(cloud, db)
    first, last = "2026-01-01", "2026-01-30"
    await service.sync_many(["heart_rate"], first, last)
    assert len(db.synced_days("u1", "heart_rate", first, last)) == 30
    assert not db.synced_days("u2", "heart_rate", first, last)
    assert not db.synced_days("u1", "workouts", first, last)
    cloud.calls.clear()
    await service.sync_many(["heart_rate"], end_date=last)
    assert cloud.calls == [("2026-01-27", last)]
    with db._get_connection() as conn:
        assert conn.execute("SELECT last_record_timestamp FROM sync_cursor").fetchone()[0] is None
    assert db.get_sync_state("u1", "heart_rate")["last_record_timestamp"] is None



def test_upgrade_v7_does_not_infer_coverage_from_last_record(db):
    when = datetime(2026, 1, 1, tzinfo=TZ)
    db.upsert_with_cursor("heart_rate", [sample(when)], "u1", when)
    with db._get_connection() as conn:
        conn.execute("DROP TABLE sync_days")
        conn.execute("PRAGMA user_version=7")
        conn.commit()
    db.close()
    migrated = Database(db.db_path)
    try:
        state = migrated.get_sync_state("u1", "heart_rate")
        assert state["last_record_timestamp"] == when.isoformat()
        assert state["completed_through"] is None
        assert migrated.count("heart_rate", "u1", "2026-01-01", "2026-01-01") == 1
    finally:
        migrated.close()


async def test_late_workout_and_grace_period(db, monkeypatch):
    from datetime import date

    from mi_fitness_mcp import storage
    from mi_fitness_mcp.models import Workout
    from mi_fitness_mcp.services.analytics import AnalyticsService

    day = "2025-01-01"
    current = date.fromisoformat(day)

    class Late(CloudStub):
        async def iter_workouts(self, start, end):
            if self.samples and start <= day <= end:
                yield self.samples[0]

    monkeypatch.setattr(storage, "local_now", lambda: datetime.combine(current, datetime.min.time()))
    cloud = Late([])
    svc = SyncService(cloud, db)
    query = AnalyticsService(db, "u1")

    def count(d):
        return query.get_period_report(d, d, metrics=["workouts"])["metrics"]["workout_count"]

    await svc.sync_data_type("workouts", day, day)
    assert count(day) is None
    current = date(2025, 1, 3)
    await svc.sync_data_type("workouts", end_date=current.isoformat())
    assert count(day) is None and count("2025-01-02") is None
    cloud.samples.append(Workout(id="late", workout_id="late", user_id="u1", provider="mi_fitness",
                                 source_type="cloud_session", activity_type="run", duration_minutes=60,
                                 start_at=day + "T09:00:00", end_at=day + "T10:00:00"))
    assert (await svc.sync_data_type("workouts", end_date=current.isoformat()))["added"] == 1
    assert count(day) == 1
    current = date(2025, 1, 5)
    assert count("2025-01-02") is None
    await svc.sync_data_type("workouts", end_date=current.isoformat())
    assert count("2025-01-02") == 0 and count("2025-01-03") is None
