"""Regression tests for v1.0.10+ full-codebase deep review fixes (Auth/QR, Agent/MCP, Frontend Mobile UX)."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import jsonschema
import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import security, server
from mi_fitness_mcp.api import _auth as auth_routes
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.demo import generate_demo_data
from mi_fitness_mcp.models import DailyActivity, HeartRateSample, SleepSession, Workout
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.query_service import workout_evidence
from mi_fitness_mcp.storage import Database

STATIC = Path(__file__).resolve().parents[1] / "src" / "mi_fitness_mcp" / "web_assets" / "static"


# ======================================================================
# Pillar A: QR Login, Proxy, Keyring & Auth Security
# ======================================================================


def test_web_keyring_problem_detects_nested_alt_cryptfile_plaintext_and_locked_secret_service(monkeypatch):
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)

    # 1. Nested wrapper (.keyring) around keyrings.alt.file
    inner_alt = type("EncryptedKeyring", (), {"__module__": "keyrings.alt.file"})()
    wrapped = SimpleNamespace(keyring=inner_alt)
    monkeypatch.setattr("keyring.get_keyring", lambda: wrapped)
    assert "MI_FITNESS_SECRET_KEY_FILE" in (security.web_keyring_problem() or "")

    # 2. keyrings.cryptfile
    cryptfile = type("CryptFileKeyring", (), {"__module__": "keyrings.cryptfile.cryptfile"})()
    monkeypatch.setattr("keyring.get_keyring", lambda: cryptfile)
    assert "MI_FITNESS_SECRET_KEY_FILE" in (security.web_keyring_problem() or "")

    # 3. PlaintextKeyring rejected even outside WEB_CREDENTIALS
    plaintext = type("PlaintextKeyring", (), {"__module__": "keyrings.alt.file"})()
    monkeypatch.setattr("keyring.get_keyring", lambda: plaintext)
    assert "明文" in (security.web_keyring_problem() or "")
    with pytest.raises(RuntimeError, match="PlaintextKeyring"):
        security._system_keyring()

    # 4. Locked SecretService detected without calling unlock()
    ss_backend = type("Keyring", (), {"__module__": "keyring.backends.SecretService"})()
    monkeypatch.setattr("keyring.get_keyring", lambda: ss_backend)
    unlocked_called = []

    class FakeCollection:
        def is_locked(self):
            return True

        def unlock(self):
            unlocked_called.append(True)

    class FakeBus:
        def close(self):
            pass

    fake_ss = SimpleNamespace(
        dbus_init=lambda: FakeBus(),
        Collection=lambda _bus: FakeCollection(),
        get_default_collection=lambda _bus: pytest.fail("preflight may create a collection"),
    )
    monkeypatch.setitem(__import__("sys").modules, "secretstorage", fake_ss)
    problem = security.web_keyring_problem()
    assert problem is not None and "已锁定" in problem and "MI_FITNESS_SECRET_KEY_FILE" in problem
    assert not unlocked_called

    # A missing default must not cause SecretStorage to start an interactive creation prompt.
    def lookup(_bus, path=None):
        if path != "/org/freedesktop/secrets/collection/work":
            raise LookupError
        return SimpleNamespace(is_locked=lambda: False)

    fake_ss.Collection = lookup
    assert "MI_FITNESS_SECRET_KEY_FILE" in security.web_keyring_problem()
    ss_backend.preferred_collection = "/org/freedesktop/secrets/collection/work"
    assert security.web_keyring_problem() is None


def test_non_qr_auth_endpoints_preflight_storage_before_upstream(tmp_path, monkeypatch):
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setenv("MI_FITNESS_DEMO", "0")

    cfg = Config(database_path=str(tmp_path / "auth.db"), mode="not_configured")
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, None, None))
    bad_backend = type("EncryptedKeyring", (), {"__module__": "keyrings.alt.file"})()
    monkeypatch.setattr("keyring.get_keyring", lambda: bad_backend)

    # Ensure Xiaomi upstream is never contacted when storage is unusable.
    async def fail_verify(*_a, **_kw):
        raise AssertionError("upstream verify should not be called when storage fails preflight")

    async def fail_pw(*_a, **_kw):
        raise AssertionError("password login should not contact Xiaomi when storage fails preflight")

    monkeypatch.setattr(auth_routes, "_verify_xiaomi_adapter", fail_verify)
    monkeypatch.setattr(auth_routes, "login_with_password", fail_pw)

    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        headers = {"X-Admin-Key": "test-admin"}
        r1 = c.post("/api/auth/token-login", json={"user_id": "123", "pass_token": "tok", "region": "cn"}, headers=headers)
        r2 = c.post("/api/auth/keys", json={"user_id": "123", "pass_token": "tok", "region": "cn"}, headers=headers)
        r3 = c.post("/api/auth/login", json={"username": "u", "password": "p", "region": "cn"}, headers=headers)
        for r in (r1, r2, r3):
            assert r.status_code == 503 and "MI_FITNESS_SECRET_KEY_FILE" in r.json()["detail"]


def test_qr_poll_concurrent_cancel_closed_resource_and_timeout_after_expiry(tmp_path, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "synthetic-test-key")
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(tmp_path / "secrets.enc"))
    cfg = Config(database_path=str(tmp_path / "qr.db"), mode="not_configured")
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, None, None))

    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        headers = {"X-Admin-Key": "test-admin"}

        # 1. ClosedResourceError after concurrent cancel -> 200 expired (not 500)
        class ClosingClient:
            async def get(self, *_a, **_kw):
                c.app.state.qr_sessions["tok-closed"]["status"] = "expired"
                raise anyio.ClosedResourceError()

            async def aclose(self):
                pass

        c.app.state.qr_sessions["tok-closed"] = {
            "lp": "https://lp.account.xiaomi.com/lp",
            "region": "cn",
            "created_at": 1e12,
            "expires_in": 300,
            "status": "waiting",
            "client": ClosingClient(),
        }
        r = c.get("/api/auth/qr/poll", params={"token": "tok-closed"}, headers=headers)
        assert r.status_code == 200 and r.json() == {"status": "expired"}

        # 2. ReadTimeout after expiry closes client and returns expired
        closed_calls = []

        class TimeoutExpiredClient:
            async def get(self, *_a, **_kw):
                c.app.state.qr_sessions["tok-timeout"]["expires_at_mono"] = 0.0
                raise httpx.ReadTimeout("timeout")

            async def aclose(self):
                closed_calls.append(True)

        c.app.state.qr_sessions["tok-timeout"] = {
            "lp": "https://lp.account.xiaomi.com/lp",
            "region": "cn",
            "created_at": 0.0,
            "expires_at_mono": 9e12,
            "expires_in": 120,
            "status": "waiting",
            "client": TimeoutExpiredClient(),
        }
        r2 = c.get("/api/auth/qr/poll", params={"token": "tok-timeout"}, headers=headers)
        assert r2.status_code == 200 and r2.json() == {"status": "expired"}
        assert closed_calls


def test_cors_origins_never_expose_auth_endpoints_and_early_403_sets_security_headers(monkeypatch):
    monkeypatch.setattr(api_module, "_CORS_ORIGINS", ["http://localhost:3000"])
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    with TestClient(api_module.app, base_url="http://127.0.0.1:8321", client=("127.0.0.1", 50000)) as c:
        # Cross-origin auth requests must always be rejected even with X-API-Key & no MI_FITNESS_PUBLIC_ORIGIN.
        for method, path in (
            ("GET", "/api/auth/session"),
            ("POST", "/api/auth/session/unlock"),
            ("POST", "/api/auth/qr/preflight"),
        ):
            r = c.request(
                method,
                path,
                headers={"Origin": "http://localhost:3000", "X-API-Key": "dummy"},
                json={"token": "x"} if method == "POST" else None,
            )
            assert r.status_code == 403, path
            assert r.headers.get("cache-control") == "no-store"
            assert r.headers.get("x-frame-options") == "DENY"
            assert r.headers.get("x-content-type-options") == "nosniff"

        # Non-auth API endpoints still allow configured CORS origin with X-API-Key.
        ok = c.get("/api/coverage", headers={"Origin": "http://localhost:3000", "X-API-Key": "dummy"})
        assert ok.status_code != 403


def test_cors_normalization_host_wildcard_and_ipv6_peer_normalization(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_CORS_ORIGINS", "HTTPS://App.Example.COM:443/, http://localhost:80/, http://[::1]:3000/")
    assert security.cors_origins_from_env() == [
        "https://app.example.com",
        "http://localhost",
        "http://[::1]:3000",
    ]
    assert not security.host_allowed("", {"*"})
    assert not security.host_allowed("   ", {"*"})
    assert not security.host_allowed("bad host", {"*"})
    assert security.host_allowed("example.com", {"*"})

    # IPv4-mapped IPv6 and bracketed/uppercase IPv6 peers
    assert security.is_loopback_ip("::ffff:127.0.0.1")
    assert security.is_loopback_ip("[::1]")
    assert security.normalize_peer_ip("[FD00:0000::1]") == "fd00::1"
    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_PROXY_IPS", "[127.0.0.1], [FD00::1]")
    req = SimpleNamespace(
        client=SimpleNamespace(host="::ffff:127.0.0.1"),
        headers=SimpleNamespace(getlist=lambda _k: ["https"]),
    )
    assert api_context._trusted_tls_proxy(req) is True
    req_v6 = SimpleNamespace(
        client=SimpleNamespace(host="fd00::1"),
        headers=SimpleNamespace(getlist=lambda _k: ["https"]),
    )
    assert api_context._trusted_tls_proxy(req_v6) is True


def test_empty_secret_key_file_fails_closed_without_env_fallback(tmp_path, monkeypatch):
    empty_file = tmp_path / "empty.key"
    empty_file.write_text("   \n", encoding="utf-8")
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY_FILE", str(empty_file))
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "should-not-be-used")
    assert security._vault_passphrase() is None


def test_resolve_context_never_negatively_caches_empty_secret_and_never_rebinds_revoked_key(tmp_path, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    cfg = Config(database_path=str(tmp_path / "ctx.db"), mode="not_configured")
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, None, None))
    monkeypatch.setattr("keyring.get_keyring", lambda: SimpleNamespace())

    secrets_map: dict[str, str] = {}
    transient_fail = {"on": True}
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda k, t: secrets_map.__setitem__(k, t) or True)
    monkeypatch.setattr(
        api_context,
        "load_api_key_secret",
        lambda k: None if transient_fail["on"] else secrets_map.get(k),
    )
    monkeypatch.setattr(api_context, "delete_api_key_secret", lambda k: secrets_map.pop(k, None))

    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        transient_fail["on"] = False
        k1 = auth_routes._create_key_record(c.app.state.db, "u1", "tok-shared", "cn", "k1")
        k2 = auth_routes._create_key_record(c.app.state.db, "u1", "tok-shared", "cn", "k2")

        # 1. Transient failure on first call must NOT negatively cache "" for 300s.
        transient_fail["on"] = True
        assert c.get("/api/coverage", headers={"X-API-Key": k1}).status_code == 401
        transient_fail["on"] = False
        assert c.get("/api/coverage", headers={"X-API-Key": k1}).status_code == 200
        assert c.get("/api/coverage", headers={"X-API-Key": k2}).status_code == 200

        # 2. Revoking k1 discards k1 from shared ctx.bound_key_ids; even if stale row reaches _resolve_context,
        # it is rejected and never re-added.
        r_rev = c.delete(f"/api/auth/keys/{api_context.api_key_id(k1)[:24]}", headers={"X-Admin-Key": "test-admin"})
        assert r_rev.status_code == 200
        ctx_entry = next(iter(c.app.state.contexts.values()))
        k1_id = api_context.api_key_id(k1)
        assert k1_id not in ctx_entry.bound_key_ids
        assert c.get("/api/coverage", headers={"X-API-Key": k1}).status_code == 401
        assert k1_id not in ctx_entry.bound_key_ids


def test_partial_rotation_retry_updates_cold_sibling_and_matching_default(tmp_path, monkeypatch):
    db = Database(tmp_path / "rot.db")
    try:
        secrets_map: dict[str, str] = {}
        fail_for: set[str] = set()
        default_token = {"val": "T1"}

        monkeypatch.setattr(
            api_context,
            "store_api_key_secret",
            lambda k, t: False if k in fail_for else (secrets_map.__setitem__(k, t) or True),
        )
        monkeypatch.setattr(api_context, "load_api_key_secret", lambda k: secrets_map.get(k))
        monkeypatch.setattr(api_context, "delete_api_key_secret", lambda k: secrets_map.pop(k, None))

        def fake_persist_default(uid, new_tok, *, expected_old_token=None):
            if uid != "u1":
                return False
            if expected_old_token is not None and default_token["val"] != expected_old_token:
                return False
            default_token["val"] = new_tok
            return True

        monkeypatch.setattr(api_context, "persist_default_token_rotation", fake_persist_default)

        k_bound = auth_routes._create_key_record(db, "u1", "T1", "cn", "bound")
        k_cold = auth_routes._create_key_record(db, "u1", "T1", "cn", "cold")
        bound_id = api_context.api_key_id(k_bound)
        cold_id = api_context.api_key_id(k_cold)

        ctx = api_context.UserContext("u1", "cn", bound_key_ids={bound_id})
        state = SimpleNamespace(
            context_lock=__import__("threading").Lock(),
            default_context=None,
            default_credentials=("u1", "T1", "cn"),
            contexts={("u1", "T1", "cn"): ctx},
            retired_contexts=[],
            secret_cache=api_context.TTLCache("sec", max_entries=16),
        )
        handler = api_context._make_rotation_handler(state, db, ctx, is_default=False)

        # Attempt 1: cold sibling updates to T2, bound key fails -> returns False.
        fail_for.add(bound_id)
        assert handler("u1", "T2", expected_old_token="T1") is False
        assert secrets_map[cold_id] == "T2"
        assert secrets_map[bound_id] == "T1"
        assert default_token["val"] == "T2"

        # Attempt 2: bound key recovers, rotates to T3 -> cold sibling MUST also advance to T3 (not stranded on T2).
        fail_for.clear()
        assert handler("u1", "T3", expected_old_token="T1") is True
        assert secrets_map[bound_id] == "T3"
        assert secrets_map[cold_id] == "T3"
        assert default_token["val"] == "T3"
        assert state.default_credentials == ("u1", "T3", "cn")
    finally:
        db.close()


# ======================================================================
# Pillar B: Personal Agent, MCP Protocol & Analytics
# ======================================================================


async def test_sync_recent_output_schema_validates_with_jsonschema(tmp_path, monkeypatch):
    db = Database(tmp_path / "mcp_schema.db")
    try:
        qs = AnalyticsService(db, "u-schema")
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "config", Config(database_path=str(tmp_path / "mcp_schema.db")))
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", True)
        monkeypatch.setattr(server, "recent_sync_enabled", True)
        monkeypatch.setattr(server, "local_today_str", lambda: "2026-05-10")

        async def fake_sync(_query, _types, _start, end):
            db.upsert("daily_activity", [
                DailyActivity(
                    id="a1", user_id="u-schema", provider="mi_fitness", source_type="cloud_session",
                    date=end, steps=5000, active_kcal=200, distance_m=3500,
                )
            ])
            return True

        monkeypatch.setattr(server, "_recent_cloud_sync", fake_sync)
        tools = {t.name: t for t in await server.list_tools()}
        assert "sync_recent" in tools
        result = await server._on_call_tool(None, SimpleNamespace(name="sync_recent", arguments={"days": 3}))
        assert not result.is_error
        jsonschema.validate(instance=result.structured_content, schema=tools["sync_recent"].output_schema)
        assert result.structured_content["data"]["cloud_verified"] is True

        # In --demo mode, list_tools hides sync_recent even if recent_sync_enabled is True.
        monkeypatch.setattr(server, "demo_mode", True)
        demo_tools = {t.name for t in await server.list_tools()}
        assert "sync_recent" not in demo_tools
    finally:
        db.close()


def test_total_sleep_scope_gaps_and_today_comparison(tmp_path, monkeypatch):
    db = Database(tmp_path / "sleep_total.db")
    try:
        today = date(2026, 6, 10)
        monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.services.query_service.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.cache.local_today_str", today.isoformat)

        records = []
        # 14 days (prev 7 + curr 7): days 1-5 normal main+nap, days 6-7 nap-only on curr, plus today morning main-only
        for offset in range(-13, 1):
            d = (today + timedelta(days=offset)).isoformat()
            if offset in (-2, -1):
                # Nap-only days in current window
                records.append(SleepSession(
                    id=f"nap-{d}", sleep_id=f"nap-{d}", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                    start_at=f"{d}T13:00:00+08:00", end_at=f"{d}T14:00:00+08:00",
                    duration_minutes=60, time_asleep_minutes=60, time_awake_minutes=0, is_nap=True,
                ))
            else:
                records.append(SleepSession(
                    id=f"main-{d}", sleep_id=f"main-{d}", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                    start_at=f"{d}T00:30:00+08:00", end_at=f"{d}T07:30:00+08:00",
                    duration_minutes=420, time_asleep_minutes=420, time_awake_minutes=0, is_nap=False,
                ))
                if offset < 0:
                    records.append(SleepSession(
                        id=f"nap2-{d}", sleep_id=f"nap2-{d}", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                        start_at=f"{d}T13:00:00+08:00", end_at=f"{d}T13:45:00+08:00",
                        duration_minutes=45, time_asleep_minutes=45, time_awake_minutes=0, is_nap=True,
                    ))
        db.upsert("sleep", records)
        svc = AnalyticsService(db, "u1")

        # 1. gaps must match evidence.sleep when sleep_scope="total" (nap-only days are NOT missing!)
        ctx = svc.get_health_context(
            end_date=today.isoformat(), days=7, metrics=["sleep"], sleep_scope="total",
            compare="previous_period", detail="compact",
        )
        assert ctx["evidence"]["sleep"]["coverage"]["missing_days"] == 0
        sleep_gaps = [g for g in ctx.get("gaps", []) if g["data_type"] == "sleep"]
        assert not sleep_gaps or sleep_gaps[0]["missing_days"] == 0

        # 2. sleep_scope="total" MUST NOT include today's in-progress total sleep in closed-day comparison!
        assert ctx["comparison"]["period"]["end_date"] == (today - timedelta(days=1)).isoformat()
        assert "sleep" not in ctx["comparison"].get("metric_periods", {})
    finally:
        db.close()


def test_total_sleep_weekly_avg_hr_evidence_and_workout_minmax_grace(tmp_path, monkeypatch):
    db = Database(tmp_path / "series_fix.db")
    try:
        today = date(2026, 6, 10)
        monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.services.query_service.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.cache.local_today_str", today.isoformat)

        # 1. Weekly total_sleep_minutes defaults to avg (~450 min/day), matching sleep_minutes
        sessions = []
        for i in range(1, 8):
            d = f"2026-06-0{i}"
            sessions.append(SleepSession(
                id=f"m-{d}", sleep_id=f"m-{d}", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                start_at=f"{d}T01:00:00+08:00", end_at=f"{d}T08:00:00+08:00",
                duration_minutes=420, time_asleep_minutes=420, time_awake_minutes=0, is_nap=False,
            ))
            sessions.append(SleepSession(
                id=f"n-{d}", sleep_id=f"n-{d}", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                start_at=f"{d}T13:00:00+08:00", end_at=f"{d}T13:30:00+08:00",
                duration_minutes=30, time_asleep_minutes=30, time_awake_minutes=0, is_nap=True,
            ))
        db.upsert("sleep", sessions)

        # 2. Heart rate samples
        db.upsert("heart_rate", [
            HeartRateSample(id="h1", user_id="u1", provider="mi_fitness", source_type="cloud_session", timestamp="2026-06-01T08:00:00+08:00", bpm=58, sample_type="resting"),
            HeartRateSample(id="h2", user_id="u1", provider="mi_fitness", source_type="cloud_session", timestamp="2026-06-01T10:00:00+08:00", bpm=140, sample_type="active"),
        ])

        # 3. Workouts: 1 workout on 2026-06-01 + synced rest days 2026-06-02..2026-06-07
        db.upsert("workouts", [
            Workout(id="w1", workout_id="w1", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                    activity_type="running", start_at="2026-06-01T07:00:00+08:00", end_at="2026-06-01T08:00:00+08:00",
                    duration_minutes=60, distance_m=10000, calories_kcal=600),
        ])
        with db._write_connection() as conn:
            for i in range(1, 8):
                conn.execute(
                    "INSERT INTO sync_days (user_id, data_type, day, closed) VALUES ('u1', 'workouts', ?, 1)",
                    (f"2026-06-0{i}",),
                )

        svc = AnalyticsService(db, "u1")
        pts, _ev = svc.get_metric_series_with_evidence("total_sleep_minutes", "2026-06-01", "2026-06-07", "week")
        assert len(pts) == 1 and pts[0]["value"] == 450
        # A one-day partial week must not have the weight of seven complete days.
        db.upsert("sleep", [SleepSession(
            id="extra", sleep_id="extra", user_id="u1", provider="mi_fitness", source_type="cloud_session",
            start_at="2026-06-08T00:00:00+08:00", end_at="2026-06-08T08:50:00+08:00",
            duration_minutes=530, time_asleep_minutes=530, time_awake_minutes=0, is_nap=False,
        )])
        weekly, ev = svc.get_metric_series_with_evidence("total_sleep_minutes", "2026-06-01", "2026-06-08", "week")
        assert [point["value"] for point in weekly] == [450, 530]
        assert ev["day_mean"] == 460 and ev["unit"] == "min/day"
        totals, ev = svc.get_metric_series_with_evidence("total_sleep_minutes", "2026-06-01", "2026-06-08", "month", "sum")
        assert totals[0]["value"] == 3680 and "day_mean" not in ev

        _, hr_rest_ev = svc.get_metric_series_with_evidence("resting_heart_rate", "2026-06-01", "2026-06-07", "day")
        assert hr_rest_ev["weighting"] == "day"

        _, hr_max_ev = svc.get_metric_series_with_evidence("max_heart_rate", "2026-06-01", "2026-06-07", "day", "avg")
        assert hr_max_ev["aggregation"] == "mean_of_daily_maxima" and hr_max_ev["weighting"] == "day"

        # Weekly workout min/max must NOT inject 0 for rest days!
        w_min, _ = svc.get_metric_series_with_evidence("workout_minutes", "2026-06-01", "2026-06-07", "week", "min")
        assert len(w_min) == 1 and w_min[0]["value"] == 60

        # Recorded workouts inside grace period must NOT report quality="empty" or completeness="empty".
        ev_grace = workout_evidence(
            "2026-06-04", "2026-06-10", "sessions",
            synced=set(), recorded={"2026-06-09", "2026-06-10"}, observed={"2026-06-09", "2026-06-10"},
            total=2, measured=2,
        )
        assert ev_grace["quality"] != "empty"
        assert ev_grace["completeness"] != "empty"
    finally:
        db.close()


async def test_query_workouts_excludes_future_rows_and_agent_text_fixes(tmp_path, monkeypatch):
    db = Database(tmp_path / "agent_text.db")
    try:
        today = date(2026, 6, 10)
        tomorrow = (today + timedelta(days=1)).isoformat()
        monkeypatch.setattr("mi_fitness_mcp.services.analytics.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.services.query_service.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.mcp_queries.local_today_str", today.isoformat)
        monkeypatch.setattr("mi_fitness_mcp.cache.local_today_str", today.isoformat)
        monkeypatch.setattr(server, "local_today_str", today.isoformat)

        db.upsert("workouts", [
            Workout(id="w-past", workout_id="w-past", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                    activity_type="running", start_at="2026-06-09T07:00:00+08:00", end_at="2026-06-09T07:30:00+08:00",
                    duration_minutes=30, distance_m=5000, calories_kcal=300),
            Workout(id="w-fut", workout_id="w-fut", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                    activity_type="running", start_at=f"{tomorrow}T07:00:00+08:00", end_at=f"{tomorrow}T07:30:00+08:00",
                    duration_minutes=30, distance_m=5000, calories_kcal=300),
        ])
        db.upsert("heart_rate", [
            HeartRateSample(id="h-p", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                            timestamp="2026-06-09T10:00:00+08:00", bpm=75, sample_type="passive"),
        ])
        # Corrupt sleep_score > 100 must not win best_sleep_score
        db.upsert("sleep", [
            SleepSession(id="s-ok", sleep_id="s-ok", user_id="u1", provider="mi_fitness", source_type="cloud_session",
                         start_at="2026-06-09T00:00:00+08:00", end_at="2026-06-09T07:00:00+08:00",
                         duration_minutes=420, time_asleep_minutes=420, time_awake_minutes=0, sleep_score=88, is_nap=False),
        ])
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO sleep_sessions (id, user_id, provider, source_type, sleep_id, start_at, end_at, duration_minutes, time_asleep_minutes, time_awake_minutes, sleep_score, is_nap) "
                "VALUES ('s-bad','u1','mi_fitness','cloud_session','s-bad','2026-06-08T00:00:00','2026-06-08T07:00:00',420,420,0,999,0)"
            )
            conn.execute(
                "INSERT INTO sleep_sessions (id, user_id, provider, source_type, sleep_id, start_at, end_at, duration_minutes, time_asleep_minutes, time_awake_minutes, sleep_score, is_nap) "
                "VALUES ('s-empty','u1','mi_fitness','cloud_session','s-empty','2026-06-07T00:00:00','',420,420,0,70,0)"
            )

        qs = AnalyticsService(db, "u1")
        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", False)
        monkeypatch.setattr(server, "config", Config(database_path=str(tmp_path / "agent_text.db")))

        # 1. query_workouts count == len(workouts) even when future rows exist
        res_w = await server._on_call_tool(
            None, SimpleNamespace(name="query_workouts", arguments={"start_date": "2026-06-08", "end_date": tomorrow})
        )
        assert res_w.structured_content["data"]["count"] == len(res_w.structured_content["data"]["workouts"]) == 1

        # 2. query_sleep(detail="summary") tolerates end_at=None without TypeError
        res_s = await server._on_call_tool(
            None, SimpleNamespace(name="query_sleep", arguments={"start_date": "2026-06-07", "end_date": "2026-06-09", "detail": "summary", "include_naps": False})
        )
        assert not res_s.is_error

        # 3. best_sleep_score ignores score > 100
        assert qs.get_personal_records()["best_sleep_score"]["sleep_score"] == 88

        # 4. Agent mode: resting HR missing still labeled 静息心率, and change_pct_suppressed kept on metrics[name]
        monkeypatch.setattr(server, "agent_mode", True)
        monkeypatch.delenv("MI_FITNESS_MCP_TEXT", raising=False)
        res_hr = await server._on_call_tool(
            None, SimpleNamespace(name="get_health_context", arguments={"days": 3, "end_date": "2026-06-09", "metrics": ["heart_rate"], "compare": "previous_period"})
        )
        assert "静息心率（按有效日等权）: 未知" in res_hr.content[0].text
        assert "change_pct_suppressed" in res_hr.structured_content["data"]["metrics"]["heart_rate"]

        # 5. morning_brief prompt includes include_baseline=true
        prompt = await server._on_get_prompt(None, SimpleNamespace(name="morning_brief", arguments={"date": today.isoformat()}))
        assert "include_baseline=true" in prompt.messages[0].content.text
    finally:
        db.close()


def test_cli_brief_sleep_scope_total(capsys, tmp_path, monkeypatch):
    from mi_fitness_mcp import demo as demo_module
    from mi_fitness_mcp import main as cli_module

    db = Database(tmp_path / "brief_scope.db")
    generate_demo_data(db, days=14)
    monkeypatch.setattr(demo_module, "demo_database", lambda: db)
    cli_module.main(["brief", "--demo", "--days", "7", "--metrics", "sleep", "--sleep-scope", "total"])
    out = json.loads(capsys.readouterr().out)
    assert out["metrics"]["avg_sleep_minutes"]["sleep_scope"] == "total"
    assert "total_stage_days" in out["metrics"]["avg_sleep_minutes"]
    assert "stage_nights" not in out["metrics"]["avg_sleep_minutes"]


def test_dashboard_disables_local_session_when_admin_via_proxy_enabled(monkeypatch):
    from mi_fitness_mcp import main as cli_module

    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)
    monkeypatch.delenv("MI_FITNESS_DASHBOARD_NO_SESSION", raising=False)

    enabled = []
    monkeypatch.setattr(api_context, "enable_local_dashboard_session", lambda: enabled.append(True) or "mif_ses_x")
    monkeypatch.setattr("uvicorn.run", lambda *_a, **_kw: None)
    cli_module.cmd_dashboard(SimpleNamespace(host="127.0.0.1", port=8321, demo=False, no_browser=True))
    assert not enabled


def test_qr_preflight_checks_issue_key_false_and_proxy_config(tmp_path, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "synthetic-test-key")
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(tmp_path / "secrets.enc"))
    cfg = Config(database_path=str(tmp_path / "pf.db"), mode="not_configured")
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, None, None))
    monkeypatch.setattr("keyring.get_keyring", lambda: SimpleNamespace())

    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
        key = auth_routes._create_key_record(c.app.state.db, "u1", "tok", "cn", "k1")
        r_conflict = c.post(
            "/api/auth/qr/preflight?issue_key=false",
            headers={"X-API-Key": key, "X-Admin-Key": "test-admin"},
        )
        assert r_conflict.status_code == 409

        def bad_proxy(**_kw):
            raise security.ProxyConfigurationError("bad proxy fixture")

        monkeypatch.setattr(auth_routes, "build_async_http_client", bad_proxy)
        r_proxy = c.post("/api/auth/qr/preflight", headers={"X-Admin-Key": "test-admin"})
        assert r_proxy.status_code == 503 and "bad proxy fixture" in r_proxy.json()["detail"]


# ======================================================================
# Pillar C: Frontend Mobile UX, QR Safety, Sync 403 & Brief Dedup
# ======================================================================


def test_frontend_mobile_ux_qr_safety_sync_403_and_brief_dedup(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")

    # 1. Verify CSS mobile z-index, toast breakpoint/modal rules, dialog padding & light popover opacity
    comp_css = (STATIC / "css" / "components.css").read_text("utf-8")
    layout_css = (STATIC / "css" / "layout.css").read_text("utf-8")
    assert '.trend-card:has(.metric-select[data-open="true"]) { z-index: 35; }' in comp_css
    assert "@media (max-width: 980px) { .toasts" in comp_css
    assert "body:has(.scrim) .toasts" in comp_css
    assert "color-mix(in srgb, var(--surface) 96%, transparent)" in comp_css
    assert ".dates form { display: grid; gap: 18px; padding: var(--pad); }" in layout_css

    # 2. Node ESM verification of sync 403 terminal, copy() fallback, QR 409 canCompat & demo skipKeys, brief dedup
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = r"""
        import assert from 'node:assert/strict';

        // --- copy() execCommand fallback on HTTP LAN ---
        let execCalled = false;
        const created = [];
        globalThis.document = {
          body: {
            append() {},
            appendChild(el) { created.push(el); return el; },
          },
          createElement(tag) {
            return {
              tag, value: '', style: { cssText: '' }, dataset: {}, className: '',
              setAttribute() {}, focus() {}, select() {}, setSelectionRange() {},
              addEventListener() {}, remove() {}, append() {},
            };
          },
          execCommand(cmd) { execCalled = (cmd === 'copy'); return true; },
          addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
        };
        globalThis.CustomEvent = class { constructor(t) { this.type = t; } };
        globalThis.setTimeout = () => 1;
        globalThis.clearTimeout = () => {};
        globalThis.localStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.sessionStorage = {
          _m: new Map(),
          getItem(k) { return this._m.get(k) ?? null; },
          setItem(k, v) { this._m.set(k, v); },
          removeItem(k) { this._m.delete(k); },
        };
        const { copy } = await import('./js/lib/ui.js');
        assert.equal(await copy('hello-lan'), true);
        assert.equal(execCalled, true);

        // --- sync.js treats 403 as terminal instead of polling forever ---
        let scheduledSync = 0;
        globalThis.setTimeout = () => { scheduledSync++; return scheduledSync; };
        globalThis.fetch = async () => Response.json({ detail: 'Missing sync scope' }, { status: 403 });
        const { default: syncView } = await import('./js/views/sync.js');
        const { state } = await import('./js/state.js');
        state.view = 'sync';
        sessionStorage.setItem('mi_fitness_sync_job', 'job-403');
        const jobBox = { innerHTML: '' };
        const syncRoot = { isConnected: true, querySelector: (s) => s === '#job' ? jobBox : null };
        await syncView.load(syncRoot).catch(() => {});
        syncView.poll(syncRoot);
        await new Promise((r) => setImmediate(r));
        await new Promise((r) => setImmediate(r));
        assert.equal(scheduledSync, 0);
        assert.equal(sessionStorage.getItem('mi_fitness_sync_job'), null);
        assert.match(jobBox.innerHTML, /缺少同步权限/);

        // --- access.js: demo skips /api/auth/keys & known-region 409 does not show canCompat ---
        const seenUrls = [];
        globalThis.fetch = async (url) => {
          seenUrls.push(url);
          if (url === '/api/auth/session') return Response.json({ unlocked: false, can_unlock: false, demo: true, direct_local: true });
          if (url === '/api/auth/qr/preflight') return Response.json({ ready: true, transport: 'http' });
          if (url.startsWith('/api/auth/qr/start')) {
            return Response.json({ detail: '小米扫码票据为 sg，与所选区域 cn 不符。请核对账号区域，并检查服务端的代理 / VPN 出口，或改用密码登录。' }, { status: 409 });
          }
          return Response.json({ data: [] });
        };
        const { default: access } = await import('./js/views/access.js');
        state.status = { mode: 'demo' };
        const accessRoot = { isConnected: true, innerHTML: '' };
        await access.load(accessRoot);
        assert.equal(seenUrls.includes('/api/auth/keys'), false);

        // Known region mismatch 409 must NOT offer 启用代理兼容扫码并重试
        state.status = { mode: 'not_configured' };
        const noticeSlot = { innerHTML: '' };
        const compatBox = { checked: false, focus() {} };
        const qrRoot = {
          isConnected: true,
          querySelector: (s) => ({ '#qr-notice-slot': noticeSlot, '#qr-compat': compatBox, '#qr-region': { value: 'cn' } })[s] || null,
        };
        await access.startQr(qrRoot);
        assert.doesNotMatch(noticeSlot.innerHTML, /data-qr-compat-retry/);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert done.returncode == 0, done.stderr
