"""REST API: auth gate, key lifecycle guards, analytics endpoints (demo database, no network)."""

import asyncio
import csv
import io
import json
import threading
import time
from collections import OrderedDict
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import auth
from mi_fitness_mcp import config as config_module
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _auth as auth_routes
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.api import _queries as query_routes
from mi_fitness_mcp.api import _sync as sync_routes
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.demo import DEMO_USER_ID, generate_demo_data
from mi_fitness_mcp.services.sync_service import SyncInProgressError, SyncService
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database


def test_context_overflow_warns_without_evicting_active_syncs(caplog):
    cap = api_context.MAX_USER_CONTEXTS
    contexts = OrderedDict((i, api_context.UserContext("synthetic", "cn", sync_running=True)) for i in range(cap + 1))
    state = SimpleNamespace(contexts=contexts, retired_contexts=[])
    assert api_context._evict_excess_contexts_locked(state) == []
    assert len(state.contexts) == cap + 1 and state.retired_contexts == []
    assert len(caplog.records) == 1 and f"{cap + 1} > {cap}" in caplog.text


@pytest.fixture(autouse=True)
def local_test_access(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.delenv("MI_FITNESS_ADMIN_VIA_PROXY", raising=False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)
    monkeypatch.setattr("keyring.get_keyring", lambda: SimpleNamespace())
    monkeypatch.setattr(auth_routes, "_login_device_id", lambda: "A" * 16)
    db_path = tmp_path / "api.db"
    generate_demo_data(Database(db_path), days=30)
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.setattr(config_module, "get_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(api_context, "demo_database", lambda: Database(db_path))
    defaults = {}
    monkeypatch.setattr(auth, "load_secret", lambda key, **_: defaults.get(key))
    monkeypatch.setattr(auth, "store_secrets", lambda items: defaults.update(items) or True)

    def delete_default(keys):
        for key in keys:
            defaults.pop(key, None)

    monkeypatch.setattr(auth, "delete_secrets", delete_default)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    secret_store: dict[str, str] = {}
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda k, t: (secret_store.__setitem__(k, t) or True))
    monkeypatch.setattr(api_context, "delete_api_key_secret", lambda k: secret_store.pop(k, None))
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda k: secret_store.get(k))
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        c.headers["X-Admin-Key"] = "test-admin"
        yield c


def window(client):
    last = client.get("/api/coverage").json()["data"][0]["last_date"]
    return {"start_date": last[:8] + "01", "end_date": last}


def test_demo_status_and_root(client):
    assert client.get("/api/status").json()["mode"] == "demo"
    assert "steps" in client.get("/").json()["metrics"]


def test_coverage_window_is_opt_in_and_cannot_fall_back_to_all_time(client):
    key = {"data_types": "heart_rate", "include_fields": True}
    bad = client.get("/api/coverage", params={"data_types": ["heart_rate", "heartrate"]})
    assert bad.status_code == 400
    all_time = client.get("/api/coverage", params=key).json()["data"]
    assert len(all_time) == 1 and "sync" not in all_time[0] and all_time[0]["record_count"] > 0
    start, end = "1900-01-01", "1900-01-07"
    assert client.get("/api/coverage", params={**key, "start_date": start}).status_code == 400
    args = {**key, "start_date": start, "end_date": end}
    row, = client.get("/api/coverage", params=args).json()["data"]
    assert row["record_count"] == row["field_counts"]["bpm"] == 0
    assert row["last_date"] is None and row["sync"] == {
        "status": "unknown", "synced_days": 0, "closed_days": 0, "eligible_days": 7, "last_synced_date": None,
    }
    assert client.get("/api/coverage", params=key).json()["data"] == all_time


def test_report_chart_and_field_coverage_are_opt_in_and_cache_isolated(client):
    w = window(client)
    report = client.get("/api/report", params=w).json()["data"]
    assert "daily" not in report
    for metric in ("steps", "workout_minutes", "avg_heart_rate", "sleep_minutes"):
        chart = client.get("/api/report", params={**w, "chart_metric": metric}).json()["data"]
        daily = chart.pop("daily")
        assert set(daily) == {metric}
        assert chart["metrics"].items() < report["metrics"].items()
        if metric == "sleep_minutes":
            assert set(chart["metrics"]) == {"avg_sleep_minutes"}
            assert set(chart["coverage"]["current"]) == {"sleep_days"}
        assert len(daily[metric]["previous"]) == len(daily[metric]["current"]) == report["period"]["days"]
    assert client.get("/api/report", params={**w, "chart_metric": "bpm"}).status_code == 400
    assert client.get("/api/report", params={**w, "metric": "sleep"}).status_code == 400
    scoped = client.get("/api/report", params={**w, "metrics": "sleep,steps"}).json()["data"]
    assert set(scoped["metrics"]) == {"avg_sleep_minutes", "avg_daily_steps", "total_steps", "days_with_activity"}
    assert client.get("/api/report", params=w).json()["data"] == report
    row, = client.get("/api/coverage?data_types=heart_rate&include_fields=true").json()["data"]
    assert row["field_counts"] == {"bpm": row["record_count"]}
    assert "field_counts" not in client.get("/api/coverage?data_types=heart_rate").json()["data"][0]


def test_dashboard_matches_separate_reads_with_scoped_cache(client, monkeypatch):
    from mi_fitness_mcp.models import DailyActivity

    w = window(client)
    response = client.get("/api/dashboard", params=w)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    bundle = response.json()["data"]
    assert bundle["overview"] == client.get("/api/overview", params={"date": w["end_date"]}).json()["data"]
    assert bundle["report"] == client.get("/api/report", params=w).json()["data"]
    assert set(bundle["series"]) == {"steps", "resting_heart_rate", "sleep_minutes", "spo2", "stress"}
    for metric, points in bundle["series"].items():
        original = client.get("/api/metric-series", params={**w, "metric": metric}).json()
        assert points == original["data"]
        assert bundle["evidence"][metric] == original["evidence"][metric]

    db = client.app.state.db
    key = auth_routes._create_key_record(db, "other", "fixture", "cn", None)
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda _: "fixture")
    headers = {"X-API-Key": key}
    other = client.get("/api/dashboard", params=w, headers=headers).json()["data"]
    assert other["overview"]["today"] is None and not any(other["series"].values())
    screen = {**w, "compact": True}
    assert client.get("/api/dashboard", params=screen, headers=headers).json()["data"]["report"]["metrics"] == {
        "avg_daily_steps": None, "avg_stress": None, "min_spo2": None,
    }
    db.upsert("daily_activity", [
        DailyActivity(id="d", date=w["end_date"], steps=42, user_id="other",
                      provider="mi_fitness", source_type="cloud_session", distance_m=30, active_kcal=1),
    ])
    updated = client.get("/api/dashboard", params=w, headers=headers).json()["data"]
    assert updated["series"]["steps"] == [{"date": w["end_date"], "value": 42}]
    refreshed = client.get("/api/dashboard", params=screen, headers=headers).json()["data"]
    assert refreshed["report"]["metrics"]["avg_daily_steps"] == 42
    assert client.get("/api/dashboard", params=w).json()["data"] == bundle
    assert client.get("/api/dashboard", params={**w, "end_date": "1900-01-01"}).status_code == 400


def test_compact_dashboard_skips_report_and_shares_chart_reads(client, monkeypatch):
    w = window(client)
    state = client.app.state
    calls, aggregate = [], state.db.aggregate

    def counted(kind, uid, first, last, *args, **kwargs):
        if kind in ("stress", "spo2") and (first, last) == (w["start_date"], w["end_date"]):
            calls.append((kind, kwargs.get("group")))
        return aggregate(kind, uid, first, last, *args, **kwargs)

    monkeypatch.setattr(state.db, "aggregate", counted)
    with monkeypatch.context() as patch:
        patch.setattr(state.default_context.query_service, "get_period_report",
                      lambda *a, **kw: pytest.fail("compact must not compute the previous period"))
        response = client.get("/api/dashboard", params={**w, "compact": "true"})
    # The complete dashboard still needs past-period metrics, but the
    # current period should reuse the daily rows already in the query cache.
    full = client.get("/api/dashboard", params=w)
    assert sorted(calls) == [("spo2", "day"), ("stress", "day")]
    assert len(response.content) < len(full.content)
    compact, original = response.json()["data"], full.json()["data"]
    for name in ("overview", "series", "evidence"):
        assert compact[name] == original[name]
    assert compact["report"] == {"metrics": {
        k: original["report"]["metrics"][k] for k in ("avg_daily_steps", "min_spo2", "avg_stress")
    }}
    assert "associations" in original["personal"]
    assert compact["personal"] == {
        k: {"steps": original["personal"][k]["steps"]} for k in ("baseline", "evidence")
    }
    assert client.get("/api/dashboard", params={**w, "compact": True, "end_date": "1900-01-01"}).status_code == 400


def test_analytics_endpoints_return_data(client):
    # A single month-to-date day can legitimately contain no completed night.
    extent = client.get("/api/coverage").json()["data"][0]
    w = {"start_date": extent["first_date"], "end_date": extent["last_date"]}
    assert client.get("/api/overview").json()["data"]["date"]
    assert client.get("/api/report", params=w).json()["data"]["metrics"]["total_steps"] >= 0
    summary = client.get("/api/sleep-summary", params=w).json()["data"]
    assert summary["nights"] > 0 and "daily" not in summary
    daily = client.get("/api/sleep-summary", params={**w, "include_daily": True}).json()["data"]["daily"]
    assert len(daily) == summary["nights"]
    assert round(sum(p["value"] for p in daily) / len(daily)) == summary["avg_asleep_minutes"]
    assert client.get("/api/heart-rate-summary", params=w).json()["data"]["days"]
    assert client.get("/api/records").json()["data"]["step_goal"] == 8000
    assert client.get("/api/gaps", params=w).json()["count"] == 5


