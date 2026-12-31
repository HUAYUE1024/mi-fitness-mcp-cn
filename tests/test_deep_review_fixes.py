"""Regression tests for deep-review P0/P1 fixes and 10x ergonomics upgrades."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

import mi_fitness_mcp.cache as cache_mod
from mi_fitness_mcp import server
from mi_fitness_mcp.api import _allowed_origin
from mi_fitness_mcp.auth import qr_login
from mi_fitness_mcp.cache import TTLCache, _clone
from mi_fitness_mcp.mcp_queries import _strict_number
from mi_fitness_mcp.models import DailyActivity, HeartRateSample, SleepSession, SleepStage
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.security import xiaomi_https_url
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.storage.sleep import select_main_sleep


def test_allowed_origin_accepts_https_same_origin_behind_trusted_tls_proxy(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_PROXY_IPS", "127.0.0.1")
    scope = {
        "type": "http",
        "scheme": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "client": ("127.0.0.1", 54321),
        "headers": [
            (b"host", b"health.example.com"),
            (b"origin", b"https://health.example.com"),
            (b"x-forwarded-proto", b"https"),
            (b"sec-fetch-site", b"same-origin"),
        ],
    }
    assert _allowed_origin(scope, "health.example.com") is True

    # Untrusted peer cannot spoof https scheme via X-Forwarded-Proto.
    untrusted = {**scope, "client": ("10.0.0.99", 54321)}
    assert _allowed_origin(untrusted, "health.example.com") is False


def test_cli_login_no_browser_preserves_2fa_continuation(monkeypatch, capsys):
    import sys

    from mi_fitness_mcp import config as config_mod
    from mi_fitness_mcp.auth import password_login as pw_mod
    from mi_fitness_mcp.main import main

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("mi_fitness_mcp.auth.ensure_secret_storage_ready", lambda: None)
    monkeypatch.setattr(config_mod, "save_config", lambda cfg: None)

    saved = []
    monkeypatch.setattr("mi_fitness_mcp.auth.save_default_account", lambda u, t, r: saved.append((u, t, r)))
    monkeypatch.setattr("mi_fitness_mcp.main._check_adapter_health", lambda adapter: asyncio.sleep(0, result=(True, [], "cn")))
    opened = []
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: opened.append(url) or True)

    jar = httpx.Cookies({"sid_challenge": "fixture"})
    passwords = iter(["pw-1", "pw-2"])
    monkeypatch.setattr("getpass.getpass", lambda _: next(passwords))

    async def login_flow(username, password, **kwargs):
        if password == "pw-1":
            return pw_mod.PasswordLoginResult(
                status="verification_required",
                verification_url="https://account.xiaomi.com/pass/verify",
                continuation=jar,
            )
        assert kwargs.get("continuation") is jar
        return pw_mod.PasswordLoginResult(status="ok", user_id="u-ssh", pass_token="pt-ssh")

    monkeypatch.setattr(pw_mod, "login_with_password", login_flow)
    main(["login", "--username", "alice@example.com", "--region", "cn", "--no-browser"])
    out = capsys.readouterr().out
    assert not opened
    assert "https://account.xiaomi.com/pass/verify" in out
    assert saved == [("u-ssh", "pt-ssh", "cn")]


def test_cache_clone_isolates_sets_and_rejects_nan_env(monkeypatch):
    source = ({"day": 1}, {"2026-04-01", "2026-04-02"})
    copied = _clone(source)
    assert copied == source
    assert copied[1] is not source[1]
    copied[1].add("2026-04-03")
    assert "2026-04-03" not in source[1]

    monkeypatch.setenv("MI_FITNESS_HISTORY_CACHE_TTL", "nan")
    assert cache_mod.history_cache_ttl() == 3600.0
    monkeypatch.setenv("MI_FITNESS_HISTORY_CACHE_TTL", "inf")
    assert cache_mod.history_cache_ttl() == 3600.0

    # Long cooldown cache stays operational even when MI_FITNESS_CACHE_ENABLED=0.
    monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
    cd = TTLCache("cooldown", ignore_env_disable=True)
    cd.set("u", 123.0, 60.0)
    assert cd.get("u") == (True, 123.0)


def test_nan_and_inf_rejected_in_validation_and_mcp_serialization(tmp_path):
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            _strict_number(bad, "x", minimum=0.0)
        with pytest.raises(ValueError):
            server._serialize({"x": bad})

    with closing(Database(tmp_path / "nan.db")) as db:
        qs = AnalyticsService(db, "u")
        for bad in (float("nan"), float("inf")):
            with pytest.raises(ValueError, match="min_distance_km"):
                qs.get_workouts("2026-04-01", "2026-04-07", min_distance_km=bad)


async def test_sync_worker_propagates_reporting_timezone_and_updates_cursor(tmp_path):
    tz8 = timezone(timedelta(hours=8))

    class FakeAdapter:
        def is_connected(self):
            return True

        def get_user_id(self):
            return "u"

        async def iter_heart_rate(self, start_date, end_date):
            base = datetime(2026, 4, 2, 0, 10, tzinfo=tz8)
            for i in range(60):
                ts = base + timedelta(minutes=i)
                yield HeartRateSample(
                    id=f"hr-{i}",
                    user_id="u",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    timestamp=ts,
                    bpm=70 + (i % 5),
                    sample_type="passive",
                )

    with closing(Database(tmp_path / "tz-sync.db")) as db:
        svc = SyncService(FakeAdapter(), db)
        with reporting_time("Asia/Shanghai"):
            res = await svc.sync_data_type("heart_rate", "2026-04-02", "2026-04-02")
        assert res["status"] == "ok" and res["added"] == 60
        state = db.get_sync_state("u", "heart_rate")
        assert state is not None and state["last_record_timestamp"] is not None

        # Even if completed range is strictly in the future, sync_cursor must still update.
        future = "2099-12-31"
        db.upsert_with_cursor("heart_rate", [], "u", "2026-04-02T01:00:00+08:00", completed=(future, future))
        assert db.get_sync_state("u", "heart_rate")["last_sync_at"] is not None


def test_calorie_only_daily_activity_upsert_preserves_distance(tmp_path):
    with closing(Database(tmp_path / "dist.db")) as db:
        full = DailyActivity(
            id="mi_fitness_daily_u_2026-04-01",
            user_id="u",
            provider="mi_fitness",
            source_type="cloud_session",
            date="2026-04-01",
            steps=6500,
            steps_recorded=True,
            distance_m=4800.0,
            active_kcal=220.0,
        )
        cal_only = DailyActivity(
            id="mi_fitness_daily_u_2026-04-01",
            user_id="u",
            provider="mi_fitness",
            source_type="cloud_session",
            date="2026-04-01",
            steps=0,
            steps_recorded=False,
            distance_m=0.0,
            active_kcal=250.0,
        )
        db.upsert("daily_activity", [full])
        db.upsert("daily_activity", [cal_only])
        row = db.daily_activity_days("u", "2026-04-01", "2026-04-01")[0]
        assert row["steps"] == 6500
        assert row["distance_m"] == 4800.0
        assert row["active_kcal"] == 250.0


def test_overview_picks_detailed_watch_sleep_before_stage_compaction(tmp_path):
    tz8 = timezone(timedelta(hours=8))
    start = datetime(2026, 4, 2, 1, 0, tzinfo=tz8)
    # 40 raw segments totaling 280 min in a 290 min span: valid detail=3 raw, fails if compacted to 3 rows first.
    stages = [SleepStage(stage=("deep", "rem", "light")[i % 3], minutes=7) for i in range(40)]
    watch = SleepSession(
        id="watch",
        sleep_id="watch",
        user_id="u",
        provider="mi_fitness",
        source_type="cloud_session",
        start_at=start,
        end_at=start + timedelta(minutes=290),
        duration_minutes=290,
        time_asleep_minutes=280,
        time_awake_minutes=10,
        stages=stages,
        sleep_score=84,
    )
    phone = SleepSession(
        id="phone",
        sleep_id="phone",
        user_id="u",
        provider="mi_fitness",
        source_type="cloud_session",
        start_at=start + timedelta(minutes=15),
        end_at=start + timedelta(minutes=310),
        duration_minutes=295,
        time_asleep_minutes=295,
        time_awake_minutes=0,
        stages=[],
    )
    with closing(Database(tmp_path / "sleep-ov.db")) as db:
        db.upsert("sleep", [watch, phone])
        ov = AnalyticsService(db, "u").get_overview("2026-04-02")
        assert ov["sleep_last_night"]["sleep_id"] == "watch"
        # Cross-midnight wake split for the same overlapping sleep resolves to one winner.
        split_a = {
            "sleep_id": "a",
            "start_at": "2026-04-01T21:00:00+08:00",
            "end_at": "2026-04-01T23:55:00+08:00",
            "duration_minutes": 175,
            "time_asleep_minutes": 175,
            "stages": [],
        }
        split_b = {
            "sleep_id": "b",
            "start_at": "2026-04-01T21:05:00+08:00",
            "end_at": "2026-04-02T00:05:00+08:00",
            "duration_minutes": 180,
            "time_asleep_minutes": 180,
            "stages": [],
        }
        assert len(select_main_sleep([split_a, split_b])) == 1


def test_qr_ticket_region_null_and_blank_dc_and_strict_xiaomi_url():
    assert qr_login._check_ticket_region(
        {"dc": None},
        ("https://cn.account.xiaomi.com/poll?dc=", "https://account.xiaomi.com/qr"),
        "cn",
    ) is True
    c3_urls = (
        "https://c3.account.xiaomi.com/longPolling/login?ticket=t&dc=c3&sid=xiaomiio",
        "https://c3.lp.account.xiaomi.com/lp/s?k=t",
        "https://account.xiaomi.com/pass/qr/login?ticket=t&dc=c3&sid=xiaomiio",
    )
    assert qr_login._check_ticket_region({}, c3_urls, "cn") is True
    with pytest.raises(qr_login.QRLoginError) as mismatch:
        qr_login._check_ticket_region({}, c3_urls, "sg", allow_unconfirmed_region=True)
    assert mismatch.value.status_code == 409 and "cn" in str(mismatch.value)
    assert qr_login._check_ticket_region(
        {"dc": ""},
        ("https://account.xiaomi.com/poll", "https://account.xiaomi.com/qr"),
        "cn",
        allow_unconfirmed_region=True,
    ) is False

    for bad_url in (
        "https://account.xiaomi.com/path with space",
        'https://account.xiaomi.com/a"b',
        "https://account.xiaomi.com/a\\b",
    ):
        with pytest.raises(ValueError):
            xiaomi_https_url(bad_url)


async def test_mcp_all_tools_have_annotations_and_prompts_work(monkeypatch):
    monkeypatch.setattr(server, "agent_mode", False)
    tools = await server.list_tools()
    assert len(tools) >= 24
    for t in tools:
        assert t.annotations is not None, f"Missing ToolAnnotations on {t.name}"
        if t.name in {"sync_data", "sync_recent", "cancel_sync", "clear_cache", "get_annual_report"}:
            assert t.annotations.read_only_hint is False
        else:
            assert t.annotations.read_only_hint is True
        # Optional properties hoist their description above anyOf.
        for prop_name, prop_schema in t.input_schema.get("properties", {}).items():
            if "anyOf" in prop_schema and isinstance(prop_schema["anyOf"][0], dict) and "description" in prop_schema["anyOf"][0]:
                assert "description" in prop_schema, f"{t.name}.{prop_name} missing hoisted description"

    listed = await server._on_list_prompts(None, None)
    names = {p.name for p in listed.prompts}
    assert {"morning_brief", "weekly_review", "sleep_audit", "training_load_check"}.issubset(names)
    prompt = await server._on_get_prompt(None, SimpleNamespace(name="morning_brief", arguments={"date": "2026-04-02"}))
    text = prompt.messages[0].content.text
    assert "2026-04-02" in text and "2026-04-01" in text and "days=1" in text and "days=7" not in text
    monkeypatch.setattr(server, "local_today_str", lambda: "2026-04-02")
    for arguments, expected in (({}, "2026-04-01"), ({"end_date": "2024-02-29"}, "2024-02-29")):
        weekly = await server._on_get_prompt(None, SimpleNamespace(name="weekly_review", arguments=arguments))
        assert weekly.messages[0].content.text.count(expected) >= 2
    zero = {"metric": "stress", "deviation_pct": None, "baseline_delta": 12, "unit": "score", "observed_days": 3}
    msg = server._agent_text("get_anomalies", {"data_mode": "demo", "data": {"anomalies": [zero]}})
    assert "+12 score" in msg and "%" not in msg
    for name, args in (("weekly_review", {"end_date": "2024-02-30"}), ("morning_brief", {"date": "tomorrow"}),
                       ("training_load_check", {"days": "2.5"}), ("sleep_audit", {"days": "366"}),
                       ("weekly_review", {"days": "7"}), ("sleep_audit", {"days": "7 extra"})):
        with pytest.raises(ValueError):
            await server._on_get_prompt(None, SimpleNamespace(name=name, arguments=args))


def test_frontend_mcp_workbench_suppression_hints_and_null_formatting(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    from pathlib import Path

    static_js = Path(__file__).resolve().parent.parent / "src" / "mi_fitness_mcp" / "web_assets" / "static" / "js"
    shutil.copytree(static_js, tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = r"""
        import assert from 'node:assert/strict';
        import { suppressionHint } from './js/lib/format.js';

        assert.match(suppressionHint('day_not_closed'), /当天尚未结束/);
        assert.match(suppressionHint('upload_grace'), /宽限期/);
        assert.match(suppressionHint('unequal_observation_days'), /观测天数/);
        assert.equal(suppressionHint(null), '');

        // Trends handles evidence.note without field_coverage (no TypeError, no "(0 / 0 次)").
        globalThis.Chart = class { constructor() {} destroy() {} };
        globalThis.fetch = async () => new Response(JSON.stringify({
          data: [{ date: '2026-04-01', value: 0 }],
          evidence: {
            workout_minutes: {
              unit: 'min',
              note: '仅已确认日期为零；近期日期仍可补传，不代表全期无运动。',
              coverage: { observed_days: 1, days_in_range: 7, missing_days: 6 },
            },
          },
        }));
        const { default: trends } = await import('./js/views/trends.js');
        const { state } = await import('./js/state.js');
        state.range = { start: '2026-04-01', end: '2026-04-07' };
        state.nextTrendMetric = 'workout_minutes';
        const root = { isConnected: true, innerHTML: '', contains: () => true, addEventListener() {}, querySelector: () => null };
        trends.init(root);
        await trends.load(root);
        assert.match(root.innerHTML, /仅已确认日期为零/);
        assert.doesNotMatch(root.innerHTML, /0 \/ 0 次/);

        // Data view never formats null distance_m as "0.00 公里".
        globalThis.fetch = async () => new Response(JSON.stringify({
          data: [{ date: '2026-04-01', steps: 1000, distance_m: null, active_kcal: null }],
        }));
        const { default: dataView } = await import('./js/views/data.js');
        const dataRoot = { isConnected: true, innerHTML: '', contains: () => true, addEventListener() {} };
        dataView.init(dataRoot);
        await dataView.load(dataRoot);
        assert.doesNotMatch(dataRoot.innerHTML, /0\.00 公里/);
        assert.doesNotMatch(dataRoot.innerHTML, /null/);

        // Access view renders MCP workbench without any secret values.
        globalThis.localStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.sessionStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.fetch = async () => new Response(JSON.stringify({ data: [] }));
        const { default: access } = await import('./js/views/access.js');
        state.status = { mode: 'mi_fitness_cloud', region: 'cn' };
        const accRoot = { isConnected: true, innerHTML: '', contains: () => true, addEventListener() {}, querySelector: () => null };
        access.init(accRoot);
        await access.load(accRoot);
        assert.match(accRoot.innerHTML, /id="mcp-workbench"/);
        assert.match(accRoot.innerHTML, /&quot;mi-fitness&quot;/);
        assert.match(accRoot.innerHTML, /&quot;--agent&quot;/);
        assert.match(accRoot.innerHTML, /id="token-login-form"/);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_local_dashboard_session_unlock_and_direct_token_login(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from mi_fitness_mcp import api as api_module
    from mi_fitness_mcp.api import _auth as auth_routes
    from mi_fitness_mcp.api import _context as api_context
    from mi_fitness_mcp.config import Config

    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_TRUST_LOOPBACK", raising=False)
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)

    db_path = tmp_path / "dash.db"
    saved_accounts = []

    def fake_load_default():
        return Config(database_path=str(db_path), mode="not_configured"), None, None

    def fake_save_default(uid, tok, reg, *, first_setup=False):
        saved_accounts.append((uid, tok, reg, first_setup))
        return Config(database_path=str(db_path), mode="mi_fitness_cloud", region=reg), uid, tok

    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

    class FakeCloudAdapter:
        normalize_region = staticmethod(MiFitnessCloudAdapter.normalize_region)

        def __init__(self, user_id, pass_token, region="cn"):
            self.user_id = user_id
            self.pass_token = pass_token
            self.region = region
            self.last_error = None
            self._connected = False

        async def connect(self):
            if self.pass_token != "good-pass-token":
                self.last_error = "invalid passToken"
                return False
            self._connected = True
            return True

        def is_connected(self):
            return self._connected

        def get_available_data_types(self):
            return ["daily_activity", "sleep"]

        async def close(self):
            self._connected = False

    monkeypatch.setattr(api_context, "load_default_account", fake_load_default)
    monkeypatch.setattr(api_context, "MiFitnessCloudAdapter", FakeCloudAdapter)
    monkeypatch.setattr(auth_routes, "save_default_account", fake_save_default)

    tok = api_context.enable_local_dashboard_session()
    try:
        with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            # Loading public HTML does not prove possession of the launch secret.
            page = client.get("/", headers={"Accept": "text/html"})
            assert page.status_code == 200 and "mif_dash_session" not in page.headers.get("set-cookie", "")
            cap = client.get("/api/auth/session")
            assert cap.status_code == 200 and cap.json()["can_unlock"] is True and cap.json()["unlocked"] is False
            assert client.get("/api/status?deep=false").status_code == 401
            assert client.get("/api/auth/keys").status_code == 401

            # Proxied unlock attempt is rejected with 403.
            assert client.post(
                "/api/auth/session/unlock", json={"token": tok}, headers={"X-Forwarded-For": "1.2.3.4"}
            ).status_code == 403

            # Bad token rejected with 401.
            assert client.post("/api/auth/session/unlock", json={"token": "wrong"}).status_code == 401

            # The browser exchanges a fragment for a cookie by POST, never by query string.
            assert client.get("/auth/session", params={"token": tok}, follow_redirects=False).status_code == 404
            assert client.post("/api/auth/session/unlock", json={"token": tok},
                               headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
            boot = client.post("/api/auth/session/unlock", json={"token": tok})
            assert boot.status_code == 200 and tok not in boot.text
            assert "httponly" in boot.headers["set-cookie"].lower()
            assert "samesite=strict" in boot.headers["set-cookie"].lower()
            assert boot.headers.get("cache-control") == "no-store"

            # A stale explicit key must not silently change the request to the default account.
            stale_headers = {"X-API-Key": "stale-garbage-key"}
            cap_stale = client.get("/api/auth/session", headers=stale_headers).json()
            assert cap_stale["unlocked"] is True and cap_stale["stale_api_key"] is True
            assert client.get("/api/status?deep=false", headers=stale_headers).status_code == 401
            assert client.get("/api/auth/keys", headers=stale_headers).status_code == 401

            # Now both /api/status and /api/auth/keys work with zero env keys.
            st0 = client.get("/api/status?deep=false")
            assert st0.status_code == 200 and st0.json()["mode"] == "not_configured"
            assert client.get("/api/auth/keys").status_code == 200

            # An account-scoped API key would still select that account after a default switch.
            with monkeypatch.context() as mp:
                mp.setenv("MI_FITNESS_API_KEY", "static")
                mp.setenv("MI_FITNESS_ADMIN_KEY", "admin")
                mp.setattr(api_module.app.state.db, "api_key_row", lambda key: {"revoked": False})
                client.cookies.clear()
                conflict = client.post(
                    "/api/auth/token-login", headers={"X-API-Key": "scoped", "X-Admin-Key": "admin"},
                    json={"user_id": "12345", "pass_token": "good-pass-token", "region": "cn"},
                )
                assert conflict.status_code == 409 and not saved_accounts
                headers = {"X-API-Key": "scoped", "X-Admin-Key": "admin"}
                login = {"username": "local", "password": "test", "issue_key": False}
                assert client.post("/api/auth/login", headers=headers, json=login).status_code == 409
                assert client.post("/api/auth/qr/start?issue_key=false", headers=headers).status_code == 409
            assert client.post("/api/auth/session/unlock", json={"token": tok}).status_code == 200

            # Invalid passToken fails cleanly without altering account.
            bad_login = client.post("/api/auth/token-login", json={"user_id": "12345", "pass_token": "bad", "region": "cn"})
            assert bad_login.status_code == 400 and not saved_accounts

            # Direct passToken login verifies and enters logged-in state without issuing any api_key row!
            ok_login = client.post(
                "/api/auth/token-login",
                json={"user_id": "12345", "pass_token": "good-pass-token", "region": "sg"},
            )
            assert ok_login.status_code == 200
            body = ok_login.json()
            assert body["logged_in"] is True and body["user_id"] == "12345" and body["region"] == "sg"
            assert "api_key" not in body
            assert saved_accounts == [("12345", "good-pass-token", "sg", False)]
            assert client.get("/api/auth/keys").json()["data"] == []

            # Dashboard immediately sees the logged-in Xiaomi Cloud account.
            st1 = client.get("/api/status?deep=false").json()
            assert st1["mode"] == "mi_fitness_cloud" and st1["user_id"] == "12345"
            assert st1["region"] == "sg" and st1["connected"] is True

            # Explicit MI_FITNESS_API_KEY / MI_FITNESS_ADMIN_KEY are never bypassed by the cookie.
            monkeypatch.setenv("MI_FITNESS_API_KEY", "strict-api")
            assert client.get("/api/status?deep=false").status_code == 401
            monkeypatch.delenv("MI_FITNESS_API_KEY")
            monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "strict-admin")
            assert client.get("/api/auth/keys").status_code == 401
            monkeypatch.delenv("MI_FITNESS_ADMIN_KEY")

            # Logout revokes the browser session cookie.
            assert client.post("/api/auth/session/logout").status_code == 200
            assert client.get("/api/status?deep=false").status_code == 401
    finally:
        api_context.clear_local_dashboard_session()


