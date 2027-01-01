"""Regression tests for v1.1.6 deep security, performance, reliability, and frontend optimizations."""

from __future__ import annotations

import asyncio
import errno
import json
import shutil
import subprocess
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import config as config_module
from mi_fitness_mcp import security as security_module
from mi_fitness_mcp import server as server_module
from mi_fitness_mcp.annual import build_annual_report, export_annual_html, render_annual_html
from mi_fitness_mcp.annual.metrics import resolve_target_year
from mi_fitness_mcp.annual.renderer import THEMES
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    ActivitySample,
    BodyMeasurement,
    DailyActivity,
    HeartRateSample,
    SleepSession,
    SpO2Sample,
)
from mi_fitness_mcp.reporting import local_today_str
from mi_fitness_mcp.security import file_lock
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.web import DEFAULT_ASSETS_DIR

STATIC = DEFAULT_ASSETS_DIR / "static"


def _isolate_api(monkeypatch, tmp_path: Path, *, user_id: str = "u_iso") -> tuple[Config, dict[str, str]]:
    db_path = tmp_path / "iso.db"
    cfg_path = tmp_path / "config.json"
    store: dict[str, str] = {}
    monkeypatch.setattr(config_module, "get_config_path", lambda: cfg_path)
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY_FILE", str(tmp_path / "secret.key"))
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_TRUST_LOOPBACK", raising=False)
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda k, v: store.__setitem__(k, v) or True)
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda k: store.get(k))
    monkeypatch.setattr(api_context, "delete_api_key_secret", lambda k: store.pop(k, None))
    cfg = Config(mode="mi_fitness_cloud", region="cn", database_path=db_path, timezone="Asia/Shanghai")
    config_module.save_config(cfg)
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, user_id, "pt_default"))
    return cfg, store


def _insert_db_key(
    db: Database,
    raw_key: str,
    user_id: str,
    scopes: list[str],
    store: dict[str, str] | None = None,
) -> str:
    identifier = security_module.api_key_id(raw_key)
    if store is not None:
        store[identifier] = "pt_key_secret"
    with db._write_connection() as conn:
        conn.execute(
            "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, scopes, expires_at, rate_limit_rpm) "
            "VALUES (?,?,?,'',?,?,?,?,?)",
            (identifier, "fixture", user_id, "cn", "2026-01-01T00:00:00+00:00", json.dumps(scopes), None, None),
        )
        conn.commit()
    return identifier


# ------------------------------------------------------------------ security & auth


def test_zero_scope_api_key_rejected_by_gate_before_vault_or_last_used_at(tmp_path, monkeypatch):
    _isolate_api(monkeypatch, tmp_path)
    raw_key = "mif_sk_zeroscope_fixture_0123456789abcdef"

    def boom(*_args, **_kwargs):
        raise AssertionError("Zero-scope key must be rejected before touching secret vault")

    monkeypatch.setattr(api_context, "load_api_key_secret", boom)
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        identifier = _insert_db_key(client.app.state.db, raw_key, "u_iso", scopes=[])
        headers = {"X-API-Key": raw_key}
        for path in ("/api/info", "/api/status", "/openapi.json", "/docs"):
            resp = client.get(path, headers=headers)
            assert resp.status_code == 403, f"{path}: {resp.status_code} {resp.text}"
        root_resp = client.get("/", headers={**headers, "Accept": "application/json"})
        assert root_resp.status_code == 403
        # last_used_at must remain untouched because gate rejected the key early.
        with client.app.state.db._get_connection() as conn:
            row = conn.execute("SELECT last_used_at FROM api_keys WHERE key = ?", (identifier,)).fetchone()
        assert row is not None and row["last_used_at"] is None


def test_root_json_enforces_allowed_origin(tmp_path, monkeypatch):
    _isolate_api(monkeypatch, tmp_path)
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        resp = client.get(
            "/",
            headers={"Accept": "application/json", "Origin": "https://evil.example"},
        )
        assert resp.status_code == 403
        ok_resp = client.get("/", headers={"Accept": "application/json"})
        assert ok_resp.status_code == 200


def test_api_status_exposes_can_sync_flag(tmp_path, monkeypatch):
    _, store = _isolate_api(monkeypatch, tmp_path)
    ro_key = "mif_sk_readonly_fixture_0123456789abcdef"
    rw_key = "mif_sk_readsync_fixture_0123456789abcdef"
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        _insert_db_key(client.app.state.db, ro_key, "u_iso", scopes=["read"], store=store)
        _insert_db_key(client.app.state.db, rw_key, "u_iso", scopes=["read", "sync"], store=store)

        r_ro = client.get("/api/status?deep=false", headers={"X-API-Key": ro_key})
        assert r_ro.status_code == 200
        assert r_ro.json()["can_sync"] is False

        r_rw = client.get("/api/status?deep=false", headers={"X-API-Key": rw_key})
        assert r_rw.status_code == 200
        assert r_rw.json()["can_sync"] is True


def test_file_lock_read_only_fallback_on_erofs_and_eacces(tmp_path, monkeypatch):
    target = tmp_path / "readonly.lock"
    real_open = open

    def deny_lock(path, *args, **kwargs):
        if Path(path) == target:
            raise OSError(errno.EROFS, "Read-only file system")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", deny_lock)
    entered = False
    with file_lock(target, read_only_fallback=True):
        entered = True
    assert entered is True

    with pytest.raises(OSError), file_lock(target, read_only_fallback=False):
        pass


def test_vault_cache_zeroized_on_recent_sync_early_return(monkeypatch):
    from mi_fitness_mcp import auth as auth_mod
    from mi_fitness_mcp import security as sec_mod

    cleared: list[bool] = []
    monkeypatch.setattr(sec_mod, "clear_vault_cache", lambda: cleared.append(True))
    monkeypatch.setattr(auth_mod, "load_default_account", lambda: (Config(), "", ""))
    monkeypatch.setattr(server_module, "config", Config())
    monkeypatch.setattr(server_module, "query_service", SimpleNamespace(user_id="u1"))

    ok = asyncio.run(
        server_module._recent_cloud_sync(
            SimpleNamespace(user_id="u1"), ["daily_activity"], "2026-04-01", "2026-04-03"
        )
    )
    assert ok is False
    assert len(cleared) >= 1