async def test_seven_day_steps_evidence_agrees_across_cloud_storage_rest_and_mcp(tmp_path, monkeypatch):
    from mi_fitness_mcp import server
    from mi_fitness_mcp.services.analytics import AnalyticsService

    start, end = "2026-04-06", "2026-04-12"
    interval = {"start_date": start, "end_date": end}
    path = tmp_path / "trusted-week.db"
    adapter = MiFitnessCloudAdapter(user_id=DEMO_USER_ID, region="cn")
    adapter._connected, adapter._client = True, object()
    adapter._available_types = ["daily_activity"]

    def row(day, value):
        return {
            "time": int(datetime.fromisoformat(f"{day}T12:00:00+08:00").timestamp()),
            "zone_offset": 28_800, "sid": "fixture", "value": value,
        }

    async def request(_base, _path, payload):
        rows = (
            [row(start, {"steps": 0}), row("2026-04-07", {"steps": 6000}), row(end, {"steps": -1})]
            if payload["key"] == "steps" else [row(end, {"calories": 50})]
        )
        return {"data_list": rows, "has_more": False}

    monkeypatch.setattr(adapter, "_request", request)
    writer = Database(path)
    try:
        result = await SyncService(adapter, writer).sync_many(["daily_activity"], start, end)
        assert result["status"] == "ok" and result["records_added"] == 3
        assert writer.query(
            "daily_activity", DEMO_USER_ID, start, end, columns=("date", "steps_recorded"),
        ) == [
            {"date": start, "steps_recorded": 1}, {"date": "2026-04-07", "steps_recorded": 1},
            {"date": end, "steps_recorded": 0},
        ]
    finally:
        writer.close()
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setattr(api_context, "demo_database", lambda: Database(path))
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as http:
        overview = http.get("/api/overview", params={"date": end}).json()["data"]
        report = http.get("/api/report", params=interval).json()["data"]
        days = http.get("/api/summary", params=interval).json()["data"]
        assert [(d["date"], d["steps"]) for d in days] == [(start, 0), ("2026-04-07", 6000), (end, None)]
        assert overview["today"]["active_kcal"] == 50 and overview["today"]["steps"] is None
        week, coverage = overview["last_7_days"], report["coverage"]["current"]
        assert (week["avg_steps"], week["days_with_data"], week["missing_days"]) == (3000, 2, 5)
        screen = http.get("/api/dashboard", params={**interval, "compact": True}).json()["data"]
        assert screen["report"]["metrics"]["avg_daily_steps"] == 3000
        assert screen["evidence"]["steps"]["coverage"]["missing_days"] == 5
        assert (report["metrics"]["avg_daily_steps"], coverage["steps_days"], coverage["steps_missing_days"]) == (3000, 2, 5)
        trend = http.get("/api/metric-series", params={
            **interval, "metric": "steps", "granularity": "week", "aggregation": "avg",
        }).json()
        series = trend["data"]
        assert series == [{"date": start, "value": 3000, "observed_days": 2, **interval}]
        assert trend["count"] == 1
        assert trend["evidence"]["steps"] == report["evidence"]["avg_daily_steps"]
        export = {**interval, "data_type": "daily_activity"}
        assert [row["steps"] for row in http.get("/api/export", params={**export, "format": "json"}).json()["data"]] == [0, 6000, None]
        text = http.get("/api/export", params={**export, "format": "csv"}).text
        assert [row["steps"] for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff")))] == ["0", "6000", ""]
        monkeypatch.setattr(server, "query_service", AnalyticsService(http.app.state.db, DEMO_USER_ID))
        for name, args, expected, metric in (
            ("get_health_overview", {"date": end}, overview, "avg_steps"),
            ("get_period_report", interval, report, "avg_daily_steps"),
            ("query_metric_series", {**interval, "metric": "steps", "granularity": "week", "aggregation": "avg"},
             {"metric": "steps", "series": series, "count": 1}, "steps"),
        ):
            response = await server._on_call_tool(None, SimpleNamespace(name=name, arguments=args))
            assert not response.is_error and response.structured_content == json.loads(response.content[0].text)
            data = response.structured_content["data"]
            assert {k: data[k] for k in expected} == expected
            assert {k: data["evidence"][metric][k] for k in (*interval, "data_through", "unit", "coverage")} == {
                **interval, "data_through": "2026-04-07", "unit": "steps/day",
                "coverage": {"days_in_range": 7, "observed_days": 2, "missing_days": 5, "ratio": 2 / 7},
            }
        for args, is_error in (
            ({"metric": "steps", "start_date": "2026-04-08", "end_date": end}, False),
            ({"metric": "invalid", **interval}, True),
        ):
            response = await server._on_call_tool(None, SimpleNamespace(name="query_metric_series", arguments=args))
            assert response.is_error == is_error
            assert response.structured_content == json.loads(response.content[0].text)
            if not is_error:
                data = response.structured_content["data"]
                assert data["count"] == 0 and data["series"] == []
                assert data["evidence"]["steps"]["data_through"] is None
                assert data["evidence"]["steps"]["coverage"]["missing_days"] == 5
                rest = http.get("/api/metric-series", params=args).json()
                assert rest["data"] == [] and rest["count"] == 0
                assert rest["evidence"] == data["evidence"]


async def test_resting_series_never_substitutes_passive_samples_for_rest_and_mcp(client, monkeypatch):
    from mi_fitness_mcp import server
    from mi_fitness_mcp.models import HeartRateSample
    from mi_fitness_mcp.services.analytics import AnalyticsService

    day = "2000-05-01"
    db = client.app.state.db
    db.upsert("heart_rate", [
        HeartRateSample(id="passive", timestamp=day + "T10:00:00+08:00", bpm=75,
                        provider="mi_fitness", source_type="cloud_session", user_id=DEMO_USER_ID),
    ])
    monkeypatch.setattr(server, "query_service", AnalyticsService(db, DEMO_USER_ID))
    args = {"metric": "resting_heart_rate", "start_date": day, "end_date": day}
    rest = client.get("/api/metric-series", params=args).json()
    assert rest["data"] == []
    assert rest["evidence"]["resting_heart_rate"]["source"] == "none"
    avg = client.get("/api/metric-series", params={**args, "metric": "avg_heart_rate"}).json()
    assert avg["data"] == [{"date": day, "value": 75}]
    ctx = server.query_service.get_health_context(metrics=["heart_rate"], start_date=day, end_date=day, compare="none")
    assert ctx["metrics"]["heart_rate"]["value"] is None
    assert ctx["metrics"]["heart_rate"]["avg_heart_rate"] == 75
    assert ctx["evidence"]["heart_rate"]["fields"]["avg_heart_rate"]["coverage"]["observed_days"] == 1
    assert ctx["gaps"][0]["missing_days"] == 1
    result = await server._on_call_tool(None, SimpleNamespace(name="query_metric_series", arguments=args))
    assert not result.is_error and result.structured_content == json.loads(result.content[0].text)
    assert result.structured_content["data"]["evidence"] == rest["evidence"]
    assert client.get("/api/overview", params={"date": day}).json()["data"]["resting_heart_rate"] is None


def test_metric_series_validation_and_new_metrics(client):
    w = window(client)
    ok = client.get("/api/metric-series", params={**w, "metric": "resting_heart_rate"})
    assert ok.status_code == 200 and ok.json()["count"] > 0
    assert ok.json()["evidence"]["resting_heart_rate"]["source"] == "resting"
    avg = client.get("/api/metric-series", params={
        **w, "metric": "sleep_minutes", "granularity": "week", "aggregation": "avg",
    }).json()
    assert avg["evidence"]["sleep_minutes"]["unit"] == "min/day"
    assert client.get("/api/metric-series", params={**w, "metric": "bogus"}).status_code == 400
    assert client.get("/api/metric-series", params={**w, "metric": "steps", "granularity": "year"}).status_code == 400


def test_bad_dates_are_rejected_not_500(client):
    assert client.get("/api/summary", params={"start_date": "yesterday", "end_date": "2025-01-01"}).status_code == 422
    assert client.get("/api/summary", params={"start_date": "2025-13-45", "end_date": "2025-14-01"}).status_code == 400


def test_export_csv_and_json(client):
    w = window(client)
    csv_resp = client.get("/api/export", params={**w, "data_type": "daily_activity", "format": "csv"})
    assert csv_resp.status_code == 200 and csv_resp.text.startswith("﻿")
    assert "steps" in csv_resp.text.splitlines()[0]
    assert client.get("/api/export", params={**w, "data_type": "nope"}).status_code == 400


def test_static_api_key_is_enforced(client, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_API_KEY", "s3cret")
    assert client.get("/api/dashboard", params={"start_date": "2026-01-01", "end_date": "2026-01-01"}).status_code == 401
    assert client.get("/api/overview").status_code == 401
    assert client.get("/api/overview", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/api/overview", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_foreign_host_is_blocked(client):
    resp = client.get("/api/overview", headers={"Host": "evil.example.com"})
    assert resp.status_code == 403


def test_admin_key_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "adm")
    assert client.get("/api/auth/keys").status_code == 401
    assert client.get("/api/auth/keys", headers={"X-Admin-Key": "adm"}).status_code == 200


def test_revoke_requires_a_unique_long_prefix(client):
    auth_routes._create_key_record(client.app.state.db, "u1", "tok", "cn", "a")
    auth_routes._create_key_record(client.app.state.db, "u2", "tok", "cn", "b")
    assert client.delete("/api/auth/keys/mif_").status_code == 400  # 过短：不会一次吊销全部
    keys = client.get("/api/auth/keys").json()["data"]
    assert all(not k["revoked"] for k in keys)
    first = keys[0]["prefix"]
    resp = client.delete(f"/api/auth/keys/{first}")
    assert resp.status_code == 200 and len(resp.json()["revoked"]) == 1
    remaining = [k for k in client.get("/api/auth/keys").json()["data"] if not k["revoked"]]
    assert len(remaining) == 1


async def test_revoke_uses_a_worker_for_writer_reservation(tmp_path, monkeypatch):
    db = Database(tmp_path / "revoke.db")
    callers = []
    lock = db._write_lock

    class ObservedLock:
        def __enter__(self):
            callers.append(threading.get_ident())
            lock.acquire()

        def __exit__(self, *_):
            lock.release()

    monkeypatch.setattr(db, "_write_lock", ObservedLock())
    monkeypatch.setattr(api_module.app.state, "db", db, raising=False)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_module.app), base_url="http://127.0.0.1"
        ) as http:
            response = await http.delete("/api/auth/keys/missing-fixture", headers={"X-Admin-Key": "test-admin"})
        assert response.status_code == 404
        assert len(callers) == 1 and callers[0] != threading.get_ident()
    finally:
        db.close()


@pytest.mark.parametrize("gaps_only", [True, False])
async def test_background_sync_reports_progress_for_its_account_only(monkeypatch, gaps_only):
    started, finish = asyncio.Event(), asyncio.Event()
    date_range = {"start_date": "2026-04-01", "end_date": "2026-04-07"}

    async def sync_many(data_types, start_date, end_date, force_full, *, sync_id, on_progress, **options):
        assert options["gaps_only"] == gaps_only
        assert (data_types, start_date, end_date, force_full) == (
            ["heart_rate"], date_range["start_date"], date_range["end_date"], not gaps_only,
        )
        on_progress({"data_type": "heart_rate", "status": "ok", **date_range})
        started.set()
        await finish.wait()
        return {"status": "ok", "sync_id": sync_id, "results": []}

    ctx = api_context.UserContext(
        "u1", "cn",
        adapter=SimpleNamespace(is_connected=lambda: True),
        sync_service=SimpleNamespace(sync_many=sync_many),
    )
    other = api_context.UserContext("u2", "cn")
    state = api_module.app.state
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setattr(state, "sync_tasks", {}, raising=False)
    monkeypatch.setattr(state, "context_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(state, "config", SimpleNamespace(sync_type_timeout_seconds=5), raising=False)
    monkeypatch.setattr(api_context, "_resolve_context", lambda req: other if "X-Other" in req.headers else ctx)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_module.app), base_url="http://127.0.0.1"
    ) as http:
        accepted = await http.post("/api/sync", json={
            "data_types": ["heart_rate"], "background": True, "force_full_sync": not gaps_only,
            "gaps_only": gaps_only, **date_range,
        })
        sync_id = accepted.json()["sync_id"]
        task = state.sync_tasks[sync_id]["task"]
        url = f"/api/sync/{sync_id}"
        try:
            await asyncio.wait_for(started.wait(), 3)
            assert (await http.get(url, headers={"X-Other": "1"})).status_code == 404
            status = (await http.get(url)).json()
            assert status["status"] == "running"
            assert status["progress"]["heart_rate"] == {
                "data_type": "heart_rate", "status": "ok", "completed_chunks": 1, **date_range,
            }
            assert "owner" not in status and "task" not in status
        finally:
            finish.set()
            await asyncio.wait_for(task, 3)
        assert (await http.get(url)).json()["status"] == "ok"


async def test_overlapping_qr_polls_issue_one_key(monkeypatch):
    issued, release = threading.Event(), threading.Event()
    calls = []

    async def get(*_, **__):
        return httpx.Response(200, json={"code": 0, "userId": "fixture", "passToken": "fixture"})

    def create(*_):
        calls.append(1)
        issued.set()
        assert release.wait(3)
        return "fixture-key"

    state = api_module.app.state
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setattr(state, "db", object(), raising=False)
    monkeypatch.setattr(state, "demo", False, raising=False)
    monkeypatch.setattr(state, "config", Config(mode="mi_fitness_cloud"), raising=False)
    monkeypatch.setattr(state, "qr_sessions", {"fixture": {
        "status": "waiting", "created_at": time.time(), "expires_in": 60, "lp": "", "region": "cn",
    }}, raising=False)
    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    monkeypatch.setattr(auth_routes, "_create_key_record", create)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_module.app), base_url="http://127.0.0.1"
    ) as http:
        http.headers["X-Admin-Key"] = "test-admin"
        path = "/api/auth/qr/poll?token=fixture"
        first = asyncio.create_task(http.get(path))
        try:
            assert await asyncio.to_thread(issued.wait, 3)
            assert (await http.get(path)).json() == {"status": "waiting"}
        finally:
            release.set()
            response = await asyncio.wait_for(first, 3)
        assert response.json()["api_key"] == "fixture-key"
        assert (await http.get(path)).json()["api_key"] is None
        assert len(calls) == 1


def test_list_keys_exposes_prefix_for_the_dashboard(client):
    auth_routes._create_key_record(client.app.state.db, "u1", "tok", "cn", "lbl")
    item = client.get("/api/auth/keys").json()["data"][0]
    assert item["prefix"].startswith("mif_sk_") and "…" in item["key_masked"]
    assert "pass_token" not in item and "key" not in item


def test_concurrent_issued_key_uses_one_context(client, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    state = client.app.state
    key = auth_routes._create_key_record(state.db, "u1", "fixture", "cn", None)
    rendezvous = threading.Barrier(2)
    builds = []
    build = api_context._build_context

    def get_secret(_key):
        rendezvous.wait(timeout=5)
        return "fixture"

    def slow_build(*args):
        builds.append(1)
        time.sleep(0.02)  # Let both request threads contend for the same context.
        return build(*args)

    monkeypatch.setattr(api_context, "load_api_key_secret", get_secret)
    monkeypatch.setattr(api_context, "_build_context", slow_build)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: client.get("/api/overview", headers={"X-API-Key": key}), range(2)
        ))
    assert [resp.status_code for resp in results] == [200, 200]
    assert len(builds) == len(state.contexts) == 1


