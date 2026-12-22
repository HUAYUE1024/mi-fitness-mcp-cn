"""Mi Fitness records records."""


import contextlib
import contextvars
import json
import math
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from functools import cache
from sys import getsizeof
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError

_JSON_DECODE = json.JSONDecoder().decode

_READONLY_FETCH_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mi_fitness_readonly_fetch", default=False
)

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

    def _timestamp_to_datetime(self, timestamp: Any, zone_offset: Any = 0) -> datetime:
        if isinstance(zone_offset, bool):
            raise InvalidRecordError("invalid_timestamp", field="zone_offset", expected="offset in seconds", received=zone_offset)
        try:
            tz = _tz_for_offset(int(zone_offset or 0))
        except (TypeError, ValueError, OverflowError):
            raise InvalidRecordError("invalid_timestamp", field="zone_offset", expected="offset in seconds", received=zone_offset) from None
        if isinstance(timestamp, bool):
            raise InvalidRecordError("invalid_timestamp", field="time", expected="Unix timestamp", received=timestamp)
        try:
            return datetime.fromtimestamp(int(timestamp), tz=tz)
        except (TypeError, ValueError, OverflowError, OSError):
            raise InvalidRecordError("invalid_timestamp", field="time", expected="Unix timestamp", received=timestamp) from None

    def _optional_timestamp_datetime(self, timestamp: int | None, zone_offset: Any) -> datetime | None:
        if timestamp is None:
            return None
        try:
            return self._timestamp_to_datetime(timestamp, zone_offset)
        except InvalidRecordError:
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