# ------------------------------------------------------------------ API deadline, singleflight, query params


def test_cached_json_enforces_query_deadline_returns_504(tmp_path, monkeypatch):
    _isolate_api(monkeypatch, tmp_path)
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        def slow_overview(*_args, **_kwargs):
            raise TimeoutError("Query exceeded deadline")

        monkeypatch.setattr(client.app.state.default_context.query_service, "get_overview", slow_overview)
        resp = client.get("/api/overview")
        assert resp.status_code == 504


def test_annual_report_html_singleflight_coalesces_concurrent_requests(tmp_path, monkeypatch):
    from mi_fitness_mcp import annual as annual_mod
    from mi_fitness_mcp.api import _queries as api_queries

    _isolate_api(monkeypatch, tmp_path)
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    build_calls = 0
    real_build = annual_mod.build_annual_report

    def slow_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        time.sleep(0.08)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(annual_mod, "build_annual_report", slow_build)
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        async def fire_three():
            req = SimpleNamespace(
                app=client.app,
                state=SimpleNamespace(api_key_record=None, _api_key_row=None),
                headers={},
                query_params={},
            )

            async def one():
                return await api_queries.get_annual_report_html(
                    request=req, year=2025, step_goal=8000, theme="moonlight", download=False
                )

            return await asyncio.gather(one(), one(), one())

        responses = asyncio.run(fire_three())
        assert len(responses) == 3
        assert build_calls == 1
        # Each HTTP response gets its own unique per-request CSP nonce while sharing the single cached HTML template.
        assert responses[0].body != responses[1].body
        assert all(b"2025" in r.body for r in responses)


def test_api_sleep_and_activity_samples_low_bandwidth_params(tmp_path, monkeypatch):
    _isolate_api(monkeypatch, tmp_path)
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        db = client.app.state.db
        db.upsert(
            "sleep",
            [
                SleepSession(
                    id="s1",
                    sleep_id="s1",
                    user_id="u_iso",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    start_at="2026-03-01T23:00:00+08:00",
                    end_at="2026-03-02T07:00:00+08:00",
                    duration_minutes=480,
                    time_asleep_minutes=450,
                    time_awake_minutes=30,
                    is_nap=False,
                    stages=[{"stage": "deep", "start_at": "2026-03-01T23:00:00+08:00", "minutes": 450}],
                ),
                SleepSession(
                    id="s2",
                    sleep_id="s2",
                    user_id="u_iso",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    start_at="2026-03-02T23:00:00+08:00",
                    end_at="2026-03-03T07:00:00+08:00",
                    duration_minutes=480,
                    time_asleep_minutes=440,
                    time_awake_minutes=40,
                    is_nap=False,
                    stages=[{"stage": "light", "start_at": "2026-03-02T23:00:00+08:00", "minutes": 440}],
                ),
            ],
        )
        db.upsert(
            "activity_samples",
            [
                ActivitySample(
                    id=f"a{i}",
                    user_id="u_iso",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date="2026-03-02",
                    timestamp=f"2026-03-02T08:{i:02d}:00+08:00",
                    bucket_start="2026-03-02T08:00:00+08:00",
                    steps=10 + i,
                    distance_m=8.0,
                    active_kcal=0.5,
                )
                for i in range(5)
            ],
        )
        r_sleep = client.get(
            "/api/sleep",
            params={"start_date": "2026-03-01", "end_date": "2026-03-04", "include_stages": "false", "limit": 1},
        )
        assert r_sleep.status_code == 200
        body = r_sleep.json()
        assert len(body["data"]) == 1
        assert "stages" not in body["data"][0]
        assert body["has_more"] is True
        assert body["truncated"] is True

        r_act = client.get(
            "/api/activity-samples",
            params={
                "start_date": "2026-03-02",
                "end_date": "2026-03-02",
                "granularity": "minute",
                "limit": 2,
                "include_total": "false",
            },
        )
        assert r_act.status_code == 200
        act_body = r_act.json()
        assert len(act_body["data"]) == 2
        assert act_body["has_more"] is True
        assert act_body.get("total_available") is None


# ------------------------------------------------------------------ storage & analytics


def test_database_query_deadline_interrupts_on_cancel_event(tmp_path):
    db = Database(tmp_path / "cancel.db")
    ev = threading.Event()
    timer = threading.Timer(0.05, ev.set)
    try:
        timer.start()
        t0 = time.monotonic()
        with pytest.raises(TimeoutError), db.query_deadline(30.0, cancel_event=ev), db._get_connection() as conn:
            conn.execute(
                "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 50000000) "
                "SELECT sum(x) FROM cnt"
            ).fetchone()
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, f"Expected prompt interruption via cancel_event, took {elapsed:.2f}s"
    finally:
        timer.cancel()
        db.close()


def test_export_rows_activity_samples_uniform_and_mixed_offset(tmp_path):
    db = Database(tmp_path / "export_act.db")
    try:
        uniform = [
            ActivitySample(
                id=f"u{i}",
                user_id="u_uni",
                provider="mi_fitness",
                source_type="cloud_session",
                date="2026-05-01",
                timestamp=f"2026-05-01T0{i}:15:00+08:00",
                bucket_start=f"2026-05-01T0{i}:00:00+08:00",
                steps=100 * i,
                distance_m=50.0,
                active_kcal=2.0,
            )
            for i in (3, 1, 2)
        ]
        db.upsert("activity_samples", uniform)

        # Uniform offset fast path must return strictly ordered rows and accurate count.
        cols = ("timestamp", "steps", "distance_m", "active_kcal")
        with db.export_rows(
            "activity_samples", "u_uni", "2026-05-01", "2026-05-01", cols, include_count=True
        ) as (cnt, cur):
            rows = cur.fetchall()
        assert cnt == 3
        assert [r[0] for r in rows] == [
            "2026-05-01T01:15:00+08:00",
            "2026-05-01T02:15:00+08:00",
            "2026-05-01T03:15:00+08:00",
        ]

        # Mixed DST offsets must fall back to epoch ordering so chronological UTC instant wins.
        mixed = [
            ActivitySample(
                id="m_late_local_early_utc",
                user_id="u_mix",
                provider="mi_fitness",
                source_type="cloud_session",
                date="2026-10-25",
                timestamp="2026-10-25T02:30:00+02:00",  # 00:30Z (earlier!)
                bucket_start="2026-10-25T02:30:00+02:00",
                steps=10,
                distance_m=5.0,
                active_kcal=1.0,
            ),
            ActivitySample(
                id="m_same_local_later_utc",
                user_id="u_mix",
                provider="mi_fitness",
                source_type="cloud_session",
                date="2026-10-25",
                timestamp="2026-10-25T02:30:00+01:00",  # 01:30Z (later!)
                bucket_start="2026-10-25T02:30:00+01:00",
                steps=20,
                distance_m=10.0,
                active_kcal=2.0,
            ),
        ]
        db.upsert("activity_samples", mixed)
        with db.export_rows(
            "activity_samples", "u_mix", "2026-10-25", "2026-10-25", cols, include_count=True
        ) as (cnt2, cur2):
            rows2 = cur2.fetchall()
        assert cnt2 == 2
        assert [r[0] for r in rows2] == [
            "2026-10-25T02:30:00+02:00",
            "2026-10-25T02:30:00+01:00",
        ]
    finally:
        db.close()


