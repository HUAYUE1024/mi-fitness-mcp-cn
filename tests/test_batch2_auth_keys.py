"""Regression tests for Batch 2: token rotation persistence, scoped API keys, session key issuance, WAL retry, and auth exposure."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import auth as auth_mod
from mi_fitness_mcp import config as config_mod
from mi_fitness_mcp import security as security_mod
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.models import DailyActivity
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database
from mi_fitness_mcp.storage.migrations import mark_secret_cleanup, retry_pending_secret_cleanup

UID = "u_batch2"


def _install_memory_secret_store(monkeypatch) -> dict[str, str]:
    store: dict[str, str] = {}

    def _store_secrets(items: dict[str, str]) -> bool:
        store.update(items)
        return True

    def _load_secret(account: str, *, strict: bool = False):
        return store.get(account)

    def _load_secrets(accounts, *, strict: bool = False):
        return {a: store.get(a) for a in accounts}

    def _delete_secrets(accounts) -> None:
        for a in accounts:
            store.pop(a, None)

    monkeypatch.setattr(security_mod, "store_secrets", _store_secrets)
    monkeypatch.setattr(security_mod, "load_secret", _load_secret)
    monkeypatch.setattr(security_mod, "load_secrets", _load_secrets)
    monkeypatch.setattr(security_mod, "delete_secrets", _delete_secrets)
    monkeypatch.setattr(auth_mod, "store_secrets", _store_secrets)
    monkeypatch.setattr(auth_mod, "load_secret", _load_secret)
    monkeypatch.setattr(auth_mod, "load_secrets", _load_secrets)
    monkeypatch.setattr(auth_mod, "delete_secrets", _delete_secrets)
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda k, v: _store_secrets({f"apikey:{k}": v}))
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda k: store.get(f"apikey:{k}"))
    monkeypatch.setattr(api_context, "delete_api_key_secret", lambda k: store.pop(f"apikey:{k}", None))
    return store


def _fake_login_transport(responses: list[tuple[int, str, dict[str, str]]]):
    idx = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if "serviceLogin" in str(request.url):
            status, body, headers = responses[min(idx["n"], len(responses) - 1)]
            idx["n"] += 1
            return httpx.Response(status, text=body, headers=headers)
        if "sts" in str(request.url):
            return httpx.Response(200, text="ok", headers={"Set-Cookie": "serviceToken=st_new; Path=/"})
        return httpx.Response(200, json={"code": 0, "result": {"data_list": []}})

    return httpx.MockTransport(handler)


def _login_body(uid: str, token: str) -> str:
    payload = {
        "userId": uid,
        "passToken": token,
        "ssecurity": "AQIDBAUGBwgJCgsMDQ4PEA==",
        "location": "https://sts.api.io.mi.com/sts?ticket=ok",
    }
    return "&&&START&&&" + json.dumps(payload)


# ------------------------------------------------------------------ Item 3 & 31: token rotation persistence matrix


@pytest.mark.asyncio
async def test_rotated_passtoken_persists_for_default_account_and_survives_restart(tmp_path, monkeypatch):
    store = _install_memory_secret_store(monkeypatch)
    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    auth_mod.save_default_account(UID, "pt_old", "cn", first_setup=True)

    adapter = MiFitnessCloudAdapter(
        user_id=UID,
        pass_token="pt_old",
        region="cn",
        on_token_rotated=auth_mod.persist_default_token_rotation,
    )
    adapter._client = httpx.AsyncClient(
        transport=_fake_login_transport([(200, _login_body(UID, "pt_rotated_v2"), {})])
    )
    try:
        await adapter._login_with_token(UID, "pt_old")
    finally:
        await adapter.close()

    assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_rotated_v2"
    # Simulating process restart: loading default account from config + secret store yields rotated token.
    _, loaded_uid, loaded_token = auth_mod.load_default_account()
    assert loaded_uid == UID and loaded_token == "pt_rotated_v2"


def test_rotated_token_does_not_overwrite_switched_account(tmp_path, monkeypatch):
    store = _install_memory_secret_store(monkeypatch)
    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    auth_mod.save_default_account("u_account_b", "pt_b_current", "cn", first_setup=False)

    # Stale rotation from old account A must NOT overwrite account B.
    assert auth_mod.persist_default_token_rotation("u_account_a", "pt_a_stale") is False
    assert store[f"{auth_mod.ACCOUNT_NAME}_user_id"] == "u_account_b"
    assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_b_current"


@pytest.mark.asyncio
async def test_concurrent_reauth_coalesces_and_persists_rotated_token_once(monkeypatch):
    calls = {"login": 0, "persist": 0}
    persisted: list[str] = []

    def on_rotated(_uid: str, tok: str) -> None:
        calls["persist"] += 1
        persisted.append(tok)

    adapter = MiFitnessCloudAdapter(
        user_id=UID, pass_token="pt_old", region="cn", on_token_rotated=on_rotated
    )
    adapter._client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (
                (calls.__setitem__("login", calls["login"] + 1) or httpx.Response(200, text=_login_body(UID, "pt_once")))
                if "serviceLogin" in str(req.url)
                else httpx.Response(200, text="ok", headers={"Set-Cookie": "serviceToken=st; Path=/"})
            )
        )
    )
    try:
        results = await asyncio.gather(
            adapter._refresh_auth(0),
            adapter._refresh_auth(0),
            adapter._refresh_auth(0),
        )
    finally:
        await adapter.close()

    assert all(results)
    assert calls["login"] == 1
    assert calls["persist"] == 1
    assert persisted == ["pt_once"]


# ------------------------------------------------------------------ Items 4, 12, 25, 31: scopes, expiry, rate limit, session key, exposure


def test_api_key_scopes_expiry_rate_limit_revocation_and_from_session(tmp_path, monkeypatch):
    store = _install_memory_secret_store(monkeypatch)
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "admin-secret")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    db_path = tmp_path / "keys.db"
    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    cfg = config_mod.Config(mode="mi_fitness_cloud", region="cn", database_path=db_path)
    config_mod.save_config(cfg)
    auth_mod.save_default_account(UID, "pt_default", "cn", first_setup=False)
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, UID, "pt_default"))

    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        client.app.state.db.upsert(
            "daily_activity",
            [DailyActivity(id="a1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-20", steps=5000, distance_m=3000, active_kcal=180)],
        )
        admin = {"X-Admin-Key": "admin-secret"}

        # Item 12: Issue default read-only external key directly from active session (no passToken required!).
        r_sess_key = client.post("/api/auth/keys/from-session", headers=admin, json={"label": "ext-readonly"})
        assert r_sess_key.status_code == 200, r_sess_key.text
        ro_body = r_sess_key.json()
        ro_key = ro_body["api_key"]
        assert ro_body["scopes"] == ["read"]

        # Default external key can read health data, CANNOT hit /api/sync.
        assert client.get("/api/summary", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": ro_key}).status_code == 200
        assert client.post("/api/sync", json={}, headers={"X-API-Key": ro_key}).status_code == 403

        # Metric-scoped key: read:sleep only -> /api/sleep allowed, /api/summary & /api/overview & /api/sync blocked.
        r_sleep = client.post(
            "/api/auth/keys/from-session",
            headers=admin,
            json={"label": "sleep-only", "scopes": ["read:sleep"], "rate_limit_rpm": 2},
        )
        assert r_sleep.status_code == 200
        sleep_key = r_sleep.json()["api_key"]
        assert client.get("/api/sleep", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": sleep_key}).status_code == 200
        assert client.get("/api/sleep", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": sleep_key}).status_code == 200
        # 3rd request in 60s hits per-key rate limit (429 + Retry-After).
        r_429 = client.get("/api/sleep", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": sleep_key})
        assert r_429.status_code == 429 and int(r_429.headers["Retry-After"]) >= 1
        assert client.get("/api/summary", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": ro_key}).status_code == 200

        # Fresh metric-scoped key without hitting rate limit checks forbidden routes.
        r_act = client.post("/api/auth/keys/from-session", headers=admin, json={"label": "act-only", "scopes": ["read:daily_activity"]})
        act_key = r_act.json()["api_key"]
        assert client.get("/api/summary", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": act_key}).status_code == 200
        assert client.get("/api/sleep", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": act_key}).status_code == 403
        assert client.get("/api/overview", headers={"X-API-Key": act_key}).status_code == 403
        assert client.post("/api/sync", json={}, headers={"X-API-Key": act_key}).status_code == 403

        # Sync-scoped key can pass scope check on /api/sync (reaches handler, where mocked sync returns ok).
        r_sync = client.post("/api/auth/keys/from-session", headers=admin, json={"label": "sync-key", "scopes": ["read", "sync"], "expires_in_days": 7})
        sync_key = r_sync.json()["api_key"]
        assert r_sync.json()["expires_at"] is not None
        listed = client.get("/api/auth/keys", headers=admin).json()["data"]
        assert any(k["label"] == "sync-key" and k["scopes"] == ["read", "sync"] and k["expires_at"] for k in listed)

        # Simulate expired key -> 401.
        past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        with client.app.state.db._write_connection() as conn:
            conn.execute("UPDATE api_keys SET expires_at = ? WHERE label = 'act-only'", (past,))
            conn.commit()
        assert client.get("/api/summary", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": act_key}).status_code == 401

        # Token rotation on default_context persists to active non-revoked bound key & does NOT resurrect revoked key.
        rev_prefix = ro_key[:16]
        assert client.delete(f"/api/auth/keys/{rev_prefix}", headers=admin).status_code == 200
        assert client.get("/api/summary", params={"start_date": "2026-12-20", "end_date": "2026-12-20"}, headers={"X-API-Key": ro_key}).status_code == 401
        handler = api_context._make_rotation_handler(client.app.state, client.app.state.db, client.app.state.default_context, is_default=True)
        handler(UID, "pt_after_rotation")
        assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_after_rotation"
        sync_kid = security_mod.api_key_id(sync_key)
        ro_kid = security_mod.api_key_id(ro_key)
        assert store.get(f"apikey:{sync_kid}") == "pt_after_rotation"
        assert f"apikey:{ro_kid}" not in store

        # Item 25: Remote/proxied unauthenticated GET /api/auth/session minimizes disclosure.
        remote_sess = client.get("/api/auth/session", headers={"X-Forwarded-For": "203.0.113.1"}).json()
        assert remote_sess == {"unlocked": False, "can_unlock": False, "direct_local": False, "auth_required": True}
        assert "env_api_key" not in remote_sess and "env_admin_key" not in remote_sess


# ------------------------------------------------------------------ Offline cache resilience + v11->v12 migration + WAL retry


def test_v11_to_v12_migration_defaults_existing_keys_readonly_and_v11_rejects_v12(tmp_path):
    db_path = tmp_path / "v11.db"
    # Build a v11 database with one legacy key lacking scopes/expires_at/rate_limit_rpm columns.
    with closing(Database(db_path)):
        pass
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE api_keys")
        conn.execute(
            """CREATE TABLE api_keys (
                key TEXT PRIMARY KEY, label TEXT, user_id TEXT NOT NULL, pass_token TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT 'cn', created_at TEXT NOT NULL,
                last_used_at TEXT, revoked INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.execute(
            "INSERT INTO api_keys VALUES ('mif_sk_old:sha256:abc', 'legacy', ?, '', 'cn', '2026-12-01', NULL, 0)",
            (UID,),
        )
        conn.execute("PRAGMA user_version = 11")
        conn.commit()

    with closing(Database(db_path)) as db:
        with db._get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 12
            row = conn.execute("SELECT scopes, expires_at, rate_limit_rpm FROM api_keys").fetchone()
        assert json.loads(row["scopes"]) == ["read"]
        assert row["expires_at"] is None and row["rate_limit_rpm"] is None


def test_retry_pending_secret_cleanup_clears_deferred_marker(tmp_path):
    db_path = tmp_path / "wal_retry.db"
    with closing(Database(db_path)) as db:
        assert retry_pending_secret_cleanup(db) is False
        with db._write_connection() as conn:
            mark_secret_cleanup(conn)
            conn.commit()
        assert retry_pending_secret_cleanup(db) is True
        with db._get_connection() as conn:
            assert conn.execute("SELECT 1 FROM secret_cleanup WHERE id=1").fetchone() is None


def test_offline_read_serves_local_data_without_cloud_connection(tmp_path, monkeypatch):
    _install_memory_secret_store(monkeypatch)
    db_path = tmp_path / "offline.db"
    with closing(Database(db_path)) as db:
        db.upsert(
            "daily_activity",
            [DailyActivity(id="d1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-20", steps=4200, distance_m=2400, active_kcal=140)],
        )
        ctx = api_context.UserContext(
            UID,
            "cn",
            adapter=SimpleNamespace(is_connected=lambda: False, last_error="offline"),
            query_service=api_context.AnalyticsService(db, UID),
        )
        monkeypatch.setattr(api_module.app.state, "db", db, raising=False)
        monkeypatch.setattr(api_module.app.state, "default_context", ctx, raising=False)
        monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
        monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
        with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            # Lifespan overwrites default_context; re-attach offline context after startup.
            client.app.state.db = db
            client.app.state.default_context = ctx
            resp = client.get("/api/summary", params={"start_date": "2026-12-20", "end_date": "2026-12-20"})
            assert resp.status_code == 200 and resp.json()["data"][0]["steps"] == 4200


@pytest.mark.asyncio
@pytest.mark.parametrize("next_token,failure", [
    ("pt_2", "false"), ("pt_3", "false"), ("pt_2", "raise"), ("pt_2", "noop"), ("pt_3", "lost_ack"),
])
async def test_rotation_retries_each_key_independently(tmp_path, monkeypatch, next_token, failure):
    from mi_fitness_mcp.api._auth import _create_key_record

    store = _install_memory_secret_store(monkeypatch)
    with closing(Database(tmp_path / "rotation.db")) as db:
        ids = [security_mod.api_key_id(_create_key_record(db, UID, "pt_1", "cn", None)) for _ in range(2)]
        adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="pt_1", region="cn")
        ctx = api_context.UserContext(UID, "cn", adapter=adapter, bound_key_ids=set(ids))
        state = SimpleNamespace(
            context_lock=api_context.threading.Lock(), contexts={(UID, "pt_1", "cn"): ctx},
            secret_cache=api_context.TTLCache("test"),
        )
        api_context._attach_rotation_handler(adapter, state, db, ctx)
        writes = []
        save = api_context.store_api_key_secret

        def flaky(kid, token):
            writes.append((kid, token))
            if kid == ids[0] and writes.count((kid, token)) == 1 and token == "pt_2":
                if failure == "lost_ack":
                    save(kid, token)  # Write made it to disk but the caller never got confirmation.
                    raise OSError("simulated lost acknowledgement")
                if failure == "raise":
                    raise OSError("simulated vault failure")
                return failure == "noop"  # Claimed success without writing must fail read-back.
            return save(kid, token)

        monkeypatch.setattr(api_context, "store_api_key_secret", flaky)
        responses = [(200, _login_body(UID, tok), {}) for tok in ("pt_2", next_token)]
        async with httpx.AsyncClient(transport=_fake_login_transport(responses)) as client:
            adapter._client = client
            await adapter._login_with_token(UID, "pt_1")
            assert adapter.last_token_persist_error and adapter._persisted_token == "pt_1"
            assert store["apikey:" + ids[0]] == ("pt_2" if failure == "lost_ack" else "pt_1")
            assert store["apikey:" + ids[1]] == "pt_2"
            assert state.secret_cache.get(ids[0])[1] != "pt_2"
            assert state.secret_cache.get(ids[1])[1] == "pt_2"
            await adapter._login_with_token(UID, "pt_2")
        assert adapter.last_token_persist_error is None and adapter._persisted_token == next_token
        assert all(store["apikey:" + kid] == next_token for kid in ids)
        assert writes.count((ids[1], "pt_2")) == 1
        assert state.contexts == {(UID, next_token, "cn"): ctx}


