"""MCP server: tool registry, schema sanity and the new analytics tools on demo data."""

import json

import pytest

from mi_fitness_mcp import server
from mi_fitness_mcp.demo import DEMO_USER_ID, generate_demo_data
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.storage import Database

EXPECTED_TOOLS = {
    "get_connection_status", "sync_data", "get_sync_status", "cancel_sync", "get_profile", "get_daily_summary",
    "query_activity_samples", "query_metric_series", "query_heart_rate", "query_body_measurements", "query_sleep",
    "query_workouts", "query_spo2", "query_stress", "query_abnormal_heart_beat", "get_data_coverage",
    "get_health_overview", "get_health_context", "get_period_report", "get_sleep_summary", "get_heart_rate_summary",
    "get_personal_records", "find_data_gaps", "get_personal_insights", "get_anomalies", "get_annual_report",
}


@pytest.fixture
def demo_server(tmp_path, monkeypatch):
    db = Database(tmp_path / "mcp.db")
    generate_demo_data(db, days=45)
    monkeypatch.setattr(server, "query_service", AnalyticsService(db, DEMO_USER_ID))
    monkeypatch.setattr(server, "demo_mode", True)
    monkeypatch.setattr(server, "config", None)
    return db


async def call(name, arguments=None):
    (content,) = await server.call_tool(name, arguments)
    return json.loads(content.text)


async def test_short_agent_text_cannot_hide_oversized_cached_payload(demo_server, monkeypatch):
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    server._mcp_response_cache.clear()
    args = {"days": 7, "metrics": ["steps"]}
    monkeypatch.setattr(server, "_MCP_CACHE_MAX_ENTRY_BYTES", 1024)
    payload, text = await server._call_tool_payload("get_health_context", args, for_agent_wire=True)
    assert len(text.encode()) < 1024 < len(server._serialize(payload).encode())
    assert server._mcp_response_cache.stats()["size"] == 0


@pytest.mark.parametrize("write_first", [False, True])
async def test_sample_page_count_and_rows_share_snapshot(tmp_path, monkeypatch, write_first):
    from contextlib import closing
    from datetime import datetime

    from mi_fitness_mcp.models import HeartRateSample

    path = tmp_path / "pages.db"
    day = "2025-04-01"

    def sample(i):
        return HeartRateSample(id=str(i), user_id="demo", provider="mi_fitness", source_type="cloud_session",
                               timestamp=datetime(2025, 4, 1, 7, i), bpm=60 + i, sample_type="resting")

    with closing(Database(path)) as db, closing(Database(path)) as writer:
        db.upsert("heart_rate", [sample(i) for i in range(3)])
        monkeypatch.setattr(server, "query_service", AnalyticsService(db, "demo"))
        original = db.query
        args = {"start_date": day, "end_date": day, "limit": 1, "sample_type": "resting"}
        if write_first:
            # Warm the count but not this page. A commit can race the first SELECT.
            zero = (await call("query_heart_rate", {**args, "limit": 0}))["data"]
            assert zero["count"] == 0 and zero["total_available"] == 3

        def concurrent_write(*a, **kw):
            if write_first:
                writer.upsert("heart_rate", [sample(3)])
                return original(*a, **kw)
            rows = original(*a, **kw)
            writer.upsert("heart_rate", [sample(3)])
            return rows

        monkeypatch.setattr(db, "query", concurrent_write)
        first = (await call("query_heart_rate", args))["data"]
        assert first["samples"][0]["bpm"] == 60 and first["total_available"] == (4 if write_first else 3)
        monkeypatch.setattr(db, "query", original)
        second = (await call("query_heart_rate", {**args, "cursor": first["next_cursor"]}))["data"]
        assert second["samples"][0]["bpm"] == 61 and second["total_available"] == 4
        monkeypatch.setattr(db, "count", lambda *a, **kw: pytest.fail("unchanged count not reused"))
        third = (await call("query_heart_rate", {**args, "cursor": second["next_cursor"]}))["data"]
        assert third["samples"][0]["bpm"] == 62 and third["total_available"] == 4


@pytest.mark.asyncio
async def test_every_tool_is_registered_with_a_valid_schema():
    tools = await server.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t.description and len(t.description) >= 8, f"{t.name} 缺少有用的描述"
        schema = t.input_schema
        assert schema["type"] == "object"
        assert set(schema.get("required", [])) <= set(schema["properties"]), t.name


@pytest.mark.asyncio
async def test_agent_profile_filters_discovery_and_direct_calls_even_after_cache_hit(demo_server, monkeypatch):
    coverage = (await call("get_data_coverage"))["data"]["coverage"]
    day = max(item["last_date"] for item in coverage)
    dates = {"start_date": day, "end_date": day}
    assert (await call("query_heart_rate", dates))["status"] == "ok"
    monkeypatch.setattr(server, "agent_mode", True)
    tools = await server.list_tools()
    assert {t.name for t in tools} == {
        "get_health_context", "get_data_coverage", "get_period_report", "get_personal_insights", "query_metric_series",
        "get_anomalies",
    }
    assert all(t.output_schema and t.annotations.read_only_hint and not t.annotations.open_world_hint for t in tools)
    for name in (EXPECTED_TOOLS | {"sync_recent"}) - {t.name for t in tools}:
        assert (await call(name, dates))["error_code"] == "unknown_tool"
    assert (await call("get_health_context", {"days": 7, "metrics": ["steps"]}))["data_mode"] == "demo"
    monkeypatch.setattr(server, "query_service", None)
    assert (await call("get_data_coverage"))["error_code"] == "not_configured"


@pytest.mark.asyncio
async def test_metric_enum_matches_what_the_service_supports():
    from mi_fitness_mcp.services.query_service import SERIES_METRICS

    spec = next(t for t in await server.list_tools() if t.name == "query_metric_series")
    assert spec.input_schema["properties"]["metric"]["enum"] == list(SERIES_METRICS)


@pytest.mark.asyncio
async def test_overview_and_report_tools(demo_server):
    overview = await call("get_health_overview")
    assert overview["status"] == "ok" and overview["data"]["last_7_days"]["days_with_data"] > 0
    coverage = (await call("get_data_coverage"))["data"]["coverage"]
    last = max(c["last_date"] for c in coverage)
    insight = await call("get_personal_insights", {"end_date": last, "window": 90})
    assert insight["data"]["evidence"]["steps"]["coverage"]["days_in_range"] == 90
    assert (await call("get_personal_insights", {"end_date": last, "window": 7}))["status"] == "error"
    first = last[:8] + "01"
    report = await call("get_period_report", {"start_date": first, "end_date": last})
    assert "metrics" in report["data"]
    gaps = await call("find_data_gaps", {"start_date": first, "end_date": last, "data_types": ["sleep"]})
    assert gaps["data"]["gaps"][0]["data_type"] == "sleep"


