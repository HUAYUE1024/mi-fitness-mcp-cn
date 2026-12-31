import asyncio
import base64
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import random
import struct
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import cache
from typing import Any
from urllib.parse import urlencode

import httpx

from mi_fitness_mcp.adapters.base import DataAdapter, IncompletePageError
from mi_fitness_mcp.cache import (
    TTLCache,
    cache_enabled,
    health_check_cache_ttl,
    make_cache_key,
    ttl_for_date_range,
)
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.security import (
    ProxyConfigurationError,
    build_async_http_client,
    xiaomi_https_url,
)

from .cloud_activity import ActivityRecords
from .cloud_measurements import MeasurementRecords
from .cloud_records import (
    _READONLY_FETCH_CTX,
    RecordDecoding,
    active_sync_diagnostics,
    raw_page_weight,
)
from .cloud_samples import SampleRecords
from .cloud_sleep import SleepRecords


def _raw_page_weight(value: Any) -> int:
    return raw_page_weight(value, _RAW_PAGE_CACHE_BYTES)


LOGIN_PREFIX = b"&&&START&&&"
XIAOMI_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
KNOWN_REGIONS = ["ru", "cn", "de", "i2", "sg", "us"]
AUTH_ERROR_MARKERS = (
    "authentication failed",
    "invalid credential",
    "invalid pass token",
    "invalid passtoken",
    "login required",
    "not logged in",
    "session expired",
    "unauthorized",
)
RATE_LIMIT_MARKERS = (
    "too many requests",
    "rate limit",
    "frequently",
    "system busy",
    "try again later",
    "service busy",
)
DEFAULT_MAX_CONCURRENCY = 3
MAX_RETRY_BACKOFF_SECONDS = 30.0
MAX_RETRY_AFTER_SECONDS = 300.0
# sync_recent discards the credential-bearing adapter after every attempt.
_MAX_PERSISTED_RETRY_AFTER_SECONDS = 30 * 86400.0
_LONG_COOLDOWNS = TTLCache("long_cooldown", max_entries=128, ignore_env_disable=True)
RC4_OFFLOAD_THRESHOLD = 32 * 1024
_RC4_DROP = bytes(1024)
_RAW_PAGE_CACHE_BYTES = 16 * 1024 * 1024
_FORCE_REFRESH_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mi_fitness_force_refresh", default=False
)
logger = logging.getLogger(__name__)


class MiFitnessAuthenticationError(RuntimeError):
    """The Xiaomi cloud session is no longer authenticated."""


class MiFitnessRateLimitError(RuntimeError):
    """The Xiaomi cloud API throttled the request."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _env_concurrency() -> int:
    raw = os.environ.get("MI_FITNESS_SYNC_CONCURRENCY")
    if not raw:
        return DEFAULT_MAX_CONCURRENCY
    try:
        return max(1, min(8, int(raw.strip())))
    except ValueError:
        return DEFAULT_MAX_CONCURRENCY


def _is_authentication_error(code: Any, message: str) -> bool:
    normalized = message.casefold()
    return code in {401, 403, -6, -10001} or any(
        marker in normalized for marker in AUTH_ERROR_MARKERS
    )


def _is_rate_limit_error(code: Any, message: str) -> bool:
    normalized = message.casefold()
    return code in {429, -20001} or any(marker in normalized for marker in RATE_LIMIT_MARKERS)


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    try:
        seconds = float(raw)
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return delta if delta >= 0 else None
    except Exception:
        return None


def _connection_error(exc: Exception) -> str:
    # Shared by doctor, REST and MCP: never include arbitrary exception text or URLs.
    if isinstance(exc, ProxyConfigurationError):
        return str(exc)  # Fixed local guidance from build_async_http_client.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, KeyError):
        return "小米未返回完整会话，请检查登录是否过期"
    return type(exc).__name__


def _read_login_payload(text: str) -> dict:
    payload = text.encode()
    if not payload.startswith(LOGIN_PREFIX):
        raise RuntimeError("unexpected Xiaomi login response")
    return json.loads(payload[len(LOGIN_PREFIX) :].decode())


def _rc4_crypt_python(key: bytes, payload: bytes) -> bytes:
    s = list(range(256))
    j = 0
    key_len = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % key_len]) & 255
        s[i], s[j] = s[j], s[i]

    i = 0
    j = 0
    for _ in range(len(_RC4_DROP)):
        i = (i + 1) & 255
        j = (j + s[i]) & 255
        si, sj = s[i], s[j]
        s[i], s[j] = sj, si

    output = bytearray(len(payload))
    for idx, value in enumerate(payload):
        i = (i + 1) & 255
        j = (j + s[i]) & 255
        si, sj = s[i], s[j]
        s[i], s[j] = sj, si
        output[idx] = value ^ s[(si + sj) & 255]
    return bytes(output)


@cache
def _native_arc4() -> Callable[[bytes, bytes], bytes] | None:
    """Probe the already-installed provider only when the cloud protocol needs ARC4."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher

        try:
            from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4
        except ImportError:
            from cryptography.hazmat.primitives.ciphers.algorithms import ARC4

        def crypt(key: bytes, payload: bytes) -> bytes:
            encryptor = Cipher(ARC4(key), mode=None).encryptor()
            encryptor.update(_RC4_DROP)
            return encryptor.update(payload) + encryptor.finalize()

        # RFC 6229 section 2, 256-bit Key 1, keystream offset 1024.
        key = bytes(range(1, 33))
        expected = bytes.fromhex("7fec5bfd9f9b89ce6548309092d7e958")
        if crypt(key, bytes(16)) == _rc4_crypt_python(key, bytes(16)) == expected:
            return crypt
    except Exception:
        pass  # The optional package or its legacy provider may be unavailable.
    return None