def test_keyring_failure_does_not_store_pass_token(client, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(api_context, "store_api_key_secret", lambda *_: False)
    db = client.app.state.db
    with pytest.raises(HTTPException) as exc:
        auth_routes._create_key_record(db, "u1", "fixture", "cn", None)
    assert exc.value.status_code == 503
    with db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0] == 0



@pytest.mark.parametrize("data_type", list(query_routes.EXPORT_SOURCES))
@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_export_bytes_match_materialized_reference(client, data_type, fmt):
    import hashlib

    from fastapi.responses import JSONResponse

    limits = window(client)
    service = client.app.state.default_context.query_service
    rows = query_routes.EXPORT_SOURCES[data_type](service, limits["start_date"], limits["end_date"])
    if fmt == "csv":
        expected = query_routes._to_csv(rows).encode()
    else:
        expected = JSONResponse(query_routes._listing(rows)).body
    res = client.get("/api/export", params={**limits, "data_type": data_type, "format": fmt})
    assert res.status_code == 200
    assert hashlib.sha256(res.content).digest() == hashlib.sha256(expected).digest()
    if fmt == "csv":
        filename = f'mi_fitness_{data_type}_{limits["start_date"]}_{limits["end_date"]}.csv'
        assert res.headers["content-disposition"] == f'attachment; filename="{filename}"'


def test_export_empty_csv_and_invalid_date(client):
    params = {"data_type": "heart_rate", "start_date": "2000-01-01", "end_date": "2000-01-01"}
    assert client.get("/api/export", params={**params, "format": "csv"}).content == b"\xef\xbb\xbf\r\n"
    assert client.get("/api/export", params=params).content == b'{"status":"ok","count":0,"data":[]}'
    assert client.get("/api/export", params={**params, "end_date": "2000-02-30"}).status_code == 400


async def test_asgi_disconnect_closes_export_snapshot(tmp_path):
    import asyncio

    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = Database(tmp_path / "export.db")
    response = query_routes._stream_samples(
        AnalyticsService(db, "u"), "heart_rate", "2025-04-01", "2025-04-01", "csv", {}
    )
    first = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.body":
            assert db._active_leases == 1
            first.set()
            await asyncio.sleep(30)

    async def receive():
        await first.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(
        response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 3
    )
    assert first.is_set() and db._active_leases == 0
    db.close()


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_export_drains_cancelled_read_before_closing_snapshot(tmp_path, monkeypatch, spec_version):
    import asyncio
    import threading
    from contextlib import contextmanager

    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = Database(tmp_path / "cancelled-export.db")
    started, release = threading.Event(), threading.Event()
    open_rows = db.export_rows

    class PausedCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchmany(self, n):
            started.set()
            assert release.wait(5)
            return self.cursor.fetchmany(n)

    @contextmanager
    def paused_rows(*args, **kwargs):
        with open_rows(*args, **kwargs) as (count, cursor):
            yield count, PausedCursor(cursor)

    monkeypatch.setattr(db, "export_rows", paused_rows)
    response = query_routes._stream_samples(
        AnalyticsService(db, "fixture"), "heart_rate", "2025-04-01", "2025-04-01", "csv", {}
    )

    async def send(_):
        pass

    async def receive():
        await asyncio.Future()

    task = asyncio.create_task(
        response({"type": "http", "asgi": {"spec_version": spec_version}}, receive, send)
    )
    try:
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.025)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert not done
        assert db._active_leases == 0
    finally:
        # Clean up the deliberately paused generator even when running the old revision.
        while response._chunks.gi_running:
            await asyncio.sleep(0.001)
        response._chunks.close()
        db.close()


def test_api_json_response_cache_invalidates_on_clear_and_db_write(client):
    from mi_fitness_mcp.models import DailyActivity

    w = window(client)
    day = w["end_date"]
    cache_obj = client.app.state.response_cache
    cache_obj.clear()

    r1 = client.get("/api/summary", params={"start_date": day, "end_date": day})
    assert r1.status_code == 200
    hits_before = cache_obj.hits
    r2 = client.get("/api/summary", params={"start_date": day, "end_date": day})
    assert r2.status_code == 200 and r2.content == r1.content
    assert cache_obj.hits == hits_before + 1

    # Clearing query_service cache invalidates the pre-serialized HTTP response cache.
    qs = client.app.state.default_context.query_service
    qs.clear_cache()
    misses_before = cache_obj.misses
    r3 = client.get("/api/summary", params={"start_date": day, "end_date": day})
    assert r3.status_code == 200 and cache_obj.misses == misses_before + 1

    # Writing new data to SQLite bumps cache_token() and immediately serves fresh data.
    new_steps = 31415
    existing_id = qs.db.query("daily_activity", qs.user_id, day, day)[0]["id"]
    qs.db.upsert(
        "daily_activity",
        [
            DailyActivity(
                id=existing_id,
                user_id=qs.user_id,
                provider="mi_fitness",
                source_type="cloud_session",
                date=day,
                steps=new_steps,
                distance_m=22000,
                active_kcal=900,
            )
        ],
    )
    r4 = client.get("/api/summary", params={"start_date": day, "end_date": day})
    assert r4.status_code == 200
    assert r4.json()["data"][0]["steps"] == new_steps


def test_vendor_static_asset_is_cacheable_and_api_is_no_store(client):
    vendor = client.get("/static/vendor/chart.umd.min.js")
    assert vendor.status_code == 200
    assert "max-age=86400" in vendor.headers.get("cache-control", "")
    assert vendor.headers.get("x-content-type-options") == "nosniff"
    api_resp = client.get("/api/coverage")
    assert api_resp.status_code == 200
    assert api_resp.headers.get("cache-control") == "no-store"


def test_healthz_is_exempt_from_api_key_gate_for_docker_healthcheck(client, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_API_KEY", "s3cret")
    assert client.get("/healthz").status_code == 200
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/api/info").status_code == 401


def test_status_returns_not_configured_when_default_context_missing(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "demo", False)
    monkeypatch.setattr(client.app.state, "default_context", None)

    resp = client.get("/api/status", params={"deep": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "not_configured"
    assert body["connected"] is False
    assert body["sync_in_progress"] is False

    monkeypatch.setenv("MI_FITNESS_API_KEY", "s3cret")
    assert client.get("/api/status", params={"deep": False}).status_code == 401
    authed = client.get("/api/status", params={"deep": False}, headers={"X-API-Key": "s3cret"})
    assert authed.status_code == 200 and authed.json()["mode"] == "not_configured"


def test_qr_png_returns_404_after_confirmation_pops_png(client):
    client.app.state.qr_sessions["confirmed-tok"] = {
        "status": "confirmed",
        "created_at": time.time(),
        "expires_in": 60,
        "lp": "",
        "region": "cn",
    }
    resp = client.get("/api/auth/qr/confirmed-tok.png")
    assert resp.status_code == 404


def test_reversed_date_range_rejected_and_distinct_dates_validates_end_date(client):
    reversed_range = {"start_date": "2026-04-10", "end_date": "2026-04-01"}
    assert client.get("/api/gaps", params=reversed_range).status_code == 400
    assert client.get("/api/sleep-summary", params=reversed_range).status_code == 400
    assert client.get("/api/export", params={**reversed_range, "data_type": "heart_rate"}).status_code == 400

    with pytest.raises(ValueError, match="end_date"):
        client.app.state.db.distinct_dates("daily_activity", "demo", "2026-02-01", "2026-02-30")


def test_healthz_loopback_allowed_even_when_custom_allowed_hosts_omits_127():
    from mi_fitness_mcp.api import LocalSecurityMiddleware

    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"status":"ok"}'})

    mw = LocalSecurityMiddleware(ok_app, allowed_hosts={"health.example.com"})
    c = TestClient(mw, base_url="http://127.0.0.1:8321")
    assert c.get("/healthz").status_code == 200
    assert c.get("/api/overview").status_code == 403
    assert c.get("/api/overview", headers={"Host": "health.example.com"}).status_code == 200


def test_revoke_key_evicts_and_closes_cached_user_context(client, monkeypatch):
    closed = []

    class FakeAdapter:
        async def close(self):
            closed.append(1)

    state = client.app.state
    key = auth_routes._create_key_record(state.db, "u-rev", "secret-tok", "cn", "rev-test")
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda k: "secret-tok" if k == auth_routes.api_key_id(key) else None)
    ctx = state.contexts[("u-rev", "secret-tok", "cn")] = api_context.UserContext(
        "u-rev", "cn", adapter=FakeAdapter()
    )

    resp = client.delete(f"/api/auth/keys/{key[:16]}")
    assert resp.status_code == 200
    assert ("u-rev", "secret-tok", "cn") not in state.contexts
    assert ctx.retired
    assert closed == [1]


def test_overview_rejects_non_zero_padded_date(client):
    assert client.get("/api/overview", params={"date": "2026-4-1"}).status_code == 400


@pytest.mark.asyncio
async def test_post_sync_works_under_eager_task_factory(monkeypatch):
    eager_factory = getattr(asyncio, "eager_task_factory", None)
    if eager_factory is None:
        pytest.skip("asyncio.eager_task_factory requires Python 3.12+")
    loop = asyncio.get_running_loop()
    prev_factory = loop.get_task_factory()
    loop.set_task_factory(eager_factory)
    try:
        async def sync_many(*_args, **_kwargs):
            await asyncio.sleep(0)
            return {"status": "ok", "results": []}

        ctx = api_context.UserContext(
            "u-eager", "cn",
            adapter=SimpleNamespace(is_connected=lambda: True),
            sync_service=SimpleNamespace(sync_many=sync_many),
        )
        state = api_module.app.state
        monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
        monkeypatch.setattr(state, "sync_tasks", {}, raising=False)
        monkeypatch.setattr(state, "context_lock", threading.Lock(), raising=False)
        monkeypatch.setattr(state, "config", SimpleNamespace(sync_type_timeout_seconds=5), raising=False)
        monkeypatch.setattr(api_context, "_resolve_context", lambda _req: ctx)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_module.app), base_url="http://127.0.0.1"
        ) as http:
            resp = await http.post("/api/sync", json={"data_types": ["heart_rate"], "background": True})
            assert resp.status_code == 200
            sync_id = resp.json()["sync_id"]
            task = state.sync_tasks[sync_id].get("task")
            if task is not None:
                await asyncio.wait_for(task, 3)
            assert state.sync_tasks[sync_id]["status"] == "ok"
            assert ctx.sync_running is False
    finally:
        loop.set_task_factory(prev_factory)


@pytest.mark.parametrize("endpoint", ["heart-rate", "spo2", "stress", "abnormal-heart-beat"])
def test_sample_limit_above_sqlite_integer_is_a_bad_request(client, endpoint):
    res = client.get(f"/api/{endpoint}", params={**window(client), "limit": 10**20})
    assert res.status_code == 400 and "SQLite" in res.json()["detail"]


def test_duplicate_hosts_are_rejected_even_for_liveness(client):
    assert client.get("/healthz", headers=[("Host", "127.0.0.1"), ("Host", "localhost")]).status_code == 403


def test_demo_rejects_all_real_auth_entry_points(client, monkeypatch):
    def unexpected(*_):
        pytest.fail("demo attempted to use the cloud authentication client")

    monkeypatch.setattr(api_context, "MiFitnessCloudAdapter", unexpected)
    monkeypatch.setattr(auth_routes, "_get_qr_http_client", unexpected)
    assert client.post("/api/auth/keys", json={"user_id": "fixture", "pass_token": "fixture"}).status_code == 400
    assert client.post("/api/auth/qr/start").status_code == 400
    assert client.get("/api/auth/qr/poll", params={"token": "fixture"}).status_code == 400


def test_region_and_sync_request_validation_precede_side_effects(client, monkeypatch):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)

    def unexpected(*_):
        pytest.fail("rejected request reached the adapter or sync context")

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", unexpected)
    monkeypatch.setattr(api_context, "_resolve_context", unexpected)
    assert client.post("/api/auth/qr/start", params={"region": "not/a/region"}).status_code == 400
    assert client.post("/api/auth/keys", json={
        "user_id": "fixture", "pass_token": "fixture", "region": "not/a/region",
    }).status_code == 400
    assert client.post("/api/sync", json={"start_date": "2026-04-02", "end_date": "2026-04-01"}).status_code == 400
    assert client.post("/api/sync", json={"data_types": ["unknown"], "background": True}).status_code == 400
    assert not state.sync_tasks


@pytest.mark.parametrize("background", [False, True])
def test_sync_rejects_empty_selection_before_reserving_or_connecting(client, monkeypatch, background):
    def unexpected(*_):
        pytest.fail("empty selection reached context resolution or synchronization")

    monkeypatch.setattr(api_context, "_resolve_context", unexpected)
    monkeypatch.setattr(sync_routes, "_run_sync", unexpected)
    response = client.post("/api/sync", json={"data_types": [], "background": background})
    assert response.status_code == 400 and response.json() == {"detail": "data_types must not be empty"}
    assert not client.app.state.sync_tasks and not client.app.state.active_sync_users