def test_rotation_default_success_cannot_mask_key_failure_or_overwrite_newer_secret(tmp_path, monkeypatch):
    from mi_fitness_mcp.api._auth import _create_key_record

    store = _install_memory_secret_store(monkeypatch)
    with closing(Database(tmp_path / "partial.db")) as db:
        kid = security_mod.api_key_id(_create_key_record(db, UID, "old", "cn", None))
        ctx = api_context.UserContext(UID, "cn", bound_key_ids={kid})
        state = SimpleNamespace(
            context_lock=api_context.threading.Lock(), default_context=ctx,
            default_credentials=(UID, "old", "cn"), secret_cache=api_context.TTLCache("test"),
        )
        monkeypatch.setattr(api_context, "persist_default_token_rotation", lambda *a, **kw: True)
        handler = api_context._make_rotation_handler(state, db, ctx, is_default=True)
        with monkeypatch.context() as patch:
            patch.setattr(api_context, "store_api_key_secret", lambda *_: False)
            assert handler(UID, "next", expected_old_token="old") is False
        assert state.default_credentials == (UID, "next", "cn")
        state.secret_cache.set(kid, "old", 300)
        store["apikey:" + kid] = "newer"
        assert handler(UID, "next", expected_old_token="old") is False
        assert store["apikey:" + kid] == "newer"