def test_best_main_sleep_score_rejects_excluded_overlap_duplicate_and_max_date(tmp_path):
    db = Database(tmp_path / "best_sleep.db")
    try:
        svc = AnalyticsService(db, "u")
        db.upsert(
            "sleep",
            [
                # Authoritative unscored sleep with rich stages on 2026-03-10
                SleepSession(
                    id="authoritative_band",
                    sleep_id="authoritative_band",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    start_at="2026-03-09T23:00:00+08:00",
                    end_at="2026-03-10T07:00:00+08:00",
                    duration_minutes=480,
                    time_asleep_minutes=460,
                    time_awake_minutes=20,
                    sleep_score=None,
                    is_nap=False,
                    stages=[
                        {"stage": "deep", "start_at": "2026-03-09T23:00:00+08:00", "minutes": 120},
                        {"stage": "light", "start_at": "2026-03-10T01:00:00+08:00", "minutes": 240},
                        {"stage": "rem", "start_at": "2026-03-10T05:00:00+08:00", "minutes": 100},
                    ],
                ),
                # Shorter overlapping duplicate without stages carrying an inflated score=99
                SleepSession(
                    id="dup_scored_99",
                    sleep_id="dup_scored_99",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    start_at="2026-03-09T23:30:00+08:00",
                    end_at="2026-03-10T06:30:00+08:00",
                    duration_minutes=420,
                    time_asleep_minutes=400,
                    time_awake_minutes=20,
                    sleep_score=99,
                    is_nap=False,
                    stages=[],
                ),
                # Genuine earlier scored night = 84
                SleepSession(
                    id="valid_84",
                    sleep_id="valid_84",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    start_at="2026-03-01T23:00:00+08:00",
                    end_at="2026-03-02T07:00:00+08:00",
                    duration_minutes=480,
                    time_asleep_minutes=440,
                    time_awake_minutes=40,
                    sleep_score=84,
                    is_nap=False,
                    stages=[{"stage": "deep", "start_at": "2026-03-01T23:00:00+08:00", "minutes": 440}],
                ),
            ],
        )
        best = svc._best_main_sleep_score("u", end_date="2026-03-31")
        assert best is not None
        assert best["sleep_score"] == 84

        # Extreme end_date=9999-12-31 must not raise OverflowError.
        best_max = svc._best_main_sleep_score("u", end_date="9999-12-31")
        assert best_max is not None and best_max["sleep_score"] == 84
    finally:
        db.close()


def test_get_anomalies_uses_include_current_false_and_hr_summary_warm_zero_sql(tmp_path, monkeypatch):
    db = Database(tmp_path / "perf_analytics.db")
    try:
        base_day = date(2026, 4, 15)
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id=f"d{i}",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date=(base_day - timedelta(days=i)).isoformat(),
                    steps=7000 + i * 10,
                    distance_m=5000.0,
                    active_kcal=250.0,
                )
                for i in range(40)
            ],
        )
        db.upsert(
            "heart_rate",
            [
                HeartRateSample(
                    id=f"hr{i}",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    timestamp=f"{(base_day - timedelta(days=i)).isoformat()}T08:00:00+08:00",
                    bpm=62 + (i % 8),
                    sample_type="resting" if i % 2 == 0 else "passive",
                )
                for i in range(45)
            ],
        )
        svc = AnalyticsService(db, "u")

        # 1) get_anomalies passes include_current=False & include_associations=False to get_personal_insights.
        seen_kwargs: list[dict] = []
        real_insights = svc.get_personal_insights

        def spy_insights(*args, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return real_insights(*args, **kwargs)

        monkeypatch.setattr(svc, "get_personal_insights", spy_insights)
        svc.get_anomalies(end_date="2026-04-15", days=3, metrics=["steps"])
        assert len(seen_kwargs) == 1
        assert seen_kwargs[0]["include_current"] is False
        assert seen_kwargs[0]["include_associations"] is False

        # 2) Multi-month get_heart_rate_summary warm hit executes 0 SQL statements.
        first = svc.get_heart_rate_summary("2026-03-01", "2026-04-15")
        assert first["overall"]["count"] > 0
        sql_count = 0
        with db._get_connection() as conn:
            conn.set_trace_callback(lambda _s: _inc())

            def _inc():
                nonlocal sql_count
                sql_count += 1

            second = svc.get_heart_rate_summary("2026-03-01", "2026-04-15")
            conn.set_trace_callback(None)
        assert second == first
        assert sql_count == 0
    finally:
        db.close()


def test_period_metrics_weight_filters_invalid_calendar_dates(tmp_path):
    db = Database(tmp_path / "weight_bad_date.db")
    try:
        db.upsert(
            "body_measurements",
            [
                BodyMeasurement(
                    id="ok1",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    timestamp="2026-02-28T08:00:00+08:00",
                    weight_kg=65.2,
                ),
            ],
        )
        # Inject legacy malformed calendar date directly into SQLite.
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO body_measurements (id, user_id, provider, source_type, timestamp, weight_kg) "
                "VALUES ('bad1', 'u', 'mi_fitness', 'cloud_sample', '2026-02-30T08:00:00+08:00', 99.9)"
            )
            conn.commit()
        svc = AnalyticsService(db, "u")
        rep = svc.get_period_report("2026-02-01", "2026-02-28", metrics=["weight"], compare=False)
        assert rep["metrics"]["weight_kg_end"] == 65.2
    finally:
        db.close()


