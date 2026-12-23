"""Regression tests for Batch 3: bare-install CLI message, stats semantics, Retry-After, and versioned assets/CSS."""

from __future__ import annotations

import builtins
import re
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import main as cli_module
from mi_fitness_mcp.models import DailyActivity
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.query_service import metric_evidence, workout_evidence
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days
from mi_fitness_mcp.storage import Database

UID = "u_batch3"


def test_bare_install_dashboard_reports_missing_web_extra(monkeypatch, capsys):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name in ("uvicorn", "fastapi"):
            raise ModuleNotFoundError(f"No module named '{name}'", name=name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(SystemExit) as exc:
        cli_module.cmd_dashboard(type("Args", (), {"demo": True, "host": "127.0.0.1", "port": 8321, "no_browser": True})())
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "mi-fitness-mcp[web]" in out and "mi-fitness-mcp[all]" in out


def test_main_sleep_total_and_mean_disambiguated():
    rows = [
        {
            "sleep_id": "m1", "start_at": "2026-12-20T00:00:00+08:00", "end_at": "2026-12-20T03:00:00+08:00",
            "duration_minutes": 180, "time_asleep_minutes": 180, "time_awake_minutes": 0, "is_nap": False,
        },
        {
            "sleep_id": "m2", "start_at": "2026-12-20T05:00:00+08:00", "end_at": "2026-12-20T08:00:00+08:00",
            "duration_minutes": 180, "time_asleep_minutes": 180, "time_awake_minutes": 0, "is_nap": False,
        },
    ]
    day, = aggregate_sleep_days(rows)
    assert day["main_sleep_minutes"] == 180  # Legacy mean preserved.
    assert day["main_sleep_mean_minutes"] == 180
    assert day["main_sleep_total_minutes"] == 360
    assert day["total_sleep_minutes"] == 360


def test_closed_day_mean_decoupled_from_in_progress_today_and_completeness(tmp_path):
    with closing(Database(tmp_path / "closed.db")) as db, reporting_time("UTC"):
        today = datetime.now(UTC).date()
        yday = today - timedelta(days=1)
        d2 = today - timedelta(days=2)
        db.upsert(
            "daily_activity",
            [
                DailyActivity(id="1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date=d2.isoformat(), steps=6000, distance_m=4000, active_kcal=200),
                DailyActivity(id="2", user_id=UID, provider="mi_fitness", source_type="cloud_session", date=yday.isoformat(), steps=8000, distance_m=5000, active_kcal=260),
                DailyActivity(id="3", user_id=UID, provider="mi_fitness", source_type="cloud_session", date=today.isoformat(), steps=500, distance_m=300, active_kcal=20),
            ],
        )
        svc = AnalyticsService(db, UID)
        _, ev = svc.get_metric_series_with_evidence("steps", d2.isoformat(), today.isoformat(), granularity="day")
        assert ev["includes_in_progress_day"] is True
        assert ev["closed_day_mean"] == 7000

        # Item 18: historical missing data keeps stale=False while completeness='partial'.
        hist_ev = metric_evidence("2025-01-01", "2025-01-10", "steps", 5, "2025-01-10")
        assert hist_ev["stale"] is False
        assert hist_ev["freshness"] == "historical"
        assert hist_ev["completeness"] == "partial"


def test_workout_grace_window_with_no_sync_evidence_is_not_fresh():
    with reporting_time("UTC"):
        today = datetime.now(UTC).date()
        start = (today - timedelta(days=1)).isoformat()
        ev = workout_evidence(start, today.isoformat(), "sessions", set(), set(), set(), total=0, measured=0)
        assert ev["source"] == "no_sync_evidence"
        assert ev["stale"] is True
        assert ev["freshness"] == "unknown"


def test_anomalies_expose_baseline_std_and_z_score(tmp_path):
    with closing(Database(tmp_path / "anom.db")) as db, reporting_time("UTC"):
        anchor = date(2026, 6, 10)
        rows = []
        for i in range(30):
            d = (anchor - timedelta(days=30 - i)).isoformat()
            steps = 5000 if i % 2 == 0 else 9000
            rows.append(
                DailyActivity(
                    id=f"b_{i}", user_id=UID, provider="mi_fitness", source_type="cloud_session",
                    date=d, steps=steps, distance_m=3000, active_kcal=180,
                )
            )
        rows.append(
            DailyActivity(
                id="cur", user_id=UID, provider="mi_fitness", source_type="cloud_session",
                date=anchor.isoformat(), steps=3500, distance_m=2000, active_kcal=120,
            )
        )
        db.upsert("daily_activity", rows)
        out = AnalyticsService(db, UID).get_anomalies(end_date=anchor.isoformat(), days=1, metrics=["steps"])
        item = out["metrics"]["steps"]
        assert item["baseline_std"] is not None and item["baseline_std"] > 0
        assert item["z_score"] is not None and item["z_score"] < 0


def test_recent_sync_cooldown_honors_longer_upstream_retry_after(tmp_path):
    with closing(Database(tmp_path / "cd.db")) as db:
        db.finish_recent_sync(UID, False, retry_after_seconds=240)
        wait = db.recent_sync_wait(UID)
        assert 200 <= wait <= 240
        db.finish_recent_sync(UID, True)
        assert db.recent_sync_wait(UID) > 3500


def test_versioned_static_assets_and_css_fixes_are_served_cleanly(tmp_path, monkeypatch):
    # Static file change produces a new version hash so clients upgrade without hard refresh.
    monkeypatch.setenv("MI_FITNESS_API_KEY", "secret-static-test")
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        page = client.get("/", headers={"Accept": "text/html"})
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        match = re.search(r"/static/v/([a-f0-9]{12})/js/app\.js", page.text)
        assert match is not None
        ver = match.group(1)

        # Versioned assets bypass X-API-Key gate (just like /static/) and carry immutable cache header.
        app_js = client.get(f"/static/v/{ver}/js/app.js")
        assert app_js.status_code == 200
        assert app_js.headers["cache-control"] == "public, max-age=31536000, immutable"

        # Encoded path traversal blocked (both raw .. and %2e%2e).
        bad_trav = client.get(f"/static/v/{ver}/%2e%2e/%2e%2e/pyproject.toml")
        assert bad_trav.status_code == 404
        assert bad_trav.headers["cache-control"] == "no-store"
        assert client.get(f"/static/v/{ver}/../../pyproject.toml").status_code == 404

    # Verify CSS rules for dark-mode double pill and flex shrink fix.
    web_css = Path(__file__).resolve().parents[1] / "src" / "mi_fitness_mcp" / "web_assets" / "static" / "css"
    layout_css = (web_css / "layout.css").read_text("utf-8")
    comp_css = (web_css / "components.css").read_text("utf-8")
    assert "flex: 0 1 418px" in layout_css
    assert ':root[data-theme="dark"] .topbar-tools .seg button[aria-pressed="true"] { background: none; box-shadow: none;' in comp_css

    # Verify content-hash updates when static dir contents change (using isolated fake WEB_ASSETS_DIR).
    fake_root = tmp_path / "web_assets"
    (fake_root / "static").mkdir(parents=True)
    asset = fake_root / "static" / "a.js"
    asset.write_text("export const v = 1;", encoding="utf-8")
    monkeypatch.setattr(api_module, "WEB_ASSETS_DIR", fake_root)
    monkeypatch.setattr(api_module, "_STATIC_VERSION_CACHE", None)
    v1 = api_module._static_version_and_sig()
    asset.write_text("export const v = 2222;", encoding="utf-8")
    v2 = api_module._static_version_and_sig()
    assert v1 != v2