def test_dashboard_shell_never_unlocks_a_browser(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from mi_fitness_mcp import api
    from mi_fitness_mcp.api import _context as ctx
    from mi_fitness_mcp.config import Config

    monkeypatch.setattr(ctx, "load_default_account", lambda: (Config(database_path=str(tmp_path / "new.db")), None, None))
    for name in ("DEMO", "API_KEY", "ADMIN_KEY", "TRUST_LOOPBACK"):
        monkeypatch.delenv("MI_FITNESS_" + name, raising=False)
    token = ctx.enable_local_dashboard_session()
    try:
        with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            assert client.post("/api/auth/session/unlock", json={"token": token}).status_code == 200
            assert client.post("/api/auth/session/logout").status_code == 200
            for page in ("/", "/dashboard"):
                res = client.get(page, headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"})
                assert res.status_code == 200 and "set-cookie" not in res.headers
                assert client.get("/api/auth/keys").status_code == 401
    finally:
        ctx.clear_local_dashboard_session()


def test_frontend_direct_token_login_and_session_unlock_flow(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    from pathlib import Path

    static_js = Path(__file__).resolve().parent.parent / "src" / "mi_fitness_mcp" / "web_assets" / "static" / "js"
    shutil.copytree(static_js, tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = r"""
        import assert from 'node:assert/strict';

        let unlocked = false;
        const calls = [];
        const events = [];
        globalThis.localStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.sessionStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        globalThis.document = { dispatchEvent: (e) => events.push(e.type) };
        globalThis.FormData = class { constructor(form) { this._m = form._fields; } get(k) { return this._m[k]; } };
        globalThis.fetch = async (url, init) => {
          calls.push([url, init?.method || 'GET', init?.body ? JSON.parse(init.body) : null]);
          if (url === '/api/auth/session') {
            // Simulate a response on a later event loop turn, not a fixed number of microtasks.
            await new Promise(resolve => setImmediate(resolve));
            return new Response(JSON.stringify({ can_unlock: true, unlocked, demo: false, direct_local: true }));
          }
          if (url === '/api/auth/session/unlock') {
            unlocked = true;
            return new Response(JSON.stringify({ status: 'ok', unlocked: true }));
          }
          if (url === '/api/auth/token-login') {
            return new Response(JSON.stringify({ status: 'ok', logged_in: true, user_id: '88888', region: 'cn' }));
          }
          return new Response(JSON.stringify({ data: [] }));
        };

        const { unlockFromFragment, log } = await import('./js/lib/api.js');
        const launch = 'mif_ses_' + 'a'.repeat(32);
        globalThis.location = { hash: '#unlock=' + launch, pathname: '/' };
        globalThis.history = { replaceState(_obj, _title, path) { assert.equal(path, '/'); location.hash = ''; } };
        await unlockFromFragment();
        assert.equal(location.hash, '');
        assert.equal(unlocked, true);
        assert.equal(calls[0][0], '/api/auth/session/unlock');
        assert.ok(!JSON.stringify(log).includes(launch));
        await unlockFromFragment();
        assert.equal(calls.length, 1);
        unlocked = false;
        calls.length = 0;

        const { default: access } = await import('./js/views/access.js');
        const { state } = await import('./js/state.js');
        state.status = { mode: 'not_configured', connected: false };
        const listeners = new Map();
        const root = {
          isConnected: true, innerHTML: '',
          contains: () => true,
          addEventListener(ev, fn) { listeners.set(ev, fn); },
          querySelector: () => null,
          querySelectorAll: () => [],
        };
        access.init(root);
        await access.load(root);
        assert.match(root.innerHTML, /id="dashboard-unlock-form"/);
        // Locked dashboard skips noisy failing /api/auth/keys fetch.
        assert.ok(!calls.some(([u]) => u === '/api/auth/keys'));

        // Unlock session via #dashboard-unlock-form.
        const tokInput = { value: 'mif_ses_demo' };
        await listeners.get('submit')({
          target: {
            id: 'dashboard-unlock-form',
            _fields: { token: 'mif_ses_demo' },
            reset() {},
            querySelector: (s) => (s.includes('input') ? tokInput : null),
          },
          preventDefault() {},
        });
        assert.equal(tokInput.value, '');
        assert.equal(unlocked, true);
        assert.ok(events.includes('auth-changed'));
        assert.doesNotMatch(root.innerHTML, /id="dashboard-unlock-form"/);

        // A browser must not send a long-lived credential over remote HTTP.
        globalThis.isSecureContext = false;
        location.hash = '#unlock=' + launch;
        const count = calls.length;
        await unlockFromFragment();
        assert.equal(location.hash, '');
        assert.equal(calls.length, count);
        for (const id of ['token-login-form', 'password-login-form', 'dashboard-unlock-form', 'key-form']) {
          let reset = false;
          const before = calls.length;
          listeners.get('submit')({
            target: { id, _fields: {}, reset() { reset = true; }, querySelector: () => null },
            preventDefault() {},
          });
          assert.equal(calls.length, before);
          assert.ok(reset);
        }
        globalThis.isSecureContext = true;
        assert.match(root.innerHTML, /替换本机默认账号/);

        // Direct passToken login submits to /api/auth/token-login and enters logged-in state immediately.
        const ptInput = { value: 'secret-pass-token' };
        await listeners.get('submit')({
          target: {
            id: 'token-login-form',
            isConnected: true,
            _fields: { user_id: '88888', pass_token: 'secret-pass-token', region: 'cn' },
            reset() {},
            querySelector: (s) => (s.includes('pass_token') ? ptInput : null),
          },
          preventDefault() {},
        });
        assert.equal(ptInput.value, '');
        assert.equal(state.status.mode, 'mi_fitness_cloud');
        assert.equal(state.status.user_id, '88888');
        assert.equal(state.status.connected, true);
        assert.match(root.innerHTML, /88888/);
        assert.match(root.innerHTML, /去同步数据/);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_dashboard_binds_before_opening_fragment_and_cleans_up(monkeypatch, capsys):
    import threading

    import uvicorn

    from mi_fitness_mcp import main
    from mi_fitness_mcp.api import _context as ctx

    for name in ("API_KEY", "ADMIN_KEY", "DEMO", "DASHBOARD_NO_SESSION"):
        monkeypatch.delenv("MI_FITNESS_" + name, raising=False)
    launches = []
    args = SimpleNamespace(host="127.0.0.1", port=0, no_browser=False)
    monkeypatch.setattr(threading, "Timer", lambda _, fn, args: SimpleNamespace(
        start=lambda: launches.append(args[0]), cancel=lambda: None,
    ))

    def run(self, *, sockets):
        port = sockets[0].getsockname()[1]
        assert port > 0 and ctx.local_dashboard_token()
        assert launches == [f"http://127.0.0.1:{port}/#unlock={ctx.local_dashboard_token()}"]

    monkeypatch.setattr(uvicorn.Server, "run", run)
    main.cmd_dashboard(args)
    assert ctx.local_dashboard_token() is None and "mif_ses_" not in capsys.readouterr().out
    monkeypatch.setenv("MI_FITNESS_API_KEY", "fixture")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    main.cmd_dashboard(args)
    assert len(launches) == 2 and "#" not in launches[-1]
