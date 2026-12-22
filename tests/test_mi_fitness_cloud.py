import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.adapters.mi_fitness_cloud import (
    MiFitnessCloudAdapter,
    _is_authentication_error,
)


async def _collect(async_iterable):
    items = []
    async for item in async_iterable:
        items.append(item)
    return items


@pytest.mark.parametrize(("duration", "segments", "total", "sleep", "reason"), [
    (115, [(0, 70, 2), (70, 120, 5)], 120, 70, "stages"),
    (35, [], 120, 110, "span_missing_stages"),
    (0, [], 120, 110, "span_missing_stages"),
    ("", [], 120, 110, "span_missing_stages"),
    (115, [(0, 80, 2), (75, 120, 5)], 120, 110, "span_inconsistent_stages"),
])
async def test_sleep_duration_uses_complete_stages_or_span(monkeypatch, caplog, duration, segments, total, sleep, reason):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    adapter._connected, adapter._client = True, object()
    base = 1775000000

    async def fetch(*_):
        return [{"time": base + 7200, "value": {
            "bedtime": base, "wake_up_time": base + 7200, "awake_duration": 10, "duration": duration,
            "items": [{"start_time": base + a * 60, "end_time": base + b * 60, "state": state}
                      for a, b, state in reversed(segments)],
        }}]

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    with caplog.at_level("DEBUG"):
        (row,) = await _collect(adapter.iter_sleep_sessions("2026-04-01", "2026-04-02"))
    assert (row.duration_minutes, row.time_asleep_minutes, row.time_awake_minutes) == (total, sleep, total - sleep)
    if reason != "stages":
        assert not row.stages
    assert f"method={reason}" in caplog.text
    assert str(base) not in caplog.text


def test_optional_number_helpers():
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    assert adapter._optional_float(0) is None
    assert adapter._optional_float("1.5") == 1.5
    assert adapter._optional_int(0) is None
    assert adapter._optional_int("7") == 7


@pytest.mark.parametrize("value", ["inf", "-inf", "nan", -0.5])
def test_optional_numbers_keep_device_sentinels_missing(value):
    adapter = MiFitnessCloudAdapter()
    assert adapter._optional_float(value) is None
    assert adapter._optional_int(value) is None
    assert adapter._parse_non_negative_float(value) is None
    assert adapter._parse_non_negative_int(value) is None


@pytest.mark.parametrize("value", [True, False, [], {}, "synthetic-invalid"])
def test_wrong_numeric_field_types_are_not_missing(value):
    with pytest.raises(InvalidRecordError, match="^invalid_field_type$"):
        MiFitnessCloudAdapter()._optional_int(value)


