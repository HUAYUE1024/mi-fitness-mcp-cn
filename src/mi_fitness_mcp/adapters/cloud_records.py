"""Mi Fitness records records."""


import contextlib
import contextvars
import json
import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from functools import cache
from sys import getsizeof
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError

_JSON_DECODE = json.JSONDecoder().decode

_READONLY_FETCH_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mi_fitness_readonly_fetch", default=False
)

_ALLOWED_DIAGNOSTIC_REASONS = frozenset({
    "upstream_empty",
    "empty_value",
    "sentinel_value",
    "out_of_range",
    "ambiguous_offset_duplicate",
    "missing_timestamp",
    "invalid_timestamp",
    "invalid_order",
    "invalid_field",
    "invalid_json",
    "pagination_incomplete",
    "stored_but_filtered",
})


@dataclass
class SyncDiagnostics:
    """Privacy-safe per-chunk sync counters (never stores payloads, secrets, or user IDs)."""

    data_type: str
    requested_start: str
    requested_end: str
    reporting_timezone: str = "UTC"
    fetch_start: str | None = None
    fetch_end: str | None = None
    request_timezone: str | None = None
    pages_fetched: int = 0
    upstream_records: int = 0
    parsed_records: int = 0
    skipped_records: int = 0
    filtered_records: int = 0
    reason_counts: dict[str, int] = field(default_factory=dict)

    def record_fetch_window(self, start_date: str, end_date: str, request_tz: str | None) -> None:
        if self.fetch_start is None or start_date < self.fetch_start:
            self.fetch_start = start_date
        if self.fetch_end is None or end_date > self.fetch_end:
            self.fetch_end = end_date
        if request_tz:
            self.request_timezone = request_tz

    def record_page(self, count: int) -> None:
        self.pages_fetched += 1
        self.upstream_records += max(0, int(count))

    def record_upstream_fallback(self, count: int) -> None:
        if self.pages_fetched == 0:
            self.upstream_records += max(0, int(count))

    def record_parsed(self, count: int = 1) -> None:
        self.parsed_records += max(0, int(count))

    def record_skip(self, reason: str, *, fatal: bool = True) -> None:
        if reason not in _ALLOWED_DIAGNOSTIC_REASONS:
            raise ValueError(f"Unknown diagnostic reason: {reason}")
        self.reason_counts[reason] = self.reason_counts.get(reason, 0) + 1
        if fatal:
            self.skipped_records += 1
        elif reason != "upstream_empty":
            self.filtered_records += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "data_type": self.data_type,
            "requested_range": {"start_date": self.requested_start, "end_date": self.requested_end},
            "fetch_range": (
                {"start_date": self.fetch_start, "end_date": self.fetch_end}
                if self.fetch_start and self.fetch_end
                else None
            ),
            "reporting_timezone": self.reporting_timezone,
            "request_timezone": self.request_timezone,
            "pages_fetched": self.pages_fetched,
            "upstream_records": self.upstream_records,
            "parsed_records": self.parsed_records,
            "skipped_records": self.skipped_records,
            "filtered_records": self.filtered_records,
            "reason_counts": dict(sorted(self.reason_counts.items())),
        }


_SYNC_DIAG_CTX: contextvars.ContextVar[SyncDiagnostics | None] = contextvars.ContextVar(
    "mi_fitness_sync_diagnostics", default=None
)


def active_sync_diagnostics() -> SyncDiagnostics | None:
    return _SYNC_DIAG_CTX.get()


@contextlib.contextmanager
def collect_sync_diagnostics(
    data_type: str,
    requested_start: str,
    requested_end: str,
    *,
    reporting_timezone: str = "UTC",
) -> Iterator[SyncDiagnostics]:
    diag = SyncDiagnostics(
        data_type=data_type,
        requested_start=requested_start,
        requested_end=requested_end,
        reporting_timezone=reporting_timezone,
    )
    token = _SYNC_DIAG_CTX.set(diag)
    try:
        yield diag
    finally:
        _SYNC_DIAG_CTX.reset(token)


def _padded_date_window(
    start_date: str, end_date: str, *, before_days: int = 1, after_days: int = 1
) -> tuple[str, str]:
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    fetch_start = (first - timedelta(days=min(before_days, (first - date.min).days))).isoformat()
    fetch_end = (last + timedelta(days=min(after_days, (date.max - last).days))).isoformat()
    return fetch_start, fetch_end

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


def raw_page_weight(value: Any, cap: int) -> int:
    if not isinstance(value, list):  # Health flags are not cloud pages.
        return 0
    # Charge every item conservatively (exact full-page walk, zero sampling)
    # while caching repeated dict key sizes and scalar sizes to avoid millions of getsizeof calls.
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