def test_overview_uses_the_date_in_its_cache_key(client, monkeypatch):
    monkeypatch.setattr(query_routes, "local_today_str", lambda: "2026-04-01")
    qs = client.app.state.default_context.query_service
    monkeypatch.setattr(qs, "get_overview", lambda as_of=None: {"date": as_of})
    assert client.get("/api/overview").json()["data"] == {"date": "2026-04-01"}


def test_qr_client_has_the_same_user_agent_as_the_adapter(monkeypatch):
    monkeypatch.setattr(auth_routes, "build_async_http_client", lambda **kw: kw)
    assert auth_routes._get_qr_http_client({"device_id": "synthetic"})["headers"] == {
        "User-Agent": auth_routes.qr_login.XIAOMI_USER_AGENT,
    }


def seed_qr_session(state, token="fixture"):
    state.qr_sessions[token] = {
        "status": "waiting", "created_at": time.time(), "expires_in": 60,
        "lp": "https://account.xiaomi.com/qr", "region": "sg",
    }


@pytest.mark.parametrize("response", [[], {"qr": "unused", "lp": "unused", "timeout": {"invalid": True}}])
def test_qr_start_rejects_invalid_provider_responses(client, monkeypatch, response):
    monkeypatch.setattr(client.app.state, "demo", False)

    async def get(*_, **__):
        return httpx.Response(200, json=response)

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    assert client.post("/api/auth/qr/start").status_code == 502
    assert not client.app.state.qr_sessions


@pytest.mark.parametrize("timeout", [0, False, 1.5, "0", 3601])
def test_qr_start_rejects_invalid_expiry_before_fetching_png(client, monkeypatch, timeout):
    monkeypatch.setattr(client.app.state, "demo", False)

    async def get(url, **_):
        assert url == auth_routes.qr_login.LOGIN_URL_ENDPOINT
        return httpx.Response(200, json={
            "qr": "https://account.xiaomi.com/image", "lp": "https://account.xiaomi.com/poll",
            "dc": "cn", "timeout": timeout,
        })

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    assert client.post("/api/auth/qr/start").status_code == 502
    assert not client.app.state.qr_sessions


def test_qr_image_failure_is_distinct_from_ticket_failure(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "demo", False)

    def provider(req):
        if req.url.path == "/image":
            return httpx.Response(503, text="not-for-client")
        return httpx.Response(200, json={
            "qr": "https://account.xiaomi.com/image", "lp": "https://account.xiaomi.com/poll", "dc": "cn",
        })

    monkeypatch.setattr(
        auth_routes, "build_async_http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kw),
    )
    result = client.post("/api/auth/qr/start")
    assert result.status_code == 502 and "图片" in result.json()["detail"]
    assert "not-for-client" not in result.text and not client.app.state.qr_sessions


@pytest.mark.parametrize("too_deep", [False, True])
def test_qr_poll_rejects_non_object_provider_response(client, monkeypatch, too_deep):
    monkeypatch.setattr(client.app.state, "demo", False)
    seed_qr_session(client.app.state)
    if too_deep:
        def reject(_):
            raise RecursionError("private-payload")

        monkeypatch.setattr(auth_routes.qr_login, "_parse_xiaomi_json", reject)

    async def get(*_, **__):
        return httpx.Response(200, json=[])

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    res = client.get("/api/auth/qr/poll", params={"token": "fixture"})
    assert res.status_code == 502 and "private-payload" not in res.text
    assert client.get("/api/auth/qr/poll", params={"token": "fixture"}).json() == {"status": "expired"}
    assert "lp" not in client.app.state.qr_sessions["fixture"]


@pytest.mark.parametrize("delay", [0, 5, 10, 11])
def test_qr_grace_only_finishes_polls_started_before_expiry(client, monkeypatch, delay):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    now = 100.0
    # Only replace the route's clock, not the event loop's monotonic time.
    monkeypatch.setattr(auth_routes, "time", SimpleNamespace(time=time.time, monotonic=lambda: now))

    async def ticket(*args, **kwargs):
        return auth_routes.qr_login.Ticket(b"fixture", "https://c3.lp.account.xiaomi.com/poll", "", True, 102.0)

    async def get(*args, **kwargs):
        nonlocal now
        assert delay, "expired ticket must not start a new poll"
        now = 102.0 + delay
        return httpx.Response(200, json={"code": 0, "userId": "fixture-user", "passToken": "fixture-token"})

    monkeypatch.setattr(auth_routes.qr_login, "fetch_ticket", ticket)
    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    data = client.post("/api/auth/qr/start").json()
    if not delay:
        now = 102.0
        assert client.get(data["qr_image"]).status_code == 404
    res = client.get("/api/auth/qr/poll", params={"token": data["qr_token"]})
    assert res.json()["status"] == ("confirmed" if delay == 5 else "expired")
    assert bool(res.json().get("api_key")) == (delay == 5)
    assert "lp" not in state.qr_sessions[data["qr_token"]]


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ReadError])
def test_qr_grace_does_not_keep_a_failed_poll_alive(client, monkeypatch, error):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    seed_qr_session(state)
    sess = state.qr_sessions["fixture"]
    sess["png"] = b"fixture"
    now = 1.0
    sess["expires_at_mono"] = 2.0
    monkeypatch.setattr(auth_routes, "time", SimpleNamespace(monotonic=lambda: now))

    async def get(*args, **kwargs):
        nonlocal now
        now = 2.0
        raise error("fixture")

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    res = client.get("/api/auth/qr/poll", params={"token": "fixture"})
    assert res.json() == {"status": "expired"}
    assert not {"lp", "png", "polling"}.intersection(sess)


@pytest.mark.parametrize("payload", [
    {"code": 0, "userId": "private-id"},
    {"code": 0, "userId": "private-id", "passToken": "  "},
    {"code": 0, "passToken": "private-token"},
    {"code": False, "userId": "private-id", "passToken": "private-token"},
])
def test_qr_incomplete_confirmation_never_reports_login(client, monkeypatch, payload):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    seed_qr_session(state)

    async def get(*_, **__):
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    path = "/api/auth/qr/poll?token=fixture"
    r = client.get(path)
    assert r.status_code == 502 and "private" not in r.text
    assert client.get(path).json() == {"status": "expired"}
    assert "lp" not in state.qr_sessions["fixture"]


@pytest.mark.parametrize("save_fails", [False, True])
def test_first_qr_sets_up_default_account_without_losing_key_on_config_failure(client, monkeypatch, save_fails):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    monkeypatch.setattr(state, "default_context", None)
    seed_qr_session(state)
    saved = []
    write_config = config_module.save_config

    async def get(*_, **__):
        return httpx.Response(200, json={"code": 0, "userId": "fixture-user", "passToken": "fixture-token"})

    def persist(config):
        assert auth.load_mi_fitness_token() == ("fixture-user", "fixture-token")
        saved.append((config.mode, config.region, threading.current_thread().name))
        if save_fails and len(saved) == 1:
            raise OSError("fixture readonly config")
        write_config(config)

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    monkeypatch.setattr(config_module, "save_config", persist)
    response = client.get("/api/auth/qr/poll", params={"token": "fixture"})
    assert response.status_code == 200 and response.json()["api_key"].startswith("mif_sk_")
    assert client.post("/api/auth/qr/cancel", json={"token": "fixture"}).json() == {"status": "confirmed"}
    assert saved[0][:2] == ("mi_fitness_cloud", "sg") and "worker" in saved[0][2].lower()
    if save_fails:
        assert state.default_context is None and state.config.mode == "not_configured"
        assert auth.load_mi_fitness_token() == (None, None)
    seed_qr_session(state, "second")
    assert client.get("/api/auth/qr/poll", params={"token": "second"}).json()["api_key"]
    assert state.default_context.user_id == "fixture-user"
    assert config_module.load_config().mode == "mi_fitness_cloud" and state.config.region == "sg"
    assert len(saved) == (2 if save_fails else 1)


@pytest.mark.parametrize(("configured", "has_credentials"), [(True, True), (False, True), (True, False)])
def test_first_qr_does_not_replace_default_saved_after_server_start(
    client, monkeypatch, configured, has_credentials,
):
    from mi_fitness_mcp import main

    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    monkeypatch.setattr(state, "default_context", None)
    if configured and has_credentials:
        main.cmd_setup(SimpleNamespace(mode="mi_fitness_cloud", user_id="account-a", pass_token="sample-a", region="de"))
    elif configured:
        config_module.save_config(Config(mode="mi_fitness_cloud", region="de"))
    elif has_credentials:
        auth.save_mi_fitness_token("account-a", "sample-a")
    before_credentials = auth.load_mi_fitness_token()
    path = config_module.get_config_path()
    before_config = path.read_bytes() if path.exists() else None
    assert state.config.mode == "not_configured"  # The server is still holding its startup snapshot.

    async def get(*_args, **_kwargs):
        return httpx.Response(200, json={"code": 0, "userId": "account-b", "passToken": "sample-b"})

    seed_qr_session(state)
    state.qr_sessions["fixture"]["region"] = "cn"
    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    response = client.get("/api/auth/qr/poll", params={"token": "fixture"})
    assert response.status_code == 200 and response.json()["user_id"] == "account-b"
    row = state.db.api_key_row(response.json()["api_key"])
    assert row["user_id"] == "account-b" and row["region"] == "cn"
    assert auth.load_mi_fitness_token() == before_credentials
    assert (path.read_bytes() if path.exists() else None) == before_config
    assert state.config.region == ("de" if configured else Config().region)
    if configured and has_credentials:
        assert state.default_context.user_id == "account-a"
        assert state.default_context.region == state.config.region
    else:
        assert state.default_context is None


def test_qr_can_complete_legacy_partial_setup_without_overwriting_the_same_accounts_token(client, monkeypatch):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    monkeypatch.setattr(state, "default_context", None)
    auth.save_mi_fitness_token("fixture-user", "original-token")

    async def get(*_, **__):
        return httpx.Response(200, json={"code": 0, "userId": "fixture-user", "passToken": "qr-token"})

    seed_qr_session(state)
    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    assert client.get("/api/auth/qr/poll", params={"token": "fixture"}).json()["api_key"]
    config, uid, token = auth.load_default_account()
    assert (config.mode, config.region, uid, token) == ("mi_fitness_cloud", "sg", "fixture-user", "original-token")
    assert state.default_context.region == "sg"


def test_revocation_during_context_resolution_does_not_recreate_context(client, monkeypatch):
    state = client.app.state
    key = auth_routes._create_key_record(state.db, "fixture", "fixture", "cn", None)

    def revoke_while_loading(_key):
        with state.db._write_lock, state.db._get_connection() as conn:
            conn.execute("UPDATE api_keys SET revoked = 1 WHERE key = ?", (auth_routes.api_key_id(key),))
            conn.commit()
        return "fixture"

    monkeypatch.setattr(api_context, "load_api_key_secret", revoke_while_loading)
    response = client.get("/api/overview", headers={"X-API-Key": key})
    assert response.status_code == 401
    assert not state.contexts and state.secret_cache.get(auth_routes.api_key_id(key))[0] is False


def test_revocation_reads_sibling_secrets_outside_map_lock(client, monkeypatch):
    state = client.app.state
    first = auth_routes._create_key_record(state.db, "fixture", "fixture", "cn", None)
    second = auth_routes._create_key_record(state.db, "fixture", "fixture", "cn", None)
    closed = []

    async def close():
        closed.append(True)

    def load(_key):
        assert not state.context_lock.locked()
        return "fixture"

    ctx = state.contexts[("fixture", "fixture", "cn")] = api_context.UserContext(
        "fixture", "cn", adapter=SimpleNamespace(close=close),
    )
    monkeypatch.setattr(api_context, "load_api_key_secret", load)
    assert client.delete(f"/api/auth/keys/{first[:16]}").status_code == 200
    assert not closed and not ctx.retired
    assert client.delete(f"/api/auth/keys/{second[:16]}").status_code == 200
    assert closed == [True] and ctx.retired


def test_sync_reserves_context_before_awaiting_retired_cleanup(client, monkeypatch):
    state = client.app.state
    ctx = api_context.UserContext("fixture", "cn", sync_service=object())
    order = []

    async def drain(_):
        assert ctx.sync_running
        order.append("drain")

    async def sync(*_):
        order.append("sync")
        return {"status": "ok"}

    monkeypatch.setattr(api_context, "_resolve_context", lambda _: ctx)
    monkeypatch.setattr(api_context, "_drain_retired_contexts", drain)
    monkeypatch.setattr(sync_routes, "_run_sync", sync)
    assert client.post("/api/sync", json={}).json() == {"status": "ok"}
    assert order == ["drain", "sync"] and not ctx.sync_running
    state.contexts["fixture"] = ctx
    monkeypatch.setattr(api_context, "MAX_USER_CONTEXTS", 0)
    with state.context_lock:
        assert api_context._evict_excess_contexts_locked(state) == [ctx]
    assert ctx.retired
    assert client.post("/api/sync", json={}).status_code == 401
    assert order == ["drain", "sync"]


