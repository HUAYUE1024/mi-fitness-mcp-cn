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
import errno
import hashlib
import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SERVICE_NAME = "mi-fitness-mcp"
WEB_CREDENTIALS = ContextVar("web_credentials", default=False)
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_XIAOMI_DOMAINS = ("xiaomi.com", "io.mi.com")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_UNKNOWN_SECRET = object()
_VAULT_AAD = b"mi-fitness-mcp:vault:v1"
_VAULT_LOCK = threading.Lock()
_DERIVED_KEY_CACHE: OrderedDict[tuple[bytes, bytes], bytes] = OrderedDict()
_VAULT_SNAPSHOT: tuple[Path, bytes, bytes, dict[str, str]] | None = None


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    labels = host.split(".")
    return all(_DNS_LABEL_RE.fullmatch(label) is not None for label in labels)


def xiaomi_https_url(value: str) -> str:
    """Validate cloud-supplied redirects strictly across RFC 3986 and WHATWG browser URL parsers."""
    from httpx import URL, InvalidURL

    if (
        not isinstance(value, str)
        or not value
        or any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch in ('"', "\\") for ch in value)
    ):
        raise ValueError("小米返回了无效的登录地址")
    if "://" not in value:
        raise ValueError("小米返回了无效的登录地址")
    authority = value.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in authority or "\\" in authority:
        raise ValueError("小米返回了非白名单的登录地址")
    try:
        url = URL(value)
    except (InvalidURL, TypeError) as exc:
        raise ValueError("小米返回了无效的登录地址") from exc
    host = (url.host or "").lower()
    if (
        url.scheme != "https"
        or url.userinfo
        or b"@" in url.netloc
        or b"\\" in url.netloc
        or url.port not in (None, 443)
        or not _is_valid_hostname(host)
        or not any(host == domain or host.endswith("." + domain) for domain in _XIAOMI_DOMAINS)
    ):
        raise ValueError("小米返回了非白名单的登录地址")
    return value


def default_allowed_hosts() -> set[str]:
    """Host allowlist. Defaults to loopback only; MI_FITNESS_ALLOWED_HOSTS overrides (comma-separated, * allows all)."""
    env = os.environ.get("MI_FITNESS_ALLOWED_HOSTS")
    if env:
        hosts = {h.strip().lower() for h in env.split(",") if h.strip()}
        if hosts:
            return hosts
    return set(LOOPBACK_HOSTS)


def _valid_port(port: str) -> bool:
    return 0 < len(port) <= 5 and port.isascii() and port.isdigit() and 1 <= int(port) <= 65535