async def test_close_during_connect_cannot_reopen_retired_adapter(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture", pass_token="fixture")
    started, finish = asyncio.Event(), asyncio.Event()
    closed = []

    async def login(*_):
        started.set()
        await finish.wait()

    async def aclose():
        assert adapter._client is None
        closed.append(True)

    monkeypatch.setattr(adapter, "_login_with_token", login)
    monkeypatch.setattr(adapter, "_build_client", lambda: SimpleNamespace(aclose=aclose))
    connecting = asyncio.create_task(adapter.connect())
    await asyncio.wait_for(started.wait(), 3)
    closing = asyncio.create_task(adapter.close())
    await asyncio.sleep(0)
    next_connect = asyncio.create_task(adapter.connect())
    finish.set()
    await asyncio.wait_for(closing, 3)
    assert not await asyncio.wait_for(connecting, 3)
    assert not await asyncio.wait_for(next_connect, 3)
    assert closed == [True] and not adapter.is_connected()


def test_parse_value_dict_and_json():
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    assert adapter._parse_value({"value": {"steps": 1}}) == {"steps": 1}
    assert adapter._parse_value({"value": '{"steps": 2}'}) == {"steps": 2}


@pytest.mark.parametrize(("value", "category"), [
    ('{"synthetic-private":', "invalid_json"), (" ", "invalid_json"),
    (0, "invalid_value_type"), ([], "invalid_value_type"),
    ('"synthetic-private"', "invalid_value_type"), ("[]", "invalid_value_type"),
])
def test_nonempty_bad_values_have_only_a_fixed_error_category(value, category):
    with pytest.raises(InvalidRecordError, match=f"^{category}$"):
        MiFitnessCloudAdapter._parse_value({"value": value})


def test_record_datetime_uses_zone_offset():
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    dt = adapter._record_datetime({"time": 0, "zone_offset": 10800})
    assert dt.isoformat().startswith("1970-01-01T03:00:00")


@pytest.mark.asyncio
async def test_iter_daily_activity_aggregates_steps_and_calories(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "steps":
            return [
                {
                    "time": 1743467400,
                    "zone_offset": 0,
                    "value": '{"steps": 10, "distance": 8, "calories": 1}',
                },
                {
                    "time": 1743467460,
                    "zone_offset": 0,
                    "value": '{"steps": 20, "distance": 16, "calories": 2}',
                },
            ]
        if key == "calories":
            return [
                {"time": 1743467400, "zone_offset": 0, "value": '{"calories": 5}'},
                {"time": 1743467460, "zone_offset": 0, "value": '{"calories": 7}'},
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    items = await _collect(adapter.iter_daily_activity("2025-04-01", "2025-04-01"))

    assert len(items) == 1
    assert items[0].steps == 30
    assert items[0].distance_m == 24
    assert items[0].active_kcal == 12


async def test_activity_uses_measurement_bucket_at_midnight_and_ignores_sentinels(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    adapter._connected, adapter._client = True, object()
    measured = int(datetime.fromisoformat("2026-04-01T23:45:00+08:00").timestamp())
    collected = int(datetime.fromisoformat("2026-04-02T00:05:00+08:00").timestamp())

    def row(sid, time, **payload):
        return {"sid": sid, "time": time, "zone_offset": 28800, "value": {"time": measured, **payload}}

    async def fetch(key, *_):
        if key == "steps":
            return [
                row("band", collected, steps="10.0", distance="8.1", calories=-1),
                row("band", collected, steps=-1, distance=-1, calories=-1),
                row("phone", measured, steps=9, distance=9, calories=2),
            ]
        return [row("band", collected, calories=12), row("phone", measured, calories=10)]

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    (item,) = await _collect(adapter.iter_daily_activity("2026-04-01", "2026-04-02"))
    assert (item.date, item.steps, item.distance_m, item.active_kcal) == ("2026-04-01", 10, 8.1, 12)
    assert item.collected_at.isoformat() == "2026-04-02T00:05:00+08:00"


@pytest.mark.parametrize(("day", "fetch_start", "fetch_end"), [
    ("0001-01-01", "0001-01-01", "0001-01-03"),
    ("2026-04-01", "2026-03-31", "2026-04-03"),
    ("9999-12-31", "9999-12-30", "9999-12-31"),
])
async def test_daily_activity_pads_both_upload_boundaries_without_overflow(monkeypatch, day, fetch_start, fetch_end):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    adapter._connected, adapter._client = True, object()
    windows = {}

    async def fetch(key, start_date, end_date):
        windows[key] = (start_date, end_date)
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    assert await _collect(adapter.iter_daily_activity(day, day)) == []
    assert windows == {"steps": (fetch_start, fetch_end), "calories": (fetch_start, fetch_end)}


@pytest.mark.parametrize("name", ["iter_spo2", "iter_stress", "iter_abnormal_heart_beat"])
async def test_cloud_samples_skip_invalid_timestamps(name, monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    adapter._connected, adapter._client = True, object()

    async def fetch(*_):
        return [{"time": stamp, "value": {"spo2": 97, "score": 40}} for stamp in ("", 0, "invalid", "1e50")]

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    assert await _collect(getattr(adapter, name)("2026-04-01", "2026-04-01")) == []


async def test_sleep_and_workouts_parse_primary_and_fallback_fields_separately(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    adapter._connected, adapter._client = True, object()
    base = 1775000000

    async def sleep(*_):
        return [{"time": base + 7200, "value": {
            "bedtime": -1, "device_bedtime": base, "wake_up_time": -1,
            "device_wake_up_time": base + 7200, "score": -1, "sleep_score": "88",
        }}]

    async def workouts(*_):
        return [{"time": base, "value": {
            "start_time": -1, "end_time": base + 600, "duration": -1,
            "calories": -1, "total_cal": "42.5", "steps": -1, "total_steps": "123",
        }}]

    monkeypatch.setattr(adapter, "_fetch_key", sleep)
    monkeypatch.setattr(adapter, "_fetch_sport_records_by_time", workouts)
    (sleep_item,) = await _collect(adapter.iter_sleep_sessions("2026-04-01", "2026-04-02"))
    (workout,) = await _collect(adapter.iter_workouts("2026-04-01", "2026-04-02"))
    assert (sleep_item.sleep_score, sleep_item.duration_minutes) == (88, 120)
    assert (workout.calories_kcal, workout.total_steps, workout.duration_minutes) == (42.5, 123, 10)

    async def zeros(*_):
        return [{"time": base, "value": {"duration": 60, "calories": "0", "total_cal": 80,
                                          "steps": 0, "total_steps": 42, "distance": 0}},
                {"time": base + 90, "value": {"duration": 60, "calories": None}},
                {"time": base + 180, "value": {"duration": 60, "total_cal": 0}}]

    monkeypatch.setattr(adapter, "_fetch_sport_records_by_time", zeros)
    first, missing, last = await _collect(adapter.iter_workouts("2026-04-01", "2026-04-02"))
    assert first.calories_kcal == first.total_steps == first.distance_m == last.calories_kcal == 0
    assert missing.calories_kcal is missing.total_steps is missing.distance_m is None


@pytest.mark.asyncio
async def test_fetch_key_rejects_repeated_pagination_cursor(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    adapter._client = object()

    async def fake_request(base_url, api_path, payload):
        return {"data_list": [], "has_more": True, "next_key": "same"}

    monkeypatch.setattr(adapter, "_request", fake_request)
    with pytest.raises(RuntimeError, match="cursor loop"):
        await adapter._fetch_key("steps", "2026-07-06", "2026-07-12")


@pytest.mark.asyncio
async def test_connect_failure_closes_client(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="bad", region="cn")

    async def failed_login(user_id, pass_token):
        raise RuntimeError("invalid credentials")

    monkeypatch.setattr(adapter, "_login_with_token", failed_login)
    assert await adapter.connect() is False
    assert adapter._client is None
    assert adapter.last_error == "RuntimeError"


def test_authentication_error_detection():
    assert _is_authentication_error(401, "denied")
    assert _is_authentication_error(0, "session expired")
    assert _is_authentication_error(-10001, "unknown")
    assert not _is_authentication_error(500, "temporary server failure")


def test_rc4_known_vector_and_runtime_failure_falls_back(monkeypatch):
    from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud

    key = bytes(range(1, 33))
    expected = bytes.fromhex("7fec5bfd9f9b89ce6548309092d7e958")
    assert cloud._rc4_crypt_python(key, bytes(16)) == expected
    assert cloud._rc4_crypt(key, bytes(16)) == expected
    native = cloud._native_arc4()
    if native is not None:
        payload = bytes(range(256)) * 257
        assert native(key, payload) == cloud._rc4_crypt_python(key, payload)
    attempted = []

    def fail(*_):
        attempted.append(1)
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(cloud, "_native_arc4", lambda: fail)
    assert cloud._rc4_crypt(key, bytes(16)) == expected
    assert attempted == [1]


def test_rc4_falls_back_without_optional_package(monkeypatch):
    import builtins

    from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud

    original = builtins.__import__

    def no_native(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ImportError("fixture without optional package")
        return original(name, *args, **kwargs)

    cloud._native_arc4.cache_clear()
    try:
        monkeypatch.setattr(builtins, "__import__", no_native)
        assert cloud._native_arc4() is None
        assert cloud._rc4_crypt(bytes(range(1, 33)), bytes(16)).hex() == "7fec5bfd9f9b89ce6548309092d7e958"
    finally:
        cloud._native_arc4.cache_clear()


async def test_cloud_raw_page_budget_evicts_and_never_caches_oversized_response(monkeypatch):
    from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud

    monkeypatch.setattr(cloud, "_RAW_PAGE_CACHE_BYTES", 2400)
    adapter = cloud.MiFitnessCloudAdapter(user_id="u1")
    requests = []

    async def request(_base, _path, payload):
        k = payload["key"]
        requests.append(k)
        return {"data_list": [{"time": 1, "value": "a" * (4000 if k == "large" else 1500)}], "has_more": False}

    monkeypatch.setattr(adapter, "_request", request)

    async def get(key):
        return await adapter._fetch_key(key, "2024-04-01", "2024-04-02")

    out = await get("a")
    out[0]["value"] = "modified"
    assert (await get("a"))[0]["value"] == "a" * 1500
    assert requests == ["a"]
    await get("b")
    await get("a")
    assert requests == ["a", "b", "a"]
    for _ in range(2):
        assert len((await get("large"))[0]["value"]) == 4000
    assert requests[-2:] == ["large", "large"]
    stats = adapter.cache_stats()
    assert 0 < stats["weight"] <= stats["max_weight"] == 2400
    adapter.clear_cache()
    assert adapter.cache_stats()["weight"] == 0


def test_sleep_stage_codes_match_verified_mapping():
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    assert adapter._sleep_stage_name(2) == "deep"
    assert adapter._sleep_stage_name(3) == "light"
    assert adapter._sleep_stage_name(4) == "rem"
    assert adapter._sleep_stage_name(5) == "awake"
    assert adapter._sleep_stage_name(1) is None
    assert adapter._sleep_stage_name(None) is None
    assert adapter._sleep_stage_name("bad") is None
    assert adapter._sleep_stage_name(6) is None


@pytest.mark.asyncio
async def test_iter_daily_activity_deduplicates_multi_sid_half_hour_buckets(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "steps":
            return [
                # Bucket 1: band only (100 steps)
                {"sid": "band", "time": 1743465600, "zone_offset": 0, "value": '{"steps": 100, "distance": 70, "calories": 4}'},
                # Bucket 2: band (200) and phone (180) overlap -> pick 200
                {"sid": "band", "time": 1743467400, "zone_offset": 0, "value": '{"steps": 120, "distance": 80, "calories": 5}'},
                {"sid": "band", "time": 1743467460, "zone_offset": 0, "value": '{"steps": 80, "distance": 50, "calories": 3}'},
                {"sid": "hlth.gen_1", "time": 1743467400, "zone_offset": 0, "value": '{"steps": 180, "distance": 110, "calories": 7}'},
                # Bucket 3: phone only (300 steps)
                {"sid": "hlth.gen_1", "time": 1743469200, "zone_offset": 0, "value": '{"steps": 300, "distance": 190, "calories": 12}'},
            ]
        if key == "calories":
            return [
                {"sid": "band", "time": 1743465600, "zone_offset": 0, "value": '{"calories": 10}'},
                {"sid": "band", "time": 1743467400, "zone_offset": 0, "value": '{"calories": 25}'},
                {"sid": "hlth.gen_1", "time": 1743467400, "zone_offset": 0, "value": '{"calories": 20}'},
                {"sid": "hlth.gen_1", "time": 1743469200, "zone_offset": 0, "value": '{"calories": 15}'},
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    items = await _collect(adapter.iter_daily_activity("2025-04-01", "2025-04-01"))

    assert len(items) == 1
    assert items[0].steps == 600
    assert items[0].distance_m == 390
    assert items[0].active_kcal == 50


@pytest.mark.asyncio
async def test_iter_sleep_sessions_maps_stages_net_duration_and_naps(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    night_start = 1743465600
    night_end = night_start + 540 * 60
    nap_start = night_end + 3 * 3600
    nap_end = nap_start + 28 * 60
    legacy_start = night_end + 14 * 3600
    legacy_end = legacy_start + 480 * 60

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "sleep":
            return [
                {
                    "sid": "band_1",
                    "time": night_end,
                    "zone_offset": 28800,
                    "zone_name": "Asia/Shanghai",
                    "value": {
                        "bedtime": night_start,
                        "wake_up_time": night_end,
                        "duration": 512,
                        "sleep_deep_duration": 88,
                        "sleep_light_duration": 285,
                        "sleep_rem_duration": 139,
                        "sleep_awake_duration": 28,
                        "items": [
                            {"state": 2, "start_time": night_start, "end_time": night_start + 88 * 60},
                            {"state": 3, "start_time": night_start + 88 * 60, "end_time": night_start + 373 * 60},
                            {"state": 4, "start_time": night_start + 373 * 60, "end_time": night_start + 512 * 60},
                            {"state": 5, "start_time": night_start + 512 * 60, "end_time": night_end},
                        ],
                    },
                },
                {
                    "sid": "band_1",
                    "time": nap_end,
                    "zone_offset": 28800,
                    "zone_name": "Asia/Shanghai",
                    "value": {
                        "bedtime": nap_start,
                        "wake_up_time": nap_end,
                        "duration": 28,
                        "sleep_deep_duration": 0,
                        "sleep_light_duration": 0,
                        "sleep_awake_duration": 0,
                    },
                },
                {
                    "sid": "band_1",
                    "time": legacy_end,
                    "zone_offset": 0,
                    "zone_name": "UTC",
                    "value": {
                        "bedtime": legacy_start,
                        "wake_up_time": legacy_end,
                        "duration": 480,
                        "awake_duration": 30,
                    },
                },
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    items = await _collect(adapter.iter_sleep_sessions("2025-04-01", "2025-04-02"))

    assert len(items) == 3
    night, nap, legacy = items
    assert night.is_nap is False
    assert night.time_asleep_minutes == 512
    assert night.time_awake_minutes == 28
    assert night.duration_minutes == 540
    assert [(s.stage, s.minutes) for s in night.stages] == [
        ("deep", 88),
        ("light", 285),
        ("rem", 139),
        ("awake", 28),
    ]
    # Upstream omitted is_nap on a short zeroed-stage payload: preserve as unknown (None), never guess nap=True.
    assert nap.is_nap is None
    assert nap.time_asleep_minutes == 28
    assert nap.duration_minutes == 28
    assert legacy.is_nap is False
    assert legacy.duration_minutes == 480
    assert legacy.time_asleep_minutes == 450
    assert legacy.time_awake_minutes == 30


@pytest.mark.asyncio
async def test_iter_sleep_sessions_edge_cases_zero_empty_duration_and_legacy_short_night(monkeypatch):
    """Edge cases hardened from PR #2 review: duration=0/'', legacy short night, explicit is_nap."""
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    t0 = 1743465600
    t_zero_end = t0 + 480 * 60
    t_empty_start = t_zero_end + 86400
    t_empty_end = t_empty_start + 420 * 60
    t_short_start = t_empty_end + 86400
    t_short_end = t_short_start + 120 * 60
    t_total_stage_start = t_short_end + 86400
    t_total_stage_end = t_total_stage_start + 540 * 60
    t_explicit_false_start = t_total_stage_end + 3600
    t_explicit_false_end = t_explicit_false_start + 45 * 60

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "sleep":
            return [
                # 1. duration=0 falls back to timestamp span (480 - 30 = 450)
                {
                    "sid": "band_1",
                    "time": t_zero_end,
                    "zone_offset": 0,
                    "value": {
                        "bedtime": t0,
                        "wake_up_time": t_zero_end,
                        "duration": 0,
                        "awake_duration": 30,
                    },
                },
                # 2. duration="" falls back cleanly instead of raising ValueError
                {
                    "sid": "band_1",
                    "time": t_empty_end,
                    "zone_offset": 0,
                    "value": {
                        "bedtime": t_empty_start,
                        "wake_up_time": t_empty_end,
                        "duration": "",
                        "awake_duration": "",
                    },
                },
                # 3. Legacy short night without sleep_*_duration must NOT be misclassified as a nap
                {
                    "sid": "band_1",
                    "time": t_short_end,
                    "zone_offset": 0,
                    "value": {
                        "bedtime": t_short_start,
                        "wake_up_time": t_short_end,
                        "duration": 120,
                        "awake_duration": 20,
                    },
                },
                # 4. Payload with stage totals where duration already includes awake time
                {
                    "sid": "band_1",
                    "time": t_total_stage_end,
                    "zone_offset": 0,
                    "value": {
                        "bedtime": t_total_stage_start,
                        "wake_up_time": t_total_stage_end,
                        "duration": 540,
                        "sleep_deep_duration": 88,
                        "sleep_light_duration": 285,
                        "sleep_rem_duration": 139,
                        "sleep_awake_duration": 28,
                    },
                },
                # 5. Explicit is_nap=False overrides CN zeroed-stage inference
                {
                    "sid": "band_1",
                    "time": t_explicit_false_end,
                    "zone_offset": 28800,
                    "value": {
                        "bedtime": t_explicit_false_start,
                        "wake_up_time": t_explicit_false_end,
                        "duration": 45,
                        "sleep_deep_duration": 0,
                        "sleep_light_duration": 0,
                        "is_nap": False,
                    },
                },
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    items = await _collect(adapter.iter_sleep_sessions("2025-04-01", "2025-04-06"))

    assert len(items) == 5
    zero_dur, empty_dur, short_night, total_with_stages, explicit_false = items

    assert zero_dur.duration_minutes == 480
    assert zero_dur.time_asleep_minutes == 450
    assert zero_dur.time_awake_minutes == 30
    assert zero_dur.is_nap is False

    assert empty_dur.duration_minutes == 420
    assert empty_dur.time_asleep_minutes == 420
    assert empty_dur.time_awake_minutes == 0
    assert empty_dur.is_nap is False

    assert short_night.is_nap is False
    assert short_night.duration_minutes == 120
    assert short_night.time_asleep_minutes == 100
    assert short_night.time_awake_minutes == 20

    assert total_with_stages.duration_minutes == 540
    assert total_with_stages.time_asleep_minutes == 512
    assert total_with_stages.time_awake_minutes == 28

    assert explicit_false.is_nap is False
    assert explicit_false.time_asleep_minutes == 45


@pytest.mark.asyncio
async def test_connect_handles_malformed_no_proxy_and_client_build_error(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1]")
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    with pytest.raises(ValueError, match="NO_PROXY"):
        adapter._build_client()

    def boom():
        raise RuntimeError("proxy init exploded")

    adapter2 = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    monkeypatch.setattr(adapter2, "_build_client", boom)
    assert await adapter2.connect() is False
    assert adapter2.last_error == "RuntimeError"
    assert not await adapter.connect()
    assert "NO_PROXY" in adapter.last_error


def test_sleep_stage_unverified_code_logs_warning_once(caplog):
    import logging

    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    MiFitnessCloudAdapter._UNVERIFIED_SLEEP_STAGE_WARNED.discard(1)
    with caplog.at_level(logging.WARNING):
        assert adapter._sleep_stage_name(1) is None
        assert adapter._sleep_stage_name(1) is None
    warnings = [r for r in caplog.records if "unverified Mi Fitness sleep stage" in r.message]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_iter_sleep_sessions_parses_string_is_nap_safely(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    t0 = 1743465600
    t1 = t0 + 40 * 60
    t2 = t1 + 3600
    t3 = t2 + 40 * 60

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "sleep":
            return [
                {
                    "sid": "band_1",
                    "time": t1,
                    "zone_offset": 28800,
                    "value": {
                        "bedtime": t0,
                        "wake_up_time": t1,
                        "duration": 40,
                        "sleep_deep_duration": 0,
                        "sleep_light_duration": 0,
                        "is_nap": "false",
                    },
                },
                {
                    "sid": "band_1",
                    "time": t3,
                    "zone_offset": 28800,
                    "value": {
                        "bedtime": t2,
                        "wake_up_time": t3,
                        "duration": 40,
                        "is_nap": "true",
                    },
                },
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    items = await _collect(adapter.iter_sleep_sessions("2025-04-01", "2025-04-02"))
    assert [s.is_nap for s in items] == [False, True]


@pytest.mark.asyncio
async def test_iter_body_measurements_skips_zero_weight_and_tolerates_zero_bmi(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "weight":
            return [
                {"time": 1743465600, "zone_offset": 0, "value": '{"weight": 0, "bmi": 0}'},
                {
                    "time": 1743469200,
                    "zone_offset": 0,
                    "value": '{"weight": 68.5, "bmi": 0, "body_fat_rate": "", "visceral_fat": ""}',
                },
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)
    items = await _collect(adapter.iter_body_measurements("2025-04-01", "2025-04-01"))
    assert len(items) == 1
    assert items[0].weight_kg == 68.5
    assert items[0].bmi is None
    assert items[0].body_fat_pct is None
    assert items[0].visceral_fat_score is None


@pytest.mark.asyncio
async def test_cloud_null_payloads_sentinels_and_float_visceral_fat(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1")
    adapter._connected = True
    adapter._client = object()

    async def fake_fetch(key, start_date, end_date, region=None):
        if key == "weight":
            return [
                {"time": 1743465600, "zone_offset": 0, "value": None},
                {"time": 1743465700, "zone_offset": 0, "value": "null"},
                {
                    "time": 1743469200,
                    "zone_offset": 0,
                    "value": '{"weight": 70.2, "bmi": -1, "body_fat_rate": -1, "visceral_fat": 8.5, "body_age": -1}',
                },
            ]
        if key == "heart_rate":
            return [
                {"time": 1743465600, "zone_offset": 0, "value": '{"bpm": 0}'},
                {"time": 1743465700, "zone_offset": 0, "value": '{"bpm": -1}'},
                {"time": 1743465800, "zone_offset": 0, "value": '{"bpm": 72}'},
            ]
        if key == "spo2":
            return [
                {"time": 1743465600, "zone_offset": 0, "value": '{"spo2": 0}'},
                {"time": 1743465700, "zone_offset": 0, "value": '{"spo2": 255}'},
                {"time": 1743465800, "zone_offset": 0, "value": '{"spo2": 98}'},
            ]
        if key == "stress":
            return [
                {"time": 1743465600, "zone_offset": 0, "value": '{"stress": -1}'},
                {"time": 1743465700, "zone_offset": 0, "value": '{"stress": 255}'},
                {"time": 1743465800, "zone_offset": 0, "value": '{"stress": 45}'},
            ]
        return []

    monkeypatch.setattr(adapter, "_fetch_key", fake_fetch)

    weights = await _collect(adapter.iter_body_measurements("2025-04-01", "2025-04-01"))
    assert len(weights) == 1
    assert weights[0].weight_kg == 70.2
    assert weights[0].bmi is None and weights[0].body_fat_pct is None and weights[0].metabolic_age is None
    assert weights[0].visceral_fat_score == 8.5

    hrs = await adapter.fetch_heart_rate_batch("2025-04-01", "2025-04-01")
    assert [h.bpm for h in hrs] == [72]

    spo2s = await _collect(adapter.iter_spo2("2025-04-01", "2025-04-01"))
    assert [s.spo2_pct for s in spo2s] == [98]

    stresses = await _collect(adapter.iter_stress("2025-04-01", "2025-04-01"))
    assert [s.stress_score for s in stresses] == [45]


@pytest.mark.asyncio
async def test_refresh_auth_cancellation_restores_connected_state(monkeypatch):
    import asyncio

    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")
    adapter._connected = True
    adapter._client = object()
    adapter._auth_epoch = 1

    entered = asyncio.Event()

    async def slow_login(_uid, _tok):
        entered.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(adapter, "_login_with_token", slow_login)
    task = asyncio.create_task(adapter._refresh_auth(1))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Restored so surviving requests / TaskGroup siblings are not poisoned.
    assert adapter.is_connected() is True
    assert adapter._auth_epoch == 1


@pytest.mark.asyncio
async def test_login_with_token_rejects_empty_cookies(monkeypatch):
    import base64
    import json

    import httpx

    adapter = MiFitnessCloudAdapter(user_id="u1", pass_token="p1", region="cn")

    class FakeClient:
        async def get(self, url, **_kwargs):
            if "serviceLogin" in url:
                payload = {
                    "code": 0,
                    "userId": "u1",
                    "passToken": "p2",
                    "ssecurity": base64.b64encode(b"0123456789abcdef").decode(),
                    "location": "https://hlth.io.mi.com/sts?d=1",
                }
                return httpx.Response(200, text="&&&START&&&" + json.dumps(payload), request=httpx.Request("GET", url))
            return httpx.Response(200, headers={}, request=httpx.Request("GET", url))

    adapter._client = FakeClient()
    with pytest.raises(RuntimeError, match="incomplete session"):
        await adapter._login_with_token("u1", "p1")


async def test_health_error_omits_upstream_data(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture", region="cn")
    adapter._connected, adapter._client = True, object()

    async def fail(*_):
        raise RuntimeError("upstream response: fixture-sensitive-data")

    monkeypatch.setattr(adapter, "_fetch_key", fail)
    assert not await adapter.health_check(force=True)
    assert adapter.last_error and "fixture-sensitive-data" not in adapter.last_error
    assert adapter.is_connected()


@pytest.mark.parametrize("state,reported,net", [(6, 91, 91), (6, 3600, 90), (3, 91, 91)])
async def test_sleep_subminute_cloud_totals_require_consistent_evidence(monkeypatch, state, reported, net):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    monkeypatch.setattr(adapter, "is_connected", lambda: True)
    base = 1775000000
    end = base + 6000 + 35

    async def fetch(*_):
        return [{"time": end, "value": {
            "bedtime": base, "wake_up_time": end, "duration": reported,
            "sleep_awake_duration": 10, "sleep_light_duration": 91 if state == 3 else 0,
            "sleep_deep_duration": 0, "items": [
                {"start_time": base + 600, "end_time": end, "state": state},
                {"start_time": base, "end_time": base + 600, "state": 5},
            ],
        }}]

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    row, = await _collect(adapter.iter_sleep_sessions("2026-04-01", "2026-04-02"))
    assert not row.is_nap
    assert (row.duration_minutes, row.time_asleep_minutes, row.time_awake_minutes) == (net + 10, net, 10)
    assert [(s.stage, s.minutes) for s in row.stages] == ([("awake", 10), ("light", 91)] if state == 3 else [])


async def test_unknown_sleep_stage_does_not_invent_light_or_ignore_timed_awake(monkeypatch):
    adapter = MiFitnessCloudAdapter(user_id="fixture")
    monkeypatch.setattr(adapter, "is_connected", lambda: True)
    base = 1775000000

    async def fetch(*_):
        return [{"time": base + 3600, "value": {
            "bedtime": base, "wake_up_time": base + 3600, "sleep_deep_duration": 0,
            "items": [{"start_time": base, "end_time": base + 3000, "state": 6},
                      {"start_time": base + 3000, "end_time": base + 3600, "state": 5}],
        }}]

    monkeypatch.setattr(adapter, "_fetch_key", fetch)
    row, = await _collect(adapter.iter_sleep_sessions("2026-04-01", "2026-04-02"))
    assert not row.is_nap and not row.stages
    assert row.time_asleep_minutes == 50 and row.time_awake_minutes == 10
