"""Tests for local security hardening (host allowlist, CORS, keyring secrets, CSV export)."""

import keyring
import pytest

from mi_fitness_mcp.api import _to_csv
from mi_fitness_mcp.security import (
    default_allowed_hosts,
    delete_api_key_secret,
    host_allowed,
    load_api_key_secret,
    store_api_key_secret,
)


def test_host_allowed_strips_ports():
    allowed = default_allowed_hosts()
    assert host_allowed("127.0.0.1:8321", allowed)
    assert host_allowed("localhost:9999", allowed)
    assert host_allowed("LOCALHOST", allowed)
    assert host_allowed("[::1]:8321", allowed)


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