def test_annual_resolve_target_year_ignores_abnormal_hb_and_rejects_windows_device_names(tmp_path):
    db = Database(tmp_path / "annual_edge.db")
    try:
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id="d2024",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date="2024-06-15",
                    steps=9000,
                    distance_m=6200.0,
                    active_kcal=300.0,
                )
            ],
        )
        db.upsert(
            "heart_rate",
            [
                HeartRateSample(
                    id="hr1",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    timestamp="2024-06-15T07:00:00+08:00",
                    bpm=56,
                    sample_type="resting",
                ),
                HeartRateSample(
                    id="hr2",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    timestamp="2024-06-15T18:00:00+08:00",
                    bpm=162,
                    sample_type="active",
                ),
            ],
        )
        db.upsert(
            "spo2",
            [
                SpO2Sample(
                    id="sp1",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    timestamp="2024-06-15T07:05:00+08:00",
                    spo2_pct=98,
                )
            ],
        )
        db.upsert(
            "abnormal_heart_beat",
            [
                AbnormalHeartBeatEvent(
                    id="abn2025",
                    event_id="abn2025",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    start_at="2025-02-01T10:00:00+08:00",
                    end_at="2025-02-01T10:01:00+08:00",
                    duration_seconds=60,
                )
            ],
        )
        svc = AnalyticsService(db, "u")
        # 2025 only has abnormal_heart_beat -> auto-selected year must be 2024.
        assert resolve_target_year(svc, None)[0] == 2024

        report = build_annual_report(svc, year=2024, theme="paper")
        assert report["vitals"]["heart_rate"]["avg_resting_bpm"] == 56.0
        assert report["vitals"]["heart_rate"]["max_bpm"] == 162
        assert report["vitals"]["spo2"]["avg_spo2"] == 98.0

        # Windows reserved device names must be rejected by export_annual_html.
        for bad in ("NUL.html", "CON.html", "COM1.html", "LPT9.html"):
            with pytest.raises(ValueError):
                export_annual_html(report, bad, allowed_root=tmp_path)

        # Annual renderer paper contrast & poster export improvements.
        assert THEMES["paper"].poster_accent == "#9c3e29"
        assert THEMES["paper"].poster_muted == "#535d70"
        html_out = render_annual_html(report, theme="paper")
        assert "canvas.toBlob" in html_out
        assert "card.querySelector('.hm-svg')" in html_out
        assert "Math.abs(mount.clientWidth - lastW) > 1" in html_out
        assert "g1.addColorStop(1, 'transparent')" not in html_out
    finally:
        db.close()


# ------------------------------------------------------------------ MCP protocol & wire cache


def test_mcp_schema_budget_wire_cache_and_error_sanitization(tmp_path, monkeypatch):
    db = Database(tmp_path / "mcp_v116.db")
    try:
        today = local_today_str()
        future_day = (date.fromisoformat(today) + timedelta(days=30)).isoformat()
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id="past1",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date=today,
                    steps=8500,
                    distance_m=6000.0,
                    active_kcal=300.0,
                ),
                DailyActivity(
                    id="future1",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date=future_day,
                    steps=99999,
                    distance_m=50000.0,
                    active_kcal=1500.0,
                ),
            ],
        )
        svc = AnalyticsService(db, "u")
        monkeypatch.setattr(server_module, "query_service", svc)
        monkeypatch.setattr(server_module, "demo_mode", False)
        monkeypatch.setattr(server_module, "config", Config(database_path=tmp_path / "mcp_v116.db"))
        server_module._mcp_response_cache.clear()

        async def run_checks():
            # 1) Full-mode tools/list schema budget stays slim & sync_recent declares error fields.
            monkeypatch.setattr(server_module, "agent_mode", False)
            monkeypatch.setattr(server_module, "recent_sync_enabled", False)
            full_tools = await server_module.list_tools()
            full_bytes = len(json.dumps([t.model_dump(exclude_none=True) for t in full_tools]).encode("utf-8"))
            assert full_bytes < 52_000, f"Full tools/list bloated: {full_bytes} bytes"

            monkeypatch.setattr(server_module, "agent_mode", True)
            monkeypatch.setattr(server_module, "recent_sync_enabled", True)
            agent_tools = await server_module.list_tools()
            agent_bytes = len(json.dumps([t.model_dump(exclude_none=True) for t in agent_tools]).encode("utf-8"))
            assert agent_bytes < 21_000, f"Agent tools/list bloated: {agent_bytes} bytes"
            sync_recent_tool = next(t for t in agent_tools if t.name == "sync_recent")
            sr_props = sync_recent_tool.output_schema["properties"]
            assert {"error", "error_code", "retryable"}.issubset(sr_props.keys())

            # 2) Wire cache shares exact generated_at across agent-text, agent-json, and raw calls with 1 compute.
            calls = 0
            orig_ctx = svc.get_health_context

            def counted_ctx(*args, **kwargs):
                nonlocal calls
                calls += 1
                return orig_ctx(*args, **kwargs)

            monkeypatch.setattr(svc, "get_health_context", counted_ctx)
            monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
            req = SimpleNamespace(name="get_health_context", arguments={"days": 7, "metrics": ["steps"]})
            r_text = await server_module._on_call_tool(None, req)
            monkeypatch.setenv("MI_FITNESS_MCP_TEXT", "json")
            r_json = await server_module._on_call_tool(None, req)
            monkeypatch.setattr(server_module, "agent_mode", False)
            r_raw, _ = await server_module._call_tool_payload("get_health_context", req.arguments)
            assert calls == 1
            assert r_text.structured_content["generated_at"] == r_json.structured_content["generated_at"]
            assert r_text.structured_content["generated_at"] == r_raw["generated_at"]
            assert json.loads(r_json.content[0].text) == r_text.structured_content

            # 3) get_personal_records MCP evidence excludes future rows.
            rec_payload, _ = await server_module._call_tool_payload("get_personal_records", {"step_goal": 8000})
            assert rec_payload["data"]["evidence"]["steps"]["data_through"] == today
            assert rec_payload["data"]["evidence"]["steps"]["coverage"]["observed_days"] == 1

            # 4) Agent mode sanitizes unexpected internal_error messages.
            monkeypatch.setattr(server_module, "agent_mode", True)
            monkeypatch.setattr(svc, "get_health_context", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("secret/path/leak")))
            server_module._mcp_response_cache.clear()
            err_res = await server_module._on_call_tool(None, req)
            assert err_res.is_error is True
            assert "secret/path/leak" not in err_res.content[0].text

        asyncio.run(run_checks())
    finally:
        db.close()