def normalize_peer_ip(raw: str | None) -> str | None:
    """Canonicalize an IPv4/IPv6 peer IP (strips brackets, unwraps ::ffff: IPv4-mapped addresses)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def is_loopback_ip(raw: str | None) -> bool:
    """True when the socket peer is IPv4 or IPv6 loopback (including ::ffff:127.0.0.1)."""
    return normalize_peer_ip(raw) in ("127.0.0.1", "::1")


def host_allowed(host: str | None, allowed_hosts: set[str]) -> bool:
    """Verify the HTTP Host header against the allowlist (validates optional port and IPv6)."""
    if not host:
        return False
    h = host.strip().lower()
    if not h or any(c.isspace() for c in h):
        return False
    if "*" in allowed_hosts:
        return True
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return False
        rest = h[end + 1 :]
        if rest and not (rest.startswith(":") and _valid_port(rest[1:])):
            return False
        bracketed = h[: end + 1]
        bare = h[1:end]
        return h in allowed_hosts or bracketed in allowed_hosts or bare in allowed_hosts
    colon_count = h.count(":")
    if colon_count == 1:
        name, port = h.split(":", 1)
        if not name or not _valid_port(port):
            return False
        return h in allowed_hosts or name in allowed_hosts
    if colon_count >= 2:
        return h in allowed_hosts or f"[{h}]" in allowed_hosts
    return h in allowed_hosts


def public_origin_from_env() -> str:
    """One deployment-controlled HTTPS origin. Never derive this from a request header."""
    from ipaddress import IPv6Address

    raw = os.getenv("MI_FITNESS_PUBLIC_ORIGIN", "").strip()
    if not raw:
        return ""
    error = "MI_FITNESS_PUBLIC_ORIGIN 必须是单个 HTTPS 来源，例如 https://fitness.example.org:8443"
    match = re.fullmatch(r"https://([a-z0-9.-]+|\[[a-f0-9:]+\])(?::([0-9]+))?/?", raw.lower())
    if not raw.isascii() or not match:
        raise ValueError(error)
    host, port = match.groups()
    if host.startswith("["):
        try:
            host = f"[{IPv6Address(host[1:-1])}]"
        except ValueError:
            raise ValueError(error) from None
    elif not _is_valid_hostname(host):
        raise ValueError(error)
    if port and not _valid_port(port):
        raise ValueError(error)
    return f"https://{host}" + (f":{int(port)}" if port and int(port) != 443 else "")


def _normalize_cors_origin(raw: str) -> str | None:
    candidate = raw.strip()
    if not candidate:
        return None
    parts = urlsplit(candidate)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/"):
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{scheme}://{host}{suffix}"


def cors_origins_from_env() -> list[str]:
    """Only explicit canonical origins, never a wildcard or an opaque origin."""
    origins = os.environ.get("MI_FITNESS_CORS_ORIGINS", "").split(",")
    normalized: list[str] = []
    for item in origins:
        if (origin := _normalize_cors_origin(item)) and origin not in normalized:
            normalized.append(origin)
    return normalized


class ProxyConfigurationError(ValueError):
    """Safe to display: never include proxy addresses or HTTPX exception messages."""


def build_async_http_client(**kwargs: Any):
    """Never silently route cloud traffic outside a configured proxy."""
    import httpx

    try:
        return httpx.AsyncClient(**kwargs)
    except ImportError:
        raise ProxyConfigurationError('SOCKS 代理依赖缺失，请安装 httpx[socks] 后重试') from None
    except (httpx.InvalidURL, ValueError):
        raise ProxyConfigurationError("代理配置无效，请检查 HTTP(S)_PROXY、ALL_PROXY 和 NO_PROXY 的 IPv6 格式") from None


# ------------------------------------------------------- Encrypted local vault


def _vault_passphrase() -> bytes | None:
    key_file = os.environ.get("MI_FITNESS_SECRET_KEY_FILE", "").strip()
    if key_file:
        text = Path(key_file).read_text(encoding="utf-8").strip()
        # Fail closed when an explicit key file is empty instead of falling back to another env var.
        return text.encode("utf-8") if text else None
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


def clear_vault_cache() -> None:
    """Drop in-memory decrypted vault snapshot and derived KDF keys (used by read-only agents)."""
    global _VAULT_SNAPSHOT
    with _VAULT_LOCK:
        _VAULT_SNAPSHOT = None
        _DERIVED_KEY_CACHE.clear()


class FileLockBusyError(OSError):
    """A nonblocking lock request conflicted with an existing holder."""


@contextlib.contextmanager
def file_lock(
    lock_path: Path, *, wait: bool = True, timeout: float = 5.0, read_only_fallback: bool = False
) -> Iterator[None]:
    """Cross-process exclusive lock on a private, persistent lock file with bounded wait.

    When ``read_only_fallback=True``, read-only callers gracefully fall back to lock-free
    atomic reads if the containing volume is mounted read-only (EROFS/EACCES/EPERM).
    """
    with contextlib.ExitStack() as stack:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_file = stack.enter_context(
                open(lock_path, "a+b", opener=lambda path, flags: os.open(path, flags, 0o600))
            )
        except OSError as exc:
            if read_only_fallback and exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM):
                yield
                return
            raise
        with contextlib.suppress(OSError):
            os.chmod(lock_path, 0o600)
        deadline = time.monotonic() + max(0.0, timeout)
        fd = lock_file.fileno()
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK, None):
                        raise
                    if not wait or time.monotonic() >= deadline:
                        raise FileLockBusyError("File lock is held") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lock_file.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    if not wait or time.monotonic() >= deadline:
                        raise FileLockBusyError("File lock is held") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)


def _vault_file_lock(path: Path, *, read_only_fallback: bool = False) -> contextlib.AbstractContextManager[None]:
    return file_lock(path.with_name(path.name + ".lock"), read_only_fallback=read_only_fallback)


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Atomic replace with short retry on Windows transient reader/AV sharing locks."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    delays = (0.02, 0.04, 0.08, 0.16, 0.25)
    for i, delay in enumerate(delays):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == len(delays) - 1:
                raise
            time.sleep(delay)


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
    raw = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".secrets.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        _replace_with_retry(tmp_path, path)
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


def _unwrap_keyring_backends(root: Any) -> list[Any]:
    """Recursively unwrap ChainedKeyring (.backends) and wrapper (.keyring) backends."""
    found: list[Any] = []
    seen: set[int] = set()
    stack = [root]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        children: list[Any] = []
        raw_backends = getattr(current, "backends", None)
        if isinstance(raw_backends, (list, tuple)):
            children.extend(raw_backends)
        inner = getattr(current, "keyring", None)
        if inner is not None and inner is not current:
            children.append(inner)
        if children:
            stack.extend(reversed(children))
        else:
            found.append(current)
    return found


def _is_plaintext_backend(backend: Any) -> bool:
    cls = type(backend).__name__.lower()
    return "plaintext" in cls


def _is_interactive_third_party_module(mod: str) -> bool:
    return (
        mod == "keyrings.alt"
        or mod.startswith("keyrings.alt.")
        or mod == "keyrings.cryptfile"
        or mod.startswith("keyrings.cryptfile.")
    )


def _secret_service_locked_problem(backend: Any) -> str | None:
    """Check SecretService lock state without invoking unlock() or prompting a GUI dialog."""
    if type(backend).__module__ != "keyring.backends.SecretService" or type(backend).__name__ != "Keyring":
        return None
    try:
        import secretstorage

        bus = secretstorage.dbus_init()
        try:
            # get_default_collection() creates a missing collection and can prompt.
            if hasattr(backend, "preferred_collection"):
                collection = secretstorage.Collection(bus, backend.preferred_collection)
            else:
                collection = secretstorage.Collection(bus)
            if collection.is_locked():
                return (
                    "系统 Secret Service 凭据库已锁定，非交互会话无法弹窗解锁。"
                    "请解锁桌面钥匙串，或配置 MI_FITNESS_SECRET_KEY_FILE 后重启。"
                )
        finally:
            with contextlib.suppress(Exception):
                bus.close()
    except Exception:
        return (
            "系统 Secret Service 凭据库当前不可用。"
            "无桌面服务请配置 MI_FITNESS_SECRET_KEY_FILE 后重启，再检查扫码权限。"
        )
    return None


def _plaintext_keyring_problem(keyring_mod: Any) -> str | None:
    try:
        backends = _unwrap_keyring_backends(keyring_mod.get_keyring())
    except Exception:
        return None
    if any(_is_plaintext_backend(b) for b in backends):
        return (
            "检测到明文 keyring 后端（PlaintextKeyring），已拒绝以防凭据明文落盘。"
            "请配置 MI_FITNESS_SECRET_KEY_FILE 或使用系统安全凭据库。"
        )
    return None


def web_keyring_problem() -> str | None:
    """Detect known unusable Web/non-interactive backends without reading or writing a credential."""
    try:
        import keyring

        backends = _unwrap_keyring_backends(keyring.get_keyring())
    except Exception:
        backends = []
    if any(_is_plaintext_backend(b) for b in backends):
        return (
            "检测到明文 keyring 后端（PlaintextKeyring），已拒绝以防凭据明文落盘。"
            "请配置 MI_FITNESS_SECRET_KEY_FILE 或使用系统安全凭据库后重启。"
        )
    modules = {type(b).__module__ for b in backends}
    if any(_is_interactive_third_party_module(m) for m in modules):
        return "keyrings.alt / cryptfile 文件后端可能等待终端密码或使用明文。请配置 MI_FITNESS_SECRET_KEY_FILE 或非交互系统凭据库后重启。"
    if not modules or modules <= {"keyring.backends.fail", "keyring.backends.null"}:
        return "没有可用的系统 keyring。无桌面服务请配置 MI_FITNESS_SECRET_KEY_FILE 并重启，再检查扫码权限。"
    for b in backends:
        if locked_msg := _secret_service_locked_problem(b):
            return locked_msg
    return None


def _system_keyring():
    import keyring

    if plaintext_problem := _plaintext_keyring_problem(keyring):
        raise RuntimeError(plaintext_problem)
    if WEB_CREDENTIALS.get() and (problem := web_keyring_problem()):
        raise RuntimeError(problem)
    return keyring


def store_secrets(items: dict[str, str]) -> bool:
    """Atomically store multiple secrets in the encrypted vault, or roll back on keyring failure."""
    if not items:
        return True
    if secret_vault_configured():
        try:
            passphrase = _vault_passphrase()
            if not passphrase:
                return False
            with _VAULT_LOCK, _vault_file_lock(_vault_path()):
                data = _read_vault(passphrase)
                data.update(items)
                _write_vault(passphrase, data)
            return True
        except Exception:
            return False
    try:
        keyring = _system_keyring()

        previous: dict[str, Any] = {}
        written: list[str] = []
        try:
            for account, secret in items.items():
                try:
                    previous[account] = keyring.get_password(SERVICE_NAME, account)
                except Exception:
                    previous[account] = _UNKNOWN_SECRET
                keyring.set_password(SERVICE_NAME, account, secret)
                written.append(account)
            return True
        except Exception:
            for account in reversed(written):
                old = previous.get(account, _UNKNOWN_SECRET)
                if old is _UNKNOWN_SECRET:
                    continue
                with contextlib.suppress(Exception):
                    if old is None:
                        keyring.delete_password(SERVICE_NAME, account)
                    else:
                        keyring.set_password(SERVICE_NAME, account, old)
            return False
    except Exception:
        return False


def store_secret(account: str, secret: str) -> bool:
    """Store a secret in the encrypted local vault (when configured) or the OS keyring."""
    return store_secrets({account: secret})


def load_secrets(accounts: Iterable[str], *, strict: bool = False) -> dict[str, str | None]:
    """Load multiple secrets in one vault lock/read when using the encrypted local vault."""
    targets = list(accounts)
    if not targets:
        return {}
    if secret_vault_configured():
        try:
            passphrase = _vault_passphrase()
            if not passphrase:
                if strict:
                    raise ValueError("Secret vault passphrase is empty")
                return dict.fromkeys(targets)
            with _VAULT_LOCK, _vault_file_lock(_vault_path(), read_only_fallback=True):
                data = _read_vault(passphrase)
                return {account: data.get(account) for account in targets}
        except Exception as exc:
            if strict:
                raise
            logger.warning("Failed to read encrypted secret vault (%s)", type(exc).__name__)
            return dict.fromkeys(targets)
    try:
        keyring = _system_keyring()

        return {account: keyring.get_password(SERVICE_NAME, account) for account in targets}
    except Exception:
        if strict:
            raise
        return dict.fromkeys(targets)


def load_secret(account: str, *, strict: bool = False) -> str | None:
    """Load a secret from the encrypted local vault (when configured) or the OS keyring."""
    return load_secrets((account,), strict=strict)[account]


def delete_secrets(accounts: Iterable[str]) -> None:
    """Delete one or more secrets from the active secret store."""
    targets = list(accounts)
    if not targets:
        return
    if secret_vault_configured():
        try:
            passphrase = _vault_passphrase()
            if not passphrase:
                return
            with _VAULT_LOCK, _vault_file_lock(_vault_path()):
                data = _read_vault(passphrase)
                changed = False
                for account in targets:
                    if account in data:
                        del data[account]
                        changed = True
                if changed:
                    _write_vault(passphrase, data)
        except Exception as exc:
            logger.warning("Failed to delete secret(s) from vault (%s)", type(exc).__name__)
        return
    try:
        keyring = _system_keyring()

        for account in targets:
            try:
                keyring.delete_password(SERVICE_NAME, account)
            except Exception as exc:
                if type(exc).__name__ != "PasswordDeleteError":
                    logger.warning("Failed to delete secret from keyring (%s)", type(exc).__name__)
    except Exception as exc:
        logger.warning("Keyring unavailable during secret deletion (%s)", type(exc).__name__)


def delete_secret(account: str) -> None:
    """Delete a secret from the active secret store (encrypted vault or OS keyring)."""
    delete_secrets((account,))


def api_key_id(raw: str) -> str:
    """One-way lookup for random bearer keys. Never trust a header as a stored ID."""
    digest = hashlib.sha256(raw.encode()).hexdigest()
    prefix = raw[:16] if len(raw) >= 40 else "mif_sk_" + digest[:9]
    return f"{prefix}:sha256:{digest}"


def _account_for(api_key: str) -> str:
    # Match the historical vault address without keeping the bearer in SQLite.
    digest = api_key.partition(":sha256:")[2] or hashlib.sha256(api_key.encode()).hexdigest()
    return f"apikey_{digest[:16]}"


def store_api_key_secret(api_key: str, pass_token: str) -> bool:
    """Store the passToken associated with an API key in keyring or encrypted vault."""
    return store_secret(_account_for(api_key), pass_token)


def load_api_key_secret(api_key: str) -> str | None:
    return load_secret(_account_for(api_key))


def delete_api_key_secret(api_key: str) -> None:
    delete_secret(_account_for(api_key))


def delete_api_key_secrets(api_keys: Iterable[str]) -> None:
    """Batch-delete multiple API key secrets in a single vault lock/write."""
    delete_secrets(_account_for(k) for k in api_keys)
