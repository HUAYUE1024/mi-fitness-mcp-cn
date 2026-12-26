"""Formal v1.0.7 auth, multiprocess CAS rotation, Cookie rollback, and QR first-sync E2E tests."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import threading
from collections import OrderedDict
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from mi_fitness_mcp import api
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _auth
from mi_fitness_mcp.api import _context as c
from mi_fitness_mcp.auth.password_login import PasswordLoginResult
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.models import DailyActivity
from mi_fitness_mcp.security import api_key_id
from mi_fitness_mcp.storage import Database

DAY = "2026-12-21"
UID = "synthetic-user"
_REAL_LOGIN_WITH_TOKEN = MiFitnessCloudAdapter._login_with_token


@pytest.fixture(autouse=True)
def _isolated_auth_env(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("MI_FITNESS_") or name.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    async def deny_cloud(*a, **kw):
        raise AssertionError("Real Xiaomi cloud access forbidden in this suite")

    monkeypatch.setattr(MiFitnessCloudAdapter, "_login_with_token", deny_cloud)


@pytest.fixture
def db(tmp_path):
    with closing(Database(tmp_path / "auth.db")) as database:
        yield database


@pytest.fixture
def vault(monkeypatch):
    data: dict[str, str] = {}
    monkeypatch.setattr(c, "store_api_key_secret", lambda k, v: (data.__setitem__(k, v) or True))
    monkeypatch.setattr(c, "load_api_key_secret", lambda k: data.get(k))
    monkeypatch.setattr(c, "delete_api_key_secret", lambda k: data.pop(k, None))
    return data


@pytest.fixture
def client(db, vault, monkeypatch):
    monkeypatch.setattr(api.app.state, "db", db, raising=False)
    monkeypatch.setattr(api.app.state, "demo", False, raising=False)
    monkeypatch.setattr(api.app.state, "default_context", None, raising=False)
    monkeypatch.setattr(api.app.state, "default_credentials", None, raising=False)
    monkeypatch.setattr(api.app.state, "context_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(api.app.state, "default_setup_lock", asyncio.Lock(), raising=False)
    monkeypatch.setattr(api.app.state, "contexts", OrderedDict(), raising=False)
    monkeypatch.setattr(api.app.state, "retired_contexts", [], raising=False)
    monkeypatch.setattr(api.app.state, "active_sync_users", set(), raising=False)
    monkeypatch.setattr(api.app.state, "secret_cache", c.TTLCache("sec"), raising=False)
    monkeypatch.setattr(api.app.state, "response_cache", c._new_response_cache(), raising=False)
    monkeypatch.setattr(api.app.state, "key_last_touched", {}, raising=False)
    monkeypatch.setattr(api.app.state, "key_rate_buckets", {}, raising=False)
    monkeypatch.setattr(api.app.state, "qr_sessions", {}, raising=False)
    monkeypatch.setattr(api.app.state, "sync_tasks", {}, raising=False)
    monkeypatch.setattr(api.app.state, "login_attempts", {}, raising=False)
    monkeypatch.setattr(api.app.state, "login_verifications", {}, raising=False)
    monkeypatch.setattr(api.app.state, "dashboard_sessions", {}, raising=False)
    monkeypatch.setattr(api.app.state, "dashboard_unlock_attempts", [], raising=False)
    monkeypatch.setattr(api.app.state, "schema_version", 12, raising=False)
    monkeypatch.setattr(api.app.state, "config", Config(mode="not_configured", region="cn"), raising=False)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "synthetic-admin")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    cl = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000), raise_server_exceptions=False)
    try:
        yield cl
    finally:
        cl.close()


def _state_for(ctx):
    return SimpleNamespace(context_lock=threading.Lock(), contexts={(UID, "old", "cn"): ctx}, secret_cache=c.TTLCache("sec"))


# ------------------------------------------------------------------ Cookie rollback & region policy


@pytest.mark.parametrize("case", ["first_step_failure", "redirect_failure", "cancel"])
def test_guard_cookie_rollback(case, monkeypatch):
    monkeypatch.setattr(MiFitnessCloudAdapter, "_login_with_token", _REAL_LOGIN_WITH_TOKEN)

    async def probe():
        entered = asyncio.Event()

        async def handler(request):
            if request.url.host == "account.xiaomi.com":
                if case == "first_step_failure":
                    return httpx.Response(500, headers={"Set-Cookie": "session=dirty; Path=/"})
                payload = {
                    "code": 0,
                    "userId": "synthetic-id",
                    "passToken": "synthetic-new",
                    "ssecurity": base64.b64encode(b"0123456789abcdef").decode(),
                    "location": "https://hlth.io.mi.com/sts",
                }
                return httpx.Response(
                    200, text="&&&START&&&" + json.dumps(payload), headers={"Set-Cookie": "session=dirty; Path=/"}
                )
            assert request.url.host == "hlth.io.mi.com"
            if case == "cancel":
                entered.set()
                await asyncio.Future()
            return httpx.Response(500, headers={"Set-Cookie": "session=dirty2; Path=/"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as http:
            http.cookies.set("session", "old", domain="account.xiaomi.com", path="/")
            http.cookies.set("session", "old2", domain="hlth.io.mi.com", path="/")
            before = [(ck.domain, ck.path, ck.name, ck.value) for ck in http.cookies.jar]
            adapter = MiFitnessCloudAdapter(user_id="synthetic-id", pass_token="synthetic-old", region="cn")
            adapter._client = http
            adapter._cookies = "session=old2"
            if case == "cancel":
                task = asyncio.create_task(adapter._login_with_token("synthetic-id", "synthetic-old"))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            else:
                with pytest.raises(httpx.HTTPStatusError):
                    await adapter._login_with_token("synthetic-id", "synthetic-old")
            after = [(ck.domain, ck.path, ck.name, ck.value) for ck in http.cookies.jar]
            assert before == after
            assert adapter.pass_token == "synthetic-old"
            assert adapter._cookies == "session=old2"

    asyncio.run(probe())


@pytest.mark.parametrize("factory", [Config, MiFitnessCloudAdapter])
def test_default_region_ru_policy_retained_while_interactive_defaults_cn(factory):
    """Policy decision: keep unconfigured object default='ru' for international compatibility;
    interactive CLI/Web QR login routes explicitly default to 'cn'."""
    assert factory().region == "ru"
    import inspect

    assert inspect.signature(_auth.qr_start).parameters["region"].default == "cn"
    assert _auth.PasswordLoginRequest.model_fields["region"].default == "cn"


@pytest.mark.parametrize("region", ["cn", "ru", "de", "i2", "sg", "us"])
def test_explicit_account_region_preserved(region):
    assert Config(region=region).region == region
    assert MiFitnessCloudAdapter(region=region).region == region


# ------------------------------------------------------------------ Key policy, rotation, CAS, multiprocess


@pytest.mark.parametrize(
    "invalid",
    [
        {"scopes": ["not-a-valid-scope"]},
        {"expires_in_days": 0},
        {"rate_limit_rpm": 0},
    ],
)
def test_invalid_key_policy_rejected_before_password_login_and_preserves_session(invalid, monkeypatch):
    calls = []

    async def simulated_login(*args, **kwargs):
        calls.append(True)
        return PasswordLoginResult(status="ok", user_id="synthetic-id", pass_token="synthetic-token")

    monkeypatch.setattr(_auth, "login_with_password", simulated_login)
    verifications = {"ver-123": (9e12, ("owner",), object())}
    state = SimpleNamespace(
        demo=False,
        login_attempts={},
        login_verifications=verifications,
        config=SimpleNamespace(http_timeout_seconds=1),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state), client=SimpleNamespace(host="127.0.0.1"), headers={})
    body = _auth.PasswordLoginRequest(username="synthetic", password="synthetic", verification_id="ver-123", **invalid)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_auth.password_login(body, request))
    assert exc.value.status_code == 400
    assert not calls
    assert "ver-123" in verifications


def test_cold_sibling_key_rotation_isolates_sessions_users_and_regions(db, vault):
    shared = [api_key_id(_auth._create_key_record(db, UID, "old", "cn", f"k{i}")) for i in range(2)]
    other_session = api_key_id(_auth._create_key_record(db, UID, "independent", "cn", "other-sess"))
    other_user = api_key_id(_auth._create_key_record(db, "another-user", "old", "cn", "other-user"))
    other_region = api_key_id(_auth._create_key_record(db, UID, "old", "sg", "other-region"))

    ctx = c.UserContext(UID, "cn", bound_key_ids={shared[0]})
    ok = c._make_rotation_handler(_state_for(ctx), db, ctx)(UID, "new", expected_old_token="old")
    assert ok is True
    assert [vault[k] for k in shared] == ["new", "new"]
    assert vault[other_session] == "independent"
    assert vault[other_user] == "old"
    assert vault[other_region] == "old"


def test_partial_rotation_failure_returns_false_and_recovers_on_retry(db, vault, monkeypatch):
    kids = [api_key_id(_auth._create_key_record(db, UID, "old", "cn", f"k{i}")) for i in range(2)]
    fail_once = {"kid": kids[1], "failed": False}

    def flaky_store(k, v):
        if k == fail_once["kid"] and not fail_once["failed"]:
            fail_once["failed"] = True
            return False
        vault[k] = v
        return True

    monkeypatch.setattr(c, "store_api_key_secret", flaky_store)
    ctx = c.UserContext(UID, "cn", bound_key_ids={kids[0]})
    handler = c._make_rotation_handler(_state_for(ctx), db, ctx)
    assert handler(UID, "new", expected_old_token="old") is False
    assert vault[kids[0]] == "new" and vault[kids[1]] == "old"
    # Retry completes the failed sibling without clobbering the already-rotated key.
    assert handler(UID, "new", expected_old_token="old") is True
    assert [vault[k] for k in kids] == ["new", "new"]


def test_key_issuance_failed_readback_does_not_leave_row_and_keeps_old_key(db, vault, monkeypatch):
    old_id = api_key_id(_auth._create_key_record(db, UID, "old-ok", "cn", "existing"))
    monkeypatch.setattr(c, "store_api_key_secret", lambda *a: True)
    with pytest.raises(HTTPException) as exc:
        _auth._create_key_record(db, UID, "mock-token", "cn", "bad-new")
    assert exc.value.status_code == 503
    with db._get_connection() as conn:
        rows = conn.execute("SELECT key, label FROM api_keys").fetchall()
    assert len(rows) == 1 and rows[0]["key"] == old_id
    assert vault[old_id] == "old-ok"


def test_cas_race_two_db_instances(tmp_path, vault, monkeypatch):
    p = tmp_path / "race.db"
    with closing(Database(p)) as d1, closing(Database(p)) as d2:
        kid = api_key_id(_auth._create_key_record(d1, UID, "old", "cn", None))
        ctx1 = c.UserContext(UID, "cn", bound_key_ids={kid})
        ctx2 = c.UserContext(UID, "cn", bound_key_ids={kid})
        h1 = c._make_rotation_handler(_state_for(ctx1), d1, ctx1)
        h2 = c._make_rotation_handler(_state_for(ctx2), d2, ctx2)
        at_write, release, second_done = threading.Event(), threading.Event(), threading.Event()
        results, errors = {}, []

        def store(k, v):
            if v == "older":
                at_write.set()
                if not release.wait(5):
                    raise RuntimeError("probe timeout")
            vault[k] = v
            return True

        monkeypatch.setattr(c, "store_api_key_secret", store)

        def run(handler, name, done=None):
            try:
                results[name] = handler(UID, name, expected_old_token="old")
            except Exception as e:
                errors.append(type(e).__name__)
            finally:
                if done:
                    done.set()

        t1 = threading.Thread(target=run, args=(h1, "older"), daemon=True)
        t2 = threading.Thread(target=run, args=(h2, "newer", second_done), daemon=True)
        t1.start()
        try:
            assert at_write.wait(5)
            t2.start()
            raced = second_done.wait(0.3)
        finally:
            release.set()
            t1.join(5)
            if t2.ident:
                t2.join(5)
        assert not errors and not t1.is_alive() and not t2.is_alive()
        assert not (raced and results.get("newer") and results.get("older") and vault[kid] == "older")


def test_multiprocess_rotation_cas_file_lock(tmp_path):
    """Real two-process contention over the same SQLite DB + shared file vault + auth.lock."""
    db_path = tmp_path / "mp.db"
    vault_path = tmp_path / "vault.json"
    ready_file = tmp_path / "p1_ready"
    release_file = tmp_path / "p1_release"
    with closing(Database(db_path)) as db:
        from mi_fitness_mcp.security import api_key_id as _kid

        key = "mif_sk_" + "a" * 40
        kid = _kid(key)
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, scopes) "
                "VALUES (?, 'mp', ?, '', 'cn', '2026-12-24T00:00:00+00:00', '[\"read\"]')",
                (kid, UID),
            )
            conn.commit()
    vault_path.write_text(json.dumps({kid: "old"}), encoding="utf-8")

    worker = """
