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
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import cache
from sys import getsizeof
from typing import Any
from urllib.parse import urlencode

import httpx

from mi_fitness_mcp.adapters.base import DataAdapter, IncompletePageError, InvalidRecordError
from mi_fitness_mcp.cache import (
    TTLCache,
    cache_enabled,
    health_check_cache_ttl,
    make_cache_key,
    ttl_for_date_range,
)
from mi_fitness_mcp.models import (
    DATA_TYPES,
    AbnormalHeartBeatEvent,
    BodyMeasurement,
    DailyActivity,
    HeartRateSample,
    SleepSession,
    SleepStage,
    SpO2Sample,
    StressSample,
    Workout,
)
from mi_fitness_mcp.security import build_async_http_client, xiaomi_https_url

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
RC4_OFFLOAD_THRESHOLD = 32 * 1024
_RC4_DROP = bytes(1024)
_RAW_PAGE_CACHE_BYTES = 16 * 1024 * 1024
_JSON_DECODE = json.JSONDecoder().decode
_FORCE_REFRESH_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mi_fitness_force_refresh", default=False
)
_READONLY_FETCH_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mi_fitness_readonly_fetch", default=False
)
logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _readonly_fetch() -> Iterator[None]:
    token = _READONLY_FETCH_CTX.set(True)
    try:
        yield
    finally:
        _READONLY_FETCH_CTX.reset(token)


@cache
def _tz_for_offset(seconds: int) -> timezone:
    return timezone(timedelta(seconds=seconds))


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
        return max(0.0, min(MAX_RETRY_BACKOFF_SECONDS, seconds))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, min(MAX_RETRY_BACKOFF_SECONDS, delta))
    except Exception:
        return None


def _login_error(exc: Exception) -> str:
    # HTTPX errors can embed a cloud-supplied login URL with session material.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, (httpx.HTTPError, httpx.InvalidURL)):
        return type(exc).__name__
    return f"{type(exc).__name__}: {exc}"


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
    if len(payload) >= RC4_OFFLOAD_THRESHOLD or not _native_arc4.cache_info().currsize:
        return await asyncio.to_thread(_rc4_crypt, key, payload)
    return _rc4_crypt(key, payload)


_SCALAR_TYPES = (str, int, float, bool, bytes)
_INT_SIZE = getsizeof(0)
_FLOAT_SIZE = getsizeof(0.0)
_NONE_SIZE = getsizeof(None)
_SMALL_DICT_SIZE = getsizeof({"a": 1, "b": 2, "c": 3, "d": 4})
_ASCII_STR_BASE = getsizeof("a") - 1


def _nested_weight(obj: Any, remaining: int) -> int:
    sizeof = getsizeof
    total = sizeof(obj)
    if total > remaining:
        return total
    if type(obj) is dict:
        for k, v in obj.items():
            total += sizeof(k)
            tv = type(v)
            total += sizeof(v) if (v is None or tv in _SCALAR_TYPES) else _nested_weight(v, remaining - total)
            if total > remaining:
                return total
    elif type(obj) is list:
        for item in obj:
            ti = type(item)
            total += sizeof(item) if (item is None or ti in _SCALAR_TYPES) else _nested_weight(item, remaining - total)
            if total > remaining:
                return total
    return total


