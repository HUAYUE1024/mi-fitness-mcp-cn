"""Tests for the unified FastAPI web dashboard & REST API (single-stack on port 8321)."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp.demo import generate_demo_data
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.web import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "web.db"
    generate_demo_data(Database(db_path), days=30)
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setattr(api_module._context, "demo_database", lambda: Database(db_path))
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    app = create_app(demo=True)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        yield c


def test_single_asset_scan_per_response(client, monkeypatch):
    import asyncio

    scans = 0
    original = api_module._static_version_and_sig

    def count():
        nonlocal scans
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()  # Filesystem scans must run off the event loop.
        scans += 1
        return original()

    monkeypatch.setattr(api_module, "_static_version_and_sig", count)
    version = original()
    for path in ("/dashboard", "/api/info", f"/static/v/{version}/js/app.js", "/api/status"):
        scans = 0
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["x-asset-version"] == version
        assert scans == 1, path


def test_root_serves_dashboard_html_to_browsers(client):
    response = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Mi Fitness" in response.text
    assert re.search(r"/static/v/[a-f0-9]{12}/vendor/chart\.umd\.min\.js", response.text)
    assert response.headers["Cache-Control"] == "no-store"


def test_root_serves_service_json_to_api_clients(client):
    response = client.get("/", headers={"Accept": "application/json"})
    assert response.status_code == 200
    data = response.json()
    assert data["service"] == "mi-fitness-api"
    assert data["dashboard"] == "/"
    assert "steps" in data["metrics"]


def test_dashboard_shell_accessible_even_when_api_key_is_set(client, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_API_KEY", "secret-token")
    # Browser loads shell HTML + static JS/CSS without X-API-Key so user can enter key in UI.
    assert client.get("/", headers={"Accept": "text/html"}).status_code == 200
    assert client.get("/dashboard").status_code == 200
    assert client.get("/static/js/app.js").status_code == 200
    assert client.get("/static/vendor/chart.umd.min.js").status_code == 200
    assert client.get("/static/logo.svg").status_code == 200
    # Protected API endpoints still enforce X-API-Key.
    assert client.get("/api/overview").status_code == 401
    assert client.get("/api/info").status_code == 401
    assert client.get("/api/info", headers={"X-API-Key": "secret-token"}).status_code == 200


def test_direct_export_streams_without_proxy_hop(client):
    cov = client.get("/api/coverage").json()["data"]
    last = cov[0]["last_date"]
    start = last[:8] + "01"
    with client.stream(
        "GET",
        "/api/export",
        params={"data_type": "heart_rate", "start_date": start, "end_date": last, "format": "csv"},
    ) as res:
        assert res.status_code == 200
        assert res.headers["Cache-Control"] == "no-store"
        assert "attachment" in res.headers["Content-Disposition"]
        first_chunk = next(res.iter_bytes())
        assert first_chunk.startswith(b"\xef\xbb\xbf")


def test_static_assets_use_gzip_and_layered_cache_control(client):
    vendor = client.get("/static/vendor/chart.umd.min.js", headers={"Accept-Encoding": "gzip"})
    assert vendor.status_code == 200
    assert vendor.headers.get("content-encoding") == "gzip"
    assert vendor.headers.get("cache-control") == "public, max-age=86400, immutable"
    assert 0 < vendor.num_bytes_downloaded < len(vendor.content)

    app_js = client.get("/static/js/app.js", headers={"Accept-Encoding": "gzip"})
    assert app_js.status_code == 200
    assert app_js.headers.get("content-encoding") == "gzip"
    assert app_js.headers.get("cache-control") == "public, max-age=0, must-revalidate"

    html = client.get("/", headers={"Accept": "text/html"})
    assert html.status_code == 200
    assert html.headers.get("cache-control") == "no-store"
    m = re.search(r'<script defer src="(/static/v/([a-f0-9]{12})/vendor/chart\.umd\.min\.js)"></script>', html.text)
    assert m is not None
    versioned_vendor = client.get(m.group(1), headers={"Accept-Encoding": "gzip"})
    assert versioned_vendor.status_code == 200
    assert versioned_vendor.headers.get("content-encoding") == "gzip"
    assert versioned_vendor.headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert versioned_vendor.headers.get("x-asset-version") == m.group(2)
    assert versioned_vendor.headers.get("etag", "").startswith('W/"')
    stale_hash = "0" * 12 if m.group(2) != "0" * 12 else "1" * 12
    stale_asset = client.get(f"/static/v/{stale_hash}/js/app.js")
    assert stale_asset.status_code == 410
    assert stale_asset.headers.get("cache-control") == "no-store"
    assert stale_asset.headers.get("x-asset-version") == m.group(2)