import json, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from mi_fitness_mcp.api import _context as c
from mi_fitness_mcp.storage import Database

db_path, vault_path, kid, uid, new_tok, role, ready_p, rel_p = sys.argv[1:9]
vp = Path(vault_path)
def load(k): return json.loads(vp.read_text("utf-8")).get(k)
def store(k, v):
    if role == "first":
        Path(ready_p).write_text("1", encoding="utf-8")
        deadline = time.monotonic() + 8
        while not Path(rel_p).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    data = json.loads(vp.read_text("utf-8"))
    data[k] = v
    vp.write_text(json.dumps(data), encoding="utf-8")
    return True
c.load_api_key_secret = load
c.store_api_key_secret = store
db = Database(Path(db_path))
ctx = c.UserContext(uid, "cn", bound_key_ids={kid})
state = SimpleNamespace(context_lock=threading.Lock(), contexts={(uid, "old", "cn"): ctx}, secret_cache=c.TTLCache("s"))
ok = c._make_rotation_handler(state, db, ctx)(uid, new_tok, expected_old_token="old")
db.close()
print(json.dumps({"role": role, "ok": ok}))
"""
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker, str(db_path), str(vault_path), kid, UID, "tok_A", "first", str(ready_file), str(release_file)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    deadline = 50
    while not ready_file.exists() and deadline > 0:
        import time

        time.sleep(0.05)
        deadline -= 1
    assert ready_file.exists(), p1.stderr.read()
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker, str(db_path), str(vault_path), kid, UID, "tok_B", "second", str(ready_file), str(release_file)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    import time

    time.sleep(0.25)
    assert p2.poll() is None, "Process 2 bypassed cross-process auth.lock while Process 1 held it"
    release_file.write_text("go", encoding="utf-8")
    out1, err1 = p1.communicate(timeout=10)
    out2, err2 = p2.communicate(timeout=10)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    r1, r2 = json.loads(out1), json.loads(out2)
    assert r1["ok"] is True
    assert r2["ok"] is False  # Stale second process saw tok_A != expected 'old' and refused overwrite!
    assert json.loads(vault_path.read_text("utf-8"))[kid] == "tok_A"


# ------------------------------------------------------------------ Scope checks & QR first-sync E2E


def test_invalid_rate_limit_fails_closed():
    s = SimpleNamespace(context_lock=threading.Lock())
    with pytest.raises(HTTPException) as exc:
        c._check_key_rate_limit(s, "synthetic", "bad")
    assert 400 <= exc.value.status_code < 500


def test_chart_metric_scope_narrow_sleep_key(client, db):
    key = _auth._create_key_record(db, UID, "mock-token", "cn", "sleep-only", scopes=["read:sleep"])
    assert client.get("/api/report", params={"start_date": DAY, "end_date": DAY, "chart_metric": "sleep_minutes"}, headers={"X-API-Key": key}).status_code == 200
    assert client.get("/api/report", params={"start_date": DAY, "end_date": DAY, "chart_metric": "steps"}, headers={"X-API-Key": key}).status_code == 403
    assert client.get("/api/report", params={"start_date": DAY, "end_date": DAY, "chart_metric": "all"}, headers={"X-API-Key": key}).status_code == 403


def test_admin_only_gate_and_default_first_login_key_cannot_deep_check(client, db):
    assert client.get("/api/auth/keys", headers={"X-Admin-Key": "synthetic-admin"}).status_code == 403
    key = _auth._create_key_record(db, UID, "mock-token", "cn", "qr-login")
    assert client.get("/api/status?deep=true", headers={"X-API-Key": key}).status_code == 403
    js = (api.WEB_ASSETS_DIR / "static/js/views/access.js").read_text(encoding="utf-8")
    assert "get('/api/status', { deep: true })" not in js


def test_qr_first_login_e2e_readonly_and_grant_sync(client, db, monkeypatch, tmp_path):
    """End-to-end ASGI test of QR login -> check connection -> sync -> overview
    for BOTH default read-only Key (grant_sync=false) and explicit sync Key (grant_sync=true)."""
    from mi_fitness_mcp import auth as auth_mod
    from mi_fitness_mcp import config as config_mod
    from mi_fitness_mcp.services.sync_service import SyncService

    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "cfg.json")
    monkeypatch.setattr("keyring.get_keyring", lambda: object())
    secret_cfg: dict[str, str] = {}
    monkeypatch.setattr(auth_mod, "store_secrets", lambda d: (secret_cfg.update(d) or True))
    monkeypatch.setattr(auth_mod, "load_secret", lambda k, *, strict=False: secret_cfg.get(k))
    monkeypatch.setattr(auth_mod, "load_secrets", lambda ks, *, strict=False: {k: secret_cfg.get(k) for k in ks})
    monkeypatch.setattr(auth_mod, "delete_secrets", lambda ks: [secret_cfg.pop(k, None) for k in ks])

    class FakeQrHttp:
        async def get(self, url, params=None, timeout=None):
            req = httpx.Request("GET", url)
            if "loginUrl" in url:
                payload = {
                    "code": 0, "timeout": 300,
                    "qr": "https://account.xiaomi.com/qr.png?dc=cn",
                    "lp": "https://account.xiaomi.com/lp?dc=cn",
                    "loginUrl": "https://account.xiaomi.com/login?dc=cn",
                }
                return httpx.Response(200, text="&&&START&&&" + json.dumps(payload), request=req)
            if url.endswith("qr.png?dc=cn"):
                return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfake", request=req)
            return httpx.Response(
                200, text="&&&START&&&" + json.dumps({"code": 0, "userId": UID, "passToken": "pt_qr"}), request=req
            )

        async def aclose(self):
            pass

    monkeypatch.setattr(_auth, "_get_qr_http_client", lambda s: FakeQrHttp())

    class FakeCloud:
        @staticmethod
        def _base_url(region: str) -> str:
            return MiFitnessCloudAdapter._base_url(region)

        def __init__(self, *a, **kw):
            self.user_id = UID
            self.region = "cn"
            self.last_error = None
            self.last_token_persist_error = None
            self._connected = True

        def get_user_id(self):
            return self.user_id

        def is_connected(self):
            return self._connected

        async def connect(self):
            self._connected = True
            return True

        async def health_check(self):
            return True

        def get_available_data_types(self):
            return ["daily_activity"]

        def set_token_rotation_handler(self, cb):
            pass

        async def iter_daily_activity(self, start, end):
            yield DailyActivity(
                id="qr_da_1", user_id=UID, provider="mi_fitness", source_type="cloud_session",
                date=DAY, steps=8888, distance_m=5600, active_kcal=290,
            )

        async def close(self):
            pass

    monkeypatch.setattr(c, "MiFitnessCloudAdapter", FakeCloud)
    api.app.state.config = Config(mode="mi_fitness_cloud", region="cn")
    monkeypatch.setattr(
        c,
        "_build_context",
        lambda database, cfg, uid, pt, rg: c.UserContext(
            uid, rg, adapter=FakeCloud(), sync_service=SyncService(FakeCloud(), database, 30, 7),
            query_service=c.AnalyticsService(database, uid),
        ),
    )

    adm_key = _auth._create_key_record(db, UID, "pt_seed", "cn", "seed", scopes=["read"])
    adm_hdr = {"X-Admin-Key": "synthetic-admin", "X-API-Key": adm_key}

    # 1) Default QR login (grant_sync omitted -> False) mints strictly ["read"].
    r_q1 = client.post("/api/auth/qr/start?region=cn", headers=adm_hdr)
    assert r_q1.status_code == 200, r_q1.text
    q1 = r_q1.json()
    p1 = client.get("/api/auth/qr/poll", params={"token": q1["qr_token"]}, headers=adm_hdr).json()
    assert p1["status"] == "confirmed" and p1["scopes"] == ["read"]
    ro_hdr = {"X-API-Key": p1["api_key"]}
    assert client.get("/api/status?deep=true", headers=ro_hdr).status_code == 403
    assert client.post("/api/sync", json={"data_types": ["daily_activity"]}, headers=ro_hdr).status_code == 403
    assert client.get("/api/overview", params={"date": DAY}, headers=ro_hdr).status_code == 200

    # 2) Explicit opt-in QR login (grant_sync=true) completes full check -> sync -> overview path.
    r_q2 = client.post("/api/auth/qr/start?region=cn&grant_sync=true", headers=adm_hdr)
    assert r_q2.status_code == 200, r_q2.text
    q2 = r_q2.json()
    p2 = client.get("/api/auth/qr/poll", params={"token": q2["qr_token"]}, headers=adm_hdr).json()
    assert p2["status"] == "confirmed" and p2["scopes"] == ["read", "sync"]
    sync_hdr = {"X-API-Key": p2["api_key"]}
    assert client.get("/api/status?deep=true", headers=sync_hdr).json()["connected"] is True
    rs = client.post(
        "/api/sync",
        json={"data_types": ["daily_activity"], "start_date": DAY, "end_date": DAY, "background": False},
        headers=sync_hdr,
    )
    assert rs.status_code == 200, rs.text
    ov = client.get("/api/overview", params={"date": DAY}, headers=sync_hdr)
    assert ov.status_code == 200 and ov.json()["data"]["today"]["steps"] == 8888

    # 3) Unlocked local session (issue_key=false) activates default account -> check -> sync -> overview.
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    monkeypatch.setattr(c, "_LOCAL_DASHBOARD_TOKEN", "local-unlock-tok")
    un = client.post("/api/auth/session/unlock", json={"token": "local-unlock-tok"})
    assert un.status_code == 200, un.text
    r_q3 = client.post("/api/auth/qr/start?region=cn&issue_key=false")
    assert r_q3.status_code == 200, r_q3.text
    q3 = r_q3.json()
    p3 = client.get("/api/auth/qr/poll", params={"token": q3["qr_token"]}).json()
    assert p3["status"] == "confirmed" and p3["logged_in"] is True and p3["api_key"] is None
    assert client.get("/api/status?deep=true").json()["connected"] is True
    rs3 = client.post(
        "/api/sync",
        json={"data_types": ["daily_activity"], "start_date": DAY, "end_date": DAY, "background": False},
    )
    assert rs3.status_code == 200, rs3.text
    ov3 = client.get("/api/overview", params={"date": DAY})
    assert ov3.status_code == 200 and ov3.json()["data"]["today"]["steps"] == 8888