@pytest.mark.asyncio
async def test_bad_arguments_become_errors_not_crashes(demo_server):
    missing = await call("get_period_report", {"start_date": "2025-01-01"})
    assert missing["status"] == "error" and "end_date" in missing["error"]
    bad_date = await call("get_sleep_summary", {"start_date": "soon", "end_date": "2025-01-01"})
    assert bad_date["status"] == "error" and "YYYY-MM-DD" in bad_date["error"]
    bad_metric = await call(
        "query_metric_series", {"metric": "nope", "start_date": "2025-01-01", "end_date": "2025-01-02"}
    )
    assert bad_metric["status"] == "error"
    assert (await call("no_such_tool"))["status"] == "error"


async def test_cache_version_failure_becomes_tool_error(demo_server, monkeypatch):
    def unavailable():
        raise RuntimeError("fixture database unavailable")

    monkeypatch.setattr(server.query_service, "_cache_version", unavailable)
    assert await call("get_health_overview") == {
        "status": "error",
        "error": "fixture database unavailable",
        "error_code": "internal_error",
        "retryable": False,
    }


@pytest.mark.parametrize("value", [None, ""])
async def test_overview_cache_rolls_over_with_an_explicit_empty_date(monkeypatch, value):
    today = "2026-04-01"

    class Query:
        def get_overview(self, as_of, *, force_refresh):
            assert as_of == value
            return {"anchor": today}

    monkeypatch.setattr(server, "query_service", Query())
    monkeypatch.setattr(server, "local_today_str", lambda: today)
    server.clear_caches()
    try:
        assert (await call("get_health_overview", {"date": value}))["data"]["anchor"] == "2026-04-01"
        today = "2026-04-02"
        assert (await call("get_health_overview", {"date": value}))["data"]["anchor"] == "2026-04-02"
    finally:
        server.clear_caches()


@pytest.mark.asyncio
async def test_demo_mode_blocks_cloud_sync_and_reports_mode(demo_server):
    assert (await call("sync_data"))["status"] == "error"
    assert (await call("get_connection_status"))["mode"] == "demo"
    assert (await call("get_profile"))["data"]["profile"]["user_id"] == DEMO_USER_ID


@pytest.mark.asyncio
async def test_non_ascii_survives_json_encoding(demo_server):
    (content,) = await server.call_tool("get_connection_status", None)
    assert "演示模式" in content.text  # ensure_ascii=False：模型看到的是汉字而不是 \uXXXX


async def test_mcp_cold_reads_use_two_workers_and_hot_hit_does_not_submit(monkeypatch):
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    class Query:
        user_id = "fixture"

        def get_heart_rate_summary(self, *args, **kwargs):
            nonlocal active
            with lock:
                active += 1
                calls.append(threading.get_ident())
                if active == 2:
                    started.set()
            try:
                assert release.wait(5)
                return {"days": []}
            finally:
                with lock:
                    active -= 1

    active = 0
    calls = []
    lock = threading.Lock()
    started, release = threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    monkeypatch.setattr(server, "query_service", Query())
    server.clear_caches()
    with ThreadPoolExecutor(max_workers=2) as pool:
        monkeypatch.setattr(server, "_query_pool", pool)
        # Distinct cold queries fan out across both query pool workers.
        ranges = [
            {"start_date": f"2025-04-0{i}", "end_date": f"2025-04-0{i + 1}"}
            for i in range(1, 5)
        ]
        tasks = [asyncio.create_task(server.call_tool("get_heart_rate_summary", r)) for r in ranges]
        try:
            assert await asyncio.to_thread(started.wait, 5)
            assert len(calls) == 2
            assert main_thread not in calls
        finally:
            release.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert len(calls) == 4 and len(set(calls)) == 2
        cached = await server.call_tool("get_heart_rate_summary", ranges[0])
        assert cached[0].text == outcomes[0][0].text and len(calls) == 4
    server.clear_caches()


async def test_concurrent_force_refresh_coalesces_on_same_snapshot(monkeypatch):
    import asyncio

    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    class Query:
        user_id = "fixture"

        def get_heart_rate_summary(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            return {"days": [{"date": "2025-04-01", "avg": 70}], "overall": {"count": 1}}

    async def slow_handler(args):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"status": "ok", "data": {"days": [], "evidence": {}}}

    monkeypatch.setattr(server, "query_service", Query())
    orig_spec = server.TOOLS["get_heart_rate_summary"]
    monkeypatch.setitem(
        server.TOOLS,
        "get_heart_rate_summary",
        server.ToolSpec(orig_spec.description, orig_spec.properties, orig_spec.required, slow_handler),
    )
    server.clear_caches()
    args = {"start_date": "2025-04-01", "end_date": "2025-04-02", "force_refresh": True}
    tasks = [asyncio.create_task(server.call_tool("get_heart_rate_summary", args)) for _ in range(8)]
    await asyncio.wait_for(started.wait(), 3)
    await asyncio.sleep(0.01)
    release.set()
    results = await asyncio.wait_for(asyncio.gather(*tasks), 3)
    assert calls == 1
    assert len({r[0].text for r in results}) == 1
    assert server.get_cache_stats()["mcp_response"]["coalesced"] >= 7
    server.clear_caches()


@pytest.mark.asyncio
async def test_unified_is_error_and_strict_argument_validation(demo_server):
    from types import SimpleNamespace

    async def invoke(name, arguments=None):
        return await server._on_call_tool(None, SimpleNamespace(name=name, arguments=arguments))

    # P0-1: Every tool sets is_error=True on error, and False on valid empty data.
    missing_date = await invoke("get_daily_summary", {})
    assert missing_date.is_error is True
    assert json.loads(missing_date.content[0].text)["error_code"] == "invalid_argument"

    reversed_hr = await invoke("get_heart_rate_summary", {"start_date": "2025-04-05", "end_date": "2025-04-01"})
    assert reversed_hr.is_error is True and reversed_hr.structured_content["status"] == "error"

    empty_hr = await invoke("query_heart_rate", {"start_date": "2000-01-01", "end_date": "2000-01-02"})
    assert empty_hr.is_error is False
    assert json.loads(empty_hr.content[0].text)["data"]["count"] == 0

    # P0-2: Reject float limits, boolean flags as int, invalid enums, and empty lists.
    float_limit = await invoke("query_heart_rate", {"start_date": "2020-01-01", "end_date": "2030-01-01", "limit": 1.9})
    assert float_limit.is_error is True and "integer" in json.loads(float_limit.content[0].text)["error"]

    bad_sample_type = await invoke(
        "query_heart_rate", {"start_date": "2020-01-01", "end_date": "2030-01-01", "sample_type": "bogus"}
    )
    assert bad_sample_type.is_error is True

    bad_level = await invoke(
        "query_stress", {"start_date": "2020-01-01", "end_date": "2030-01-01", "level": "extreme"}
    )
    assert bad_level.is_error is True

    bad_fields = await invoke(
        "query_heart_rate", {"start_date": "2020-01-01", "end_date": "2030-01-01", "fields": ["nope"]}
    )
    assert bad_fields.is_error is True