def _rc4_crypt(key: bytes, payload: bytes) -> bytes:
    native = _native_arc4()
    if native is not None:
        with contextlib.suppress(Exception):
            return native(key, payload)
    return _rc4_crypt_python(key, payload)


async def _rc4_crypt_async(key: bytes, payload: bytes) -> bytes:
    if (
        len(payload) >= RC4_OFFLOAD_THRESHOLD
        or not _native_arc4.cache_info().currsize
        or _native_arc4() is None
    ):
        return await asyncio.to_thread(_rc4_crypt, key, payload)
    return _rc4_crypt(key, payload)


_DEFAULT_RC4_CRYPT_ASYNC = _rc4_crypt_async


def _decrypt_and_parse_json(key: bytes, encoded_text: str) -> dict:
    plaintext = _rc4_crypt(key, base64.b64decode(encoded_text))
    return json.loads(plaintext)


async def _decrypt_and_parse_json_async(key: bytes, encoded_text: str) -> dict:
    if _rc4_crypt_async is not _DEFAULT_RC4_CRYPT_ASYNC:
        plaintext = await _rc4_crypt_async(key, base64.b64decode(encoded_text))
        return json.loads(plaintext)
    if (
        len(encoded_text) >= RC4_OFFLOAD_THRESHOLD
        or not _native_arc4.cache_info().currsize
        or _native_arc4() is None
    ):
        return await asyncio.to_thread(_decrypt_and_parse_json, key, encoded_text)
    return _decrypt_and_parse_json(key, encoded_text)


