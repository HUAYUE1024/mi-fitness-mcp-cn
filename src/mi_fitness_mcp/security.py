"""Local security hardening: Host allowlist, CORS, Xiaomi URL validation, and encrypted secret storage.

Design goals (see docs/PRIVACY.md):
- Block cross-origin browser pages from reading local health data (loopback CORS default).
- Block DNS rebinding attacks against loopback servers (Host header allowlist).
- Never persist passToken secrets in plaintext SQLite or plaintext fallback files:
  use the OS keyring (DPAPI / Keychain / Secret Service) on desktops, or an
  AES-256-GCM encrypted local vault (MI_FITNESS_SECRET_KEY / MI_FITNESS_SECRET_KEY_FILE)
  on headless Linux servers and Docker containers.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SERVICE_NAME = "mi-fitness-mcp"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_XIAOMI_DOMAINS = ("xiaomi.com", "io.mi.com")
_VAULT_AAD = b"mi-fitness-mcp:vault:v1"
_VAULT_LOCK = threading.Lock()
_DERIVED_KEY_CACHE: OrderedDict[tuple[bytes, bytes], bytes] = OrderedDict()
_VAULT_SNAPSHOT: tuple[Path, bytes, bytes, dict[str, str]] | None = None


def xiaomi_https_url(value: str) -> str:
    """Validate cloud-supplied redirects with the same URL parser as the HTTP client."""
    from httpx import URL, InvalidURL

    try:
        url = URL(value)
    except (InvalidURL, TypeError) as exc:
        raise ValueError("小米返回了无效的登录地址") from exc
    host = (url.host or "").lower()
    if (
        url.scheme != "https"
        or url.userinfo
        or not any(host == domain or host.endswith("." + domain) for domain in _XIAOMI_DOMAINS)
    ):
        raise ValueError("小米返回了非白名单的登录地址")
    return value


def default_allowed_hosts() -> set[str]:
    """Host allowlist. Defaults to loopback only; MI_FITNESS_ALLOWED_HOSTS overrides (comma-separated, * allows all)."""
    env = os.environ.get("MI_FITNESS_ALLOWED_HOSTS")
    if env:
        return {h.strip().lower() for h in env.split(",") if h.strip()}
    return set(LOOPBACK_HOSTS)


def host_allowed(host: str | None, allowed_hosts: set[str]) -> bool:
    """Verify the HTTP Host header against the allowlist (strips port, supports bracketed IPv6)."""
    if "*" in allowed_hosts:
        return True
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        if end != -1:
            h = h[: end + 1]
    elif ":" in h:
        h = h.rsplit(":", 1)[0]
    return h in allowed_hosts


def cors_origins_from_env(default_regex: str) -> dict:
    """CORS config: exact origins from MI_FITNESS_CORS_ORIGINS, or loopback regex default."""
    env = os.environ.get("MI_FITNESS_CORS_ORIGINS")
    if env:
        origins = [o.strip() for o in env.split(",") if o.strip()]
        if origins:
            return {"allow_origins": origins}
    return {"allow_origin_regex": default_regex}


def build_async_http_client(**kwargs: Any):
    """Build an httpx.AsyncClient, falling back to trust_env=False on malformed proxy/NO_PROXY env."""
    import httpx

    try:
        return httpx.AsyncClient(**kwargs)
    except (httpx.InvalidURL, ValueError) as exc:
        if kwargs.get("trust_env") is False:
            raise
        logger.warning(
            "Ignoring malformed proxy/NO_PROXY environment setting (%s); falling back to direct connection",
            exc,
        )
        return httpx.AsyncClient(**kwargs, trust_env=False)


# ------------------------------------------------------- Encrypted local vault


def _vault_passphrase() -> bytes | None:
    key_file = os.environ.get("MI_FITNESS_SECRET_KEY_FILE", "").strip()
    if key_file:
        text = Path(key_file).read_text(encoding="utf-8").strip()
        if text:
            return text.encode("utf-8")
    raw = os.environ.get("MI_FITNESS_SECRET_KEY", "").strip()
    return raw.encode("utf-8") if raw else None


def secret_vault_configured() -> bool:
    """True when an explicit encrypted-vault master key is configured for headless Linux / Docker."""
    return bool(
        os.environ.get("MI_FITNESS_SECRET_KEY_FILE", "").strip()
        or os.environ.get("MI_FITNESS_SECRET_KEY", "").strip()
    )


def _vault_path() -> Path:
    override = os.environ.get("MI_FITNESS_SECRET_VAULT", "").strip()
    if override:
        return Path(override)
    from mi_fitness_mcp.config import get_config_dir

    return get_config_dir() / "secrets.enc"


def _derive_vault_key(passphrase: bytes, salt: bytes) -> bytes:
    cache_key = (hashlib.sha256(passphrase).digest(), salt)
    cached = _DERIVED_KEY_CACHE.get(cache_key)
    if cached is not None:
        _DERIVED_KEY_CACHE.move_to_end(cache_key)
        return cached
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
    derived = kdf.derive(passphrase)
    _DERIVED_KEY_CACHE[cache_key] = derived
    if len(_DERIVED_KEY_CACHE) > 8:
        _DERIVED_KEY_CACHE.popitem(last=False)
    return derived


def _read_vault(passphrase: bytes) -> dict[str, str]:
    global _VAULT_SNAPSHOT
    path = _vault_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        _VAULT_SNAPSHOT = None
        return {}
    pw_digest = hashlib.sha256(passphrase).digest()
    snap = _VAULT_SNAPSHOT
    if snap is not None and snap[0] == path and snap[1] == raw and snap[2] == pw_digest:
        return dict(snap[3])
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    envelope = json.loads(raw.decode("utf-8"))
    if envelope.get("v") != 1 or envelope.get("kdf") != "scrypt":
        raise ValueError("Unsupported encrypted secret vault format")
    salt = base64.b64decode(envelope["salt"])
    nonce = base64.b64decode(envelope["nonce"])
    ciphertext = base64.b64decode(envelope["ct"])
    key = _derive_vault_key(passphrase, salt)
    plaintext = AESGCM(key).decrypt(nonce, ciphertext, _VAULT_AAD)
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Corrupted secret vault payload")
    result = {str(k): str(v) for k, v in data.items()}
    _VAULT_SNAPSHOT = (path, raw, pw_digest, result)
    return dict(result)


def _write_vault(passphrase: bytes, secrets_map: dict[str, str]) -> None:
    global _VAULT_SNAPSHOT
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    path = _vault_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_vault_key(passphrase, salt)
    payload = json.dumps(secrets_map, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, payload, _VAULT_AAD)
    envelope = {
        "v": 1,
        "kdf": "scrypt",
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".secrets.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    raw = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        _VAULT_SNAPSHOT = (
            path,
            raw,
            hashlib.sha256(passphrase).digest(),
            dict(secrets_map),
        )
    except BaseException:
        _VAULT_SNAPSHOT = None
        tmp_path.unlink(missing_ok=True)
        raise


def store_secret(account: str, secret: str) -> bool:
    """Store a secret in the encrypted local vault (when configured) or the OS keyring."""
    if secret_vault_configured():
        try:
            passphrase = _vault_passphrase()
            if not passphrase:
                return False
            with _VAULT_LOCK:
                data = _read_vault(passphrase)
                data[account] = secret
                _write_vault(passphrase, data)
            return True
        except Exception:
            return False
    try:
        import keyring

        keyring.set_password(SERVICE_NAME, account, secret)
        return True
    except Exception:
        return False


def load_secret(account: str) -> str | None:
    """Load a secret from the encrypted local vault (when configured) or the OS keyring."""
    if secret_vault_configured():
        try:
            passphrase = _vault_passphrase()
            if not passphrase:
                return None
            with _VAULT_LOCK:
                return _read_vault(passphrase).get(account)
        except Exception:
            return None
    try:
        import keyring

        return keyring.get_password(SERVICE_NAME, account)
    except Exception:
        return None


def delete_secret(account: str) -> None:
    """Delete a secret from the active secret store (encrypted vault or OS keyring)."""
    if secret_vault_configured():
        with contextlib.suppress(Exception):
            passphrase = _vault_passphrase()
            if not passphrase:
                return
            with _VAULT_LOCK:
                data = _read_vault(passphrase)
                if account in data:
                    del data[account]
                    _write_vault(passphrase, data)
        return
    try:
        import keyring

        keyring.delete_password(SERVICE_NAME, account)
    except Exception:
        pass


def _account_for(api_key: str) -> str:
    digest = hashlib.sha256(api_key.encode()).hexdigest()[:16]
    return f"apikey_{digest}"


def store_api_key_secret(api_key: str, pass_token: str) -> bool:
    """Store the passToken associated with an API key in keyring or encrypted vault."""
    return store_secret(_account_for(api_key), pass_token)


def load_api_key_secret(api_key: str) -> str | None:
    return load_secret(_account_for(api_key))


def delete_api_key_secret(api_key: str) -> None:
    delete_secret(_account_for(api_key))