@pytest.mark.asyncio
async def test_cursor_pagination_and_truncation_signals_even_with_explicit_limit(demo_server):
    coverage = (await call("get_data_coverage", {"data_types": ["heart_rate"]}))["data"]["coverage"][0]
    start, end = coverage["first_date"], coverage["last_date"]

    page1 = (await call("query_heart_rate", {"start_date": start, "end_date": end, "limit": 5}))["data"]
    assert page1["count"] == 5
    assert page1["has_more"] is True
    assert page1["truncated"] is True
    assert page1["limit_applied"] == 5
    assert page1["total_available"] > 5
    assert page1["next_cursor"]

    page2 = (await call("query_heart_rate", {
        "start_date": start, "end_date": end, "limit": 5, "cursor": page1["next_cursor"],
    }))["data"]
    assert page2["count"] == 5
    assert page1["samples"][-1]["timestamp"] <= page2["samples"][0]["timestamp"]
    assert page1["samples"] != page2["samples"]

    # Invalid or cross-tool cursor is rejected.
    bad = await call("query_spo2", {"start_date": start, "end_date": end, "cursor": page1["next_cursor"]})
    assert bad["status"] == "error" and bad["error_code"] == "invalid_argument"


@pytest.mark.asyncio
async def test_token_optimization_detail_modes_and_health_context(demo_server):
    from types import SimpleNamespace

    coverage = (await call("get_data_coverage"))["data"]["coverage"]
    first = min(c["first_date"] for c in coverage)
    last = max(c["last_date"] for c in coverage)

    full_series = await server.call_tool("query_metric_series", {
        "metric": "steps", "start_date": first, "end_date": last, "detail": "full",
    })
    compact_series = await server.call_tool("query_metric_series", {
        "metric": "steps", "start_date": first, "end_date": last, "detail": "compact",
    })
    summary_series = await server.call_tool("query_metric_series", {
        "metric": "steps", "start_date": first, "end_date": last, "detail": "summary",
    })
    assert len(compact_series[0].text) < len(full_series[0].text)
    assert len(summary_series[0].text) < len(compact_series[0].text)

    # One-call get_health_context with structured output + full evidence
    ctx_res = await server._on_call_tool(None, SimpleNamespace(
        name="get_health_context",
        arguments={"end_date": last, "days": 30, "detail": "compact"},
    ))
    assert not ctx_res.is_error
    ctx = ctx_res.structured_content
    assert ctx == json.loads(ctx_res.content[0].text)
    assert set(ctx["data"]["metrics"]) == {"sleep", "steps", "heart_rate", "stress", "spo2"}
    assert set(ctx["data"]["evidence"]) == {"sleep", "steps", "heart_rate", "stress", "spo2"}

    window = {"start_date": first, "end_date": last}
    result = await call("get_period_report", {**window, "detail": "summary", "chart_metric": "steps"})
    assert set(result["data"]["daily"]) == {"steps"}
    assert "previous_period" in result["data"]
    assert "daily" not in (await call("get_period_report", window))["data"]
    assert (await call("get_period_report", {**window, "chart_metric": "unknown"}))["error_code"] == "invalid_argument"
    fields = (await call("get_data_coverage", {"include_fields": True, "data_types": ["workouts"]}))["data"]
    workouts, = fields["coverage"]
    assert workouts["field_counts"]["duration_minutes"] == workouts["record_count"]
    assert "field_counts" not in coverage[0]
    short = (await call("query_workouts", {**window, "detail": "compact"}))["data"]["workouts"]
    assert short and all("duration_minutes" in w and "workout_id" not in w for w in short)
    projected = await call("query_workouts", {**window, "detail": "compact", "fields": ["workout_id"]})
    assert all(set(w) == {"workout_id"} for w in projected["data"]["workouts"])

    # All analytics tools provide structured_content with evidence
    for tool_name, tool_args in (
        ("get_sleep_summary", {"start_date": first, "end_date": last}),
        ("get_heart_rate_summary", {"start_date": first, "end_date": last, "detail": "summary"}),
        ("get_personal_records", {}),
        ("find_data_gaps", {"start_date": first, "end_date": last}),
    ):
        res = await server._on_call_tool(None, SimpleNamespace(name=tool_name, arguments=tool_args))
        assert not res.is_error and res.structured_content is not None
        assert "evidence" in res.structured_content["data"]

    # Rich report evidence covers beyond just steps
    report = (await call("get_period_report", {"start_date": first, "end_date": last}))["data"]
    assert {"total_steps", "avg_daily_steps", "avg_sleep_minutes", "avg_heart_rate", "avg_spo2", "avg_stress"} <= set(
        report["evidence"]
    )
    assert "tools" in server.get_cache_stats()


@pytest.mark.asyncio
async def test_sync_preview_only_and_cancel_sync(demo_server):
    coverage = (await call("get_data_coverage"))["data"]["coverage"]
    last = max(c["last_date"] for c in coverage)
    preview = await call("sync_data", {
        "start_date": last, "end_date": last, "preview_only": True, "data_types": ["daily_activity"],
    })
    assert preview["status"] == "ok" and preview["data"]["preview"] is True
    missing_cancel = await call("cancel_sync", {"sync_id": "missing"})
    assert missing_cancel["status"] == "error" and missing_cancel["error_code"] == "not_found"


@pytest.mark.asyncio
async def test_review_regressions_queued_cancel_per_key_cache_cursor_and_context(demo_server, monkeypatch):
    import asyncio

    from mi_fitness_mcp.cache import TTLCache
    from mi_fitness_mcp.constants import MAX_SQLITE_LIMIT
    from mi_fitness_mcp.services.query_service import metric_evidence

    # 1) P0-1: Cancelling a queued background sync before it starts must release sync_active & mark cancelled.
    monkeypatch.setattr(server, "demo_mode", False)

    async def slow_sync(*_, **__):
        await asyncio.sleep(10)
        return {"status": "ok"}

    monkeypatch.setattr(server, "_run_sync_data", slow_sync)
    accepted = await call("sync_data", {"background": True})
    assert accepted["status"] == "accepted" and server.sync_active is True
    # Cancel immediately before event loop steps _background_sync.
    cancelled = await call("cancel_sync", {"sync_id": accepted["sync_id"]})
    assert cancelled["status"] == "ok" and cancelled["cancelled"] is True and cancelled["job_status"] == "cancelled"
    assert server.sync_active is False

    # 2) P1-2: TTLCache concurrent force_refresh on distinct keys preserves both fresh values.
    c = TTLCache("review_per_key")
    c.set("k2", "stale2", 60)
    c.set("k3", "stale3", 60)
    gate = asyncio.Event()

    async def refresh_k2():
        return "fresh2"

    async def refresh_k3():
        await gate.wait()
        return "fresh3"

    t3 = asyncio.create_task(c.get_or_set_async("k3", refresh_k3, 60, force_refresh=True))
    await asyncio.sleep(0)
    assert await c.get_or_set_async("k2", refresh_k2, 60, force_refresh=True) == "fresh2"
    gate.set()
    assert await t3 == "fresh3"
    assert c.get("k2") == (True, "fresh2")
    assert c.get("k3") == (True, "fresh3")

    # 3) P1-3 & P2-5: limit == MAX_SQLITE_LIMIT does not overflow, and cursor is bound to filter/date scope.
    coverage = (await call("get_data_coverage"))["data"]["coverage"]
    last = max(item["last_date"] for item in coverage)
    first = min(item["first_date"] for item in coverage)
    big_limit = await call("query_heart_rate", {"start_date": last, "end_date": last, "limit": MAX_SQLITE_LIMIT})
    assert big_limit["status"] == "ok"
    p1 = await call("query_heart_rate", {"start_date": first, "end_date": last, "limit": 2})
    bad_scope = await call("query_heart_rate", {
        "start_date": last, "end_date": last, "limit": 2, "cursor": p1["data"]["next_cursor"],
    })
    assert bad_scope["status"] == "error" and bad_scope["error_code"] == "invalid_argument"

    # 4) P1-4: metric_evidence clamps observed_days so malformed legacy timestamps never break schema bounds.
    ev = metric_evidence("2024-02-29", "2024-03-01", "bpm", 3, "2024-03-01")
    assert ev["coverage"]["observed_days"] == 2
    assert ev["coverage"]["missing_days"] == 0
    assert ev["coverage"]["ratio"] == 1.0

    # 5) P1-1 & P3-1: get_health_context workouts has no unit-mismatched baseline_mean, and compare="none" works near date.min.
    ctx = (await call("get_health_context", {"days": 7, "end_date": last, "metrics": ["steps", "workouts"], "compare": "none"}))["data"]
    assert "baseline_mean" not in ctx["metrics"]["workouts"]
    assert "previous_period" not in ctx
    near_min = await call("get_health_context", {"days": 7, "end_date": "0001-01-10", "compare": "none"})
    assert near_min["status"] == "ok"