def _raw_page_weight(value: Any) -> int:
    if not isinstance(value, list):  # Health flags are not cloud pages.
        return 0
    # Charge every item conservatively (exact full-page walk, zero sampling)
    # while caching repeated dict key sizes and scalar sizes to avoid millions of getsizeof calls.
    cap = _RAW_PAGE_CACHE_BYTES
    sizeof = getsizeof
    total = sizeof(value)
    dict_t, str_t, int_t, float_t, bool_t = dict, str, int, float, bool
    int_sz, float_sz, none_sz = _INT_SIZE, _FLOAT_SIZE, _NONE_SIZE
    small_dict_sz, str_base = _SMALL_DICT_SIZE, _ASCII_STR_BASE
    key_sizes: dict[Any, int] = {}
    for item in value:
        if type(item) is dict_t:
            total += small_dict_sz if len(item) <= 5 else sizeof(item)
            for k, v in item.items():
                ks = key_sizes.get(k)
                if ks is None:
                    ks = sizeof(k)
                    key_sizes[k] = ks
                total += ks
                tv = type(v)
                if tv is str_t:
                    total += (str_base + len(v)) if v.isascii() else sizeof(v)
                elif tv is int_t or tv is bool_t:
                    total += int_sz
                elif v is None:
                    total += none_sz
                elif tv is float_t:
                    total += float_sz
                else:
                    total += _nested_weight(v, cap - total)
        elif item is None or type(item) in _SCALAR_TYPES:
            total += sizeof(item)
        else:
            total += _nested_weight(item, cap - total)
        if total > cap:
            return total
    return total


_DEFAULT_RC4_CRYPT_ASYNC = _rc4_crypt_async


def _decrypt_and_parse_json(key: bytes, encoded_text: str) -> dict:
    plaintext = _rc4_crypt(key, base64.b64decode(encoded_text))
    return json.loads(plaintext)


async def _decrypt_and_parse_json_async(key: bytes, encoded_text: str) -> dict:
    if _rc4_crypt_async is not _DEFAULT_RC4_CRYPT_ASYNC:
        plaintext = await _rc4_crypt_async(key, base64.b64decode(encoded_text))
        return json.loads(plaintext)
    if len(encoded_text) >= RC4_OFFLOAD_THRESHOLD or not _native_arc4.cache_info().currsize:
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