def test_foreground_sync_maps_cross_process_conflict_to_409(client, monkeypatch):
    async def busy(*_, **__):
        raise SyncInProgressError()

    ctx = api_context.UserContext(
        "fixture", "cn", adapter=SimpleNamespace(is_connected=lambda: True),
        sync_service=SimpleNamespace(sync_many=busy),
    )
    monkeypatch.setattr(api_context, "_resolve_context", lambda _: ctx)
    result = client.post("/api/sync", json={})
    assert result.status_code == 409 and "in progress" in result.json()["detail"]
    assert not ctx.sync_running and not client.app.state.active_sync_users


@pytest.mark.parametrize("keyed_first", [False, True])
async def test_same_account_sync_and_status_share_reservation_across_credentials(tmp_path, monkeypatch, keyed_first):
    for name in ("MI_FITNESS_DEMO", "MI_FITNESS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api_context, "load_default_account", lambda: (
        Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "sync.db"),
        "fixture", "default-token",
    ))
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda *_: True)
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda _: "issued-token")
    started, finish = asyncio.Event(), asyncio.Event()

    async def run_sync(*_):
        started.set()
        await finish.wait()
        return {"status": "ok"}

    async def unexpected_health_check(*_):
        pytest.fail("the shared sync reservation must suppress cloud health checks on both paths")

    monkeypatch.setattr(sync_routes, "_run_sync", run_sync)
    monkeypatch.setattr(api_context.MiFitnessCloudAdapter, "health_check", unexpected_health_check)
    async with api_context.lifespan(api_module.app):
        state = api_module.app.state
        key = auth_routes._create_key_record(
            state.db, "fixture", "issued-token", "cn", None, scopes=("read", "sync")
        )
        keyed = {"X-API-Key": key}
        first, second = (keyed, {}) if keyed_first else ({}, keyed)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_module.app), base_url="http://127.0.0.1",
        ) as http:
            accepted = await http.post("/api/sync", headers=first, json={"background": True})
            assert accepted.status_code == 200 and accepted.json()["status"] == "accepted"
            task = state.sync_tasks[accepted.json()["sync_id"]]["task"]
            try:
                await asyncio.wait_for(started.wait(), 3)
                blocked = await http.post("/api/sync", headers=second, json={"background": True})
                assert blocked.status_code == 409
                for headers in (first, second):
                    status = await http.get("/api/status", headers=headers)
                    assert status.status_code == 200 and status.json()["sync_in_progress"] is True
            finally:
                finish.set()
                await asyncio.wait_for(task, 3)
            resumed = await http.post("/api/sync", headers=second, json={})
            assert resumed.status_code == 200 and resumed.json()["status"] == "ok"
            assert not state.active_sync_users
            for headers in (first, second):
                status = await http.get("/api/status", headers=headers, params={"deep": False})
                assert status.json()["sync_in_progress"] is False


@pytest.mark.asyncio
async def test_mcp_tool_handles_explicit_null_and_rejects_negative_limit_or_string_list(tmp_path, monkeypatch):
    import json

    from mi_fitness_mcp import server
    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = Database(tmp_path / "mcp_null.db")
    generate_demo_data(db, days=7, seed=1)
    monkeypatch.setattr(server, "query_service", AnalyticsService(db, "demo"))
    monkeypatch.setattr(server, "demo_mode", True)
    server.clear_caches()
    try:
        for name, args in (
            ("get_health_overview", {"date": 20260101}),
            ("get_data_coverage", {"data_types": [123]}),
            ("query_heart_rate", {"start_date": "2026-04-01", "end_date": "2026-04-02", "limit": 10**20}),
        ):
            (bad,) = await server.call_tool(name, args)
            assert json.loads(bad.text)["status"] == "error"

        (rec_out,) = await server.call_tool("get_personal_records", {"step_goal": None})
        assert json.loads(rec_out.text)["status"] == "ok"

        (ser_out,) = await server.call_tool(
            "query_metric_series",
            {"metric": "steps", "start_date": "2026-04-01", "end_date": "2026-04-02", "granularity": None},
        )
        assert json.loads(ser_out.text)["status"] == "ok"

        (neg_out,) = await server.call_tool(
            "query_heart_rate",
            {"start_date": "2026-04-01", "end_date": "2026-04-02", "limit": -5},
        )
        assert json.loads(neg_out.text)["status"] == "error"

        (str_out,) = await server.call_tool("get_data_coverage", {"data_types": "heart_rate"})
        assert json.loads(str_out.text)["status"] == "error"
    finally:
        db.close()


def test_personal_insights_history_and_window_validation(client, monkeypatch):
    monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", lambda: "2025-01-01")
    assert client.get("/api/personal-insights").json()["data"]["date"] == "2024-12-31"
    end = window(client)["end_date"]
    for days in (30, 90):
        res = client.get("/api/personal-insights", params={"end_date": end, "window": days})
        data = res.json()["data"]
        assert data["date"] == end and data["window"] == days
        assert data["evidence"]["steps"]["end_date"] < end
    assert client.get("/api/personal-insights", params={"end_date": end, "window": 1}).status_code == 400


def test_gap_validation_precedes_context_lookup(client, monkeypatch):
    monkeypatch.setattr(api_context, "_resolve_context", lambda *_: pytest.fail("unexpected context"))
    gap = {"gaps_only": True, "start_date": "2026-04-01", "end_date": "2026-04-30", "data_types": ["sleep"]}
    for override in ({"start_date": None}, {"data_types": ["workouts"]}, {"force_full_sync": True}, {"end_date": "2026-08-01"}):
        assert client.post("/api/sync", json={**gap, **override, "background": True}).status_code == 400
    assert not client.app.state.sync_tasks


def test_password_login_endpoint_guards_success_and_challenges(client, monkeypatch):
    from mi_fitness_mcp.auth.password_login import PasswordLoginError, PasswordLoginResult

    state = client.app.state

    # Demo mode blocks password login before touching network.
    monkeypatch.setattr(auth_routes, "login_with_password", lambda *_, **__: pytest.fail("should not call cloud in demo"))
    assert client.post("/api/auth/login", json={"username": "u", "password": "p"}).status_code == 400

    # Non-demo: invalid region rejected before touching network.
    monkeypatch.setattr(state, "demo", False)
    assert client.post("/api/auth/login", json={"username": "u", "password": "p", "region": "bad/region"}).status_code == 400

    # Admin key required when MI_FITNESS_ADMIN_KEY is configured.
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "adm-secret")
    assert client.post("/api/auth/login", json={"username": "u", "password": "p"}).status_code == 401
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")

    # 2FA and CAPTCHA return structured 200 status without issuing keys.
    async def return_2fa(*_, **__):
        return PasswordLoginResult(
            status="verification_required",
            verification_url="https://account.xiaomi.com/pass/verify",
            message="need 2fa",
        )

    monkeypatch.setattr(auth_routes, "login_with_password", return_2fa)
    r_2fa = client.post("/api/auth/login", json={"username": "u", "password": "p", "region": "cn"})
    assert not state.login_attempts
    assert r_2fa.status_code == 200 and "no-store" in r_2fa.headers["cache-control"]
    assert r_2fa.json() == {
        "status": "verification_required",
        "message": "need 2fa",
        "verification_url": "https://account.xiaomi.com/pass/verify",
    }

    async def return_bad_pw(*_, **__):
        raise PasswordLoginError("wrong password", code="invalid_credentials", status_code=400)

    monkeypatch.setattr(auth_routes, "login_with_password", return_bad_pw)
    assert client.post("/api/auth/login", json={"username": "alice@example.com", "password": "bad"}).status_code == 400
    assert state.login_attempts

    # Happy path verifies credentials via adapter, issues API key, warms context, and configures default account once.
    monkeypatch.setattr(state, "default_context", None)

    class FakeAdapter:
        _base_url = staticmethod(MiFitnessCloudAdapter._base_url)

        def __init__(self, user_id, pass_token, region):
            self.user_id, self.pass_token, self.region = user_id, pass_token, region
            self.last_error = None
            self.closed = False

        async def connect(self):
            return True

        async def close(self):
            self.closed = True

    async def return_ok(*_, **__):
        return PasswordLoginResult(status="ok", user_id="u-pw-1", pass_token="pt-pw-1")

    monkeypatch.setattr(api_context, "MiFitnessCloudAdapter", FakeAdapter)
    monkeypatch.setattr(auth_routes, "login_with_password", return_ok)

    ok = client.post("/api/auth/login", json={"username": "alice@example.com", "password": "secret", "region": "SG", "label": "laptop"})
    assert not state.login_attempts
    assert ok.status_code == 200 and "no-store" in ok.headers["cache-control"]
    assert ok.headers.get("content-encoding") != "gzip"
    payload = ok.json()
    assert payload["status"] == "ok" and payload["user_id"] == "u-pw-1" and payload["region"] == "sg"
    assert payload["label"] == "laptop" and payload["api_key"].startswith("mif_sk_")
    assert state.default_context is not None and state.default_context.user_id == "u-pw-1"
    # First password login reuses the verified warm context instead of creating a disconnected duplicate.
    assert state.contexts[("u-pw-1", "pt-pw-1", "sg")] is state.default_context
    assert auth.load_mi_fitness_token() == ("u-pw-1", "pt-pw-1")

    # Revoking the issued key must never retire or close the shared default_context.
    revoke = client.delete(f"/api/auth/keys/{payload['api_key'][:16]}")
    assert revoke.status_code == 200
    assert state.default_context.retired is False
    assert state.default_context.adapter.closed is False

    # HTTP 422 validation errors never reflect plaintext passwords or pass_tokens.
    r422_login = client.post("/api/auth/login", json={"password": "SUPER_SECRET_PASSWORD_422"})
    assert r422_login.status_code == 422
    assert "SUPER_SECRET_PASSWORD_422" not in r422_login.text

    r422_keys = client.post("/api/auth/keys", json={"pass_token": "SUPER_SECRET_PASSTOKEN_422"})
    assert r422_keys.status_code == 422
    assert "SUPER_SECRET_PASSTOKEN_422" not in r422_keys.text

    # Admin auth runs before Pydantic 422 body validation.
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "adm-only")
    assert client.post("/api/auth/login", json={"password": "x"}).status_code == 401
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")

    # Large /api/auth/* responses bypass GZip (BREACH defense).
    big_label = "a" * 800
    r_big = client.post(
        "/api/auth/login",
        json={"username": "alice@example.com", "password": "secret", "region": "sg", "label": big_label},
        headers={"Accept-Encoding": "gzip"},
    )
    assert r_big.status_code == 200 and r_big.headers.get("content-encoding") != "gzip"


@pytest.mark.parametrize("backend", ["keyring.backends.fail", "keyring.backends.null", "keyrings.alt.file"])
def test_qr_rejects_unavailable_or_interactive_store_before_ticket(client, monkeypatch, backend):
    monkeypatch.setattr(client.app.state, "demo", False)
    candidate = type("Keyring", (), {"__module__": backend})()
    if backend == "keyrings.alt.file":
        candidate = SimpleNamespace(backends=[SimpleNamespace(), candidate])
    monkeypatch.setattr("keyring.get_keyring", lambda: candidate)
    monkeypatch.setattr("keyring.get_password", lambda *_: pytest.fail("interactive credential read"))
    monkeypatch.setattr(auth_routes, "_login_device_id", lambda: pytest.fail("unexpected ticket request"))
    for action in ("preflight", "start"):
        response = client.post("/api/auth/qr/" + action)
        assert response.status_code == 503 and "MI_FITNESS_SECRET_KEY_FILE" in response.json()["detail"]
    assert not client.app.state.qr_sessions


