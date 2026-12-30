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

import hashlib
import json
import math
import os
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from mi_fitness_mcp.reporting import local_today_str as local_today_str

if TYPE_CHECKING:
    import asyncio

T = TypeVar("T")

_FALSY = {"0", "false", "no", "off"}
_READONLY_CACHE_READS: ContextVar[bool] = ContextVar("mi_fitness_readonly_cache_reads", default=False)


@contextmanager
def readonly_cache_reads() -> Iterator[None]:
    """Skip defensive deep copies inside read-only internal analytics/serialization scopes."""
    if _READONLY_CACHE_READS.get():
        yield
        return
    token = _READONLY_CACHE_READS.set(True)
    try:
        yield
    finally:
        _READONLY_CACHE_READS.reset(token)


def cache_enabled() -> bool:
    raw = os.environ.get("MI_FITNESS_CACHE_ENABLED", "1").strip().lower()
    return raw not in _FALSY


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, val)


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


def ttl_for_date_range(end_date: str | None, *, today: str | None = None) -> float:
    """Return long TTL for immutable past ranges (end_date < today), short TTL otherwise."""
    ref_today = today or local_today_str()
    if isinstance(end_date, str) and end_date and end_date < ref_today:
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
    if isinstance(value, set):
        return {_clone(item) for item in value}
    return value


@dataclass
class _Entry:
    value: Any
    expires_at: float
    weight: int = 0


@dataclass(slots=True)
class _Flight:
    task: asyncio.Task[tuple[Any, Any]]
    waiters: int = 1
    max_waiters: int = 1


