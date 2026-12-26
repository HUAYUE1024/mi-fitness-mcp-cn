"""Tests for local security hardening (host allowlist, CORS, keyring secrets, CSV export)."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import keyring
import pytest

from mi_fitness_mcp.security import (
    default_allowed_hosts,
    delete_api_key_secret,
    host_allowed,
    load_api_key_secret,
    public_origin_from_env,
    store_api_key_secret,
)
from mi_fitness_mcp.services.export import _to_csv


def test_public_origin_is_one_canonical_https_origin(monkeypatch):
    for raw, expected in [
        ("", ""), ("https://Example.org:443/", "https://example.org"),
        ("https://[::1]:8443", "https://[::1]:8443"),
    ]:
        monkeypatch.setenv("MI_FITNESS_PUBLIC_ORIGIN", raw)
        assert public_origin_from_env() == expected
    for bad in ("http://a", "https://*", "https://x/abc", "https://a?key=x", "https://x:65536",
                "https://a,b", "https://x#frag", "https://user:secret@x", "https://[bad]", "https://a\\b"):
        monkeypatch.setenv("MI_FITNESS_PUBLIC_ORIGIN", bad)
        with pytest.raises(ValueError, match="MI_FITNESS_PUBLIC_ORIGIN") as exc:
            public_origin_from_env()
        assert bad not in str(exc.value)


def test_host_allowed_strips_ports():
    allowed = default_allowed_hosts()
    assert host_allowed("127.0.0.1:8321", allowed)
    assert host_allowed("localhost:9999", allowed)
    assert host_allowed("LOCALHOST", allowed)
    assert host_allowed("[::1]:8321", allowed)


def test_host_allowlist_respects_exact_ports(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_ALLOWED_HOSTS", "example.com:8443,[::1]:8321")
    allowed = default_allowed_hosts()
    assert host_allowed("EXAMPLE.COM:8443", allowed)
    assert host_allowed("[::1]:8321", allowed)
    assert not host_allowed("example.com:8444", allowed)
    assert not host_allowed("[::1]:8322", allowed)


@pytest.mark.skipif(os.name != "nt", reason="Windows CRT file-lock mode")
def test_vault_retries_with_nonblocking_crt_lock(tmp_path, monkeypatch):
    import msvcrt

    from mi_fitness_mcp import security

    calls, sleeps = [], []

    def locking(_fd, operation, _size):
        calls.append(operation)
        if len(calls) == 1:
            raise OSError("fixture lock busy")

    monkeypatch.setattr(msvcrt, "locking", locking)
    monkeypatch.setattr(security.time, "sleep", sleeps.append)
    with security._vault_file_lock(tmp_path / "secrets.enc"):
        assert calls == [msvcrt.LK_NBLCK, msvcrt.LK_NBLCK]
    assert calls[-1] == msvcrt.LK_UNLCK and sleeps == [0.05]


def test_load_config_without_write_access(tmp_path, monkeypatch):
    from mi_fitness_mcp import config

    target = tmp_path / "config"
    mkdir = Path.mkdir

    def readonly(path, *args, **kwargs):
        if path == target:
            raise PermissionError("fixture readonly")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(config, "user_config_dir", lambda _: str(target))
    monkeypatch.setattr(Path, "mkdir", readonly)
    assert config.load_config().mode == "not_configured"
    assert not target.exists()


def test_interactive_setup_respects_explicit_region(tmp_path, monkeypatch):
    from mi_fitness_mcp import config, main

    prompts = []

    def prompt(label):
        prompts.append(label)
        return "fixture-user"

    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("mi_fitness_mcp.auth.load_mi_fitness_token", lambda **_: (None, None))
    monkeypatch.setattr("mi_fitness_mcp.auth.save_mi_fitness_token", lambda *_: None)
    monkeypatch.setattr("builtins.input", prompt)
    monkeypatch.setattr("getpass.getpass", lambda _: "fixture-token")
    main.cmd_setup(SimpleNamespace(mode=None, user_id=None, pass_token=None, region="sg"))
    assert config.load_config().region == "sg"
    assert len(prompts) == 1


def test_host_allowed_rejects_foreign_domains():
    allowed = default_allowed_hosts()
    # DNS 重绑定场景：外部域名解析到 127.0.0.1，但 Host 头仍是外部域名
    assert not host_allowed("evil.example.com", allowed)
    assert not host_allowed("evil.example.com:8321", allowed)
    assert not host_allowed(None, allowed)
    assert not host_allowed("", allowed)


def test_host_allowed_env_override():
    # monkeypatch env via keyring-free approach: direct set check
    import os

    old = os.environ.get("MI_FITNESS_ALLOWED_HOSTS")
    try:
        os.environ["MI_FITNESS_ALLOWED_HOSTS"] = "lanhost.local,*"
        allowed = default_allowed_hosts()
        assert host_allowed("lanhost.local:8321", allowed)
        assert host_allowed("anything.com", allowed)  # * 放行
    finally:
        if old is None:
            os.environ.pop("MI_FITNESS_ALLOWED_HOSTS", None)
        else:
            os.environ["MI_FITNESS_ALLOWED_HOSTS"] = old


def test_api_key_secret_roundtrip(monkeypatch):
    store = {}

    monkeypatch.setattr(keyring, "set_password", lambda s, a, v: store.__setitem__((s, a), v))
    monkeypatch.setattr(keyring, "get_password", lambda s, a: store.get((s, a)))
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda s, a: store.pop((s, a), None),
    )

    api_key = "mif_sk_" + "a" * 40
    assert store_api_key_secret(api_key, "V1:secret-token")
    assert load_api_key_secret(api_key) == "V1:secret-token"
    # 不同 Key 的存储隔离（账号名含 key 哈希）
    other = "mif_sk_" + "b" * 40
    assert load_api_key_secret(other) is None
    delete_api_key_secret(api_key)
    assert load_api_key_secret(api_key) is None


def test_store_api_key_secret_keyring_failure(monkeypatch):
    def boom(_s, _a, _v):
        raise RuntimeError("no keyring backend")

    monkeypatch.setattr(keyring, "set_password", boom)
    assert not store_api_key_secret("mif_sk_x", "tok")
    assert load_api_key_secret("mif_sk_x") is None


def test_to_csv_flattens_and_adds_bom():
    rows = [
        {"date": "2026-08-30", "steps": 100, "stages": [{"stage": "deep", "minutes": 60}]},
        {"date": "2026-08-31", "steps": None, "stages": []},
    ]
    csv_text = _to_csv(rows)
    assert csv_text.startswith("\ufeff")
    assert "date,steps,stages" in csv_text
    # CSV 规范内层引号转义为两个引号
    assert '"[{""stage"": ""deep"", ""minutes"": 60}]"' in csv_text
    assert "2026-08-31" in csv_text


def test_cloud_redirect_destination_is_https_xiaomi_only():
    from mi_fitness_mcp.security import xiaomi_https_url

    assert xiaomi_https_url("https://sts.api.io.mi.com/sts") == "https://sts.api.io.mi.com/sts"
    assert xiaomi_https_url("https://account.xiaomi.com/") == "https://account.xiaomi.com/"
    for address in ("http://account.xiaomi.com/", "https://example.invalid/", "file:///local",
                    "https://account.xiaomi.com.example.invalid/"):
        with pytest.raises(ValueError, match="地址"):
            xiaomi_https_url(address)


def test_encrypted_vault_roundtrip_and_no_plaintext_on_disk(tmp_path, monkeypatch):
    from mi_fitness_mcp.auth import (
        delete_mi_fitness_token,
        load_mi_fitness_token,
        save_mi_fitness_token,
    )

    vault_file = tmp_path / "secrets.enc"
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(vault_file))
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "correct-horse-battery-staple")
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)

    save_mi_fitness_token("123456789", "V1:super-secret-pass-token")
    assert vault_file.is_file()
    raw = vault_file.read_text(encoding="utf-8")
    assert "super-secret-pass-token" not in raw
    assert "123456789" not in raw
    assert load_mi_fitness_token() == ("123456789", "V1:super-secret-pass-token")

    api_key = "mif_sk_" + "c" * 40
    assert store_api_key_secret(api_key, "V1:api-key-pass-token")
    assert load_api_key_secret(api_key) == "V1:api-key-pass-token"
    assert "api-key-pass-token" not in vault_file.read_text(encoding="utf-8")

    # Wrong passphrase fails decryption cleanly (returns None, never leaks data).
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "wrong-passphrase")
    assert load_mi_fitness_token() == (None, None)
    assert load_api_key_secret(api_key) is None

    # Tampered ciphertext fails AES-GCM authentication.
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "correct-horse-battery-staple")
    import json

    env = json.loads(vault_file.read_text(encoding="utf-8"))
    env["ct"] = "AAAA" + env["ct"][4:]
    vault_file.write_text(json.dumps(env), encoding="utf-8")
    assert load_mi_fitness_token() == (None, None)

    # Recreate & delete cleanly.
    vault_file.unlink()
    save_mi_fitness_token("123456789", "V1:fresh-token")
    delete_mi_fitness_token()
    assert load_mi_fitness_token() == (None, None)


def test_encrypted_vault_key_file_and_no_plaintext_fallback(tmp_path, monkeypatch):
    from mi_fitness_mcp.auth import load_mi_fitness_token, save_mi_fitness_token

    vault_file = tmp_path / "secrets.enc"
    key_file = tmp_path / "master.key"
    key_file.write_text("file-based-master-secret\n", encoding="utf-8")
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(vault_file))
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY_FILE", str(key_file))

    save_mi_fitness_token("u99", "V1:token-from-keyfile")
    assert load_mi_fitness_token() == ("u99", "V1:token-from-keyfile")

    # Without OS keyring AND without vault key, refuse to persist plaintext.
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)
    monkeypatch.setattr(keyring, "set_password", lambda *_a: (_ for _ in ()).throw(RuntimeError("no dbus")))
    with pytest.raises(RuntimeError, match="MI_FITNESS_SECRET_KEY"):
        save_mi_fitness_token("u99", "V1:should-fail")


def test_encrypted_vault_snapshot_caches_reads_and_detects_in_place_tamper(tmp_path, monkeypatch):
    from mi_fitness_mcp import security as sec
    from mi_fitness_mcp.auth import load_mi_fitness_token, save_mi_fitness_token

    vault_file = tmp_path / "secrets.enc"
    monkeypatch.setenv("MI_FITNESS_SECRET_VAULT", str(vault_file))
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY", "snapshot-cache-test-key")
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)

    derive_calls = 0
    real_derive = sec._derive_vault_key

    def counted_derive(passphrase: bytes, salt: bytes) -> bytes:
        nonlocal derive_calls
        derive_calls += 1
        return real_derive(passphrase, salt)

    monkeypatch.setattr(sec, "_derive_vault_key", counted_derive)
    save_mi_fitness_token("u42", "V1:cached-token")
    after_save = derive_calls
    # Repeated reads with unchanged vault bytes hit the in-memory snapshot without re-running KDF.
    assert load_mi_fitness_token() == ("u42", "V1:cached-token")
    assert load_mi_fitness_token() == ("u42", "V1:cached-token")
    assert derive_calls == after_save

    # Same-length in-place byte flip must invalidate snapshot immediately and fail AEAD auth.
    raw = bytearray(vault_file.read_bytes())
    idx = raw.index(b'"ct":"') + 8
    raw[idx] = ord("A") if raw[idx] != ord("A") else ord("B")
    vault_file.write_bytes(bytes(raw))
    assert load_mi_fitness_token() == (None, None)


def test_ensure_allowed_hosts_for_bind_preserves_loopback(monkeypatch):
    from mi_fitness_mcp.main import _ensure_allowed_hosts_for_bind

    monkeypatch.delenv("MI_FITNESS_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("MI_FITNESS_API_KEY", "k")

    # Wildcard 0.0.0.0 (e.g. Docker CMD) must NOT replace default loopback allowlist with "0.0.0.0".
    _ensure_allowed_hosts_for_bind("0.0.0.0")
    allowed = default_allowed_hosts()
    assert host_allowed("127.0.0.1:8321", allowed)
    assert host_allowed("localhost:8321", allowed)

    # Specific LAN bind must allow BOTH loopback and the LAN IP.
    monkeypatch.delenv("MI_FITNESS_ALLOWED_HOSTS", raising=False)
    _ensure_allowed_hosts_for_bind("192.168.1.50")
    allowed_lan = default_allowed_hosts()
    assert host_allowed("127.0.0.1:8321", allowed_lan)
    assert host_allowed("192.168.1.50:8321", allowed_lan)
    assert not host_allowed("evil.example.com", allowed_lan)


def test_cli_report_month_anchors_to_explicit_end_date(monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp import main as cli_main

    captured = {}

    class FakeService:
        def get_period_report(self, start, end):
            captured["range"] = (start, end)
            return {
                "period": {"start_date": start, "end_date": end, "days": 30},
                "previous_period": {"start_date": "2025-05-02", "end_date": "2025-05-31"},
                "metrics": {},
                "previous_metrics": {},
                "change_pct": {},
                "coverage": {
                    "current": {"activity_days": 0},
                    "previous": {"activity_days": 0},
                    "activity_comparable": False,
                },
                "sleep": {},
            }

    monkeypatch.setattr(cli_main, "_open_service", lambda _args: (FakeService(), "test"))
    cli_main.cmd_report(
        SimpleNamespace(period="month", start_date=None, end_date="2025-06-30", json=True, demo=True)
    )
    assert captured["range"] == ("2025-06-01", "2025-06-30")


def test_host_allowed_rejects_spoofed_suffixes_supports_ipv6_and_handles_whitespace_env(monkeypatch):
    allowed = default_allowed_hosts()
    # Spoofed bracketed / colon suffixes must be rejected
    assert not host_allowed("[::1].evil.com", allowed)
    assert not host_allowed("[::1]:evil", allowed)
    assert not host_allowed("localhost:evil.com", allowed)
    assert not host_allowed("localhost:0", allowed)
    assert not host_allowed("localhost:99999", allowed)
    # Bare & bracketed IPv6 loopback and LAN IPv6 must work
    assert host_allowed("::1", allowed)
    assert host_allowed("[::1]:8321", allowed)
    assert host_allowed("[fd00::1]:8321", {"fd00::1"})
    assert host_allowed("fd00::1", {"[fd00::1]"})

    # Whitespace-only or comma-only MI_FITNESS_ALLOWED_HOSTS must fall back to loopback, never empty set
    monkeypatch.setenv("MI_FITNESS_ALLOWED_HOSTS", "   ,  ")
    fallback = default_allowed_hosts()
    assert host_allowed("127.0.0.1:8321", fallback)
    assert host_allowed("localhost", fallback)


@pytest.mark.asyncio
async def test_bad_proxy_never_falls_back_to_direct_connection(monkeypatch):
    from mi_fitness_mcp.security import build_async_http_client

    monkeypatch.setenv("NO_PROXY", "localhost,[::1]")
    with pytest.raises(ValueError, match="NO_PROXY"):
        build_async_http_client(trust_env=True)


def test_save_mi_fitness_token_rolls_back_on_partial_keyring_failure(monkeypatch):
    import types

    from mi_fitness_mcp.auth import load_mi_fitness_token, save_mi_fitness_token

    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)

    store = {
        "mi_fitness_auth_user_id": "old_user",
        "mi_fitness_auth_pass_token": "old_token",
    }

    def set_password(_svc, acc, val):
        if acc.endswith("_pass_token"):
            raise RuntimeError("keyring full")
        store[acc] = val

    fake_keyring = types.SimpleNamespace(
        get_password=lambda _svc, acc: store.get(acc),
        set_password=set_password,
        delete_password=lambda _svc, acc: store.pop(acc, None),
    )
    monkeypatch.setitem(__import__("sys").modules, "keyring", fake_keyring)

    with pytest.raises(RuntimeError):
        save_mi_fitness_token("new_user", "new_token")
    # First write must be rolled back so credentials never split into (new_user, old_token).
    assert load_mi_fitness_token() == ("old_user", "old_token")


def test_cli_setup_preserves_existing_custom_config(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mi_fitness_mcp import config as cfg_mod
    from mi_fitness_mcp import main as cli_main

    cfg_dir = tmp_path / "cfg"
    monkeypatch.setattr(cfg_mod, "get_config_dir", lambda: cfg_dir)
    monkeypatch.setattr(cli_main, "_fail", lambda msg, hint=None: (_ for _ in ()).throw(AssertionError(msg)))
    saved_tokens = {}
    monkeypatch.setattr(
        "mi_fitness_mcp.auth.save_mi_fitness_token",
        lambda uid, tok: saved_tokens.update(user_id=uid, pass_token=tok),
    )
    monkeypatch.setattr("mi_fitness_mcp.auth.load_mi_fitness_token", lambda **_: (None, None))

    custom_db = tmp_path / "custom.db"
    cfg_mod.save_config(
        cfg_mod.Config(
            mode="mi_fitness_cloud",
            region="ru",
            timezone="Asia/Shanghai",
            database_path=custom_db,
            default_lookback_days=90,
            http_timeout_seconds=45.0,
        )
    )
    cli_main.cmd_setup(
        SimpleNamespace(mode="mi_fitness_cloud", user_id="u1", pass_token="tok2", region="cn")
    )
    loaded = cfg_mod.load_config()
    assert loaded.mode == "mi_fitness_cloud"
    assert loaded.region == "cn"
    assert loaded.database_path == custom_db
    assert loaded.timezone == "Asia/Shanghai"
    assert loaded.default_lookback_days == 90
    assert loaded.http_timeout_seconds == 45.0
    assert saved_tokens == {"user_id": "u1", "pass_token": "tok2"}


@pytest.fixture
def default_account_store(tmp_path, monkeypatch):
    from mi_fitness_mcp import config

    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.json")
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)
    store = {}
    monkeypatch.setattr(keyring, "get_password", lambda _service, key: store.get(key))
    monkeypatch.setattr(keyring, "set_password", lambda _service, key, value: store.update({key: value}))
    monkeypatch.setattr(keyring, "delete_password", lambda _service, key: store.pop(key, None))
    return store


@pytest.mark.parametrize("previous", [(None, None), ("old", None), ("old", "sample-old")])
def test_cli_setup_restores_exact_default_if_config_write_fails(default_account_store, monkeypatch, previous):
    from mi_fitness_mcp import auth, config, main

    for suffix, value in zip(("user_id", "pass_token"), previous, strict=True):
        if value is not None:
            default_account_store[f"{auth.ACCOUNT_NAME}_{suffix}"] = value
    config.save_config(config.Config(region="cn", mode="mi_fitness_cloud" if all(previous) else "not_configured"))
    before = config.get_config_path().read_bytes()
    args = SimpleNamespace(mode="mi_fitness_cloud", user_id="new", pass_token="sample-new", region="sg")

    def fail(_src, _dst):
        raise OSError("fixture replace failed")

    with monkeypatch.context() as settings:
        settings.setattr(config.os, "replace", fail)
        with pytest.raises(OSError, match="fixture replace failed"):
            main.cmd_setup(args)
    assert auth.load_mi_fitness_token() == previous
    assert config.get_config_path().read_bytes() == before
    main.cmd_setup(args)
    updated, user, token = auth.load_default_account()
    assert (updated.region, user, token) == ("sg", "new", "sample-new")


def test_default_account_snapshot_blocks_setup_between_reads(default_account_store, monkeypatch):
    from mi_fitness_mcp import auth, config

    auth.save_default_account("old", "sample-old", "cn")
    read_config = config.load_config
    config_read, proceed, writer_entered = threading.Event(), threading.Event(), threading.Event()

    def pause_after_config(**kwargs):
        current = read_config(**kwargs)
        if not config_read.is_set():
            assert config._CONFIG_LOCK.locked()
            config_read.set()
            assert proceed.wait(5)
        return current

    def write():
        writer_entered.set()
        auth.save_default_account("new", "sample-new", "sg")

    monkeypatch.setattr(config, "load_config", pause_after_config)
    with ThreadPoolExecutor(max_workers=2) as workers:
        reader = workers.submit(auth.load_default_account)
        try:
            assert config_read.wait(5)
            writer = workers.submit(write)
            assert writer_entered.wait(5)
            with pytest.raises(TimeoutError):
                writer.result(timeout=0.05)
        finally:
            proceed.set()
        result, uid, token = reader.result(timeout=5)
        assert (result.region, uid, token) == ("cn", "old", "sample-old")
        writer.result(timeout=5)
    result, uid, token = auth.load_default_account()
    assert (result.region, uid, token) == ("sg", "new", "sample-new")


def test_xiaomi_https_url_blocks_parser_differentials_and_non_standard_ports():
    from mi_fitness_mcp.security import xiaomi_https_url

    for bad in (
        r"https://evil.com\.xiaomi.com/phish",
        "https://account.xiaomi.com:8443/pass",
        "https://@account.xiaomi.com/pass",
        "https://user:pass@account.xiaomi.com/pass",
        "https://account.xiaomi.com/pass\r\nX-Injected: 1",
    ):
        with pytest.raises(ValueError):
            xiaomi_https_url(bad)
    assert xiaomi_https_url("https://account.xiaomi.com:443/pass") == "https://account.xiaomi.com:443/pass"


def test_store_secrets_rollback_preserves_existing_when_pre_read_fails(monkeypatch):
    from mi_fitness_mcp import security

    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY_FILE", raising=False)
    store = {"k1": "existing-1", "k2": "existing-2"}
    deleted = []

    def flaky_get(_svc, key):
        if key == "k1":
            raise RuntimeError("transient read error")
        return store.get(key)

    def fail_on_k2(_svc, key, val):
        if key == "k2":
            raise RuntimeError("write error")
        store[key] = val

    monkeypatch.setattr(keyring, "get_password", flaky_get)
    monkeypatch.setattr(keyring, "set_password", fail_on_k2)
    monkeypatch.setattr(keyring, "delete_password", lambda _svc, key: deleted.append(key) or store.pop(key, None))

    assert security.store_secrets({"k1": "new-1", "k2": "new-2"}) is False
    assert deleted == []
    assert "k1" in store and store["k2"] == "existing-2"


def test_load_secrets_strict_raises_on_empty_secret_key_file(tmp_path, monkeypatch):
    from mi_fitness_mcp import security

    empty_file = tmp_path / "empty.key"
    empty_file.write_text("   \n", encoding="utf-8")
    monkeypatch.delenv("MI_FITNESS_SECRET_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_SECRET_KEY_FILE", str(empty_file))
    assert security.load_secrets(("k1",), strict=False) == {"k1": None}
    with pytest.raises(ValueError, match="empty"):
        security.load_secrets(("k1",), strict=True)


def test_all_server_entries_require_key_and_disable_proxy_headers(monkeypatch):
    from types import SimpleNamespace

    import uvicorn

    from mi_fitness_mcp import main, web

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append(k))
    args = SimpleNamespace(host="0.0.0.0", port=0, demo=False, no_browser=True)
    for start in (lambda: main.cmd_api(args), lambda: main.cmd_dashboard(args),
                  lambda: web.run_server(host="::", port=0)):
        monkeypatch.setenv("MI_FITNESS_API_KEY", " ")
        with pytest.raises(ValueError, match="MI_FITNESS_API_KEY"):
            start()
        monkeypatch.setenv("MI_FITNESS_API_KEY", "fixture-key")
        start()
    assert len(calls) == 3 and all(call["proxy_headers"] is False for call in calls)