def test_web_startup_with_existing_account_never_prompts_in_terminal(tmp_path, monkeypatch):
    for name in ("MI_FITNESS_SECRET_KEY", "MI_FITNESS_SECRET_KEY_FILE", "MI_FITNESS_API_KEY", "MI_FITNESS_DEMO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setattr(config_module, "get_config_path", lambda: tmp_path / "config.json")
    config = Config(mode="mi_fitness_cloud", database_path=tmp_path / "api.db", logs_path=tmp_path / "logs")
    monkeypatch.setattr(config_module, "load_config", lambda **_: config)
    backend = type("Keyring", (), {"__module__": "keyrings.alt.file"})()
    monkeypatch.setattr("keyring.get_keyring", lambda: backend)
    calls = []
    monkeypatch.setattr("keyring.get_password", lambda *_: calls.append("read"))
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        response = c.post("/api/auth/qr/preflight", headers={"X-Admin-Key": "test-admin"})
        assert response.status_code == 503
    assert not calls
    # A separate CLI session can still access the original store.
    auth.load_default_account()
    assert calls


def test_qr_preflight_checks_vault_without_saving_a_probe(client, monkeypatch, tmp_path):
    from mi_fitness_mcp.security import store_secret

    monkeypatch.setattr(client.app.state, "demo", False)
    monkeypatch.setattr("keyring.get_keyring", lambda: pytest.fail("should prefer configured vault"))
    key_file = tmp_path / "private-name"
    vault = tmp_path / "secrets.enc"
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY_FILE", str(key_file))
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(vault))
    path = "/api/auth/qr/preflight"
    assert client.post(path).status_code == 503
    key_file.write_text("fixture", encoding="utf-8")
    assert client.post(path).json()["ready"] and not vault.exists()
    assert store_secret("fixture", "private-content")
    saved = vault.read_bytes()
    key_file.write_text("wrong-key", encoding="utf-8")
    result = client.post(path)
    assert result.status_code == 503 and "private" not in result.text and "wrong-key" not in result.text
    assert vault.read_bytes() == saved


def test_expired_browser_key_does_not_block_unlocked_dashboard_qr(client, monkeypatch):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    key = auth_routes._create_key_record(state.db, "fixture", "fixture", "cn", "qr-login")
    headers = {"X-API-Key": key}
    monkeypatch.setattr(api_context, "_has_valid_dashboard_session", lambda _: True)
    session = "/api/auth/session"
    assert client.get(session, headers=headers).json()["stale_api_key"] is False
    with state.db._write_connection() as conn:
        conn.execute("UPDATE api_keys SET expires_at='2000-01-01T00:00:00Z'")
    assert client.post("/api/auth/qr/preflight", headers=headers).status_code == 401
    assert client.get(session, headers=headers).json()["stale_api_key"] is True
    assert client.post("/api/auth/qr/preflight").json()["ready"] is True
    monkeypatch.setattr(api_context, "_has_valid_dashboard_session", lambda _: False)
    assert client.get(session, headers=headers).json()["stale_api_key"] is False


def test_local_is_not_admin_and_browser_origin_enforced(client, monkeypatch):
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY")
    assert client.get("/api/auth/keys").status_code == 403
    assert client.post("/api/auth/qr/start").status_code == 403
    assert client.post("/api/auth/qr/cancel", json={"token": "fixture"}).status_code == 403
    for headers in (
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:3000"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "cross-site", "Origin": "http://127.0.0.1"},
        {"X-Forwarded-For": "127.0.0.1"},
    ):
        assert client.get("/api/info", headers=headers).status_code == 403
        assert client.post("/api/sync", headers=headers).status_code == 403
    assert client.get("/api/info", headers={"Origin": "http://127.0.0.1"}).status_code == 200
    monkeypatch.setattr(api_module, "_CORS_ORIGINS", ["https://example.test"])
    headers = {"Origin": "https://example.test"}
    assert client.get("/api/info", headers=headers).status_code == 403
    monkeypatch.setenv("MI_FITNESS_API_KEY", "test-api")
    headers["X-API-Key"] = "test-api"
    assert client.get("/api/info", headers=headers).status_code == 200


def test_remote_requires_api_key_and_admin_requires_tls(client, monkeypatch):
    peer = ("192.0.2.1", 12345)
    remote = TestClient(client.app, base_url="http://127.0.0.1", client=peer)
    assert remote.get("/healthz").status_code == 200
    assert remote.get("/api/info").status_code == 403
    assert remote.post("/api/sync", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    monkeypatch.setenv("MI_FITNESS_API_KEY", "test-api")
    assert remote.get("/api/info").status_code == 401
    headers = {"X-API-Key": "test-api", "X-Admin-Key": "test-admin", "X-Forwarded-Proto": "https"}
    assert remote.get("/api/info", headers=headers).status_code == 200
    assert remote.get("/api/auth/keys", headers=headers).status_code == 403
    assert remote.get("https://127.0.0.1/api/auth/keys", headers=headers).status_code == 200


def test_password_login_budget_per_worker(client, monkeypatch):
    from types import SimpleNamespace

    calls = []

    async def reject(*args, **kwargs):
        calls.append(1)
        raise auth_routes.PasswordLoginError("denied", code="invalid_input", status_code=400)

    monkeypatch.setattr(client.app.state, "demo", False)
    clock = SimpleNamespace(monotonic=lambda: 1)
    monkeypatch.setattr(auth_routes, "time", clock)
    monkeypatch.setattr(auth_routes, "login_with_password", reject)
    payload = {"username": "fake", "password": "fake"}
    for _ in range(5):
        assert client.post("/api/auth/login", json=payload).status_code == 400
    response = client.post("/api/auth/login", json=payload)
    assert response.status_code == 429 and response.headers["retry-after"] == "900"
    assert client.post("/api/auth/login", json={**payload, "username": "another"}).status_code == 400
    assert client.post("/api/auth/login", json={**payload, "username": " FAKE "}).status_code == 429
    assert "fake" not in str(client.app.state.login_attempts)
    assert len(calls) == 6
    clock.monotonic = lambda: 901
    assert client.post("/api/auth/login", json=payload).status_code == 400
    assert len(calls) == 7 and len(client.app.state.login_attempts) == 1



@pytest.mark.parametrize("url", ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"])
def test_docs_respect_key_gate(client, monkeypatch, url):
    monkeypatch.setenv("MI_FITNESS_API_KEY", "test-api")
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"X-API-Key": "test-api"}).status_code == 200



def test_qr_https_proxy_keeps_origin_and_admin_checks_before_ticket(client, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_ALLOWED_HOSTS", "fitness.example.org,127.0.0.1")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "test-api")
    monkeypatch.setenv("MI_FITNESS_ADMIN_PROXY_IPS", "127.0.0.1")
    monkeypatch.delenv("MI_FITNESS_ADMIN_VIA_PROXY", raising=False)
    monkeypatch.setattr(client.app, "middleware_stack", None)  # reload Host allowlist
    monkeypatch.setattr(client.app.state, "demo", False)
    calls = []

    def provider(req):
        calls.append(req.url.path)
        if req.url.path == "/image":
            return httpx.Response(200, content=b"fixture")
        return httpx.Response(200, json={
            "qr": "https://account.xiaomi.com/image", "lp": "https://account.xiaomi.com/poll", "dc": "cn",
        })

    monkeypatch.setattr(
        auth_routes, "build_async_http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kw),
    )
    path = "/api/auth/qr/start?region=cn"
    headers = {
        "Host": "fitness.example.org:8443", "Origin": "https://fitness.example.org:8443",
        "X-Forwarded-Proto": "https", "Sec-Fetch-Site": "same-origin", "X-API-Key": "test-api",
    }
    assert client.post(path, headers=headers).status_code == 403  # no proxy opt-in
    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    for change in (
        {"Host": "127.0.0.1:8321", "X-Forwarded-Host": headers["Host"]},
        {"Host": "fitness.example.org"}, {"X-Forwarded-Proto": "http"}, {"Sec-Fetch-Site": "cross-site"},
    ):
        denied = client.post(path, headers=headers | change)
        assert denied.status_code == 403 and denied.json()["detail"] == "Origin not allowed"
        hint = ("同一来源" if "Sec-Fetch-Site" in change else
                "X-Forwarded-Proto" if "X-Forwarded-Proto" in change else "MI_FITNESS_PUBLIC_ORIGIN")
        assert hint in denied.json()["hint"] and "fitness.example.org" not in denied.text
    bad_host = client.post(path, headers=headers | {"Host": "unknown.example.org"})
    assert bad_host.status_code == 403 and "MI_FITNESS_ALLOWED_HOSTS" in bad_host.json()["hint"]
    assert client.post(path, headers=headers | {"X-Admin-Key": "wrong"}).status_code == 403
    assert not calls and not client.app.state.qr_sessions

    result = client.post(path, headers=headers)
    assert result.status_code == 200
    image = client.get(result.json()["qr_image"], headers=headers)
    assert image.status_code == 200 and image.content == b"fixture"
    assert len(calls) == 2


def test_public_origin_qr_login_with_rewritten_host(client, monkeypatch):
    domain = "https://fitness.example.org:8443"
    monkeypatch.setenv("MI_FITNESS_PUBLIC_ORIGIN", domain)
    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_PROXY_IPS", "127.0.0.1")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "test-api")
    monkeypatch.setattr(client.app, "middleware_stack", None)
    monkeypatch.setattr(client.app.state, "demo", False)
    calls = []

    def provider(req):
        calls.append(req.url.path)
        if req.url.path == "/image":
            return httpx.Response(200, content=b"fixture")
        if req.url.path == "/poll":
            if calls.count("/poll") == 1:
                return httpx.Response(204)
            return httpx.Response(200, json={"code": 0, "userId": "fixture-user", "passToken": "fixture-token"})
        return httpx.Response(200, json={
            "qr": "https://account.xiaomi.com/image", "lp": "https://account.xiaomi.com/poll", "dc": "cn",
        })

    monkeypatch.setattr(
        auth_routes, "build_async_http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kw),
    )
    check = "/api/auth/qr/preflight"
    start = "/api/auth/qr/start"
    headers = {
        "Host": "127.0.0.1:8321", "Origin": domain, "X-Forwarded-Proto": "https",
        "Sec-Fetch-Site": "same-origin", "X-API-Key": "test-api",
    }
    for change in (
        {"Origin": "https://127.0.0.1:8321"}, {"Origin": "https://fitness.example.org"},
        {"Origin": "https://other.example.org", "X-Forwarded-Host": "other.example.org"},
        {"Sec-Fetch-Site": "cross-site"}, {"Host": "unlisted.example.org"},
        {"X-Forwarded-Proto": "https,http"}, {"X-Admin-Key": "wrong"}, {"X-API-Key": "wrong"},
    ):
        for endpoint in (check, start):
            assert client.post(endpoint, headers=headers | change).status_code in (401, 403)
    with monkeypatch.context() as m:
        m.setenv("MI_FITNESS_ADMIN_PROXY_IPS", "192.0.2.1")
        assert client.post(start, headers=headers).status_code == 403
    assert client.post(check, headers=headers).json() == {"ready": True, "transport": "trusted_proxy"}
    assert not calls and not client.app.state.qr_sessions

    result = client.post(start, headers=headers)
    assert result.status_code == 200
    ticket = result.json()
    headers.pop("Origin")  # same-origin browser GET
    assert client.get(ticket["qr_image"], headers=headers).content == b"fixture"
    params = {"token": ticket["qr_token"]}
    poll = "/api/auth/qr/poll"
    assert client.get(poll, params=params, headers=headers).json()["status"] == "waiting"
    confirmed = client.get(poll, params=params, headers=headers).json()
    assert confirmed["status"] == "confirmed" and confirmed["scopes"] == ["read"]
    assert client.get(poll, params=params, headers=headers).json()["api_key"] is None
    assert client.get(ticket["qr_image"], headers=headers).status_code == 404
    key = {"X-API-Key": confirmed["api_key"], "X-Forwarded-Proto": "https"}
    assert client.get("/api/status", headers=key).json()["user_id"] == "fixture-user"
    assert client.get("/api/status?deep=true", headers=key).status_code == 403
    assert len(calls) == 4


def test_qr_ticket_region_and_session_cookies(client, monkeypatch):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    clients = []
    seen = []

    def transport(req):
        assert "deviceId=" + "A" * 16 in req.headers["cookie"]
        if req.url.path.endswith("/image"):
            assert "ticket=demo" in req.headers["cookie"]
            return httpx.Response(200, content=b"fake")
        if req.url.path.endswith("/poll"):
            seen.append(req.headers["cookie"])
            return httpx.Response(200, json={"code": 1})
        return httpx.Response(200, headers={"set-cookie": "ticket=demo; Path=/"}, json={
            "qr": "https://account.xiaomi.com/image", "lp": "https://account.xiaomi.com/poll",
            "loginUrl": "https://account.xiaomi.com/login?dc=cn",
        })

    def build(**kw):
        clients.append(httpx.AsyncClient(transport=httpx.MockTransport(transport), **kw))
        return clients[-1]

    monkeypatch.setattr(auth_routes, "build_async_http_client", build)
    assert client.post("/api/auth/qr/start?region=sg").status_code == 409
    assert clients[0].is_closed and not state.qr_sessions
    for _ in range(2):
        data = client.post("/api/auth/qr/start?region=cn").json()
        assert "设置" in data["instruction"] and "运动健康" not in data["instruction"]
        token = data["qr_token"]
        assert client.get("/api/auth/qr/poll", params={"token": token}).json()["status"] == "waiting"
    assert len(clients) == 3 and clients[1] is not clients[2]
    assert len(seen) == 2 and all("ticket=demo" in cookie for cookie in seen)
    cancel = "/api/auth/qr/cancel"
    assert client.post(cancel, json={"token": token}, headers={"Origin": "null"}).status_code == 403
    assert len(state.qr_sessions) == 2
    for _ in range(2):
        assert client.post(cancel, json={"token": token}).json() == {"status": "expired"}
    assert token not in state.qr_sessions and len(state.qr_sessions) == 1
    assert clients[2].is_closed and not clients[1].is_closed
    assert client.get(data["qr_image"]).status_code == 404


@pytest.mark.parametrize("end", ["waiting", "cancel", "expire"])
async def test_qr_poll_single_inflight(monkeypatch, end):
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def get(*_, **__):
        calls.append(1)
        started.set()
        await finish.wait()
        if end == "waiting":
            return httpx.Response(200, json={"code": 1})
        return httpx.Response(200, json={"code": 0, "userId": "test", "passToken": "test"})

    state = SimpleNamespace(demo=False, qr_sessions={})
    seed_qr_session(state)
    req = SimpleNamespace(app=SimpleNamespace(state=state))
    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    task = asyncio.create_task(auth_routes.qr_poll("fixture", req))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert await asyncio.wait_for(auth_routes.qr_poll("fixture", req), 2) == {"status": "waiting"}
        assert calls == [1]
        if end == "cancel":
            assert await auth_routes.qr_cancel(req, "fixture") == {"status": "expired"}
            assert not state.qr_sessions
        elif end == "expire":
            state.qr_sessions["fixture"]["expires_at_mono"] = time.monotonic() - auth_routes.qr_login.POLL_GRACE_SECONDS - 1
    finally:
        finish.set()
        result = await task
    assert result == {"status": "waiting" if end == "waiting" else "expired"}


def test_qr_proxy_error_has_no_credentials(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "demo", False)
    monkeypatch.setenv("HTTPS_PROXY", "bad://private.invalid")
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **kw: pytest.fail("unexpected cloud request"))
    response = client.post("/api/auth/qr/start")
    assert response.status_code == 503 and "NO_PROXY" in response.text and "private" not in response.text