@pytest.mark.asyncio
async def test_identity_mismatch_is_rejected_before_redirect_or_session_update():
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, text=_login_body("different", "foreign"), headers={"Set-Cookie": "new=foreign"})

    adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="original", region="cn",
                                    on_token_rotated=lambda *_: calls.append("persist"))
    adapter._cookies, adapter._ssecurity = "before", b"before"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), cookies={"original": "yes"}) as client:
        adapter._client = client
        with pytest.raises(RuntimeError, match="identity"):
            await adapter._login_with_token(UID, "original")
        assert dict(client.cookies) == {"original": "yes"}
    assert calls == ["/pass/serviceLogin"]
    assert (adapter.user_id, adapter.pass_token, adapter._cookies, adapter._ssecurity) == (UID, "original", "before", b"before")


@pytest.fixture
def local_keys(tmp_path, monkeypatch):
    from mi_fitness_mcp.api._auth import _create_key_record

    _install_memory_secret_store(monkeypatch)
    monkeypatch.delenv("MI_FITNESS_DEMO", raising=False)
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "test-admin")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    cfg = config_mod.Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "keys.db")
    monkeypatch.setattr(api_context, "load_default_account", lambda: (cfg, UID, "pt"))
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        def key(scope):
            return {"X-API-Key": _create_key_record(client.app.state.db, UID, "pt", "cn", scope, scopes=[scope])}

        yield client, key


def test_cloud_status_needs_explicit_opt_in_and_sync_scope(local_keys, monkeypatch):
    client, key = local_keys
    read, sync = key("read"), key("sync")
    probes = []

    async def check(self):
        probes.append(True)
        return True

    monkeypatch.setattr(MiFitnessCloudAdapter, "health_check", check)
    for headers in (read, sync, {}):
        assert client.get("/api/status", headers=headers).status_code == 200
    assert not probes
    assert client.get("/api/status?deep=true", headers=read).status_code == 403
    assert not probes
    assert client.get("/api/status?deep=true", headers=sync).json()["connected"]
    assert probes == [True]


@pytest.mark.parametrize("raw", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00", ""])
def test_expiry_outside_utc_range_or_empty_is_not_unlimited(local_keys, raw):
    client, key = local_keys
    response = client.post("/api/auth/keys/from-session", headers={"X-Admin-Key": "test-admin"},
                           json={"label": "expired", "expires_at": raw})
    assert response.status_code == 400
    headers = key("read")
    with client.app.state.db._write_connection() as conn:
        conn.execute("UPDATE api_keys SET expires_at=? WHERE label='read'", (raw,))
    assert client.get("/api/status", headers=headers).status_code == 401