class MiFitnessCloudAdapter(DataAdapter):
    def __init__(
        self,
        user_id: str | None = None,
        pass_token: str | None = None,
        region: str = "ru",
        *,
        max_concurrency: int | None = None,
    ):
        self.user_id = user_id
        self.pass_token = pass_token
        self.region = region
        self._cookies = ""
        self._ssecurity = b""
        self._client: httpx.AsyncClient | None = None
        self._connected = False
        self._closed = False
        self._available_types: list[str] = []
        self._connect_lock = asyncio.Lock()
        self._reauth_lock = asyncio.Lock()
        self._auth_epoch = 0
        self._cooldown_until = 0.0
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
                self.last_error = _login_error(exc)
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
            self.last_error = f"{type(exc).__name__}: {exc}"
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

    def get_user_id(self) -> str | None:
        return self.user_id

    def get_available_data_types(self) -> list[str]:
        return self._available_types.copy()

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _login_with_token(self, user_id: str, pass_token: str) -> None:
        if not self._client:
            raise RuntimeError("client not initialized")

        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                response = await self._client.get(
                    "https://account.xiaomi.com/pass/serviceLogin?_json=true&sid=miothealth",
                    headers={"Cookie": f"userId={user_id}; passToken={pass_token}"},
                )
                response.raise_for_status()
                payload = _read_login_payload(response.text)
                new_token = payload["passToken"]
                new_user = str(payload["userId"])
                new_security = base64.b64decode(payload["ssecurity"])
                redirect = await self._client.get(xiaomi_https_url(payload["location"]))
                redirect.raise_for_status()
                cookie_parts = [
                    value.split(";", 1)[0]
                    for value in redirect.headers.get_list("set-cookie")
                    if value.split(";", 1)[0].strip()
                ]
                if not new_token or not new_security or not cookie_parts:
                    raise RuntimeError("Xiaomi login returned incomplete session credentials")
                self.pass_token, self.user_id, self._ssecurity, self._cookies = (
                    new_token, new_user, new_security, "; ".join(cookie_parts)
                )
                return
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.5 + random.random() * 0.2)
                    continue
                raise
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
                self.last_error = f"Authentication refresh failed: {_login_error(exc)}"
            else:
                self._connected = not self._closed
                self._last_health_ok_monotonic = time.monotonic()
                self.last_error = None
            # Publish completed successes/failures, but not cancellations: a
            # surviving request from this epoch can finish a cancelled refresh.
            self._auth_epoch += 1
            return self.is_connected()

    async def _wait_for_cooldown(self) -> None:
        while (delay := self._cooldown_until - time.monotonic()) > 0:
            await asyncio.sleep(delay)

    def _record_cooldown(self, seconds: float) -> None:
        capped = max(0.0, min(MAX_RETRY_BACKOFF_SECONDS, seconds))
        self._cooldown_until = max(self._cooldown_until, time.monotonic() + capped)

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

                    response = await self._client.post(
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
                if body.get("code") != 0:
                    message = str(body.get("message", "unknown mi fitness error"))
                    if _is_authentication_error(body.get("code"), message):
                        raise MiFitnessAuthenticationError(message)
                    if _is_rate_limit_error(body.get("code"), message):
                        raise MiFitnessRateLimitError(message)
                    raise RuntimeError(message)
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
                    if status == 429:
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
                    base_wait = (
                        retry_after
                        if retry_after is not None
                        else min(MAX_RETRY_BACKOFF_SECONDS, 2.0 * (2**attempt))
                    )
                    backoff = min(MAX_RETRY_BACKOFF_SECONDS, base_wait + random.uniform(0.1, 0.8))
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
        if isinstance(last_error, (MiFitnessAuthenticationError, IncompletePageError)):
            raise last_error
        raise RuntimeError(f"Mi Fitness request failed: {last_error}") from last_error

    @staticmethod
    def _base_url(region_name: str) -> str:
        if region_name in ("", "cn"):
            return "https://hlth.io.mi.com"
        label = region_name.replace("-", "")
        if not label.isascii() or not label.isalnum():
            raise ValueError("无效的小米区域")
        return f"https://{region_name}.hlth.io.mi.com"

    def _request_timezone(self, region: str | None = None) -> timezone:
        region_name = self.region if region is None else region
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

    async def _fetch_key(
        self, key: str, start_date: str, end_date: str, region: str | None = None
    ) -> list[dict]:
        region_name = region or self.region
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
            ttl,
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
        candidates = [preferred_region] + [
            region for region in KNOWN_REGIONS if region != preferred_region
        ]
        for region in candidates:
            for key in ("weight", "steps", "heart_rate"):
                try:
                    result = await self._fetch_key(key, "2025-04-01", "2025-05-31", region=region)
                    if result:
                        return region
                except Exception:
                    continue
        return preferred_region

    async def _discover_data_types(self) -> list[str]:
        # 小米健康云没有可靠的能力发现接口，直接返回全部类型；某类型无记录时同步 0 条即可，
        # 比按固定历史区间探测而静默漏掉近期数据更安全。
        return list(DATA_TYPES)

    def _record_datetime(self, item: dict) -> datetime:
        return self._timestamp_to_datetime(item.get("time", 0), item.get("zone_offset", 0))

    @staticmethod
    def _parse_value(item: dict) -> dict[str, Any]:
        raw = item.get("value")
        if raw == "":
            return {}
        if isinstance(raw, str):
            try:
                raw = _JSON_DECODE(raw)
            except (ValueError, RecursionError):
                raise InvalidRecordError("invalid_json") from None
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise InvalidRecordError("invalid_value_type")
        return raw

    def _timestamp_to_datetime(self, timestamp: Any, zone_offset: Any = 0) -> datetime:
        try:
            return datetime.fromtimestamp(int(timestamp), tz=_tz_for_offset(int(zone_offset or 0)))
        except (TypeError, ValueError, OverflowError, OSError):
            raise InvalidRecordError("invalid_timestamp") from None

    def _optional_timestamp_datetime(self, timestamp: int | None, zone_offset: Any) -> datetime | None:
        if timestamp is None:
            return None
        try:
            return self._timestamp_to_datetime(timestamp, zone_offset)
        except InvalidRecordError:
            return None

    async def _fetch_sport_records_by_time(
        self, start_date: str, end_date: str, region: str | None = None
    ) -> list[dict]:
        region_name = region or self.region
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
            ttl,
            force_refresh=force,
            copy=not _READONLY_FETCH_CTX.get(),
        )

    _UNVERIFIED_SLEEP_STAGE_WARNED: set[str] = set()

    def _sleep_stage_name(self, state: Any) -> str:
        # Verified against Mi Fitness CN cloud top-level sleep_deep/light/rem/awake
        # durations: 2=deep, 3=light, 4=rem, 5=awake (unobserved 1 falls back to light).
        verified = {
            2: "deep",
            3: "light",
            4: "rem",
            5: "awake",
        }
        try:
            code = int(state)
        except Exception:
            return "light"
        name = verified.get(code)
        if name is not None:
            return name
        key = str(code)
        if key not in self._UNVERIFIED_SLEEP_STAGE_WARNED:
            self._UNVERIFIED_SLEEP_STAGE_WARNED.add(key)
            logger.warning(
                "Observed unverified Mi Fitness sleep stage code %s; falling back to 'light'",
                key,
            )
        return "light"

    def _optional_float(self, value: Any, *, max_value: float | None = None) -> float | None:
        parsed = self._parse_non_negative_float(value)
        if not parsed or (max_value is not None and parsed > max_value):
            return None
        return parsed

    def _optional_int(self, value: Any, *, max_value: int | None = None, strict: bool = True) -> int | None:
        parsed = self._parse_non_negative_int(value, strict=strict)
        if not parsed or (max_value is not None and parsed > max_value):
            return None
        return parsed

    @classmethod
    def _parse_non_negative_int(cls, value: Any, *, strict: bool = True) -> int | None:
        parsed = cls._parse_non_negative_float(value, strict=strict)
        return int(parsed) if parsed is not None else None

    @staticmethod
    def _parse_non_negative_float(value: Any, *, strict: bool = True) -> float | None:
        if value is None or value == "":
            return None
        try:
            if isinstance(value, bool):
                raise TypeError
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise InvalidRecordError("invalid_field_type") from None
            return None
        return parsed if math.isfinite(parsed) and parsed >= 0 else None

    @staticmethod
    def _parse_optional_bool(value: Any) -> bool | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            norm = value.strip().lower()
            if norm in {"true", "1", "yes"}:
                return True
            if norm in {"false", "0", "no"}:
                return False
        raise InvalidRecordError("invalid_field_type")

    async def iter_daily_activity(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[DailyActivity]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        # The cloud filters by upload time in the region's clock. Include the
        # complete device-local measurement days and one full next upload day.
        first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
        fetch_start = (first - timedelta(days=1)).isoformat() if first > date.min else start_date
        fetch_end = (last + timedelta(days=min(2, (date.max - last).days))).isoformat()
        with _readonly_fetch():
            records, calorie_records = await self._fetch_pair("steps", "calories", fetch_start, fetch_end)
        # Deduplicate multi-source records (e.g., band + phone `hlth.gen_*`) per local
        # 30-minute bucket to match Mi Fitness App's half-hour bar aggregation:
        # - Records without `sid` share the "" bucket so single-source streams still sum normally.
        # - `steps` and `calories` streams are deduplicated independently because workout/basal
        #   calorie `sid`s do not always coincide 1:1 with step `sid`s.
        # - Within a 30-minute bucket, picking the winning source assumes overlapping wear/phone
        #   tracking of the same period (matching the mobile app's bar chart).
        bucket_seconds = 1800
        daily_meta: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "timezone": "UTC",
                "collected_at": None,
            }
        )
        step_buckets: dict[str, dict[int, dict[str, list[float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))
        )
        step_days: set[str] = set()
        for item in records:
            payload = self._parse_value(item)
            if not payload:
                continue
            collected_at = self._record_datetime(item)
            raw_ts = self._optional_int(payload.get("time")) or int(collected_at.timestamp())
            zone_offset = int(item.get("zone_offset", 0) or 0)
            date_str = self._timestamp_to_datetime(raw_ts, zone_offset).date().isoformat()
            if not start_date <= date_str <= end_date:
                continue
            steps = self._parse_non_negative_float(payload.get("steps"))
            distance = self._parse_non_negative_float(payload.get("distance"))
            calories = self._parse_non_negative_float(payload.get("calories"))
            if steps is None and distance is None and calories is None:
                continue
            bucket = (raw_ts + zone_offset) // bucket_seconds
            sid = str(item.get("sid") or "")
            acc = step_buckets[date_str][bucket][sid]
            if steps is not None:
                if not steps.is_integer():
                    raise InvalidRecordError("invalid_step_count")
                step_days.add(date_str)
                acc[0] += int(steps)
            acc[1] += distance or 0.0
            acc[2] += calories or 0.0
            daily_meta[date_str]["timezone"] = item.get("zone_name") or daily_meta[date_str]["timezone"]
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at

        calorie_buckets: dict[str, dict[int, dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )
        for item in calorie_records:
            payload = self._parse_value(item)
            if not payload:
                continue
            collected_at = self._record_datetime(item)
            raw_ts = self._optional_int(payload.get("time")) or int(collected_at.timestamp())
            zone_offset = int(item.get("zone_offset", 0) or 0)
            date_str = self._timestamp_to_datetime(raw_ts, zone_offset).date().isoformat()
            if not start_date <= date_str <= end_date:
                continue
            calories = self._parse_non_negative_float(payload.get("calories"))
            if calories is None:
                continue
            bucket = (raw_ts + zone_offset) // bucket_seconds
            sid = str(item.get("sid") or "")
            calorie_buckets[date_str][bucket][sid] += calories
            daily_meta[date_str]["timezone"] = item.get("zone_name") or daily_meta[date_str]["timezone"]
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at

        for date_str in sorted(daily_meta):
            steps_total = 0
            distance_total = 0.0
            step_kcal_total = 0.0
            for sids in step_buckets.get(date_str, {}).values():
                winner = max(sids.values(), key=lambda vals: (vals[0], vals[1], vals[2]))
                steps_total += int(winner[0])
                distance_total += float(winner[1])
                step_kcal_total += float(winner[2])

            cal_date_buckets = calorie_buckets.get(date_str)
            if cal_date_buckets:
                active_kcal_total = sum(max(sids.values()) for sids in cal_date_buckets.values())
            else:
                active_kcal_total = step_kcal_total

            meta = daily_meta[date_str]
            yield DailyActivity(
                id=f"mi_fitness_activity_{date_str}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id=self.user_id or "unknown",
                timezone=str(meta["timezone"]),
                collected_at=meta["collected_at"],
                date=date_str,
                steps=steps_total,
                steps_recorded=date_str in step_days,
                distance_m=distance_total,
                active_kcal=active_kcal_total,
            )

    async def iter_sleep_sessions(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SleepSession]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("sleep", start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            zone_offset = item.get("zone_offset", 0)
            sleep_start = (
                self._optional_int(payload.get("bedtime"))
                or self._optional_int(payload.get("device_bedtime"))
                or self._optional_int(payload.get("bed_timestamp"))
            )
            sleep_end = (
                self._optional_int(payload.get("wake_up_time"))
                or self._optional_int(payload.get("device_wake_up_time"))
                or self._optional_int(payload.get("out_bed_timestamp"))
                or self._optional_int(item.get("time"), strict=False)
            )
            if not sleep_start or not sleep_end:
                continue

            start_at = self._timestamp_to_datetime(sleep_start, zone_offset)
            end_at = self._timestamp_to_datetime(sleep_end, zone_offset)
            span_minutes = max(0, (int(sleep_end) - int(sleep_start)) // 60)
            awake_minutes = (
                self._parse_non_negative_int(payload.get("awake_duration"))
                or self._parse_non_negative_int(payload.get("sleep_awake_duration"))
                or 0
            )
            stage_values = [
                self._parse_non_negative_int(payload.get(k))
                for k in ("sleep_deep_duration", "sleep_light_duration", "sleep_rem_duration")
            ]
            has_stage_totals = any(v is not None for v in stage_values)
            stage_asleep_sum = sum(v for v in stage_values if v is not None)

            raw_duration_int = self._parse_non_negative_int(payload.get("duration"))
            if raw_duration_int:
                if has_stage_totals:
                    # Mi Fitness CN stores net asleep minutes in `duration`; only treat it
                    # as total span if it is closer to (deep+light+rem+awake) than (deep+light+rem).
                    if (
                        awake_minutes > 0
                        and stage_asleep_sum > 0
                        and abs(raw_duration_int - (stage_asleep_sum + awake_minutes))
                        < abs(raw_duration_int - stage_asleep_sum)
                    ):
                        duration_minutes = raw_duration_int
                        asleep_minutes = max(0, duration_minutes - awake_minutes)
                    else:
                        asleep_minutes = raw_duration_int
                        duration_minutes = max(span_minutes, asleep_minutes + awake_minutes)
                elif awake_minutes > 0 and span_minutes >= raw_duration_int + awake_minutes:
                    asleep_minutes = raw_duration_int
                    duration_minutes = max(span_minutes, asleep_minutes + awake_minutes)
                else:
                    duration_minutes = raw_duration_int
                    asleep_minutes = max(0, duration_minutes - awake_minutes)
            else:
                duration_minutes = span_minutes
                asleep_minutes = max(0, duration_minutes - awake_minutes)

            stages: list[SleepStage] = []
            segments = payload.get("items")
            if segments not in (None, "") and not isinstance(segments, list):
                raise InvalidRecordError("invalid_field_type")
            for segment in segments or []:
                if not isinstance(segment, dict):
                    raise InvalidRecordError("invalid_field_type")
                seg_start = self._optional_int(segment.get("start_time"))
                seg_end = self._optional_int(segment.get("end_time"))
                if not seg_start or not seg_end:
                    continue
                minutes = max(0, (seg_end - seg_start) // 60)
                if minutes:
                    stages.append(SleepStage(stage=self._sleep_stage_name(segment.get("state")), minutes=minutes))

            explicit_nap = self._parse_optional_bool(payload.get("is_nap"))
            if explicit_nap is not None:
                is_nap = explicit_nap
            else:
                # Mi Fitness CN omits `is_nap` on daytime naps (< 3h) and sends empty `items`
                # with explicitly zeroed `sleep_*_duration` totals. Require `has_stage_totals`
                # so legacy payloads that omit stage metadata are not misclassified as naps.
                is_nap = (
                    has_stage_totals
                    and not stages
                    and asleep_minutes < 180
                    and stage_asleep_sum == 0
                )

            sleep_id = f"{item.get('sid', self.user_id)}_{item.get('time', int(sleep_end))}"
            yield SleepSession(
                id=f"mi_fitness_sleep_{sleep_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._record_datetime(item),
                sleep_id=sleep_id,
                start_at=start_at,
                end_at=end_at,
                duration_minutes=duration_minutes,
                time_asleep_minutes=asleep_minutes,
                time_awake_minutes=awake_minutes,
                sleep_score=self._optional_int(payload.get("score"), max_value=100)
                or self._optional_int(payload.get("sleep_score"), max_value=100),
                is_nap=is_nap,
                stages=stages,
            )

    async def iter_workouts(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[Workout]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_sport_records_by_time(start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            if not payload:
                continue
            zone_offset = item.get("zone_offset", 0)
            start_ts = self._optional_int(payload.get("start_time")) or self._optional_int(item.get("time"), strict=False)
            end_ts = self._optional_int(payload.get("end_time"))
            duration_seconds = self._parse_non_negative_int(payload.get("duration")) or 0
            if not end_ts and start_ts:
                end_ts = int(start_ts) + duration_seconds
            if not start_ts or not end_ts:
                continue

            start_at = self._timestamp_to_datetime(start_ts, zone_offset)
            end_at = self._timestamp_to_datetime(end_ts, zone_offset)
            duration_minutes = max(0, int(duration_seconds // 60))
            if duration_minutes == 0:
                duration_minutes = max(0, (int(end_ts) - int(start_ts)) // 60)

            workout_id = f"{item.get('sid', self.user_id)}_{item.get('key', 'workout')}_{item.get('time', start_ts)}"
            yield Workout(
                id=f"mi_fitness_workout_{workout_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._record_datetime(item),
                workout_id=workout_id,
                activity_type=str(
                    item.get("category")
                    or item.get("key")
                    or payload.get("sport_type")
                    or "workout"
                ),
                start_at=start_at,
                end_at=end_at,
                duration_minutes=duration_minutes,
                distance_m=self._optional_float(payload.get("distance")),
                calories_kcal=self._optional_float(payload.get("calories"))
                or self._optional_float(payload.get("total_cal")),
                avg_heart_rate_bpm=self._optional_int(payload.get("avg_hrm")),
                max_heart_rate_bpm=self._optional_int(payload.get("max_hrm")),
                avg_pace_sec_per_km=self._optional_float(payload.get("avg_pace")),
                max_pace_sec_per_km=self._optional_float(payload.get("max_pace")),
                total_steps=self._optional_int(payload.get("steps"))
                or self._optional_int(payload.get("total_steps")),
            )

    async def iter_body_measurements(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[BodyMeasurement]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("weight", start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            weight_kg = self._optional_float(payload.get("weight"))
            if weight_kg is None or weight_kg <= 0:
                continue
            measured_at = self._record_datetime(item)
            bmi = self._optional_float(payload.get("bmi"))
            yield BodyMeasurement(
                id=f"mi_fitness_weight_{int(item.get('time', 0))}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id=self.user_id or "unknown",
                timestamp=measured_at,
                weight_kg=weight_kg,
                bmi=bmi if (bmi is not None and bmi > 0) else None,
                body_fat_pct=self._optional_float(payload.get("body_fat_rate"), max_value=100.0),
                muscle_mass_kg=self._optional_float(payload.get("muscle_rate")),
                water_pct=self._optional_float(payload.get("moisture_rate"), max_value=100.0),
                bone_mass_kg=self._optional_float(payload.get("bone_mass")),
                visceral_fat_score=self._optional_float(payload.get("visceral_fat")),
                basal_metabolism_kcal=self._optional_int(payload.get("basal_metabolism")),
                metabolic_age=self._optional_int(payload.get("body_age")),
            )

    def _build_heart_rate_samples(
        self, records: list[dict[str, Any]], resting_records: list[dict[str, Any]]
    ) -> list[HeartRateSample]:
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        samples: list[HeartRateSample] = []
        append = samples.append

        if records:
            for item in records:
                payload = self._parse_value(item)
                bpm = self._optional_int(payload.get("bpm"))
                if bpm is None:
                    continue
                sample_type = "active" if self._optional_int(payload.get("type")) else "passive"
                raw_time = item.get("time", "")
                dt = self._record_datetime(item)
                ts = int(dt.timestamp())
                append(
                    HeartRateSample(
                        id=f"mi_fitness_hr_{ts}",
                        provider="mi_fitness",
                        source_type="cloud_session",
                        source_record_id=str(raw_time) or None,
                        user_id=uid,
                        timezone=item.get("zone_name") or "UTC",
                        collected_at=dt,
                        timestamp=dt,
                        bpm=bpm,
                        sample_type=sample_type,
                        created_at=now,
                        updated_at=now,
                    )
                )

        if resting_records:
            for item in resting_records:
                payload = self._parse_value(item)
                bpm = self._optional_int(payload.get("bpm"))
                if bpm is None:
                    continue
                raw_time = item.get("time", "")
                collected_at = self._record_datetime(item)
                rec_ts = int(collected_at.timestamp())
                ts = self._optional_int(payload.get("date_time")) or rec_ts
                measured_at = collected_at if ts == rec_ts else self._timestamp_to_datetime(ts, item.get("zone_offset"))
                append(
                    HeartRateSample(
                        id=f"mi_fitness_resting_hr_{ts}",
                        provider="mi_fitness",
                        source_type="cloud_session",
                        source_record_id=str(raw_time) or None,
                        user_id=uid,
                        timezone=item.get("zone_name") or "UTC",
                        collected_at=collected_at,
                        timestamp=measured_at,
                        bpm=bpm,
                        sample_type="resting",
                        created_at=now,
                        updated_at=now,
                    )
                )
        return samples

    async def fetch_heart_rate_batch(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[HeartRateSample]:
        if not self.is_connected() or not start_date or not end_date:
            return []
        with _readonly_fetch():
            records, resting_records = await self._fetch_pair(
                "heart_rate", "resting_heart_rate", start_date, end_date
            )
        return self._build_heart_rate_samples(records, resting_records)

    async def iter_heart_rate(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[HeartRateSample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        for sample in await self.fetch_heart_rate_batch(start_date, end_date):
            yield sample

    def _stress_level(self, score: int) -> str:
        if score < 30:
            return "low"
        if score < 60:
            return "medium"
        return "high"

    async def iter_spo2(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SpO2Sample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("spo2", start_date, end_date)
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        for item in records:
            payload = self._parse_value(item)
            collected_ts = self._optional_int(item.get("time"), strict=False)
            timestamp = self._optional_int(payload.get("time")) or collected_ts
            offset = item.get("zone_offset", 0)
            measured_at = self._optional_timestamp_datetime(timestamp, offset)
            spo2_val = self._optional_int(
                payload.get("spo2") if payload.get("spo2") is not None else payload.get("value"),
                max_value=100,
            )
            if measured_at is None or spo2_val is None:
                continue
            yield SpO2Sample(
                id=f"mi_fitness_spo2_{timestamp}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=uid,
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._optional_timestamp_datetime(collected_ts, offset) or measured_at,
                timestamp=measured_at,
                spo2_pct=spo2_val,
                created_at=now,
                updated_at=now,
            )

    async def iter_stress(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[StressSample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("stress", start_date, end_date)
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        for item in records:
            payload = self._parse_value(item)
            collected_ts = self._optional_int(item.get("time"), strict=False)
            timestamp = self._optional_int(payload.get("time")) or collected_ts
            offset = item.get("zone_offset", 0)
            measured_at = self._optional_timestamp_datetime(timestamp, offset)
            raw_stress = (
                payload.get("stress")
                if payload.get("stress") is not None
                else payload.get("score")
                if payload.get("score") is not None
                else payload.get("value")
            )
            score = self._parse_non_negative_int(raw_stress)
            if measured_at is None or score is None or score > 100:
                continue
            yield StressSample(
                id=f"mi_fitness_stress_{timestamp}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=uid,
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._optional_timestamp_datetime(collected_ts, offset) or measured_at,
                timestamp=measured_at,
                stress_score=score,
                level=self._stress_level(score),
                created_at=now,
                updated_at=now,
            )

    async def iter_abnormal_heart_beat(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[AbnormalHeartBeatEvent]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("abnormal_heart_beat", start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            if not payload:
                continue
            offset = item.get("zone_offset", 0)
            collected_ts = self._optional_int(item.get("time"), strict=False)
            start_ts = self._optional_int(payload.get("start_time")) or collected_ts
            start_at = self._optional_timestamp_datetime(start_ts, offset)
            if start_at is None:
                continue
            end_at = self._optional_timestamp_datetime(self._optional_int(payload.get("end_time")), offset) or start_at
            duration_seconds = max(0, int((end_at - start_at).total_seconds()))
            event_id = f"{item.get('sid', self.user_id)}_{start_ts}"
            yield AbnormalHeartBeatEvent(
                id=f"mi_fitness_abnormal_hr_{event_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._optional_timestamp_datetime(collected_ts, offset) or start_at,
                event_id=event_id,
                start_at=start_at,
                end_at=end_at,
                duration_seconds=duration_seconds,
            )

    async def close(self) -> None:
        self._closed = True
        self._connected = False
        async with self._connect_lock, self._reauth_lock:
            await self._close_client()