class RecordDecoding:
    def _record_datetime(self, item: dict) -> datetime:
        return self._timestamp_to_datetime(item.get("time", 0), item.get("zone_offset", 0))

    def _require_positive_record_datetime(self, item: dict) -> datetime:
        raw_time = item.get("time")
        if raw_time is None or raw_time == "" or isinstance(raw_time, bool):
            raise InvalidRecordError(
                "invalid_timestamp", field="time", expected="positive Unix timestamp", received=raw_time
            )
        try:
            ts = int(raw_time)
        except (TypeError, ValueError, OverflowError):
            raise InvalidRecordError(
                "invalid_timestamp", field="time", expected="positive Unix timestamp", received=raw_time
            ) from None
        if ts <= 0:
            raise InvalidRecordError(
                "invalid_timestamp", field="time", expected="positive Unix timestamp", received=raw_time
            )
        return self._timestamp_to_datetime(ts, item.get("zone_offset", 0))

    @staticmethod
    def _parse_value(item: dict) -> dict[str, Any]:
        raw = item.get("value")
        if raw == "":
            return {}
        if isinstance(raw, str):
            try:
                raw = _JSON_DECODE(raw)
            except (ValueError, RecursionError):
                raise InvalidRecordError("invalid_json", field="value", expected="JSON object", received=raw) from None
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise InvalidRecordError("invalid_value_type", field="value", expected="object", received=raw)
        return raw

    @staticmethod
    def _validate_zone_offset(zone_offset: Any) -> timezone:
        if isinstance(zone_offset, bool):
            raise InvalidRecordError("invalid_timestamp", field="zone_offset", expected="offset in seconds", received=zone_offset)
        try:
            return _tz_for_offset(int(zone_offset or 0))
        except (TypeError, ValueError, OverflowError):
            raise InvalidRecordError("invalid_timestamp", field="zone_offset", expected="offset in seconds", received=zone_offset) from None

    def _timestamp_to_datetime(self, timestamp: Any, zone_offset: Any = 0) -> datetime:
        tz = self._validate_zone_offset(zone_offset)
        if isinstance(timestamp, bool):
            raise InvalidRecordError("invalid_timestamp", field="time", expected="Unix timestamp", received=timestamp)
        try:
            return datetime.fromtimestamp(int(timestamp), tz=tz)
        except (TypeError, ValueError, OverflowError, OSError):
            raise InvalidRecordError("invalid_timestamp", field="time", expected="Unix timestamp", received=timestamp) from None

    def _item_day_if_known(self, item: dict[str, Any]) -> str | None:
        raw_time = self._optional_int(item.get("time"), strict=False)
        if raw_time is None:
            return None
        try:
            tz = self._validate_zone_offset(item.get("zone_offset", 0))
            return datetime.fromtimestamp(int(raw_time), tz=tz).date().isoformat()
        except (InvalidRecordError, TypeError, ValueError, OverflowError, OSError):
            return None

    def _optional_timestamp_datetime(self, timestamp: int | None, zone_offset: Any) -> datetime | None:
        # Corrupt zone_offset is always a record error, never a silent timestamp skip.
        tz = self._validate_zone_offset(zone_offset)
        if timestamp is None:
            return None
        if isinstance(timestamp, bool):
            return None
        try:
            return datetime.fromtimestamp(int(timestamp), tz=tz)
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def _optional_float(self, value: Any, *, field: str = "value", max_value: float | None = None) -> float | None:
        parsed = self._parse_non_negative_float(value, field=field)
        if not parsed or (max_value is not None and parsed > max_value):
            return None
        return parsed

    def _optional_int(self, value: Any, *, field: str = "value", max_value: int | None = None, strict: bool = True) -> int | None:
        parsed = self._parse_non_negative_int(value, field=field, strict=strict)
        if not parsed or (max_value is not None and parsed > max_value):
            return None
        return parsed

    @classmethod
    def _parse_non_negative_int(cls, value: Any, *, field: str = "value", strict: bool = True) -> int | None:
        parsed = cls._parse_non_negative_float(value, field=field, strict=strict)
        return int(parsed) if parsed is not None else None

    @staticmethod
    def _parse_non_negative_float(value: Any, *, field: str = "value", strict: bool = True) -> float | None:
        if value is None or value == "":
            return None
        try:
            if isinstance(value, bool):
                raise TypeError
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise InvalidRecordError("invalid_field_type", field=field, expected="number", received=value) from None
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
        raise InvalidRecordError("invalid_field_type", field="is_nap", expected="bool|0/1|bool string", received=value)