class TTLCache:
    """Thread-safe bounded LRU + TTL cache with async Singleflight coalescing."""

    def __init__(
        self,
        namespace: str,
        max_entries: int | None = None,
        *,
        copy_on_read: bool = True,
        budget: tuple[int, Callable[[Any], int]] | None = None,
        ignore_env_disable: bool = False,
    ):
        self.namespace = namespace
        self._max_entries_override = max_entries
        self.copy_on_read = copy_on_read
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._budget = budget
        self._ignore_env_disable = ignore_env_disable
        self._weight = 0
        self._clear_epoch = 0
        self._key_epochs: dict[str, int] = {}
        self._lock = threading.Lock()
        # Per-loop inflight flights tracked via WeakKeyDictionary so closed loops never leak.
        self._inflight: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, _Flight]
        ] = weakref.WeakKeyDictionary()
        self._refresh_inflight: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, _Flight]
        ] = weakref.WeakKeyDictionary()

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

    def _should_copy(self, copy: bool | None) -> bool:
        if copy is not None:
            return copy
        return self.copy_on_read and not _READONLY_CACHE_READS.get()

    def _read_value(self, value: Any, *, copy: bool | None = None) -> Any:
        return _clone(value) if self._should_copy(copy) else value

    def _drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._weight -= entry.weight

    def _detach_inflight_locked(self, key: str | None = None, prefix: str | None = None) -> None:
        for registry in (self._inflight, self._refresh_inflight):
            for flights in registry.values():
                if key is not None:
                    flights.pop(key, None)
                elif prefix is not None:
                    for k in [k for k in flights if k.startswith(prefix)]:
                        flights.pop(k, None)
                else:
                    flights.clear()

    def _is_enabled(self) -> bool:
        return self._ignore_env_disable or cache_enabled()

    def get(
        self, key: str, *, force_refresh: bool = False, copy: bool | None = None
    ) -> tuple[bool, Any]:
        if force_refresh or not self._is_enabled():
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

    def _epoch_for_locked(self, key: str) -> tuple[int, int]:
        return (self._clear_epoch, self._key_epochs.get(key, 0))

    def _bump_key_epoch_locked(self, key: str) -> None:
        if len(self._key_epochs) >= 4096 and key not in self._key_epochs:
            self._clear_epoch += 1
            self._key_epochs.clear()
        else:
            self._key_epochs[key] = self._key_epochs.get(key, 0) + 1

    def _store(
        self,
        key: str,
        value: Any,
        ttl_seconds: float,
        *,
        copy: bool | None = None,
        expected_epoch: tuple[int, int] | None = None,
        bump_epoch: bool = False,
    ) -> Any:
        if ttl_seconds <= 0 or not self._is_enabled():
            return value
        cap, weigh = self._budget or (0, None)
        weight = weigh(value) if weigh is not None else 0
        if weigh is not None and weight > cap:
            with self._lock:
                if expected_epoch is None or self._epoch_for_locked(key) == expected_epoch:
                    self._drop(key)
                    if bump_epoch:
                        self._bump_key_epoch_locked(key)
                        self._detach_inflight_locked(key=key)
            return value
        should_copy = self._should_copy(copy)
        stored = _clone(value) if should_copy else value
        now = time.monotonic()
        expires_at = now + ttl_seconds
        limit = self.max_entries
        with self._lock:
            if expected_epoch is not None and self._epoch_for_locked(key) != expected_epoch:
                return value
            if bump_epoch:
                self._bump_key_epoch_locked(key)
                self._detach_inflight_locked(key=key)
            self._drop(key)
            # Only sweep expired entries when approaching entry/byte limits instead of O(N) on every insert.
            if len(self._entries) >= limit or (weigh is not None and self._weight + weight > cap):
                expired_keys = [k for k, e in self._entries.items() if e.expires_at <= now]
                for ek in expired_keys:
                    self._drop(ek)
                    self.expirations += 1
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
        with self._lock:
            start_epoch = self._epoch_for_locked(key)
        result = factory()
        if ttl_seconds > 0 and self._is_enabled():
            self._store(
                key,
                result,
                ttl_seconds,
                expected_epoch=start_epoch,
                bump_epoch=force_refresh,
            )
        return result

    async def get_or_set_async(
        self,
        key: str,
        factory: Callable[[], Awaitable[T]],
        ttl_seconds: float,
        *,
        force_refresh: bool = False,
        coalesce_refresh: bool = False,
        copy: bool | None = None,
    ) -> T:
        """Async lookup with cancellation-safe Singleflight coalescing for concurrent misses."""
        should_copy = self._should_copy(copy)
        use_cache = self._is_enabled()
        if not use_cache:
            with self._lock:
                self.bypasses += 1
            return await factory()
        if force_refresh and not coalesce_refresh:
            with self._lock:
                self.bypasses += 1
                start_epoch = self._epoch_for_locked(key)
            result = await factory()
            if ttl_seconds > 0:
                self._store(
                    key, result, ttl_seconds, copy=should_copy,
                    expected_epoch=start_epoch, bump_epoch=True,
                )
            else:
                with self._lock:
                    if self._epoch_for_locked(key) == start_epoch:
                        self._drop(key)
                        self._bump_key_epoch_locked(key)
                        self._detach_inflight_locked(key=key)
            return result

        import asyncio

        loop = asyncio.get_running_loop()
        registry = self._refresh_inflight if force_refresh else self._inflight
        now = time.monotonic()
        hit = False
        val: Any = None
        with self._lock:
            if force_refresh:
                self.bypasses += 1
            else:
                entry = self._entries.get(key)
                if entry is not None:
                    if entry.expires_at > now:
                        self._entries.move_to_end(key)
                        self.hits += 1
                        val = entry.value
                        hit = True
                    else:
                        self._drop(key)
                        self.expirations += 1
                        self.misses += 1
                else:
                    self.misses += 1
            if not hit:
                flight = registry.get(loop, {}).get(key)
                if flight is not None and not flight.task.done():
                    flight.waiters += 1
                    flight.max_waiters = max(flight.waiters, flight.max_waiters)
                    self.coalesced += 1
                else:
                    flight = None
                    start_epoch = self._epoch_for_locked(key)
        if hit:
            return self._read_value(val, copy=should_copy)

        is_leader = flight is None
        if flight is None:
            async def _run_flight() -> tuple[Any, Any]:
                val = await factory()
                stored = self._store(
                    key, val, ttl_seconds, copy=should_copy,
                    expected_epoch=start_epoch, bump_epoch=force_refresh,
                )
                return val, stored

            # Eager task factories can call _store synchronously inside create_task().
            task = loop.create_task(_run_flight())
            flight = _Flight(task=task)
            with self._lock:
                if not task.done() and self._epoch_for_locked(key) == start_epoch:
                    flights = registry.setdefault(loop, {})
                    current = flights.get(key)
                    if current is None or current.task.done():
                        flights[key] = flight

            def _on_done(done_task: asyncio.Task[tuple[Any, Any]]) -> None:
                with self._lock:
                    cur_flights = registry.get(loop)
                    if cur_flights is not None and cur_flights.get(key) is flight:
                        cur_flights.pop(key, None)
                if not done_task.cancelled():
                    done_task.exception()

            task.add_done_callback(_on_done)

        try:
            result, stored = await asyncio.shield(flight.task)
        finally:
            cancel_task = False
            with self._lock:
                flight.waiters -= 1
                if flight.waiters == 0 and not flight.task.done():
                    cancel_task = True
                    cur_flights = registry.get(loop)
                    if cur_flights is not None and cur_flights.get(key) is flight:
                        cur_flights.pop(key, None)
            if cancel_task:
                flight.task.cancel()

        if is_leader:
            if not should_copy:
                return result
            if stored is not result:
                return result
            return _clone(result) if flight.max_waiters > 1 else result
        return self._read_value(stored, copy=should_copy)

    def delete(self, key: str) -> None:
        with self._lock:
            self._bump_key_epoch_locked(key)
            self._drop(key)
            self._detach_inflight_locked(key=key)

    def invalidate_prefix(self, prefix: str) -> int:
        with self._lock:
            self._clear_epoch += 1
            self._key_epochs.clear()
            victim_keys = [k for k in self._entries if k.startswith(prefix)]
            for key in victim_keys:
                self._drop(key)
            self._detach_inflight_locked(prefix=prefix)
            return len(victim_keys)

    def clear(self) -> None:
        with self._lock:
            self._clear_epoch += 1
            self._key_epochs.clear()
            self._entries.clear()
            self._weight = 0
            self._detach_inflight_locked()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                **(
                    {
                        "weight": self._weight,
                        "max_weight": self._budget[0],
                        "bytes_used": self._weight,
                        "max_bytes": self._budget[0],
                    }
                    if self._budget
                    else {}
                ),
                "namespace": self.namespace,
                "enabled": self._is_enabled(),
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
