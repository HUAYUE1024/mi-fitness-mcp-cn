"""Observable TTL/LRU cache with Singleflight request coalescing.

Key convention:
    ``<namespace>:<user_id>:v<version>:<operation>:<params_hash>``

TTL tiers:
    - Immutable historical ranges (``end_date < today``): long TTL (default 3600s)
    - Near-real-time / today ranges: short TTL (default 120s)
    - Cloud health checks: short TTL (default 60s)

Runtime switches (env vars):
    - ``MI_FITNESS_CACHE_ENABLED`` (default ``1``; set ``0``/``false``/``off`` to bypass)
    - ``MI_FITNESS_HISTORY_CACHE_TTL`` (default ``3600``)
    - ``MI_FITNESS_TODAY_CACHE_TTL`` (default ``120``)
    - ``MI_FITNESS_HEALTH_CHECK_TTL`` (default ``60``)
    - ``MI_FITNESS_CACHE_MAX_ENTRIES`` (default ``512``)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeVar

T = TypeVar("T")

_FALSY = {"0", "false", "no", "off"}


def cache_enabled() -> bool:
    raw = os.environ.get("MI_FITNESS_CACHE_ENABLED", "1").strip().lower()
    return raw not in _FALSY


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw.strip()))
    except ValueError:
        return default


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def history_cache_ttl() -> float:
    return _env_float("MI_FITNESS_HISTORY_CACHE_TTL", 3600.0)


def today_cache_ttl() -> float:
    return _env_float("MI_FITNESS_TODAY_CACHE_TTL", 120.0)


def health_check_cache_ttl() -> float:
    return _env_float("MI_FITNESS_HEALTH_CHECK_TTL", 60.0)


def default_max_entries() -> int:
    return _env_int("MI_FITNESS_CACHE_MAX_ENTRIES", 512)


def local_today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def ttl_for_date_range(end_date: str | None, *, today: str | None = None) -> float:
    """Return long TTL for immutable past ranges (end_date < today), short TTL otherwise."""
    ref_today = today or local_today_str()
    if end_date and end_date < ref_today:
        return history_cache_ttl()
    return today_cache_ttl()


def make_cache_key(
    namespace: str,
    user_id: str,
    version: int | str,
    operation: str,
    params: dict[str, Any] | tuple[Any, ...] | None = None,
) -> str:
    """Build a deterministic, observable cache key."""
    if not params:
        param_token = "-"
    else:
        encoded = json.dumps(params, sort_keys=True, separators=(",", ":"), default=str)
        if len(encoded) <= 64:
            param_token = encoded
        else:
            param_token = "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    return f"{namespace}:{user_id}:v{version}:{operation}:{param_token}"


_PRIMITIVES = (str, int, float, bool, bytes)


def _clone(value: Any) -> Any:
    """Fast recursive copy for JSON-like containers to prevent caller mutation of cached data."""
    if value is None or isinstance(value, _PRIMITIVES):
        return value
    if isinstance(value, list):
        return [_clone(item) for item in value]
    if isinstance(value, dict):
        if all(v is None or isinstance(v, _PRIMITIVES) for v in value.values()):
            return value.copy()
        return {k: _clone(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_clone(item) for item in value)
    return value


@dataclass
class _Entry:
    value: Any
    expires_at: float
    weight: int = 0


class TTLCache:
    """Thread-safe bounded LRU + TTL cache with async Singleflight coalescing."""

    def __init__(
        self,
        namespace: str,
        max_entries: int | None = None,
        *,
        copy_on_read: bool = True,
        budget: tuple[int, Callable[[Any], int]] | None = None,
    ):
        self.namespace = namespace
        self._max_entries_override = max_entries
        self.copy_on_read = copy_on_read
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._budget = budget
        self._weight = 0
        self._lock = threading.Lock()
        # Keyed by (id(event_loop), cache_key) so cross-loop pytest runs never collide.
        # Value is [future, follower_count] so leaders only isolate followers when needed.
        self._inflight: dict[tuple[int, str], list[Any]] = {}

        # Observability counters
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.expirations = 0
        self.coalesced = 0
        self.bypasses = 0

    @property
    def max_entries(self) -> int:
        return self._max_entries_override or default_max_entries()

    def _read_value(self, value: Any, *, copy: bool | None = None) -> Any:
        should_copy = self.copy_on_read if copy is None else copy
        return _clone(value) if should_copy else value

    def _drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._weight -= entry.weight

    def get(
        self, key: str, *, force_refresh: bool = False, copy: bool | None = None
    ) -> tuple[bool, Any]:
        if force_refresh or not cache_enabled():
            with self._lock:
                self.bypasses += 1
            return False, None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return False, None
            if entry.expires_at <= now:
                self._drop(key)
                self.expirations += 1
                self.misses += 1
                return False, None
            self._entries.move_to_end(key)
            self.hits += 1
            val = entry.value
        return True, self._read_value(val, copy=copy)

    def _store(
        self, key: str, value: Any, ttl_seconds: float, *, copy: bool | None = None
    ) -> Any:
        if ttl_seconds <= 0 or not cache_enabled():
            return value
        cap, weigh = self._budget or (0, None)
        weight = weigh(value) if weigh is not None else 0
        if weigh is not None and weight > cap:
            self.delete(key)
            return value
        should_copy = self.copy_on_read if copy is None else copy
        stored = _clone(value) if should_copy else value
        expires_at = time.monotonic() + ttl_seconds
        limit = self.max_entries
        with self._lock:
            self._drop(key)
            self._entries[key] = _Entry(stored, expires_at, weight)
            self._weight += weight
            while self._entries and (
                len(self._entries) > limit or (weigh is not None and self._weight > cap)
            ):
                _, evicted = self._entries.popitem(last=False)
                self._weight -= evicted.weight
                self.evictions += 1
        return stored

    def set(
        self, key: str, value: Any, ttl_seconds: float, *, copy: bool | None = None
    ) -> None:
        self._store(key, value, ttl_seconds, copy=copy)

    def get_or_set(
        self,
        key: str,
        factory: Callable[[], T],
        ttl_seconds: float,
        *,
        force_refresh: bool = False,
    ) -> T:
        hit, cached = self.get(key, force_refresh=force_refresh)
        if hit:
            return cached
        result = factory()
        if ttl_seconds > 0 and cache_enabled():
            self.set(key, result, ttl_seconds)
        return result

    async def get_or_set_async(
        self,
        key: str,
        factory: Callable[[], Awaitable[T]],
        ttl_seconds: float,
        *,
        force_refresh: bool = False,
        copy: bool | None = None,
    ) -> T:
        """Async lookup with Singleflight coalescing for concurrent misses on the same key."""
        should_copy = self.copy_on_read if copy is None else copy
        use_cache = cache_enabled()
        if not force_refresh and use_cache:
            hit, cached = self.get(key, copy=should_copy)
            if hit:
                return cached
        elif force_refresh:
            with self._lock:
                self.bypasses += 1

        loop = asyncio.get_running_loop()
        flight_key = (id(loop), key)

        if not force_refresh:
            existing = self._inflight.get(flight_key)
            if existing is not None and not existing[0].done():
                existing[1] += 1
                with self._lock:
                    self.coalesced += 1
                result = await asyncio.shield(existing[0])
                return self._read_value(result, copy=should_copy)

        future: asyncio.Future[Any] = loop.create_future()
        flight = [future, 0]
        if not force_refresh:
            self._inflight[flight_key] = flight

        try:
            result = await factory()
            stored = (
                self._store(key, result, ttl_seconds, copy=should_copy)
                if (use_cache and ttl_seconds > 0)
                else result
            )
            if not future.done():
                # Isolate followers if leader may mutate result and _store did not already clone it.
                shared = _clone(result) if (flight[1] > 0 and should_copy and stored is result) else stored
                future.set_result(shared)
            return result
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
                # Prevent "Future exception was never retrieved" if no follower awaited it
                future.exception()
            raise
        finally:
            if self._inflight.get(flight_key) is flight:
                self._inflight.pop(flight_key, None)

    def delete(self, key: str) -> None:
        with self._lock:
            self._drop(key)

    def invalidate_prefix(self, prefix: str) -> int:
        with self._lock:
            victim_keys = [k for k in self._entries if k.startswith(prefix)]
            for key in victim_keys:
                self._drop(key)
            return len(victim_keys)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._weight = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                **({"weight": self._weight, "max_weight": self._budget[0]} if self._budget else {}),
                "namespace": self.namespace,
                "enabled": cache_enabled(),
                "size": len(self._entries),
                "max_entries": self.max_entries,
                "hits": self.hits,
                "misses": self.misses,
                "coalesced": self.coalesced,
                "bypasses": self.bypasses,
                "evictions": self.evictions,
                "expirations": self.expirations,
                "hit_rate": round(self.hits / total, 4) if total else 0.0,
            }
