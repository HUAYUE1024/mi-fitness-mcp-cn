"""MCP server: tool registry, schema sanity and the new analytics tools on demo data."""

import json

import pytest

from mi_fitness_mcp import server
from mi_fitness_mcp.demo import DEMO_USER_ID, generate_demo_data
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.storage import Database

EXPECTED_TOOLS = {
    "get_connection_status", "sync_data", "get_sync_status", "get_profile", "get_daily_summary",
    "query_metric_series", "query_heart_rate", "query_body_measurements", "query_sleep",
    "query_workouts", "query_spo2", "query_stress", "query_abnormal_heart_beat", "get_data_coverage",
    "get_health_overview", "get_period_report", "get_sleep_summary", "get_heart_rate_summary",
    "get_personal_records", "find_data_gaps",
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
    assert await call("get_health_overview") == {"status": "error", "error": "fixture database unavailable"}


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
    args = {"start_date": "2025-04-01", "end_date": "2025-04-02"}
    server.clear_caches()
    with ThreadPoolExecutor(max_workers=2) as pool:
        monkeypatch.setattr(server, "_query_pool", pool)
        tasks = [asyncio.create_task(server.call_tool("get_heart_rate_summary", {**args, "force_refresh": True}))
                 for _ in range(4)]
        try:
            assert await asyncio.to_thread(started.wait, 5)
            assert len(calls) == 2
            assert main_thread not in calls
        finally:
            release.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert len(calls) == 4 and len(set(calls)) == 2
        cached = await server.call_tool("get_heart_rate_summary", args)
        assert cached[0].text in [r[0].text for r in outcomes] and len(calls) == 4
    server.clear_caches()


@pytest.mark.asyncio
async def test_mcp_v2_version_and_english_tool_schemas():
    from mi_fitness_mcp import __version__

    assert server.app.server_info.version == __version__
    for t in await server.list_tools():
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in (t.description or "")), t.name
        for prop_name, prop in t.input_schema["properties"].items():
            desc = prop.get("description", "")
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in desc), f"{t.name}.{prop_name}"