def _gen_nonce() -> bytes:
    raw = bytearray(os.urandom(8))
    raw.extend(struct.pack(">I", int(time.time() // 60)))
    return bytes(raw)


def _gen_signed_nonce(ssecurity: bytes, nonce: bytes) -> bytes:
    return hashlib.sha256(ssecurity + nonce).digest()


def _gen_signature(method: str, path: str, values: dict[str, str], signed_nonce: bytes) -> str:
    base = method + "&" + path + "&data=" + values["data"]
    if "rc4_hash__" in values:
        base += "&rc4_hash__=" + values["rc4_hash__"]
    base += "&" + base64.b64encode(signed_nonce).decode()
    return base64.b64encode(hashlib.sha1(base.encode()).digest()).decode()


class MiFitnessCloudAdapter(
    ActivityRecords, SleepRecords, SampleRecords, MeasurementRecords, RecordDecoding, DataAdapter,
):
    def __init__(
        self,
        user_id: str | None = None,
        pass_token: str | None = None,
        region: str = "ru",
        *,
        max_concurrency: int | None = None,
        on_token_rotated: Callable[[str, str], None] | None = None,
    ):
        self.user_id = user_id
        self.pass_token = pass_token
        self.region = region.strip().lower() if isinstance(region, str) else region
        self._on_token_rotated = on_token_rotated
        self._persisted_token: str | None = pass_token
        self.last_token_persist_error: str | None = None
        self._cookies = ""
        self._ssecurity = b""
        self._client: httpx.AsyncClient | None = None
        self._connected = False
        self._closed = False
        self._available_types: list[str] = []
        self._connect_lock = asyncio.Lock()
        self._reauth_lock = asyncio.Lock()
        self._auth_epoch = 0
        now_mono = time.monotonic()
        raw_until = _LONG_COOLDOWNS.get(user_id or "")[1] or 0.0
        self._retry_after_until = raw_until
        self._cooldown_until = min(raw_until, now_mono + MAX_RETRY_AFTER_SECONDS) if raw_until > now_mono else 0.0
        self.last_retry_after: float | None = None
        self.retry_after_truncated: bool = False
        self._max_concurrency = max_concurrency or _env_concurrency()
        self._request_sem: tuple[int, asyncio.Semaphore] | None = None
        self._cloud_cache = TTLCache("cloud", budget=(_RAW_PAGE_CACHE_BYTES, _raw_page_weight))
        self._last_health_ok_monotonic: float | None = None
        self.last_error: str | None = None
        self.last_health_check_at: datetime | None = None
        self.max_pages = 200
        self.request_retries = 3
        self.http_timeout = 20.0

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        if self._request_sem is None or self._request_sem[0] != loop_id:
            self._request_sem = (loop_id, asyncio.Semaphore(max(1, self._max_concurrency)))
        return self._request_sem[1]

    @contextlib.contextmanager
    def bypass_cache(self, enabled: bool = True) -> Iterator[None]:
        token = _FORCE_REFRESH_CTX.set(enabled)
        try:
            yield
        finally:
            _FORCE_REFRESH_CTX.reset(token)

    def clear_cache(self) -> None:
        self._cloud_cache.clear()
        self._last_health_ok_monotonic = None

    def cache_stats(self) -> dict[str, Any]:
        return self._cloud_cache.stats()

    def _build_client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(
            connect=min(5.0, self.http_timeout),
            read=self.http_timeout,
            write=min(10.0, self.http_timeout),
            pool=min(5.0, self.http_timeout),
        )
        limits = httpx.Limits(
            max_keepalive_connections=10,
            max_connections=16,
            keepalive_expiry=60.0,
        )
        return build_async_http_client(
            timeout=timeout,
            limits=limits,
            follow_redirects=False,
            # 浏览器 UA 与 Cookie 登录来源一致，避免暴露 python-httpx 指纹
            headers={"User-Agent": XIAOMI_USER_AGENT},
        )

    async def connect(self, *, force: bool = False) -> bool:
        if not force and self.is_connected():
            return True
        async with self._connect_lock:
            if self._closed:
                return False
            if not force and self.is_connected():
                return True
            if not self.user_id or not self.pass_token:
                self.last_error = "Missing Mi Fitness credentials"
                self._connected = False
                return False
            try:
                if self._client is None:
                    self._client = self._build_client()
                async with self._reauth_lock:
                    if not force and self.is_connected():
                        return True
                    await self._wait_for_cooldown()
                    await self._login_with_token(self.user_id, self.pass_token)
                    self._auth_epoch += 1
                # Trust an explicitly configured region. Expensive cross-region discovery
                # made MCP startup exceed host initialization timeouts.
                if not self.region:
                    self.region = await self._discover_region("cn")
                self._available_types = await self._discover_data_types()
                self._connected = not self._closed
                self.last_error = None
                return self._connected
            except Exception as exc:
                self.last_error = _connection_error(exc)
                logger.warning("Mi Fitness connection failed (%s)", type(exc).__name__)
                self._connected = False
                self._last_health_ok_monotonic = None
                await self._close_client()
                return False

    async def health_check(self, *, force: bool = False) -> bool:
        if not self.is_connected():
            self.last_health_check_at = datetime.now(UTC)
            ok = await self.connect(force=force)
            if ok:
                self._last_health_ok_monotonic = time.monotonic()
            return ok

        ttl = health_check_cache_ttl()
        if (
            not force
            and cache_enabled()
            and self._last_health_ok_monotonic is not None
            and (time.monotonic() - self._last_health_ok_monotonic) < ttl
        ):
            self._cloud_cache.hits += 1
            return True

        hc_key = make_cache_key("cloud", self.user_id or "unknown", self._auth_epoch, "health_check")

        async def _probe() -> bool:
            self.last_health_check_at = datetime.now(UTC)
            # A one-day query is small and verifies authentication and the data API.
            today = datetime.now(self._request_timezone()).date().isoformat()
            with self.bypass_cache(force):
                await self._fetch_key("steps", today, today)
            self.last_error = None
            self._last_health_ok_monotonic = time.monotonic()
            return True

        try:
            return await self._cloud_cache.get_or_set_async(
                hc_key, _probe, ttl, force_refresh=force
            )
        except Exception as exc:
            self.last_error = _connection_error(exc)
            self._last_health_ok_monotonic = None
            # Request handling already marks explicit HTTP authentication failures
            # disconnected. Keep a valid session on transient network/API failures.
            return False

    def is_connected(self) -> bool:
        return self._connected and self._client is not None

    async def wait_for_connection(self) -> bool:
        """Join any refresh already in progress without starting a new login."""
        async with self._reauth_lock:
            return self.is_connected()

    def set_token_rotation_handler(self, callback: Callable[..., Any] | None) -> None:
        self._on_token_rotated = callback

    async def _notify_token_rotated(self, user_id: str, old_token: str, new_token: str) -> None:
        callback = self._on_token_rotated
        if callback is None:
            return
        try:
            import inspect

            def _invoke() -> Any:
                try:
                    sig = inspect.signature(callback)
                except (TypeError, ValueError):
                    res = callback(user_id, new_token)
                else:
                    params = sig.parameters
                    if "expected_old_token" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    ):
                        res = callback(user_id, new_token, expected_old_token=old_token)
                    else:
                        res = callback(user_id, new_token)
                if res is False:
                    self.last_token_persist_error = "TokenPersistenceFailed"
                else:
                    # Update CAS cursor inside the worker thread so timeout/cancellation of the
                    # awaiting coroutine never leaves _persisted_token behind the committed vault.
                    self._persisted_token = new_token
                    self.last_token_persist_error = None
                return res

            await asyncio.shield(asyncio.to_thread(_invoke))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_token_persist_error = type(exc).__name__
            logger.warning("Failed to persist rotated passToken (%s)", type(exc).__name__)

    def get_user_id(self) -> str | None:
        return self.user_id

    def get_available_data_types(self) -> list[str]:
        return self._available_types.copy()

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _login_with_token(self, user_id: str, pass_token: str) -> None:
        client = self._client
        if not client:
            raise RuntimeError("client not initialized")
        if self.user_id is not None and self.user_id != user_id:
            raise RuntimeError("Xiaomi login identity mismatch")

        last_exc: Exception | None = None
        for attempt in range(2):
            # httpx extracts Set-Cookie before returning the response. Stage it in a
            # fresh jar and restore the prior session if either login step fails.
            previous = getattr(client, "cookies", None)
            if isinstance(previous, httpx.Cookies):
                client.cookies = httpx.Cookies()
            try:
                response = await client.get(
                    "https://account.xiaomi.com/pass/serviceLogin?_json=true&sid=miothealth",
                    headers={"Cookie": f"userId={user_id}; passToken={pass_token}"},
                )
                self._capture_http_cooldown(response)
                response.raise_for_status()
                payload = _read_login_payload(response.text)
                uid = payload.get("userId")
                if type(uid) not in (str, int) or str(uid) != user_id:
                    raise RuntimeError("Xiaomi login identity mismatch")
                new_token = payload["passToken"]
                raw_security = payload["ssecurity"]
                if (
                    not isinstance(new_token, str)
                    or not new_token.strip()
                    or not isinstance(raw_security, str)
                    or not raw_security.strip()
                ):
                    raise KeyError("passToken/ssecurity")
                new_security = base64.b64decode(raw_security)
                if not new_security:
                    raise KeyError("ssecurity")
                redirect = await client.get(xiaomi_https_url(payload["location"]))
                self._capture_http_cooldown(redirect)
                redirect.raise_for_status()
                cookie_parts = [
                    value.split(";", 1)[0]
                    for value in redirect.headers.get_list("set-cookie")
                    if value.split(";", 1)[0].strip()
                ]
                if not cookie_parts:
                    raise RuntimeError("Xiaomi login returned incomplete session credentials")
                previous = None
                old_token = self._persisted_token if self._persisted_token is not None else pass_token
                self.pass_token, self._ssecurity, self._cookies = new_token, new_security, "; ".join(cookie_parts)
                if new_token != self._persisted_token or self.last_token_persist_error:
                    await self._notify_token_rotated(user_id, old_token, new_token)
                return
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.5 + random.random() * 0.2)
                    continue
                raise
            finally:
                if isinstance(previous, httpx.Cookies):
                    client.cookies = previous
        if last_exc:
            raise last_exc

    async def _refresh_auth(self, observed_epoch: int) -> bool:
        """Coalesce concurrent 401/403 re-auth attempts under a single lock."""
        async with self._reauth_lock:
            if self._closed:
                return False
            if self._auth_epoch != observed_epoch:
                return self.is_connected()
            was_connected = self._connected
            self._connected = False
            self._last_health_ok_monotonic = None
            if not self.user_id or not self.pass_token:
                self._auth_epoch += 1
                return False
            try:
                await self._wait_for_cooldown()
                await self._login_with_token(self.user_id, self.pass_token)
            except asyncio.CancelledError:
                if self._client is not None and not self._closed:
                    self._connected = was_connected
                raise
            except Exception as exc:
                self.last_error = f"Authentication refresh failed: {_connection_error(exc)}"
            else:
                self._connected = not self._closed
                self._last_health_ok_monotonic = time.monotonic()
                self.last_error = None
            # Publish completed successes/failures, but not cancellations: a
            # surviving request from this epoch can finish a cancelled refresh.
            self._auth_epoch += 1
            return self.is_connected()

    async def _wait_for_cooldown(self) -> None:
        while (remaining := self.cooldown_remaining_seconds()) > 0:
            if remaining > MAX_RETRY_AFTER_SECONDS:
                try:
                    resume = (datetime.now(UTC) + timedelta(seconds=remaining)).isoformat(timespec="seconds")
                except OverflowError:
                    resume = "beyond representable UTC dates"
                raise MiFitnessRateLimitError(
                    f"Retry-After exceeds {int(MAX_RETRY_AFTER_SECONDS)}s; retry no earlier than {resume}",
                    retry_after=remaining,
                )
            await asyncio.sleep(remaining)

    def _capture_http_cooldown(self, response: httpx.Response) -> None:
        if response.status_code == 429 or (
            response.status_code == 503 and "Retry-After" in response.headers
        ):
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            if retry_after is not None and math.isfinite(retry_after) and retry_after >= 0:
                self._record_cooldown(retry_after)
                if retry_after > MAX_RETRY_AFTER_SECONDS:
                    self._persist_long_cooldown()

    def _persist_long_cooldown(self) -> None:
        if not self.user_id:
            return
        now = time.monotonic()
        existing_until = _LONG_COOLDOWNS.get(self.user_id)[1] or 0.0
        merged_until = max(existing_until, self._retry_after_until)
        remaining = merged_until - now
        if remaining > 0:
            ttl = min(remaining, _MAX_PERSISTED_RETRY_AFTER_SECONDS)
            _LONG_COOLDOWNS.set(self.user_id, merged_until, ttl)

    def _record_cooldown(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            return
        now = time.monotonic()
        expired = now >= self._retry_after_until
        if expired or self.last_retry_after is None or seconds >= self.last_retry_after:
            self.last_retry_after = seconds
        persisted = min(seconds, _MAX_PERSISTED_RETRY_AFTER_SECONDS)
        if expired:
            self.retry_after_truncated = seconds > _MAX_PERSISTED_RETRY_AFTER_SECONDS
        elif seconds > _MAX_PERSISTED_RETRY_AFTER_SECONDS:
            self.retry_after_truncated = True
        self._retry_after_until = max(self._retry_after_until, now + persisted)
        self._cooldown_until = max(self._cooldown_until, now + min(seconds, MAX_RETRY_AFTER_SECONDS))

    def cooldown_remaining_seconds(self) -> float:
        long_until = _LONG_COOLDOWNS.get(self.user_id or "")[1] or 0.0
        until = max(self._cooldown_until, self._retry_after_until, long_until)
        remaining = max(0.0, until - time.monotonic())
        if remaining <= 0.0 and (self.last_retry_after is not None or self.retry_after_truncated):
            self.last_retry_after = None
            self.retry_after_truncated = False
        return remaining

    async def _wait_for_request_session(self, epoch: int) -> bool:
        """Wait for cooldown and pending refresh before signing a new request."""
        while True:
            if self._reauth_lock.locked() and not await self.wait_for_connection():
                return False
            await self._wait_for_cooldown()
            if not self._reauth_lock.locked():
                return self._auth_epoch == epoch or self.is_connected()

    async def _request(self, base_url: str, api_path: str, payload: dict) -> dict:
        if not self._client:
            raise RuntimeError("client not initialized")

        last_error: Exception | None = None
        sem = self._get_semaphore()
        for attempt in range(self.request_retries):
            epoch = self._auth_epoch
            observed_epoch = epoch
            await self._wait_for_cooldown()
            try:
                async with sem:
                    if not await self._wait_for_request_session(epoch):
                        last_error = MiFitnessAuthenticationError(self.last_error or "Session refresh failed")
                        break
                    observed_epoch = self._auth_epoch
                    client = self._client
                    if client is None:
                        raise RuntimeError("client not initialized")
                    cookies = self._cookies
                    form = {"data": json.dumps(payload, separators=(",", ":"))}
                    nonce = _gen_nonce()
                    signed_nonce = _gen_signed_nonce(self._ssecurity, nonce)
                    form["rc4_hash__"] = _gen_signature("POST", api_path, form, signed_nonce)

                    encrypted: dict[str, str] = {}
                    for key, value in form.items():
                        raw_bytes = value.encode()
                        cipher = await _rc4_crypt_async(signed_nonce, raw_bytes)
                        encrypted[key] = base64.b64encode(cipher).decode()

                    encrypted["signature"] = _gen_signature(
                        "POST", api_path, encrypted, signed_nonce
                    )
                    encrypted["_nonce"] = base64.b64encode(nonce).decode()

                    response = await client.post(
                        base_url + api_path,
                        headers={
                            "Cookie": cookies,
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                        content=urlencode(encrypted),
                    )
                    response.raise_for_status()
                    try:
                        body = await _decrypt_and_parse_json_async(signed_nonce, response.text)
                    except (ValueError, RecursionError) as exc:
                        raise IncompletePageError("Upstream response is not a valid payload") from exc
                if not isinstance(body, dict) or "code" not in body:
                    raise IncompletePageError("Upstream response has no status envelope")
                body_code = body.get("code")
                if isinstance(body_code, bool) or body_code != 0:
                    message = str(body.get("message", "unknown mi fitness error"))
                    if _is_authentication_error(body_code, message):
                        raise MiFitnessAuthenticationError("Mi Fitness authentication failed")
                    if _is_rate_limit_error(body_code, message):
                        raise MiFitnessRateLimitError("Mi Fitness rate limit reached")
                    raise RuntimeError("Mi Fitness rejected the request")
                res = body.get("result")
                if not isinstance(res, dict):
                    raise IncompletePageError("Upstream success has no result object")
                return res
            except Exception as exc:
                last_error = exc
                retryable = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
                rate_limited = isinstance(exc, MiFitnessRateLimitError)
                retry_after: float | None = (
                    exc.retry_after if isinstance(exc, MiFitnessRateLimitError) else None
                )
                authentication_error = isinstance(exc, MiFitnessAuthenticationError)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    authentication_error = status in (401, 403)
                    if status == 429 or (status == 503 and "Retry-After" in exc.response.headers):
                        rate_limited = True
                        retryable = True
                        retry_after = _parse_retry_after(exc.response.headers.get("Retry-After"))
                    elif not authentication_error:
                        retryable = status >= 500
                if authentication_error:
                    if attempt < self.request_retries - 1:
                        retryable = await self._refresh_auth(observed_epoch)
                    else:
                        if observed_epoch == self._auth_epoch:
                            self._connected = False
                            self._last_health_ok_monotonic = None
                        retryable = False
                if rate_limited:
                    if retry_after is not None and (not math.isfinite(retry_after) or retry_after < 0):
                        retry_after = None
                    if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                        self._record_cooldown(retry_after)
                        self._persist_long_cooldown()
                        try:
                            resume = (datetime.now(UTC) + timedelta(seconds=retry_after)).isoformat(timespec="seconds")
                        except OverflowError:
                            resume = "beyond representable UTC dates"
                        raise MiFitnessRateLimitError(
                            f"Retry-After exceeds 300s; retry no earlier than {resume}",
                            retry_after=retry_after,
                        ) from None
                    base_wait = (
                        retry_after
                        if retry_after is not None
                        else min(MAX_RETRY_BACKOFF_SECONDS, 2.0 * (2**attempt))
                    )
                    # The local exponential cap must not shorten the server’s Retry-After.
                    backoff = min(MAX_RETRY_AFTER_SECONDS, base_wait + random.uniform(0.1, 0.8))
                    self._record_cooldown(backoff)
                    logger.warning(
                        "Mi Fitness rate-limited on %s; backing off %.2fs (attempt %d/%d)",
                        api_path,
                        backoff,
                        attempt + 1,
                        self.request_retries,
                    )
                    if attempt == self.request_retries - 1:
                        break
                    continue  # The next iteration waits on the shared deadline.
                if attempt == self.request_retries - 1 or not retryable:
                    break
                await asyncio.sleep(min(4.0, 0.5 * (2**attempt)) + random.random() * 0.1)
        if isinstance(last_error, (MiFitnessAuthenticationError, IncompletePageError, MiFitnessRateLimitError)):
            raise last_error
        if isinstance(last_error, httpx.HTTPStatusError):
            status = last_error.response.status_code
            if status in (401, 403):
                raise MiFitnessAuthenticationError(f"Mi Fitness authentication failed: HTTP {status}") from None
            if status == 429 or (status == 503 and "Retry-After" in last_error.response.headers):
                ra = _parse_retry_after(last_error.response.headers.get("Retry-After"))
                raise MiFitnessRateLimitError(f"Mi Fitness rate limit reached: HTTP {status}", retry_after=ra) from None
        raise RuntimeError(f"Mi Fitness request failed: {_connection_error(last_error)}") from None

    @staticmethod
    def normalize_region(region_name: str | None) -> str:
        if not isinstance(region_name, str):
            raise ValueError("无效的小米区域")
        normalized = region_name.strip().lower()
        if not normalized:
            return "cn"
        if normalized == "cn":
            return "cn"
        if (
            len(normalized) > 63
            or normalized[0] == "-"
            or normalized[-1] == "-"
            or not normalized.replace("-", "").isascii()
            or not normalized.replace("-", "").isalnum()
        ):
            raise ValueError("无效的小米区域")
        return normalized

    @staticmethod
    def _base_url(region_name: str) -> str:
        if region_name == "":
            return "https://hlth.io.mi.com"
        normalized = MiFitnessCloudAdapter.normalize_region(region_name)
        if normalized == "cn":
            return "https://hlth.io.mi.com"
        return f"https://{normalized}.hlth.io.mi.com"

    def _request_timezone(self, region: str | None = None) -> timezone:
        raw = self.region if region is None else region
        region_name = raw.strip().lower() if isinstance(raw, str) else ""
        if region_name in ("", "cn"):
            return timezone(timedelta(hours=8))
        return UTC

    def _date_range_to_timestamps(
        self, start_date: str, end_date: str, region: str | None = None
    ) -> tuple[int, int]:
        tz = self._request_timezone(region)
        start_dt = datetime.fromisoformat(start_date).replace(tzinfo=tz)
        end_dt = datetime.fromisoformat(end_date + "T23:59:59").replace(tzinfo=tz)
        return int(start_dt.timestamp()), int(end_dt.timestamp())

    async def _fetch_pages(
        self, base_url: str, path: str, payload: dict[str, Any], field: str,
    ) -> list[dict]:
        """Return records only after an explicit terminal page."""
        items: list[dict] = []
        seen: set[str] = set()
        cursor: str | None = None
        diag = active_sync_diagnostics()
        try:
            for page in range(1, self.max_pages + 1):
                params = payload if cursor is None else {**payload, "next_key": cursor}
                result = await self._request(base_url, path, params)
                batch = result.get(field) if isinstance(result, dict) else None
                if not isinstance(batch, list) or any(
                    not isinstance(row, dict) or "time" not in row or "value" not in row for row in batch
                ):
                    raise IncompletePageError(f"Page {page} has no valid {field} array")
                has_more = result.get("has_more")
                if type(has_more) not in (int, bool) or has_more not in (0, 1):
                    raise IncompletePageError(f"Page {page} has no valid has_more marker")
                if diag is not None:
                    diag.record_page(len(batch))
                items.extend(batch)
                if not has_more:
                    return items
                token = result.get("next_key")
                if not ((isinstance(token, str) and token.strip()) or type(token) is int):
                    raise IncompletePageError(f"Page {page} indicates more data but has no next cursor")
                cursor = str(token)
                if cursor in seen:
                    raise IncompletePageError(f"Pagination cursor loop detected on page {page}")
                seen.add(cursor)
            raise IncompletePageError("Pagination exceeded the configured page limit before a terminal page")
        except IncompletePageError:
            if diag is not None:
                diag.record_skip("pagination_incomplete", fatal=True)
            raise

    async def _fetch_key(
        self, key: str, start_date: str, end_date: str, region: str | None = None
    ) -> list[dict]:
        region_name = region or self.region
        diag = active_sync_diagnostics()
        if diag is not None:
            diag.record_fetch_window(start_date, end_date, str(self._request_timezone(region_name)))
        cache_key = make_cache_key(
            "cloud",
            self.user_id or "unknown",
            region_name,
            f"key:{key}",
            {"s": start_date, "e": end_date},
        )
        ttl = ttl_for_date_range(
            end_date, today=datetime.now(self._request_timezone(region_name)).date().isoformat()
        )
        force = _FORCE_REFRESH_CTX.get()

        async def _load() -> list[dict]:
            base_url = self._base_url(region_name)
            start_time, end_time = self._date_range_to_timestamps(
                start_date, end_date, region_name
            )
            return await self._fetch_pages(
                base_url, "/app/v1/data/get_fitness_data_by_time",
                {"start_time": start_time, "end_time": end_time, "key": key}, "data_list",
            )

        return await self._cloud_cache.get_or_set_async(
            cache_key,
            _load,
            0.0 if force else ttl,
            force_refresh=force,
            copy=not _READONLY_FETCH_CTX.get(),
        )

    async def _fetch_pair(
        self, first: str, second: str, start_date: str, end_date: str
    ) -> tuple[list[dict], list[dict]]:
        try:
            async with asyncio.TaskGroup() as group:
                left = group.create_task(self._fetch_key(first, start_date, end_date))
                right = group.create_task(self._fetch_key(second, start_date, end_date))
        except ExceptionGroup as exc:
            # Preserve the existing sync error type/message after draining the peer.
            for error in exc.exceptions:
                if isinstance(error, IncompletePageError):
                    raise error from None
            raise exc.exceptions[0] from None
        return left.result(), right.result()

    async def _discover_region(self, preferred_region: str) -> str:
        end = datetime.now(UTC).date()
        start = end - timedelta(days=59)
        start_s, end_s = start.isoformat(), end.isoformat()
        candidates = [preferred_region] + [
            region for region in KNOWN_REGIONS if region != preferred_region
        ]
        for region in candidates:
            for key in ("weight", "steps", "heart_rate"):
                try:
                    result = await self._fetch_key(key, start_s, end_s, region=region)
                    if result:
                        return region
                except Exception:
                    continue
        return preferred_region

    async def _discover_data_types(self) -> list[str]:
        # 小米健康云没有可靠的能力发现接口，直接返回全部类型；某类型无记录时同步 0 条即可，
        # 比按固定历史区间探测而静默漏掉近期数据更安全。
        return list(DATA_TYPES)


    async def _fetch_sport_records_by_time(
        self, start_date: str, end_date: str, region: str | None = None
    ) -> list[dict]:
        region_name = region or self.region
        diag = active_sync_diagnostics()
        if diag is not None:
            diag.record_fetch_window(start_date, end_date, str(self._request_timezone(region_name)))
        cache_key = make_cache_key(
            "cloud",
            self.user_id or "unknown",
            region_name,
            "sport_records",
            {"s": start_date, "e": end_date},
        )
        ttl = ttl_for_date_range(
            end_date, today=datetime.now(self._request_timezone(region_name)).date().isoformat()
        )
        force = _FORCE_REFRESH_CTX.get()

        async def _load() -> list[dict]:
            base_url = self._base_url(region_name)
            start_time, end_time = self._date_range_to_timestamps(
                start_date, end_date, region_name
            )
            return await self._fetch_pages(
                base_url, "/app/v1/data/get_sport_records_by_time",
                {"start_time": start_time, "end_time": end_time, "limit": 50}, "sport_records",
            )

        return await self._cloud_cache.get_or_set_async(
            cache_key,
            _load,
            0.0 if force else ttl,
            force_refresh=force,
            copy=not _READONLY_FETCH_CTX.get(),
        )


    async def close(self) -> None:
        self._closed = True
        self._connected = False
        async with self._connect_lock, self._reauth_lock:
            await self._close_client()