@pytest.mark.asyncio
async def test_mcp_v2_version_and_bilingual_agent_tools():
    from mi_fitness_mcp import __version__

    assert server.app.server_info.version == __version__
    for t in await server.list_tools():
        has_alias = any("\u4e00" <= ch <= "\u9fff" for ch in (t.description or ""))
        assert has_alias == (t.name in server._AGENT_TOOLS), t.name
        for prop_name, prop in t.input_schema["properties"].items():
            desc = prop.get("description", "")
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in desc), f"{t.name}.{prop_name}"



async def test_agent_strict_range_selectors_and_legacy_text(demo_server, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    window = {"start_date": "2025-06-01", "end_date": "2025-06-02"}
    assert (await call("get_health_context", {**window, "metrics": None}))["status"] == "ok"
    for extra in ({"days": 2}, {"startDate": "oops"}):
        assert (await call("get_health_context", {**window, **extra}))["error_code"] == "invalid_argument"
    args = {**window, "metrics": ["steps"], "compare": "none", "detail": "full"}
    params = SimpleNamespace(name="get_health_context", arguments=args)
    out = await server._on_call_tool(None, params)
    data = out.structured_content["data"]
    assert not out.is_error and data["period"]["days"] == 2
    assert set(data["metrics"]) == {"steps"} and "associations" not in data
    assert "未知" in out.content[0].text and "heart_rate" not in str(data)
    monkeypatch.setenv("MI_FITNESS_MCP_TEXT", "json")
    old = await server._on_call_tool(None, params)
    assert json.loads(old.content[0].text) == out.structured_content
    series = {**window, "end_date": "2025-07-02", "metric": "steps"}
    assert (await call("query_metric_series", series))["error_code"] == "invalid_argument"
    assert (await call("query_metric_series", {**series, "granularity": "week"}))["status"] == "ok"



@pytest.fixture
def fixed_agent_day(demo_server, monkeypatch):
    from datetime import date

    from mi_fitness_mcp.services import analytics, query_service

    end = date(2025, 12, 21)
    generate_demo_data(demo_server, days=45, end=end)
    monkeypatch.setattr(analytics, "local_today_str", end.isoformat)
    monkeypatch.setattr(query_service, "local_today_str", end.isoformat)


async def test_explicit_metrics_scope_insights_and_schema_matches_today(fixed_agent_day):
    from types import SimpleNamespace

    today = (await call("get_health_context", {"metrics": ["sleep"], "days": 1}))["data"]["period"]["end_date"]
    data = (await call("get_personal_insights", {"end_date": today, "metrics": ["sleep"]}))["data"]
    assert set(data["baseline"]) == set(data["evidence"]) == {"sleep_minutes"}
    assert data["associations"] == []
    params = SimpleNamespace(name="get_health_context", arguments={"metrics": ["sleep"], "days": 1})
    reply = await server._on_call_tool(None, params)
    quality = reply.structured_content["data"]["evidence"]["sleep"]["quality"]
    assert quality == "in_progress" and quality in server._METRIC_EVIDENCE_SCHEMA["properties"]["quality"]["enum"]


async def test_agent_hr_summary_weights_observed_days_not_weeks(demo_server, monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp.models import HeartRateSample

    demo_server.upsert("heart_rate", [
        HeartRateSample(id=f"r{i}", user_id=DEMO_USER_ID, provider="mi_fitness", source_type="cloud_session",
                        bpm=bpm, sample_type="resting", timestamp=f"2000-05-{d:02}T08:00:00+08:00")
        for i, (d, bpm) in enumerate([(6, 60), (7, 60), (8, 90)])
    ])
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    args = {"metric": "resting_heart_rate", "detail": "summary", "granularity": "week",
            "start_date": "2000-05-06", "end_date": "2000-05-08"}
    reply = await server._on_call_tool(None, SimpleNamespace(name="query_metric_series", arguments=args))
    summary = reply.structured_content["data"]["summary"]
    assert summary["points"] == 2 and summary["avg"] == 70 and summary["avg_weighting"] == "day"
    assert "按有效日等权" in reply.content[0].text


async def test_agent_bucket_caps_and_optional_null(demo_server, monkeypatch):
    args = {"metric": "steps", "start_date": "2000-01-01", "end_date": "2010-01-01", "aggregation": None}
    assert (await call("query_metric_series", args))["status"] == "ok"
    assert (await call("query_metric_series", {**args, "unknown": 1}))["error_code"] == "invalid_argument"
    monkeypatch.setattr(server, "agent_mode", True)
    for gran in ("week", "month"):
        series = {**args, "granularity": gran}
        assert (await call("query_metric_series", series))["error_code"] == "invalid_argument"
        assert (await call("query_metric_series", {**series, "detail": "summary"}))["status"] == "ok"



async def test_compact_agent_evidence_and_guidance(fixed_agent_day, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    hints = server._server_instructions(agent=True)
    for keyword in ("metrics=['sleep']", "query_metric_series", "get_personal_insights", "get_data_coverage",
                    "get_anomalies", "stale", "timezone", "data_through", "change_pct_suppressed"):
        assert keyword in hints
    assert "sync_recent" not in hints and "sync_data" not in hints and "get_annual_report" not in hints
    assert "sync_recent" in server._server_instructions(agent=True, allow_recent_sync=True)
    assert "sync_recent" not in server._server_instructions(agent=True, allow_recent_sync=True, demo=True)
    full = server.app.create_initialization_options().instructions
    assert "sync_data" in full and "sync_recent" not in full
    bad = await call("get_health_context", {"start_date": "2024-02-02", "end_date": "2024-02-01"})
    assert bad["error_code"] == "invalid_argument" and "日期顺序" in bad["error"]
    params = SimpleNamespace(name="get_health_context", arguments={"metrics": ["steps"], "days": 7})
    response = await server._on_call_tool(None, params)
    text = response.content[0].text
    item = response.structured_content["data"]["metrics"]["steps"]
    for key in ("data_through", "quality", "baseline_mean", "change_pct"):
        assert f"{key}={item[key]}" in text
    assert "覆盖" in text and item["stale"] is False


async def test_agent_empty_open_day_does_not_claim_a_sync_failure(demo_server, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.setattr(server, "query_service", AnalyticsService(demo_server, "empty"))
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    params = SimpleNamespace(name="get_health_context", arguments={"metrics": ["sleep"], "days": 1, "compare": "none"})
    reply = await server._on_call_tool(None, params)
    assert not reply.is_error
    item = reply.structured_content["data"]["metrics"]["sleep"]
    assert item["value"] is None and item["data_through"] is None
    text = reply.content[0].text
    assert "进行中" in text and "核对同步" in text and "数据非最新" not in text


def test_agent_does_not_mistake_missing_calories_for_no_workout():
    from mi_fitness_mcp.services.query_service import local_today_str, workout_evidence

    day = local_today_str()
    ev = workout_evidence(day, day, "kcal", set(), {day}, set(), total=1, measured=0, grace_synced=True)
    assert ev["source"] == "field_missing" and ev["freshness"] == "unknown"
    data = {"metrics": {"workout_kcal": None}, "evidence": {"workout_kcal": ev}}
    text = server._agent_text("get_period_report", {"data_mode": "demo", "data": data})
    assert "运动未记录热量" in text and "0/1 次" in text
    assert "区间无记录" not in text and "数据非最新" not in text


async def test_sync_recent_opt_in_window_and_persistent_limit(demo_server, monkeypatch):
    from mi_fitness_mcp.models import DailyActivity

    seen = []

    async def sync(query, types, start, end):
        seen.append((types, start, end))
        query.db.upsert("daily_activity", [
            DailyActivity(id="demo-recent", user_id=DEMO_USER_ID, provider="mi_fitness", source_type="cloud_session",
                          date=end, steps=0, active_kcal=0, distance_m=0),
        ])
        return True

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.setattr(server, "_recent_cloud_sync", sync)
    monkeypatch.setattr(server, "local_today_str", lambda: "2000-01-07")
    assert (await call("sync_recent"))["error_code"] == "unknown_tool"
    monkeypatch.setattr(server, "recent_sync_enabled", True)
    assert (await call("sync_recent"))["error_code"] == "not_configured"
    monkeypatch.setattr(server, "demo_mode", False)
    tool = next(t for t in await server.list_tools() if t.name == "sync_recent")
    assert not tool.annotations.read_only_hint and tool.annotations.open_world_hint
    for args in ({"days": 8}, {"days": False}, {"data_types": ["invalid"]}, {"start_date": "2024-01-01"}):
        assert (await call("sync_recent", args))["error_code"] == "invalid_argument"
    result = await call("sync_recent", {"days": 7, "data_types": ["daily_activity"]})
    assert result["source"] == "cloud_sync"
    assert result["data"]["added_days"] == 1
    assert result["data"]["data_through"] == "2000-01-07"
    assert result["data"]["window_data_through"] == "2000-01-07"
    assert result["data"]["local_data_through"] == "2000-01-07"
    assert result["data"]["window"] == {"start_date": "2000-01-01", "end_date": "2000-01-07"}
    assert result["data"]["cloud_verified"] is True
    assert result["data"]["synced_at"]
    assert (await call("sync_recent"))["error_code"] == "rate_limited"
    other = Database(demo_server.db_path)
    try:
        assert 3595 <= other.recent_sync_wait(DEMO_USER_ID) <= 3600
        assert other.recent_sync_wait("independent") == 0
    finally:
        other.close()
    assert seen == [(["daily_activity"], "2000-01-01", "2000-01-07")]


async def test_sync_recent_redacts_upstream_failure(demo_server, monkeypatch):
    async def fail(*_):
        raise RuntimeError("synthetic-secret")

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.setattr(server, "demo_mode", False)
    monkeypatch.setattr(server, "recent_sync_enabled", True)
    monkeypatch.setattr(server, "_recent_cloud_sync", fail)
    out = await call("sync_recent")
    assert out["error_code"] == "sync_failed" and "synthetic-secret" not in str(out)
    assert out["retry_after_seconds"] == 60
    assert (await call("sync_recent"))["error_code"] == "rate_limited"


async def test_recent_sync_separate_budget_and_short_failure_cooldown(demo_server, monkeypatch):
    import time

    now = 10000
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.setattr(server, "demo_mode", False)
    monkeypatch.setattr(server, "recent_sync_enabled", True)
    outcomes = iter([False, True, True])

    async def sync(*_):
        with pytest.raises(OSError), demo_server.sync_lock(DEMO_USER_ID, recent=True):
            pytest.fail("budget lock must cover the complete attempt")
        return next(outcomes)

    monkeypatch.setattr(server, "_recent_cloud_sync", sync)
    assert (await call("sync_recent"))["error_code"] == "sync_failed"
    now += 1
    limited = await call("sync_recent")
    assert (limited["error_code"], limited["retry_after_seconds"]) == ("rate_limited", 59)
    now += 59
    assert (await call("sync_recent"))["status"] == "ok"
    assert (await call("sync_recent"))["retry_after_seconds"] == 3600
    now += 3599
    assert (await call("sync_recent"))["retry_after_seconds"] == 1
    now += 1
    assert (await call("sync_recent"))["status"] == "ok"


def test_agent_config_example():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "mcp-server-config.example.json"
    conf = json.loads(path.read_text("utf-8"))["mcpServers"]["mi-fitness"]
    assert conf == {"command": "mi-fitness-mcp", "args": ["serve", "--agent", "--demo"]}
    local = json.loads(path.with_name("mcp-server-config.local.example.json").read_text("utf-8"))
    assert local["mcpServers"]["mi-fitness"] == {"command": "mi-fitness-mcp", "args": ["serve", "--agent"]}



async def test_recent_sync_binds_original_account_and_drops_credentials(demo_server, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from mi_fitness_mcp import auth

    cfg = SimpleNamespace(database_path=demo_server.db_path, region="cn")
    monkeypatch.setattr(server, "config", cfg)
    monkeypatch.setattr(server, "adapter", None)
    monkeypatch.setattr(server, "_lazy_credentials", None)
    monkeypatch.setattr(server, "sync_service", None)
    monkeypatch.setattr(auth, "load_default_account", lambda: (cfg, "different-user", "fixture"))
    args = server.query_service, ["sleep"], "2025-01-01", "2025-01-01"
    close = AsyncMock()

    async def run(data):
        assert server._lazy_credentials == (DEMO_USER_ID, "fixture")
        assert data == {"data_types": ["sleep"], "start_date": "2025-01-01", "end_date": "2025-01-01"}
        server.adapter = SimpleNamespace(close=close)
        return {"status": "partial"}

    monkeypatch.setattr(server, "_run_sync_data", run)
    assert not await server._recent_cloud_sync(*args)
    close.assert_not_awaited()
    monkeypatch.setattr(auth, "load_default_account", lambda: (cfg, DEMO_USER_ID, "fixture"))
    assert not await server._recent_cloud_sync(*args)
    close.assert_awaited_once()
    assert server._lazy_credentials is server.adapter is server.sync_service is None



async def test_report_chart_schema_limit_and_recovery(demo_server, monkeypatch):
    async def description():
        spec = next(t for t in await server.list_tools() if t.name == "get_period_report")
        field = spec.input_schema["properties"]["chart_metric"]
        desc = field["anyOf"][0]["description"]
        if server.agent_mode:
            assert field["description"] == desc
        return desc

    args = {"start_date": "2025-01-01", "end_date": "2025-02-01", "chart_metric": "steps"}
    assert "366" in await description()
    assert (await call("get_period_report", args))["status"] == "ok"
    monkeypatch.setattr(server, "agent_mode", True)
    message = await description()
    assert "31" in message and "366" not in message and "query_metric_series" in message
    series = next(t for t in await server.list_tools() if t.name == "query_metric_series")
    field = series.input_schema["properties"]["granularity"]
    assert field["description"] == field["anyOf"][0]["description"]
    assert all(x in field["description"] for x in ("31", "104", "60", "summary"))
    for detail in ("summary", "compact", "full"):
        error = await call("get_period_report", {**args, "detail": detail})
        assert error["error_code"] == "invalid_argument" and "query_metric_series" in error["error"]
        assert "省略 chart_metric" in error["error"]
    assert (await call("get_period_report", {**args, "end_date": "2025-01-31"}))["status"] == "ok"
    assert (await call("get_period_report", {**args, "chart_metric": None}))["status"] == "ok"
    monkeypatch.setattr(server, "agent_mode", False)
    assert "366" in await description()


async def test_agent_text_has_comparison_dates_values_and_insufficient_evidence(fixed_agent_day, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    for name in ("get_health_context", "get_period_report"):
        params = SimpleNamespace(name=name, arguments={
            "start_date": "2025-12-08", "end_date": "2025-12-14", "metrics": ["steps"], "detail": "summary",
        })
        response = await server._on_call_tool(None, params)
        data = response.structured_content["data"]
        text = response.content[0].text
        previous = data["previous_period"]
        assert previous["start_date"] in text and previous["end_date"] in text
        assert response.structured_content["timezone"] in text
        if name == "get_health_context":
            assert data["baseline_period"]["start_date"] in text
            value = data["metrics"]["steps"]["previous_value"]
        else:
            value = data["previous_metrics"]["avg_daily_steps"]
        assert value is not None and f"上期={value}" in text

    params = SimpleNamespace(name="get_anomalies", arguments={"days": 7, "end_date": "2001-01-08", "metrics": ["steps"]})
    response = await server._on_call_tool(None, params)
    assert not response.is_error and "证据不足" in response.content[0].text


async def test_agent_compact_coverage_anomaly_text_and_default_yesterday(fixed_agent_day, monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp.constants import HEALTH_CONTEXT_METRICS

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    insight = next(t for t in await server.list_tools() if t.name == "get_personal_insights")
    assert "end_date" not in insight.input_schema.get("required", [])
    assert (await call(insight.name))["data"]["date"] == "2025-12-20"
    params = SimpleNamespace(name="get_health_context", arguments={
        "days": 7, "end_date": "2025-12-14", "metrics": list(HEALTH_CONTEXT_METRICS),
    })
    response = await server._on_call_tool(None, params)
    compact = response.structured_content["data"]
    cached = (await call(params.name, params.arguments))["data"]
    assert len(server._serialize(response.structured_content).encode()) < 6000
    for k, ev in compact["evidence"].items():
        for field in ("quality", "data_through", "coverage", "unit"):
            assert ev[field] == cached["evidence"][k][field]
        assert compact["metrics"][k].get("change_pct") == cached["metrics"][k].get("change_pct")
    assert "coverage" in cached["baseline_evidence"]["steps"]
    assert "coverage" not in compact["baseline_evidence"]["steps"]
    today = SimpleNamespace(name=params.name, arguments={**params.arguments, "end_date": "2025-12-21"})
    live = (await server._on_call_tool(None, today)).structured_content
    data = live["data"]
    assert len(server._serialize(live).encode()) < 6000
    assert data["period"]["in_progress_days"] == 1 and data["period"]["future_days"] == 0
    assert data["period"]["denominator_days"] == 6
    assert set(data["comparison"]["full_period_metrics"]) == {"sleep", "weight"}
    assert data["comparison"]["metric_periods"]["workouts"]["period"]["days"] == 4
    assert data["evidence"]["workouts"]["coverage"]["denominator_days"] == 4
    assert data["metrics"]["steps"]["comparison_value"] is not None
    full = await server._on_call_tool(None, SimpleNamespace(name=params.name, arguments={**today.arguments, "detail": "full"}))
    raw = full.structured_content["data"]
    for key, item in data["metrics"].items():
        assert item.get("comparison_value", item["value"]) == raw["metrics"][key]["comparison_value"]
        assert item.get("change_pct") == raw["metrics"][key].get("change_pct")
        assert item["stale"] == raw["evidence"][key]["stale"]
        assert data["evidence"][key]["coverage"]["observed_days"] == raw["evidence"][key]["coverage"]["observed_days"]
    assert "sleep" in raw and "sleep" not in data
    assert "field_coverage" in compact["evidence"]["workouts"]["fields"]["workout_kcal"]
    monkeypatch.setenv("MI_FITNESS_MCP_TEXT", "json")
    assert json.loads((await server._on_call_tool(None, params)).content[0].text) == response.structured_content
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT")
    anomaly = {"metric": "heart_rate", "deviation_pct": 19.0, "observed_days": 1}
    monkeypatch.setattr(server.query_service, "get_anomalies", lambda **_: {"anomalies": [anomaly]})
    response = await server._on_call_tool(None, SimpleNamespace(name="get_anomalies", arguments={"days": 1}))
    assert "heart_rate +19%（观测 1 天）" in response.content[0].text


async def test_agent_range_coverage_distinguishes_empty_partial_and_no_evidence(demo_server, monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp import __version__, build_commit
    from mi_fitness_mcp.models import DailyActivity

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    db = demo_server
    uid = "fixture"
    monkeypatch.setattr(server, "query_service", AnalyticsService(db, uid))
    first, last = "2024-03-01", "2024-03-03"
    db.upsert_with_cursor("spo2", [], uid, completed=(first, last))
    db.upsert_with_cursor("heart_rate", [], uid, completed=(first, first))
    db.upsert_with_cursor("heart_rate", [], uid, completed=(last, last))
    db.upsert_with_cursor("workouts", [], "other", completed=(first, last))
    base = DailyActivity(id=first, date=first, provider="mi_fitness", source_type="cloud_session",
                         user_id=uid, steps=0, distance_m=0, active_kcal=10)
    db.upsert("daily_activity", [
        base, base.model_copy(update={"id": last, "date": last, "steps_recorded": False}),
        base.model_copy(update={"id": "outside", "date": "2024-03-04", "steps": 123}),
    ])
    types = ["spo2", "heart_rate", "workouts", "daily_activity"]
    params = SimpleNamespace(name="get_data_coverage", arguments={
        "data_types": types, "include_fields": True, "start_date": first, "end_date": last,
    })
    response = await server._on_call_tool(None, params)
    assert not response.is_error
    data = response.structured_content["data"]
    assert data["runtime"] == {"version": __version__, "build_commit": build_commit()}
    rows = {r["data_type"]: r for r in data["coverage"]}
    assert set(rows) == set(types) == set(data["evidence"])
    assert rows["spo2"]["record_count"] == 0 and rows["spo2"]["last_date"] is None
    assert rows["daily_activity"]["record_count"] == 2 and rows["daily_activity"]["field_counts"]["steps"] == 1
    assert data["evidence"]["daily_activity"]["coverage"]["missing_days"] == 1
    ev = data["evidence"]
    assert ev["spo2"]["sync"] == {
        "synced_days": 3, "eligible_days": 3, "closed_days": 3, "last_synced_date": last, "status": "complete",
    }
    assert ev["spo2"]["quality"] == "empty" and ev["spo2"]["coverage"]["observed_days"] == 0
    assert ev["heart_rate"]["sync"]["status"] == "partial" and ev["heart_rate"]["sync"]["synced_days"] == 2
    assert ev["workouts"]["sync"]["status"] == "unknown" and ev["workouts"]["sync"]["last_synced_date"] is None
    text = response.content[0].text
    assert "同步 3/3" in text and "暂无逐日同步凭据" in text and "无本地记录" in text
    assert "2 条" in text and "steps=1" in text and "字段" in text
    narrowed = await call(params.name, {**params.arguments, "start_date": last, "data_types": ["daily_activity"]})
    assert narrowed["data"]["coverage"][0]["field_counts"]["steps"] == 0
    assert len(narrowed["data"]["coverage"]) == 1
    db.upsert_with_cursor("heart_rate", [], uid, completed=(first, last))
    refreshed = (await call(params.name, params.arguments))["data"]
    assert refreshed["evidence"]["heart_rate"]["sync"]["status"] == "complete"
    monkeypatch.setenv("MI_FITNESS_MCP_TEXT", "json")
    compat = await server._on_call_tool(None, params)
    assert json.loads(compat.content[0].text) == compat.structured_content
    legacy = (await call(params.name, {"data_types": types}))["data"]
    assert len(legacy["coverage"]) == 1 and legacy["coverage"][0]["record_count"] == 3
    assert "sync" not in legacy["evidence"]["daily_activity"]


async def test_coverage_bounds_and_all_history_text(demo_server, monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp.models import DailyActivity
    from mi_fitness_mcp.services import query_service

    name = "get_data_coverage"
    start, today, tomorrow = "2024-03-01", "2024-03-02", "2024-03-03"
    uid = "calendar"
    monkeypatch.setattr(server, "query_service", AnalyticsService(demo_server, uid))
    monkeypatch.setattr(query_service, "local_today_str", lambda: today)
    base = DailyActivity(id=today, date=today, provider="mi_fitness", source_type="cloud_session",
                         user_id=uid, steps=0, distance_m=0, active_kcal=0)
    demo_server.upsert_with_cursor("daily_activity", [base, base.model_copy(update={"id": tomorrow, "date": tomorrow})],
                                   uid, completed=(start, tomorrow))
    for agent in (False, True):
        monkeypatch.setattr(server, "agent_mode", agent)
        for args in [{"start_date": start}, {"end_date": today}, {"start_date": tomorrow, "end_date": today},
                     {"start_date": "", "end_date": start}]:
            assert (await call(name, args))["error_code"] == "invalid_argument"
    args = {"start_date": start, "end_date": tomorrow, "data_types": ["daily_activity"]}
    data = (await call(name, args))["data"]
    assert data["coverage"][0]["record_count"] == 1
    ev = data["evidence"]["daily_activity"]
    assert ev["coverage"]["future_days"] == 1 and ev["coverage"]["missing_days"] == 1
    assert ev["sync"]["eligible_days"] == ev["sync"]["synced_days"] == 2
    future = (await call(name, {**args, "start_date": tomorrow}))["data"]["evidence"]["daily_activity"]
    assert future["sync"]["status"] == "future" and future["sync"]["eligible_days"] == 0
    assert future["quality"] == "future" and not future["stale"]
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    result = await server._on_call_tool(None, SimpleNamespace(name=name, arguments={**args, "start_date": tomorrow}))
    assert "未来 1 天不计" in result.content[0].text and "0/0" not in result.content[0].text
    response = await server._on_call_tool(None, SimpleNamespace(name=name, arguments={}))
    assert "daily_activity" in response.content[0].text.split(today)[0]
    assert response.structured_content["data"]["runtime"]["build_commit"] in response.content[0].text


async def test_agent_text_shows_observations_and_real_bucket_bounds(demo_server, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from mi_fitness_mcp.models import DailyActivity, SleepSession, SleepStage

    # Sat/Sun + Mon: the last partial week must not weigh as much as the other two days.
    common = {"user_id": DEMO_USER_ID, "provider": "mi_fitness", "source_type": "cloud_session"}
    dates = ["2000-05-06", "2000-05-07", "2000-05-08"]
    for i, day in enumerate(dates):
        end = datetime.fromisoformat(f"{day}T08:00:00+08:00")
        mins = 480 if i == 2 else 360
        demo_server.upsert("sleep", [SleepSession(
            **common, id=day, sleep_id=day, start_at=end.replace(hour=8 - mins // 60), end_at=end,
            duration_minutes=mins, time_asleep_minutes=mins, time_awake_minutes=0,
        )])
        demo_server.upsert("daily_activity", [DailyActivity(
            **common, id=day, date=day, steps=i * 100, distance_m=0, active_kcal=0,
        )])
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    window = {"start_date": dates[0], "end_date": dates[-1]}

    async def ask(name="query_metric_series", **args):
        reply = await server._on_call_tool(None, SimpleNamespace(name=name, arguments=args))
        assert not reply.is_error
        return reply.structured_content["data"], reply.content[0].text

    for detail in ("compact", "full"):
        data, text = await ask(**window, metric="sleep_minutes", granularity="week", detail=detail)
        assert data["count"] == 2 and "360" in text and "480" in text and "min" in text
        assert "2000-05-06–2000-05-07" in text and "2000-05-01" not in text
    _, text = await ask(**window, metric="steps")
    assert "2000-05-06=0" in text and "2000-05-08=200" in text
    _, text = await ask(**window, metric="total_sleep_minutes")
    assert "全天总睡眠" in text and "无主睡眠" not in text
    for granularity in ("day", "week", "month"):
        data, text = await ask(**window, metric="sleep_minutes", granularity=granularity, detail="summary")
        assert data["summary"]["avg"] == 400 and data["summary"]["avg_weighting"] == "day"
        assert "按有效日等权" in text
    data, text = await ask(**window, metric="steps", detail="summary", granularity="week")
    assert data["summary"]["avg"] == 150 and data["summary"]["avg_weighting"] == "bucket"
    assert "按周期等权" in text and "周合计" in text and "2000-05-01" not in text
    assert "2000-05-06–2000-05-07（2 天）" in text and "2000-05-08–2000-05-08（1 天）" in text
    assert data["granularity"] == "week" and data["bucket_aggregation"] == "sum"
    data, _ = await ask(**window, metric="steps", detail="summary", granularity="week", aggregation="avg")
    assert data["summary"]["avg"] == 100 and data["summary"]["avg_weighting"] == "day"
    _, text = await ask("get_health_context", **window, metrics=["sleep"], compare="none")
    assert "分期 0/3" in text and "未知" in text
    _, text = await ask("get_personal_insights", end_date=dates[-1], metrics=["sleep", "stress"])
    assert "0 对，配对不足" in text and "r=" not in text
    _, text = await ask("get_personal_insights", end_date=dates[-1], metrics=["steps"])
    assert "2000-05-08" in text and "200" in text and "2000-05-07" in text

    # A staged nap counts towards all-day evidence, not main-night coverage.
    day = "2000-05-09"
    demo_server.upsert("sleep", [SleepSession(
        **common, id=day, sleep_id=day, start_at=f"{day}T13:00:00+08:00", end_at=f"{day}T13:30:00+08:00",
        duration_minutes=30, time_asleep_minutes=30, time_awake_minutes=0, is_nap=True,
        stages=[SleepStage(stage="light", minutes=30)],
    )])
    data, text = await ask("get_health_context", start_date=day, end_date=day, metrics=["sleep"],
                           sleep_scope="total", compare="none")
    assert data["metrics"]["sleep"]["value"] == 30
    assert data["evidence"]["sleep"]["stage_nights"] == 0
    assert data["evidence"]["sleep"]["total_stage_days"] == 1
    assert "分期 1/1 天" in text and "分期 0/1 晚" not in text
    assert "无主睡眠" in text


async def test_agent_current_only_report_and_explicit_dates(demo_server, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "agent_mode", True)
    schemas = {t.name: t.input_schema["properties"] for t in await server.list_tools()}
    assert "default" not in schemas["get_health_context"]["days"]  # Hosts inject defaults even with start_date.
    assert schemas["get_period_report"]["compare"]["default"] == "previous_period"
    args = {"start_date": "0001-01-01", "end_date": "0001-01-02", "compare": "none", "chart_metric": "steps"}
    for detail in ("summary", "compact", "full"):
        result = await server._on_call_tool(None, SimpleNamespace(
            name="get_period_report", arguments={**args, "detail": detail},
        ))
        assert not result.is_error
        data = result.structured_content["data"]
        assert not {"previous_metrics", "previous_period", "comparison"} & data.keys()
        assert data["daily"]["steps"]["current"] == [None, None]
        assert not data["daily"]["steps"].get("previous")
        assert "上期" not in result.content[0].text


async def test_agent_sleep_audit_text_matches_filtered_data(fixed_agent_day, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    prompt = await server._on_get_prompt(None, SimpleNamespace(name="sleep_audit", arguments={"days": "7"}))
    instructions = prompt.messages[0].content.text
    assert 'days=7' in instructions and 'metrics=["sleep"]' in instructions and 'compare="none"' in instructions
    assert "stress" not in instructions and "workouts" not in instructions
    args = {"days": 7, "metrics": ["sleep"], "detail": "full", "include_baseline": False,
            "compare": "none", "sleep_scope": "main"}
    params = SimpleNamespace(name="get_health_context", arguments=args)
    reply = await server._on_call_tool(None, params)
    data = reply.structured_content["data"]
    assert set(data["metrics"]) == {"sleep"}
    assert not {"associations", "baseline_period", "previous_period"}.intersection(data)
    sleep = data["sleep"]
    text = reply.content[0].text
    assert sleep["avg_bedtime"] in text and sleep["avg_wake_time"] in text
    assert f'不足 6 小时 {sleep["short_nights_under_6h"]}/{sleep["nights"]} 晚' in text
    assert "stress" not in text
    for override in ({"sleep_scope": "total"}, {"detail": "compact"}, {"end_date": "2000-01-01"}):
        params.arguments = args | override
        reply = await server._on_call_tool(None, params)
        assert not reply.is_error and "不足 6 小时" not in reply.content[0].text

    params = SimpleNamespace(name="get_personal_insights", arguments={"metrics": ["sleep", "stress", "workouts"]})
    reply = await server._on_call_tool(None, params)
    text = reply.content[0].text
    pairs = reply.structured_content["data"]["associations"]
    assert len(pairs) == 2 and "次日" in text and "不代表因果" in text and "steps" not in text
    for pair in pairs:
        assert pair["pearson_r"] is not None and f'{pair["pairs"]} 对，r={pair["pearson_r"]}' in text


async def test_agent_total_sleep_baseline_includes_naps_and_keeps_main_separate(demo_server, monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp.models import SleepSession

    records = []
    for i in range(1, 32):
        day = f"2000-05-{i:02}"
        for nap, start, end, minutes in [(False, "01:00", "08:00", 420), (True, "13:00", "13:30", 30)]:
            sid = f"{day}-{start}"
            records.append(SleepSession(
                user_id=DEMO_USER_ID, provider="mi_fitness", source_type="cloud_session",
                id=sid, sleep_id=sid, start_at=f"{day}T{start}:00+08:00", end_at=f"{day}T{end}:00+08:00",
                duration_minutes=minutes, time_asleep_minutes=minutes, time_awake_minutes=0, is_nap=nap,
            ))
    demo_server.upsert("sleep", records)
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    args = {"days": 1, "end_date": "2000-05-31", "metrics": ["sleep", "stress"], "detail": "full"}
    for scope, minutes, series in (("main", 420, "sleep_minutes"), ("total", 450, "total_sleep_minutes")):
        params = SimpleNamespace(name="get_health_context", arguments=args | {"sleep_scope": scope})
        reply = await server._on_call_tool(None, params)
        data = reply.structured_content["data"]
        metric = data["metrics"]["sleep"]
        assert metric["value"] == metric["baseline_mean"] == minutes
        assert metric["baseline_delta"] == 0 and "baseline_delta=0" in reply.content[0].text
        assert set(data["baseline_evidence"]) == {series, "stress"}
        assert data["associations"][0]["left"] == series


@pytest.mark.parametrize("agent", [False, True])
async def test_range_typo_cannot_silently_expand_to_thirty_days(demo_server, monkeypatch, agent):
    monkeypatch.setattr(server, "agent_mode", agent)
    tool = next(t for t in await server.list_tools() if t.name == "get_health_context")
    assert tool.input_schema["additionalProperties"] is False
    params = {"end_date": "2026-05-02", "metrics": ["steps"], "compare": "none"}
    for arg in ("start_data", "startDate"):
        typo = await call("get_health_context", {**params, arg: "2026-05-01"})
        assert typo["error_code"] == "invalid_argument"
    correct = await call("get_health_context", {**params, "start_date": "2026-05-01"})
    assert correct["data"]["period"]["days"] == 2
