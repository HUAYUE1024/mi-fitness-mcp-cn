"""One reporting instant per CLI command, HTTP request or MCP invocation."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

_clock: ContextVar[datetime | None] = ContextVar("reporting_clock", default=None)


def _now(name: str) -> datetime:
    env_tz = (os.getenv("MI_FITNESS_TIMEZONE") or "").strip()
    name = env_tz or (name.strip() if isinstance(name, str) else name)
    if name == "UTC":
        return datetime.now(UTC)
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("无效的报表时区，请使用 IANA 名称，例如 Asia/Shanghai 或 UTC") from None
    return datetime.now(zone)


def local_now() -> datetime:
    return _clock.get() or _now("UTC")


def local_today_str() -> str:
    return local_now().date().isoformat()


def timezone_name() -> str:
    return str(local_now().tzinfo)


def bind_reporting_time(name: str):
    return _clock.set(_now(name))


@contextmanager
def reporting_time(name: str = "UTC"):
    # Capture once: midnight cannot split the cache key, coverage and comparison.
    token = bind_reporting_time(name)
    try:
        yield
    finally:
        _clock.reset(token)