def test_stored_api_key_is_not_a_bearer_and_revocation_still_works(client):
    db = client.app.state.db
    key = auth_routes._create_key_record(db, "u", "fake", "cn", None)
    row = db.api_key_row(key)
    identifier = row["key"]
    assert key not in identifier and identifier[:16] == key[:16]
    assert db.api_key_row(identifier) is None
    assert client.get("/api/info", headers={"X-API-Key": identifier}).status_code == 401
    assert client.get("/api/info", headers={"X-API-Key": key}).status_code == 200
    assert client.delete("/api/auth/keys/" + key[:16]).status_code == 200
    assert client.get("/api/info", headers={"X-API-Key": key}).status_code == 401


def test_concurrent_asset_revision_does_not_inherit_host_stdin(tmp_path, monkeypatch):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from functools import cache

    import mi_fitness_mcp
    from mi_fitness_mcp import api

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(mi_fitness_mcp, "__file__", str(tmp_path / "src/mi_fitness_mcp/__init__.py"))
    monkeypatch.setattr(api, "build_commit", cache(mi_fitness_mcp.build_commit.__wrapped__))
    monkeypatch.setattr(api, "WEB_ASSETS_DIR", tmp_path)
    calls = []

    def git(cmd, **kwargs):
        assert kwargs["stdin"] == subprocess.DEVNULL
        calls.append(cmd[2])
        return b"abc123" if cmd[2] == "rev-parse" else b""

    monkeypatch.setattr(subprocess, "check_output", git)
    with ThreadPoolExecutor(max_workers=8) as pool:
        versions = list(pool.map(lambda _: api._static_version_and_sig(), range(8)))
    assert len(set(versions)) == 1
    assert calls == ["rev-parse", "status"]


def test_weekly_brief_can_request_previous_evidence_without_charts(client):
    params = {"start_date": "2025-06-02", "end_date": "2025-06-08", "metrics": "sleep"}

    def report(**extra):
        return client.get("/api/report", params={**params, **extra}).json()["data"]

    plain = report()
    assert "previous_evidence" not in plain
    brief = report(include_previous_evidence="true")
    assert "daily" not in brief
    assert set(brief["previous_evidence"]) == set(brief["previous_metrics"]) == {"avg_sleep_minutes"}
    assert brief["previous_evidence"] == report(chart_metric="all")["previous_evidence"]
    assert report() == plain
    assert client.get("/api/report", params={**params, "include_previous_evidence": "bad"}).status_code == 422


async def test_workout_field_coverage_rest_mcp_and_agent(client, monkeypatch):
    from mi_fitness_mcp import server
    from mi_fitness_mcp.models import Workout
    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = client.app.state.db
    svc = AnalyticsService(db, DEMO_USER_ID)
    monkeypatch.setattr(server, "query_service", svc)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    prior, day, after = "2000-05-01", "2000-05-02", "2000-05-03"
    window = {"start_date": day, "end_date": day}

    def session(d, h, kcal):
        uid = f"{d}-{h}"
        return Workout(id=uid, workout_id=uid, provider="mi_fitness", source_type="cloud_session",
                       user_id=DEMO_USER_ID, activity_type="run", duration_minutes=60, calories_kcal=kcal,
                       start_at=f"{d}T{h}:00:00+08:00", end_at=f"{d}T{h+1}:00:00+08:00")

    async def tool(name, **args):
        res = await server._on_call_tool(None, SimpleNamespace(name=name, arguments={**window, **args}))
        assert not res.is_error and res.structured_content["status"] == "ok"
        if not server.agent_mode:
            assert res.structured_content == json.loads(res.content[0].text)
        return res.structured_content["data"], res.content[0].text

    db.upsert_with_cursor("workouts", [session(prior, 10, 50), session(day, 14, None)],
                          DEMO_USER_ID, completed=(prior, after))
    rest = client.get("/api/report", params={**window, "metrics": "workouts"}).json()["data"]
    assert rest["metrics"] == {"workout_count": 1, "workout_minutes": 60, "workout_kcal": None}
    ev = rest["evidence"]["workout_kcal"]
    assert ev["source"] == "field_missing" and ev["quality"] == "empty" and ev["data_through"] is None
    assert ev["coverage"]["observed_days"] == 0 and ev["field_coverage"]["missing_records"] == 1
    assert not svc.get_metric_series("workout_kcal", day, day)
    assert not svc.get_metric_series("workout_kcal", day, after, "week")
    series, _ = await tool("query_metric_series", metric="workout_minutes", granularity="week", detail="summary")
    assert series["summary"]["sum"] == 60
    assert svc.get_period_report(day, after)["metrics"]["workout_kcal"] is None
    summary, _ = await tool("query_workouts", detail="summary")
    assert summary["total_calories_kcal"] is summary["total_distance_km"] is None
    assert summary["evidence"]["total_calories_kcal"] == ev

    db.upsert("workouts", [session(day, 12, 0)])
    assert svc.get_metric_series("workout_kcal", day, day)[0]["value"] == 0
    assert not svc.get_metric_series("workout_kcal", day, day, aggregation="latest")
    assert not svc.get_metric_series("workout_kcal", prior, day, "week", "latest")
    no_matches, _ = await tool("query_workouts", detail="summary", activity_types=["swim"])
    assert no_matches["count"] == 0 and no_matches["total_calories_kcal"] is None
    assert no_matches["evidence"]["count"]["source"] == "no_matching_records"
    assert "synced_empty_days" not in no_matches["evidence"]["count"]["coverage"]
    raw, _ = await tool("query_workouts", fields=["calories_kcal"])
    assert {w["calories_kcal"] for w in raw["workouts"]} == {None, 0}
    db.upsert("workouts", [session(day, 10, 25.5)])
    report, _ = await tool("get_period_report", metrics=["workouts"])
    assert report["metrics"]["workout_kcal"] == 25.5
    assert "workout_kcal" not in report["change_pct"] and "workout_count" in report["change_pct"]
    field = report["evidence"]["workout_kcal"]
    assert field["quality"] == "partial" and field["field_coverage"]["observed_records"] == 2
    assert field["field_coverage"]["total_records"] == 3
    compact, _ = await tool("query_metric_series", metric="workout_kcal", granularity="week", detail="compact")
    assert compact["series"][0][compact["columns"].index("field_coverage")] == field["field_coverage"]
    assert compact["evidence"]["workout_kcal"]["quality"] == "partial"
    summary, _ = await tool("query_workouts", detail="summary")
    assert summary["total_calories_kcal"] == 25.5 and summary["total_duration_minutes"] == 180
    monkeypatch.setattr(server, "agent_mode", True)
    ctx, text = await tool("get_health_context", metrics=["workouts"], compare="none")
    assert ctx["metrics"]["workouts"]["workout_kcal"] == 25.5
    assert ctx["evidence"]["workouts"]["fields"]["workout_kcal"] == field
    assert "仅统计有热量记录的运动" in text and "25.5 kcal" in text
    db.upsert("workouts", [session(after, 11, 10)])
    next_report = svc.get_period_report(after, after, metrics=["workouts"])
    assert next_report["metrics"]["workout_kcal"] == 10
    assert "workout_kcal" not in next_report["change_pct"]  # Previous period was only a subtotal.


def test_env_demo_loopback_is_scoped_to_demo_and_respects_explicit_override(client, monkeypatch):
    monkeypatch.delenv("MI_FITNESS_TRUST_LOOPBACK")
    assert client.app.state.demo
    assert client.get("/api/status?deep=false").json()["mode"] == "demo"
    assert client.get("/api/info", headers={"Via": "proxy"}).status_code == 403
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    assert client.get("/api/status").status_code == 403
    monkeypatch.delenv("MI_FITNESS_TRUST_LOOPBACK")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "required")
    assert client.get("/api/info").status_code == 401


def test_loopback_requires_opt_in_and_no_proxy_markers(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "demo", False)
    monkeypatch.delenv("MI_FITNESS_TRUST_LOOPBACK")
    assert client.get("/api/info").status_code == client.post("/api/sync").status_code == 403
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    assert client.get("/api/info").status_code == 200
    for name in ("Via", "Forwarded", "X-Real-IP", "X-Forwarded-Port", "X-Forwarded-Host",
                 "X-Forwarded-Other", "CF-Connecting-IP", "True-Client-IP"):
        assert client.get("/api/info", headers={name: "fixture"}).status_code == 403


def test_issued_remote_key_and_proxy_admin_require_separate_opt_in(client, monkeypatch):
    remote = TestClient(client.app, base_url="http://127.0.0.1", client=("172.17.0.2", 12000))
    key = auth_routes._create_key_record(client.app.state.db, "u1", "tok", "cn", None)
    remote.headers.update({"X-API-Key": key, "X-Admin-Key": "test-admin"})
    assert remote.get("/api/info").status_code == 200
    assert remote.get("/api/auth/keys").status_code == 403
    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    monkeypatch.delenv("MI_FITNESS_ADMIN_PROXY_IPS", raising=False)
    assert remote.get("/api/auth/keys", headers={"X-Forwarded-Proto": "https"}).status_code == 403
    monkeypatch.setenv("MI_FITNESS_ADMIN_PROXY_IPS", "172.17.0.2")
    assert remote.get("/api/auth/keys").status_code == 403
    for proto in ("http", "https, http", "https,https"):
        assert remote.get("/api/auth/keys", headers={"X-Forwarded-Proto": proto}).status_code == 403
    remote.headers["X-Forwarded-Proto"] = "https"
    assert remote.get("/api/auth/keys", headers={"X-Admin-Key": "wrong"}).status_code == 403
    assert remote.get("/api/auth/keys").status_code == 200