# ------------------------------------------------------------------ frontend JS regressions


def test_frontend_v116_optimizations_via_node(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = r"""
        import assert from 'node:assert/strict';

        // 1) api.js: downloadFile falls back on NotAllowedError (not only SecurityError), uses 60s revoke,
        //    and request() hits response cache even when AbortSignal is passed.
        globalThis.localStorage = { getItem: () => '' };
        globalThis.sessionStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        const delays = [];
        globalThis.setTimeout = (fn, ms) => { delays.push(ms); fn(); return 1; };
        let clicked = '';
        globalThis.document = {
          body: { append() {}, appendChild: (el) => el },
          createElement: () => ({ click() { clicked = this.download; }, remove() {} }),
          dispatchEvent() {},
          addEventListener() {},
        };
        globalThis.window = {
          showSaveFilePicker: async () => { throw new DOMException('blocked gesture', 'NotAllowedError'); },
        };
        let fetches = 0;
        globalThis.fetch = async (url) => {
          fetches++;
          if (url.startsWith('/api/export')) return { ok: true, status: 200, blob: async () => new Blob(['csv']) };
          return { status: 200, text: async () => JSON.stringify({ data: { ok: 1 } }) };
        };
        const { downloadFile, get } = await import('./js/lib/api.js');
        assert.equal(await downloadFile('/api/export', { format: 'csv' }, 'out.csv'), true);
        assert.equal(clicked, 'out.csv');
        assert.equal(delays.at(-1), 60000);

        const before = fetches;
        await get('/api/overview');
        const ac = new AbortController();
        await get('/api/overview', undefined, { signal: ac.signal });
        assert.equal(fetches, before + 1);

        // 2) data.js: sends include_total=false for activity_samples and include_stages=false, limit=500 for sleep.
        const urls = [];
        globalThis.fetch = async (url) => {
          urls.push(url);
          return { status: 200, text: async () => JSON.stringify({ data: [] }) };
        };
        const { default: dataView } = await import('./js/views/data.js');
        const { state } = await import('./js/state.js');
        state.range = { start: '2026-04-01', end: '2026-04-07' };
        const segClicks = [];
        const dataRoot = {
          isConnected: true, innerHTML: '', contains: () => true,
          querySelector: () => null,
          addEventListener(ev, fn) { if (ev === 'click') segClicks.push(fn); },
        };
        dataView.init(dataRoot);
        const switchSeg = async (seg) => {
          const btn = { dataset: { seg }, closest: (s) => (s === '[data-seg]' ? btn : null) };
          segClicks.forEach((fn) => fn({ target: btn }));
          await new Promise(setImmediate);
        };
        await switchSeg('activity_samples');
        assert.match(urls.at(-1), /include_total=false/);
        await switchSeg('sleep');
        assert.match(urls.at(-1), /include_stages=false/);
        assert.match(urls.at(-1), /limit=500/);

        // 3) sync.js: hides sync controls when can_sync === false and renders cancelled status.
        globalThis.fetch = async (url) => {
          if (url.startsWith('/api/status')) return { status: 200, text: async () => JSON.stringify({ data: { mode: 'mi_fitness_cloud', user_id: 'u1', can_sync: false } }) };
          return { status: 200, text: async () => JSON.stringify({ data: [] }) };
        };
        const { default: syncView } = await import('./js/views/sync.js');
        state.status = null;
        state.firstSync = null;
        const jobSlot = { innerHTML: '' };
        const syncRoot = { isConnected: true, innerHTML: '', querySelector: (s) => (s === '#job' ? jobSlot : null) };
        await syncView.load(syncRoot);
        assert.match(syncRoot.innerHTML, /仅含只读权限/);

        // 4) charts.js: shows quiet fallback notice when Chart.js is unavailable.
        delete globalThis.Chart;
        const { chart } = await import('./js/lib/charts.js');
        const chartEl = { isConnected: true, innerHTML: '' };
        chart(chartEl, [{ date: '2026-04-01', value: 100 }]);
        assert.match(chartEl.innerHTML, /图表组件未加载/);

        // 5) overview.js: omits dangling units (bpm / %) when values are null.
        globalThis.fetch = async () => ({
          status: 200,
          text: async () => JSON.stringify({
            data: {
              overview: {
                date: '2026-04-07',
                today: { steps: null },
                sleep_last_night: null,
                sleep_summary: { has_sleep: false },
                resting_heart_rate: null,
                latest_heart_rate: null,
                latest_spo2: null,
                latest_stress: null,
                latest_weight: null,
                last_7_days: { avg_steps: null, days_with_data: 0, missing_days: 7 },
              },
              report: { metrics: { avg_daily_steps: null, min_spo2: null, avg_stress: null } },
              series: { steps: [], resting_heart_rate: [], sleep_minutes: [], spo2: [], stress: [] },
              evidence: {},
              personal: null,
            },
          }),
        });
        const { default: overviewView } = await import('./js/views/overview.js');
        const ovRoot = {
          isConnected: true, innerHTML: '', contains: () => true,
          addEventListener() {},
          querySelector: () => ({ innerHTML: '' }),
          querySelectorAll: () => [],
        };
        await overviewView.load(ovRoot);
        assert.doesNotMatch(ovRoot.innerHTML, /<b>—<\/b>\s*(bpm|%|小时)/);
        assert.doesNotMatch(ovRoot.innerHTML, /—\s*bpm|—%/);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert done.returncode == 0, done.stderr


def test_cli_setup_rejects_mixed_password_and_token_flags(tmp_path, monkeypatch, capsys):
    from mi_fitness_mcp import main as cli_mod

    monkeypatch.setattr(config_module, "get_config_path", lambda: tmp_path / "config.json")
    with pytest.raises(SystemExit) as exc:
        cli_mod.main(["setup", "--user-id", "12345", "--pass-token", "pt", "--password"])
    assert exc.value.code != 0
    captured = capsys.readouterr()
    assert "不能与" in (captured.out + captured.err)


# ------------------------------------------------------------------ activity_samples cross/same-day placement & partial-minute merge matrix


def _mock_activity_sync(db: Database, pages: dict[str, list[dict]], start: str, end: str, *, uid: str = "u_act") -> dict:
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.services.sync_service import SyncService

    class _Adapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, start_date: str, end_date: str, region: str | None = None):
            return list(pages.get(key, []))

    ad = _Adapter(user_id=uid, pass_token="fake", region="cn")
    ad._ssecurity = "fake"
    ad._c_user_id = uid
    ad._service_token = "fake"
    return asyncio.run(SyncService(ad, db).sync_data_type("daily_activity", start, end, force_full=True))


def _act_item(ts: int, payload: dict, *, sid: str = "band", offset_hours: int = 8, tz_name: str | None = None) -> dict:
    if tz_name is None:
        tz_name = {0: "UTC", 8: "Asia/Shanghai", 9: "Asia/Tokyo", -5: "America/New_York"}.get(
            offset_hours, f"UTC{offset_hours:+03d}:00"
        )
    return {
        "sid": sid,
        "time": ts,
        "value": json.dumps({**payload, "time": ts}),
        "zone_offset": offset_hours * 3600,
        "zone_name": tz_name,
    }


def _snapshot_activity(db: Database, start: str, end: str, *, uid: str = "u_act") -> tuple:
    svc = AnalyticsService(db, uid)
    days = svc.get_daily_summaries(start, end)
    rows = svc.get_activity_sample_rows(start, end)
    day_totals = tuple(round(sum(r.get(k) or 0 for r in days), 2) for k in ("steps", "distance_m", "active_kcal"))
    row_totals = tuple(round(sum(r.get(k) or 0 for r in rows), 2) for k in ("steps", "distance_m", "active_kcal"))
    min_items = svc.get_activity_samples(start, end, granularity="minute", limit=100)["items"]
    hour_items = svc.get_activity_samples(start, end, granularity="hour", limit=100)["items"]
    with db._get_connection() as conn:
        raw_rows = [
            tuple(r)
            for r in conn.execute(
                "SELECT date, timestamp, bucket_start, timezone, steps, distance_m, active_kcal, calories_source "
                "FROM activity_samples WHERE user_id = ? ORDER BY date, timestamp, id",
                (uid,),
            ).fetchall()
        ]
    return day_totals, row_totals, min_items, hour_items, raw_rows


@pytest.mark.parametrize(
    ("step_offset", "cal_offset", "expected_ts", "expected_hour"),
    [
        (0, 8, "2026-12-20T16:05:00+08:00", "2026-12-20T16:00:00+08:00"),
        (8, 0, "2026-12-20T16:05:00+08:00", "2026-12-20T16:00:00+08:00"),
        (0, -5, "2026-12-20T03:05:00-05:00", "2026-12-20T03:00:00-05:00"),
        (-5, 0, "2026-12-20T03:05:00-05:00", "2026-12-20T03:00:00-05:00"),
        (8, 9, "2026-12-20T17:05:00+09:00", "2026-12-20T17:00:00+09:00"),
        (9, 8, "2026-12-20T17:05:00+09:00", "2026-12-20T17:00:00+09:00"),
    ],
)
def test_same_date_offset_rank_independent_across_sequences(
    tmp_path, step_offset, cal_offset, expected_ts, expected_hour
):
    from datetime import UTC, datetime

    ts = int(datetime(2026, 12, 20, 8, 5, tzinfo=UTC).timestamp())
    d = "2026-12-20"
    a = {"steps": [_act_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=step_offset)]}
    b = {"calories": [_act_item(ts, {"calories": 15}, offset_hours=cal_offset)]}
    seqs = [
        [(a, d, d), (b, d, d)],
        [(b, d, d), (a, d, d)],
        [({**a, **b}, d, d)],
        [(a, d, d), (b, d, d), (a, d, d)],
        [(b, d, d), (a, d, d), (b, d, d)],
    ]
    snaps = []
    for idx, seq in enumerate(seqs):
        db = Database(tmp_path / f"same_{idx}.db")
        try:
            for payload, s, e in seq:
                assert _mock_activity_sync(db, payload, s, e)["status"] == "ok"
            snaps.append(_snapshot_activity(db, d, d))
            assert db.query("daily_activity", "u_act", d, d)[0]["timezone"] == snaps[-1][4][0][3]
        finally:
            db.close()

    for day_tot, row_tot, mins, hours, _raw in snaps:
        assert day_tot == row_tot == (100, 70.0, 15.0)
        assert mins[0]["timestamp"] == expected_ts
        assert hours[0]["bucket_start"] == expected_hour
    assert len({s[4][0] for s in snaps}) == 1


@pytest.mark.parametrize(
    ("utc_hour", "step_off", "cal_off", "win_day"),
    [
        (20, 0, 8, "2026-12-21"),   # cross-day forward (+08 beats UTC)
        (2, 0, -5, "2026-12-19"),   # cross-day backward (-05 beats UTC)
        (8, 0, 8, "2026-12-20"),    # same-day zero-calorie offset upgrade
        (8, 8, 9, "2026-12-20"),    # two non-UTC zones, including a no-op calorie upload
    ],
)
def test_all_zero_calorie_stream_preserves_kcal_and_deterministic_placement(
    tmp_path, utc_hour, step_off, cal_off, win_day
):
    from datetime import UTC, datetime

    ts = int(datetime(2026, 12, 20, utc_hour, 0, tzinfo=UTC).timestamp())
    d_step = "2026-12-20"
    d_cal = win_day
    span_start, span_end = min(d_step, d_cal), max(d_step, d_cal)
    a = {"steps": [_act_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=step_off)]}
    b = {"calories": [_act_item(ts, {"calories": 0}, offset_hours=cal_off)]}
    seqs = [
        [(a, d_step, d_step), (b, d_cal, d_cal)],
        [(b, d_cal, d_cal), (a, d_step, d_step)],
        [({**a, **b}, span_start, span_end)],
        [(a, d_step, d_step), (b, d_cal, d_cal), (a, d_step, d_step)],
        [(b, d_cal, d_cal), (a, d_step, d_step), (b, d_cal, d_cal)],
    ]
    snaps = []
    for idx, seq in enumerate(seqs):
        db = Database(tmp_path / f"zero_{idx}.db")
        try:
            for payload, s, e in seq:
                assert _mock_activity_sync(db, payload, s, e)["status"] == "ok"
            snaps.append(_snapshot_activity(db, span_start, span_end))
            assert db.query("daily_activity", "u_act", win_day, win_day)[0]["timezone"] == snaps[-1][4][0][3]
        finally:
            db.close()

    for day_tot, row_tot, mins, _hours, _raw in snaps:
        assert day_tot == row_tot == (100, 70.0, 5.0)
        assert mins[0]["date"] == win_day
    assert len({s[4][0] for s in snaps}) == 1


def test_activity_partial_fields_zero_stream_and_superseded_minutes(tmp_path):
    from contextlib import closing
    from datetime import UTC, datetime

    day = "2026-12-20"
    ts = int(datetime(2026, 12, 20, 8, tzinfo=UTC).timestamp())
    phone = _act_item(ts, {"steps": 100, "distance": 70}, sid="hlth.gen_phone")
    band = _act_item(ts + 60, {"steps": 200, "distance": 140})
    cal = _act_item(ts, {"calories": 15})
    zero = _act_item(ts, {"calories": 0})
    with closing(Database(tmp_path / "fields.db")) as db:
        def sync(steps, calories, expected):
            pages = {"steps": steps, "calories": calories}
            assert _mock_activity_sync(db, pages, day, day)["status"] == "ok"
            daily, minutes, *_ = _snapshot_activity(db, day, day)
            assert daily == minutes == expected

        sync([phone], [cal], (100, 70, 15))
        # A rejected source is different from an independent minute missing on replay.
        sync([phone, band], [cal], (200, 140, 15))
        sync([band], [zero], (200, 140, 15))
        # A real zero in a non-empty stream still supersedes the old value.
        sync([band], [zero, _act_item(ts + 60, {"calories": 7})], (200, 140, 7))
        # A step-only minute must not revive the rejected calorie source either.
        losing_cal = _act_item(ts + 60, {"calories": 7}, sid="hlth.gen_phone")
        sync([band], [cal, losing_cal], (200, 140, 15))


@pytest.mark.parametrize(("initial", "cal", "change", "expected"), [
    ([{"steps": 100, "distance": 70}, {"distance": 10, "calories": 5}], None, {"calories": 19}, (100, 80, 19)),
    ([{"distance": 9}], 11, {"distance": 9}, (0, 9, 11)),
    ([{"calories": 1}], None, {"calories": 0}, (0, 0, 1)),
])
def test_activity_partial_refresh_conserves_distance_and_calories(tmp_path, initial, cal, change, expected):
    from contextlib import closing
    from datetime import UTC, datetime

    day = "2026-12-20"
    ts = int(datetime(2026, 12, 20, 8, tzinfo=UTC).timestamp())
    with closing(Database(tmp_path / "distance.db")) as db:
        pages = {"steps": [_act_item(ts + 60 * i, value) for i, value in enumerate(initial)]}
        if cal is not None:
            pages["calories"] = [_act_item(ts, {"calories": cal})]
        assert _mock_activity_sync(db, pages, day, day)["status"] == "ok"
        update = {"steps": [_act_item(ts + 120, change)]}
        for _ in range(2):
            assert _mock_activity_sync(db, update, day, day)["status"] == "ok"
            daily, minutes, *_ = _snapshot_activity(db, day, day)
            assert daily == minutes == expected


@pytest.mark.parametrize("prior_stream", ["steps", "calories", "zero_steps"])
def test_cross_date_dual_stream_day_preserves_prior_independent_minute_and_same_day_deletion(
    tmp_path, prior_stream
):
    from datetime import UTC, datetime

    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    d1, d2 = "2026-12-20", "2026-12-21"
    if prior_stream == "steps":
        a = {"steps": [_act_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=0)]}
        b = {
            "steps": [_act_item(ts + 60, {"steps": 200, "distance": 140, "calories": 10}, offset_hours=8)],
            "calories": [_act_item(ts, {"calories": 15}, offset_hours=8)],
        }
        expected = (300, 210.0, 15.0)
    elif prior_stream == "zero_steps":
        a = {"steps": [_act_item(ts, {"steps": 0, "distance": 0, "calories": 0}, offset_hours=0)]}
        b = {
            "steps": [_act_item(ts + 60, {"steps": 200, "distance": 140, "calories": 10}, offset_hours=8)],
            "calories": [_act_item(ts, {"calories": 15}, offset_hours=8)],
        }
        expected = (200, 140.0, 15.0)
    else:
        a = {"calories": [_act_item(ts, {"calories": 15}, offset_hours=0)]}
        b = {
            "steps": [_act_item(ts, {"steps": 100, "distance": 70, "calories": 5}, offset_hours=8)],
            "calories": [_act_item(ts + 60, {"calories": 25}, offset_hours=8)],
        }
        expected = (100, 70.0, 40.0)

    together = {k: a.get(k, []) + b.get(k, []) for k in ("steps", "calories")}
    seqs = [
        [(a, d1, d1), (b, d2, d2)],
        [(b, d2, d2), (a, d1, d1)],
        [(together, d1, d2)],
        [(a, d1, d1), (b, d2, d2), (a, d1, d1)],
        # After placement moves, the next B is a same-day collision, not a new full minute.
        [(a, d1, d1), (b, d2, d2), (b, d2, d2)],
        [(b, d2, d2), (a, d1, d1), (b, d2, d2)],
    ]
    snaps = []
    for idx, seq in enumerate(seqs):
        db = Database(tmp_path / f"cross_dual_{idx}.db")
        try:
            for payload, s, e in seq:
                assert _mock_activity_sync(db, payload, s, e)["status"] == "ok"
            snaps.append(_snapshot_activity(db, d1, d2))
        finally:
            db.close()

    for day_tot, row_tot, _mins, _hours, _raw in snaps:
        assert day_tot == row_tot == expected
    assert len({tuple(s[4]) for s in snaps}) == 1
    if prior_stream == "zero_steps":
        # Explicit steps=0 at shared minute must not be erased to NULL.
        shared = next(r for r in snaps[0][4] if r[1].startswith("2026-12-21T04:00:00"))
        assert shared[4] == 0

    # Same-day full two-stream re-sync must still delete obsolete minutes absent from the day.
    db_del = Database(tmp_path / "same_day_authoritative_del.db")
    try:
        t1 = int(datetime(2026, 12, 21, 1, 0, tzinfo=UTC).timestamp())
        t2 = t1 + 60
        first = {
            "steps": [_act_item(t1, {"steps": 100, "distance": 70, "calories": 4}), _act_item(t2, {"steps": 200, "distance": 140, "calories": 8})],
            "calories": [_act_item(t1, {"calories": 10}), _act_item(t2, {"calories": 20})],
        }
        second = {
            "steps": [_act_item(t2, {"steps": 200, "distance": 140, "calories": 8})],
            "calories": [_act_item(t2, {"calories": 20})],
        }
        assert _mock_activity_sync(db_del, first, d2, d2)["status"] == "ok"
        assert _mock_activity_sync(db_del, second, d2, d2)["status"] == "ok"
        day_tot, row_tot, mins, _hours, _raw = _snapshot_activity(db_del, d2, d2)
        assert day_tot == row_tot == (200, 140.0, 20.0)
        assert len(mins) == 1
    finally:
        db_del.close()



@pytest.mark.parametrize("stream", ["steps", "calories"])
@pytest.mark.parametrize("prior_offset", [0, 8])
def test_replay_does_not_restore_device_absent_from_winning_bucket(tmp_path, stream, prior_offset):
    from contextlib import closing
    from datetime import UTC, datetime

    ts = int(datetime(2026, 5, 1, 20, tzinfo=UTC).timestamp())
    day, first = "2026-05-02", "2026-05-01" if not prior_offset else "2026-05-02"
    win = {"steps": [_act_item(ts + 60, {"steps": 200, "distance": 140})],
           "calories": [_act_item(ts, {"calories": 15})]}
    if stream == "steps":
        old = {"steps": [_act_item(ts, {"steps": 100, "distance": 70}, sid="hlth.gen_phone", offset_hours=prior_offset)],
               "calories": [_act_item(ts, {"calories": 15}, offset_hours=prior_offset)]}
    else:
        # sid alone is the band's; only calories_sid identifies the former calorie winner.
        old = {"steps": [_act_item(ts + 60, {"steps": 200, "distance": 140}, offset_hours=prior_offset)],
               "calories": [_act_item(ts + 60, {"calories": 7}, sid="hlth.gen_phone", offset_hours=prior_offset)]}
    path = tmp_path / "switch.db"
    with closing(Database(path)) as db:
        assert _mock_activity_sync(db, old, first, first)["status"] == "ok"
    with closing(Database(path)) as db:
        for _ in range(2):
            assert _mock_activity_sync(db, win, day, day)["status"] == "ok"
            daily, minutes, *_ = _snapshot_activity(db, first, day)
            assert daily == minutes == (200, 140, 15)


@pytest.mark.parametrize("provided", [False, True])
def test_activity_missing_fields_vs_explicit_zero(tmp_path, provided):
    from contextlib import closing
    from datetime import UTC, datetime

    ts = int(datetime(2026, 5, 1, 5, tzinfo=UTC).timestamp())
    start, end = "2026-05-01", "2026-05-02"
    extras = {"distance": 0, "calories": 0} if provided else {}
    batch = {"steps": [_act_item(ts, {"steps": 1000, "distance": 700, "calories": 40}),
                       _act_item(ts + 86400, {"steps": 1000, **extras})]}
    with closing(Database(tmp_path / "fields.db")) as db:
        for _ in range(2):
            assert _mock_activity_sync(db, batch, start, end)["status"] == "ok"
        q = AnalyticsService(db, "u_act")
        report = q.get_period_report(end, end)
        assert report["change_pct"]["total_steps"] == 0
        coverage = q.get_data_coverage(["daily_activity", "activity_samples"], start_date=end, end_date=end,
                                       include_fields=True)
        for field, key in (("distance_m", "total_distance_km"), ("active_kcal", "total_active_kcal")):
            expected = 0 if provided else None
            assert report["metrics"][key] == expected
            assert report["evidence"][key]["coverage"]["observed_days"] == int(provided)
            assert all(row["field_counts"][field] == int(provided) for row in coverage)
            assert report["change_pct"].get(key) == (-100 if provided else None)
            assert q.get_metric_series(field, end, end) == ([{"date": end, "value": 0}] if provided else [])
            for granularity in ("minute", "30m", "hour"):
                assert q.get_activity_samples(end, end, granularity=granularity)["items"][0][field] == expected


@pytest.mark.parametrize("offset", [0, 60])
@pytest.mark.parametrize(("first", "second", "expected"), [
    (("steps", {"steps": 1}), {"distance": 0}, (1, 0, None)),
    (("calories", {"calories": 0}), {"steps": 1}, (1, None, 0)),
    (("calories", {"calories": 0}), {"distance": 0}, (None, 0, 0)),
    (("calories", {"calories": 0}), {"steps": 1, "calories": 5}, (1, None, 5)),
])
def test_partial_activity_retains_measured_zero(tmp_path, offset, first, second, expected):
    from contextlib import closing
    from datetime import UTC, datetime

    ts = int(datetime(2026, 5, 1, 5, tzinfo=UTC).timestamp())
    day = "2026-05-01"
    with closing(Database(tmp_path / "partial.db")) as db:
        stream, values = first
        initial = {stream: [_act_item(ts, values)]}
        assert _mock_activity_sync(db, initial, day, day)["status"] == "ok"
        for _ in range(2):
            pages = {"steps": [_act_item(ts + offset, second)]}
            assert _mock_activity_sync(db, pages, day, day)["status"] == "ok"
            daily = db.daily_activity_days("u_act", day, day)[0]
            assert (daily["steps"], daily["distance_m"], daily["active_kcal"]) == expected
            with db._get_connection() as conn:
                row = conn.execute("SELECT SUM(steps), SUM(distance_m), SUM(active_kcal) FROM activity_samples").fetchone()
                assert tuple(row) == expected