@pytest.mark.parametrize(("dc", "region", "host", "expected"), [
    ("sgp", "cn", "account", 409), ("sgp", "sg", "account", 200),
    (None, "cn", "sgp.account", 409), (None, "sg", "sgp.account", 200),
    ("cn", "cn", "account", 200), ("cn", "cn", "sgp.account", 409),
    ("c3", "cn", "account", 200), ("c3", "sg", "account", 409),
    (None, "cn", "c3.account", 200), (None, "cn", "c3.lp.account", 200),
    (None, "sg", "c3.lp.account", 409), ("c3", "cn", "sgp.account", 409),
    (None, "cn", "account", 409), ("ak", "cn", "account", 409),
    ("in", "i2", "account", 200), ("unknown", "cn", "account", 409),
])
def test_qr_ticket_dc_aliases_and_host(client, monkeypatch, dc, region, host, expected):
    monkeypatch.setattr(client.app.state, "demo", False)

    def fake(req):
        if req.url.path == "/image":
            assert expected == 200
            return httpx.Response(200, content=b"image")
        data = {"lp": f"https://{host}.xiaomi.com/poll", "qr": "https://account.xiaomi.com/image"}
        if dc is not None:
            data["dc"] = dc
        return httpx.Response(200, json=data)

    monkeypatch.setattr(auth_routes, "build_async_http_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(fake), **kw))
    response = client.post("/api/auth/qr/start", params={"region": region})
    assert response.status_code == expected
    if expected == 409:
        detail = response.json()["detail"]
        assert "代理" in detail and "VPN" in detail and "密码登录" in detail
        assert "xiaomi.com" not in detail and "unknown" not in detail
        if dc == "sgp":
            assert "sg" in detail and "cn" in detail
        elif dc == "c3" and host == "sgp.account":
            assert "冲突" in detail
        elif dc == "c3":
            assert "cn" in detail and region in detail
        elif dc == "cn":
            assert "冲突" in detail
        elif dc in {"ak", "unknown"}:
            assert "无法确认" in detail



async def test_report_calendar_consistent_across_rest_mcp_pool_and_midnight(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, timedelta

    from mi_fitness_mcp import build_commit, reporting, server
    from mi_fitness_mcp.models import DailyActivity

    # Same instant either side of midnight in different calendars. No system clock changes.
    instant = datetime(2025, 6, 30, 0, 30, tzinfo=UTC)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is not None
            return instant.astimezone(tz)

    monkeypatch.setattr(reporting, "datetime", Frozen)
    monkeypatch.delenv("MI_FITNESS_TIMEZONE", raising=False)
    state = client.app.state
    qs = state.default_context.query_service
    monkeypatch.setattr(server, "config", state.config)
    monkeypatch.setattr(server, "agent_mode", True)
    monkeypatch.setattr(server, "query_service", qs)
    monkeypatch.setattr(server, "demo_mode", True)
    monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
    day = "2025-06-30"
    yesterday = "2025-06-29"
    q = {"start_date": yesterday, "end_date": day, "chart_metric": "steps"}
    qs.db.upsert("daily_activity", [
        DailyActivity(id=f"fixture-{i}", date=(instant.date()-timedelta(days=i)).isoformat(),
                      provider="mi_fitness", source_type="cloud_session", user_id=qs.user_id, steps=1 if i==0 else 100,
                      distance_m=1, active_kcal=1) for i in range(39)
    ])

    async def tool(name, **args):
        out = await server._on_call_tool(None, SimpleNamespace(name=name, arguments=args))
        assert not out.is_error, out.content[0].text
        return out.structured_content, out.content[0].text

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(server, "_query_pool", pool)
        info = client.get("/api/info").json()
        assert info["schema_version"] == info["target_schema_version"] == SCHEMA_VERSION
        assert info["build_commit"] == build_commit()
        for os_zone in ("UTC", "America/Los_Angeles"):
            monkeypatch.setenv("TZ", os_zone)
            r = client.get("/api/report", params=q).json()
            mcp, text = await tool("get_period_report", **q)
            assert r["data"] == mcp["data"] and r["timezone"] == mcp["timezone"] == "UTC"
            assert "已结束日" in text and "-50.0" not in text
            assert r["data"]["change_pct"]["total_steps"] == 0
            assert client.get("/api/overview").json()["data"]["date"] == day
            assert client.get("/api/status?deep=false").json()["today"] == day
            ctx, text = await tool("get_health_context", days=2, metrics=["steps"])
            assert ctx["data"]["period"]["end_date"] == day and not ctx["data"]["highlights"]
            assert "comparison_value=100" in text and "change_pct=0" in text
            summary, _ = await tool("get_period_report", detail="summary", **q)
            assert summary["data"]["comparison"] == r["data"]["comparison"]
        dash = client.get("/api/dashboard", params={"start_date": yesterday, "end_date": day, "compact": True})
        assert dash.json()["data"]["personal"]["baseline"]["steps"]["delta"] is None

        async def check(zone, expected_day, age):
            state.config.timezone = zone
            body, _ = await tool("get_health_context", days=1, metrics=["steps"])
            assert body["timezone"] == zone and body["generated_at"][:10] == expected_day
            assert body["data"]["period"]["end_date"] == expected_day
            http = client.get("/api/overview").json()
            assert http["timezone"] == zone and http["data"]["date"] == expected_day
            past, _ = await tool("get_health_context", days=1, metrics=["steps"], end_date=yesterday)
            item = past["data"]["metrics"]["steps"]
            assert (item["staleness_days"], item["stale"]) == (age if age <= 1 else 0, False)
            assert item["quality"] == ("in_progress" if not age else "complete")

        await check("UTC", day, 1)
        await check("Asia/Shanghai", day, 1)
        await check("America/Los_Angeles", yesterday, 0)
        instant += timedelta(hours=7)
        await check("America/Los_Angeles", day, 1)
        instant += timedelta(days=1)
        await check("America/Los_Angeles", "2025-07-01", 2)


def test_only_admin_sees_pending_migration_count_and_revoke_clears_legacy_secret(client, monkeypatch):
    db = client.app.state.db
    key = auth_routes._create_key_record(db, "u", "temporary", "cn", None)
    with db._write_connection() as conn:
        conn.execute("UPDATE api_keys SET pass_token='legacy-fixture'")
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda *_: False)
    api_context._migrate_key_secrets(db)
    assert "pending_credential_migrations" not in client.get("/api/info").json()
    assert client.get("/api/auth/keys", headers={"X-Admin-Key": "bad"}).status_code == 401
    res = client.get("/api/auth/keys")
    assert res.json()["pending_credential_migrations"] == 1 and "legacy-fixture" not in res.text
    assert client.delete("/api/auth/keys/" + key[:16]).status_code == 200
    assert client.get("/api/auth/keys").json()["pending_credential_migrations"] == 0
    assert db.api_key_row(key)["pass_token"] == ""


@pytest.mark.parametrize("reply", ["timeout", "proxy", 204, 408, 403, 502])
def test_qr_waiting_is_distinct_from_proxy_and_http_errors(client, monkeypatch, reply):
    monkeypatch.setattr(client.app.state, "demo", False)
    seed_qr_session(client.app.state)

    async def get(*_, **__):
        if reply == "timeout":
            raise httpx.ReadTimeout("private")
        if reply == "proxy":
            raise httpx.ProxyError("private")
        return httpx.Response(reply, text="private")

    monkeypatch.setattr(auth_routes, "_get_qr_http_client", lambda _: SimpleNamespace(get=get))
    r = client.get("/api/auth/qr/poll", params={"token": "fixture"})
    if reply in {"timeout", 204, 408}:
        assert r.json() == {"status": "waiting"}
    else:
        assert r.status_code == 502 and "代理" in r.json()["detail"] and "private" not in r.text
    assert not client.app.state.qr_sessions["fixture"].get("polling")


def test_login_continuation_scoped_single_use_and_expiring(client, monkeypatch):
    from mi_fitness_mcp.auth.password_login import PasswordLoginResult

    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    jar = httpx.Cookies({"fixture": "not-for-the-browser"})
    uses = []

    async def challenge(*_, continuation=None, **kw):
        uses.append(continuation is jar)
        return PasswordLoginResult(status="verification_required", verification_url="https://account.xiaomi.com/",
                                   continuation=jar)

    monkeypatch.setattr(auth_routes, "login_with_password", challenge)
    path = "/api/auth/login"
    payload = {"username": "alice", "password": "private", "region": "cn"}
    start = client.post(path, json=payload)
    assert "not-for-the-browser" not in start.text and "private" not in start.text
    resume = {**payload, "verification_id": start.json()["verification_id"]}
    for changed in ({"username": "bob"}, {"region": "sg"}):
        assert client.post(path, json={**resume, **changed}).status_code == 409
    assert uses == [False]
    assert client.post(path, json=resume).status_code == 409  # challenge again: stop, no loop
    assert client.post(path, json=resume).status_code == 409
    assert uses == [False, True] and not state.login_verifications
    again = client.post(path, json=payload).json()["verification_id"]
    now = time.monotonic()
    monkeypatch.setattr(auth_routes, "time", SimpleNamespace(monotonic=lambda: now + 301))
    assert client.post(path, json={**payload, "verification_id": again}).status_code == 409
    assert uses == [False, True, False] and not state.login_verifications


@pytest.mark.parametrize("outcome", ["connected", "failed", "different_user", "no_token"])
@pytest.mark.parametrize("query", ["?dc=ak", "?dc=other", ""])
def test_qr_ak_requires_explicit_choice_and_verified_session(client, monkeypatch, outcome, query):
    state = client.app.state
    monkeypatch.setattr(state, "demo", False)
    monkeypatch.setattr(state, "default_context", None)
    calls = []

    def upstream(req):
        if req.url.path == "/poll":
            return httpx.Response(200, json={"code": 0, "userId": "fixture",
                                              "passToken": "" if outcome == "no_token" else "initial"})
        if req.url.path == "/image":
            return httpx.Response(200, content=b"image")
        return httpx.Response(200, json={"lp": f"https://account.xiaomi.com/poll{query}",
                                         "qr": "https://account.xiaomi.com/image"})

    async def connect(adapter):
        calls.append(adapter.region)
        assert adapter.pass_token == "initial"
        adapter.pass_token = "renewed"
        if outcome == "different_user":
            adapter.user_id = "other"
        return outcome != "failed"

    monkeypatch.setattr(auth_routes, "build_async_http_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(upstream), **kw))
    monkeypatch.setattr(api_context.MiFitnessCloudAdapter, "connect", connect)
    monkeypatch.setattr(api_context.MiFitnessCloudAdapter, "_fetch_key", lambda *_: pytest.fail("health probe"))
    url = "/api/auth/qr/start?region=cn"
    assert client.post(url).status_code == 409
    assert not state.qr_sessions
    start = client.post(url + "&allow_unconfirmed_region=true")
    assert start.status_code == 200 and start.json()["region_verified"] is False
    assert client.get(start.json()["qr_image"]).content == b"image"
    poll = "/api/auth/qr/poll?token=" + start.json()["qr_token"]
    result = client.get(poll)
    assert "initial" not in result.text and "renewed" not in result.text
    assert calls == ([] if outcome == "no_token" else ["cn"])
    if outcome == "connected":
        assert result.status_code == 200 and result.json()["api_key"]
        assert auth.load_mi_fitness_token() == ("fixture", "renewed")
        assert client.get(poll).json()["api_key"] is None
    else:
        assert result.status_code in (400, 502)
        assert auth.load_mi_fitness_token() == (None, None)
        assert not state.default_context
        assert client.get(poll).json().get("status") == "expired"
    assert len(client.get("/api/auth/keys").json()["data"]) == int(outcome == "connected")


@pytest.mark.parametrize(
    "dc,host",
    [
        ("ak", "sgp.account"),
        ("ak", "c3.account"),
        ("other", "cn.account"),
        ("sg", "account"),
        ("cn", "sgp.account"),
        ("c3", "sgp.account"),
    ],
)
def test_qr_compat_does_not_override_other_routing_errors(client, monkeypatch, dc, host):
    monkeypatch.setattr(client.app.state, "demo", False)

    def reply(req):
        assert req.url.path.endswith("/loginUrl")
        return httpx.Response(200, json={"dc": dc, "lp": f"https://{host}.xiaomi.com/poll",
                                         "qr": "https://account.xiaomi.com/image"})

    monkeypatch.setattr(auth_routes, "build_async_http_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(reply), **kw))
    assert client.post("/api/auth/qr/start?region=cn&allow_unconfirmed_region=true").status_code == 409
    assert not client.app.state.qr_sessions


def test_report_totals_and_chart_share_snapshot_across_writer_commit(client, monkeypatch):
    from contextlib import closing

    from mi_fitness_mcp.models import DailyActivity

    db = client.app.state.default_context.query_service.db
    day = "2020-05-02"

    def activity(date, steps):
        return DailyActivity(id=date, date=date, user_id=DEMO_USER_ID, provider="mi_fitness",
                             source_type="cloud_session", steps=steps)

    with closing(Database(db.db_path)) as writer:
        writer.upsert("daily_activity", [activity("2020-05-01", 100), activity(day, 100)])
        original = db.daily_activity_days
        committed = False

        def read_then_commit(*args, **kwargs):
            nonlocal committed
            rows = original(*args, **kwargs)
            if not committed:
                committed = True
                assert writer.upsert("daily_activity", [activity(day, 200)])["updated"] == 1
            return rows

        monkeypatch.setattr(db, "daily_activity_days", read_then_commit)
        for expected in (100, 200):
            res = client.get("/api/report", params={"start_date": day, "end_date": day, "chart_metric": "steps"})
            assert res.status_code == 200 and committed
            r = res.json()["data"]
            assert r["metrics"]["total_steps"] == r["daily"]["steps"]["current"][0] == expected
            assert r["change_pct"]["total_steps"] == expected - 100
