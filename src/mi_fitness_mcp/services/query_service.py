"""Query service: reads the local database and builds the analyses exposed by MCP, REST and CLI."""

import base64
import calendar
import itertools
import json
import math
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from typing import Any, TypeVar

from mi_fitness_mcp.cache import (
    TTLCache,
    cache_enabled,
    local_today_str,
    make_cache_key,
    ttl_for_date_range,
)
from mi_fitness_mcp.constants import (
    AGGREGATIONS,
    GRANULARITIES,
    HEART_RATE_ZONES,
    MAX_SQLITE_LIMIT,
    METRIC_UNITS,
    OPTIONAL_BODY_FIELDS,
    SERIES_METRICS,
    SYNC_LOOKBACK_DAYS,
)
from mi_fitness_mcp.reporting import timezone_name
from mi_fitness_mcp.services.sleep_metrics import (
    SLEEP_WAKE_DATE_BASIS,
    aggregate_sleep_days,
    classify_sleep_session,
    normalize_is_nap,
)
from mi_fitness_mcp.storage import Database, validate_date
from mi_fitness_mcp.storage.schema import TABLES
from mi_fitness_mcp.storage.sleep import (
    _parse_usable_stages,
    _validate_sleep_row,
    select_main_sleep,
)
from mi_fitness_mcp.storage.sleep import (
    usable_sleep_stages as usable_sleep_stages,
)

T = TypeVar("T")
_SLEEP_BASE_COLS = (
    "sleep_id",
    "start_at",
    "end_at",
    "duration_minutes",
    "time_asleep_minutes",
    "time_awake_minutes",
    "sleep_score",
    "is_nap",
)
_SLEEP_STAGE_ORDER = ("deep", "rem", "light", "awake")
RAW_SAMPLE_COLUMNS = {
    "activity_samples": ("date", "timestamp", "bucket_start", "sid", "steps", "distance_m", "active_kcal"),
    "heart_rate": ("timestamp", "bpm", "sample_type"),
    "spo2": ("timestamp", "spo2_pct"),
    "stress": ("timestamp", "stress_score", "level"),
    "abnormal_heart_beat": ("event_id", "start_at", "end_at", "duration_seconds"),
}
ACTIVITY_SAMPLE_GRANULARITIES = ("30m", "hour", "minute")
HEART_RATE_SAMPLE_TYPES = ("resting", "active", "passive", "workout")
STRESS_LEVELS = ("low", "medium", "high")
BODY_MEASUREMENT_FIELDS = ("weight_kg", *OPTIONAL_BODY_FIELDS)
_WORKOUT_COLS = (
    "workout_id",
    "activity_type",
    "start_at",
    "end_at",
    "duration_minutes",
    "distance_m",
    "calories_kcal",
    "avg_heart_rate_bpm",
    "max_heart_rate_bpm",
    "avg_pace_sec_per_km",
    "max_pace_sec_per_km",
    "total_steps",
)


def aggregate_sleep_stages(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse fragmented per-interval sleep segments into totals per canonical stage."""
    totals: dict[str, int] = {}
    for seg in stages:
        if not isinstance(seg, dict):
            continue
        st = seg.get("stage")
        mins = int(seg.get("minutes") or 0)
        if st and mins > 0:
            totals[st] = totals.get(st, 0) + mins

    ordered = [
        {"stage": st, "minutes": totals[st]}
        for st in _SLEEP_STAGE_ORDER
        if st in totals
    ]
    for st, mins in totals.items():
        if st not in _SLEEP_STAGE_ORDER:
            ordered.append({"stage": st, "minutes": mins})
    return ordered


def _date(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d")


def _day(dt: datetime) -> str:
    return dt.date().isoformat()


def _valid_iso_day(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _validate_range(start_date: str, end_date: str) -> None:
    validate_date(start_date, "start_date")
    validate_date(end_date, "end_date")
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")


def metric_evidence(
    start: str, end: str, unit: str, observed_days: int, data_through: str | None,
) -> dict[str, Any]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    days = (last - first).days + 1
    today = date.fromisoformat(local_today_str())
    closed = min(days, max(0, (today - first).days))
    ongoing = int(first <= today <= last)
    observed = min(observed_days, closed + ongoing)
    complete = min(closed, observed - int(bool(ongoing and data_through == today.isoformat())))
    coverage = {
        "days_in_range": days, "observed_days": observed, "missing_days": closed - complete,
        "ratio": complete / closed if closed else 0.0,
    }
    if closed != days:
        coverage.update(complete_days=complete, in_progress_days=ongoing, future_days=days - closed - ongoing,
                        denominator_days=closed)
    historical = (today - last).days > 1
    reference = last if historical else today
    age = (reference - date.fromisoformat(data_through)).days if data_through else None
    quality = _quality_label(coverage)
    if coverage.get("future_days") == coverage["days_in_range"]:
        completeness = "future"
    elif not coverage["observed_days"]:
        completeness = "empty"
    elif coverage.get("complete_days") is not None and coverage.get("denominator_days", 0) > 0:
        completeness = "complete" if coverage["missing_days"] == 0 else "partial"
    else:
        eligible = coverage["days_in_range"] - coverage.get("not_applicable_days", 0)
        completeness = "complete" if coverage["observed_days"] == eligible else "partial"
    is_stale = first <= today and not historical and (age is None or age > 1 or age < 0)
    freshness = (
        "future"
        if coverage.get("future_days") == coverage["days_in_range"]
        else ("historical" if historical else ("stale" if is_stale else "fresh"))
    )
    ev = {"start_date": start, "end_date": end, "data_through": data_through, "unit": unit,
          "staleness_days": age, "stale": is_stale, "freshness": freshness,
          "completeness": completeness,
          "coverage": coverage, "quality": quality,
          "includes_in_progress_day": bool(ongoing and data_through == today.isoformat())}
    if not observed:
        ev["source"] = "none"
    elif unit in ("steps", "steps/day"):
        ev["source"] = "device_recorded"
    return ev


def _quality_label(coverage: dict) -> str:
    if coverage.get("future_days") == coverage["days_in_range"]:
        return "future"
    if not coverage["observed_days"]:
        return "empty"
    if coverage.get("in_progress_days") and not coverage["missing_days"]:
        return "in_progress"
    eligible = coverage["days_in_range"] - coverage.get("not_applicable_days", 0)
    return "complete" if coverage["observed_days"] == eligible else "partial"


def field_coverage(total: int, observed: int) -> dict:
    return {"total_records": total, "observed_records": observed, "missing_records": total - observed,
            "ratio": observed / total if total else None}


def workout_cutoff() -> date:
    """Last date for which even an empty result can be final."""
    return date.fromisoformat(local_today_str()) - timedelta(days=SYNC_LOOKBACK_DAYS)


def workout_evidence(
    start: str, end: str, unit: str, synced: set[str] | None, recorded: set[str], observed: set[str],
    *, total: int, measured: int, additive: bool = True, grace_synced: bool = False, failed_days: int = 0,
) -> dict:
    """Closed days without a session prove a zero total, never a latest/min/max reading."""
    empty = synced - recorded if synced is not None else set()
    days = observed | empty if additive else observed
    ev = metric_evidence(start, end, unit, len(days), max(days, default=None))
    cov = ev["coverage"]
    eligible = cov.get("denominator_days", cov["days_in_range"])
    if synced is not None:
        cov.update(synced_days=len(synced), synced_empty_days=len(empty))
        cutoff = workout_cutoff()
        mature = min(eligible, max(0, (cutoff - date.fromisoformat(start)).days + 1))
        grace = eligible - mature
        if grace or cov.get("in_progress_days"):
            complete = sum(d <= cutoff.isoformat() for d in days)
            cov.update(grace_days=grace, denominator_days=mature, complete_days=complete,
                       provisional_recorded_days=len(observed) - sum(d <= cutoff.isoformat() for d in observed),
                       observed_days=complete, missing_days=mature - complete,
                       ratio=complete / mature if mature else 0.0)
            if (synced or days or (grace_synced and not mature)) and (
                not mature or days and cutoff.isoformat() <= max(days) <= local_today_str()
            ):
                ev["stale"] = False
                ev["freshness"] = "fresh"
            elif not synced and not days and not cov.get("future_days"):
                # Never-synced grace window has no evidence of freshness or absence.
                ev["stale"] = True
                ev["freshness"] = "unknown"
            eligible = mature
    if not additive and empty:
        denominator = cov.get("denominator_days", cov["days_in_range"]) - len(empty)
        missing = cov["missing_days"] - len(empty)
        cov.update(not_applicable_days=len(empty), denominator_days=denominator, missing_days=missing,
                   ratio=(denominator - missing) / denominator if denominator else 0.0)
    ev["quality"] = _quality_label(cov)
    provisional_recorded = int(cov.get("provisional_recorded_days") or 0)
    if cov.get("future_days") == cov["days_in_range"]:
        ev["completeness"] = "future"
    elif not cov["observed_days"]:
        if total > 0 and measured > 0 and provisional_recorded > 0:
            ev["completeness"] = "in_progress" if not cov["missing_days"] else "partial"
        else:
            ev["completeness"] = "empty"
    else:
        # denominator_days already excludes confirmed rest days for non-additive readings.
        denom = cov.get("denominator_days", cov["days_in_range"])
        ev["completeness"] = "complete" if denom > 0 and cov["observed_days"] >= denom else "partial"
    ev["field_coverage"] = field_coverage(total, measured)
    if not total and synced is None:
        ev["source"] = "no_matching_records"
    elif not total:
        proven = eligible > 0 and len(synced) == eligible and not cov.get("future_days")
        if proven:
            ev["source"] = "synced_empty"
        elif synced:
            ev["source"] = "partial_sync"
        elif grace_synced and not eligible and not cov.get("future_days"):
            ev["source"] = "upload_grace"
            ev["quality"] = "in_progress"
            ev["completeness"] = "in_progress"
            ev["freshness"] = "unknown"
        else:
            ev["source"] = "no_sync_evidence"
        if proven and (cov.get("grace_days") or cov.get("in_progress_days")):
            ev.update(quality="in_progress", note="仅已确认日期为零；近期日期仍可补传，不代表全期无运动。")
    elif not measured:
        # A recent sync can confirm the session, not the freshness of a missing field.
        field_ev = metric_evidence(start, end, unit, 0, None)
        ev.update(source="field_missing", quality="empty", data_through=None,
                  stale=field_ev["stale"], freshness="unknown" if field_ev["stale"] else field_ev["freshness"],
                  staleness_days=None, includes_in_progress_day=False)
    elif measured < total:
        ev.update(source="device_recorded", quality="partial")
    else:
        ev["source"] = "device_recorded"
        if (cov.get("grace_days") or cov.get("in_progress_days")) and not cov["missing_days"]:
            ev["quality"] = "in_progress"
        elif not cov["observed_days"] and provisional_recorded > 0:
            ev["quality"] = "partial"
    if measured < total:
        name = "热量" if unit.startswith("kcal") else "距离"
        ev["note"] = f"仅统计有{name}记录的运动" if measured else f"运动未记录{name}"
    if failed_days:
        cov["failed_sync_days"] = failed_days
        ev.update(quality="partial", completeness="partial")
        ev["note"] = (ev.get("note", "") + f" 有 {failed_days} 天同步未完成，仅显示已保存记录。").strip()
        if not total:
            ev["source"] = "partial_sync"
    return ev


def workout_total(values: Iterable[float], evidence: dict) -> float | None:
    """An empty sum is zero only with proof of no sessions, never for missing fields."""
    if not evidence["field_coverage"]["observed_records"]:
        return 0 if evidence["source"] == "synced_empty" else None
    total = sum(values)
    return round(total / 1000, 3) if evidence["unit"] == "km" else round(total, 2)


def main_sleep_by_day(sessions: list[dict], field: str = "time_asleep_minutes") -> dict[str, int]:
    """Mean per wake date, after resolving overlaps and excluding naps."""
    nights: dict[str, list[float]] = {}
    for session in sessions:
        val = session.get(field)
        end_at = session.get("end_at")
        if (
            not isinstance(end_at, str)
            or len(end_at) < 10
            or isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or val < 0
        ):
            continue
        nights.setdefault(end_at[:10], []).append(val)
    return {day: round(sum(v) / len(v)) for day, v in nights.items()}


def _validate_limit(limit: int | None) -> None:
    if limit is None:
        return
    if type(limit) is not int:
        raise ValueError("limit must be a non-negative integer")
    if limit < 0:
        raise ValueError("limit must not be negative")
    if limit > MAX_SQLITE_LIMIT:
        raise ValueError("limit exceeds the SQLite integer range")


def _cursor_scope(start_date: str, end_date: str, where: dict[str, Any] | None) -> str:
    import hashlib

    raw = json.dumps(
        {"s": start_date, "e": end_date, "w": where or {}},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def encode_cursor(
    data_type: str, time_value: str, rowid: int, *, scope: str | None = None
) -> str:
    body: dict[str, Any] = {"v": 1, "dt": data_type, "t": time_value, "r": rowid}
    if scope is not None:
        body["s"] = scope
    payload = json.dumps(
        body,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(
    token: Any, expected_data_type: str, *, expected_scope: str | None = None
) -> tuple[str, int]:
    if not isinstance(token, str) or not token or len(token) > 512:
        raise ValueError("Invalid pagination cursor")
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid pagination cursor") from exc
    if (
        not isinstance(obj, dict)
        or type(obj.get("v")) is not int
        or obj["v"] != 1
        or obj.get("dt") != expected_data_type
        or not isinstance(obj.get("t"), str)
        or not obj["t"]
        or type(obj.get("r")) is not int
        or obj["r"] < 0
        or obj["r"] > MAX_SQLITE_LIMIT
    ):
        raise ValueError("Invalid pagination cursor")
    if expected_scope is not None and (not isinstance(obj.get("s"), str) or obj["s"] != expected_scope):
        raise ValueError("Pagination cursor does not match the current query range or filters")
    return obj["t"], obj["r"]


def encode_activity_cursor(
    granularity: str, day: str, epoch: int, tie: str, *, scope: str
) -> str:
    """Rowid-independent keyset cursor for activity_samples across minute/30m/hour granularities."""
    body = {"v": 2, "dt": "activity_samples", "g": granularity, "d": day, "e": int(epoch), "k": tie, "s": scope}
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_activity_cursor(
    token: Any, expected_granularity: str, *, expected_scope: str
) -> tuple[str, int, str]:
    if not isinstance(token, str) or not token or len(token) > 512:
        raise ValueError("Invalid pagination cursor")
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid pagination cursor") from exc
    if (
        not isinstance(obj, dict)
        or type(obj.get("v")) is not int
        or obj["v"] != 2
        or obj.get("dt") != "activity_samples"
        or obj.get("g") != expected_granularity
        or not isinstance(obj.get("d"), str)
        or len(obj["d"]) != 10
        or type(obj.get("e")) is not int
        or obj["e"] < -MAX_SQLITE_LIMIT - 1
        or obj["e"] > MAX_SQLITE_LIMIT
        or not isinstance(obj.get("k"), str)
        or not obj["k"]
    ):
        raise ValueError("Invalid pagination cursor")
    try:
        validate_date(obj["d"], "cursor")
    except ValueError as exc:
        raise ValueError("Invalid pagination cursor") from exc
    if not isinstance(obj.get("s"), str) or obj["s"] != expected_scope:
        raise ValueError("Pagination cursor does not match the current query range or granularity")
    return obj["d"], obj["e"], obj["k"]


def _bucket(day: str, granularity: str) -> str:
    if granularity == "week":
        dt = date.fromisoformat(day)
        return (dt - timedelta(days=dt.weekday())).isoformat()
    return day[:7] + "-01" if granularity == "month" else day


def _combine(values: list[float], how: str) -> float:
    if how == "sum":
        return sum(values)
    if how == "avg":
        return round(sum(values) / len(values), 2)
    if how == "min":
        return min(values)
    if how == "max":
        return max(values)
    if how == "latest":
        return values[-1]
    raise ValueError(f"aggregation 必须是 {AGGREGATIONS} 之一")


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def _pct_change(current: float | None, previous: float | None) -> float | None:
    if current is None or not previous:
        return None
    return round((current - previous) / abs(previous) * 100, 1)


_QUERY_CACHE_BYTES = 32 * 1024 * 1024
_QS_INSTANCE_SEQ = itertools.count(1)
_PINNED_CACHE_VERSIONS: ContextVar[dict[int, str] | None] = ContextVar(
    "mi_fitness_pinned_cache_versions", default=None
)


def _estimate_query_weight(value: Any) -> int:
    """Fast O(1)/bounded memory weight estimate to prevent OOM pinning in QueryService._cache."""
    if value is None or isinstance(value, (bool, int, float)):
        return 32
    if isinstance(value, (str, bytes)):
        return len(value) + 48
    if isinstance(value, list):
        n = len(value)
        if n == 0:
            return 64
        sample = value[0]
        if isinstance(sample, dict):
            per = max(128, len(sample) * 96)
            nested_stages = sample.get("stages")
            if isinstance(nested_stages, list):
                per += len(nested_stages) * 96
        else:
            per = 64
        return 64 + n * per
    if isinstance(value, dict):
        return 128 + sum(64 + _estimate_query_weight(v) for v in itertools.islice(value.values(), 32))
    if isinstance(value, tuple):
        return 64 + sum(_estimate_query_weight(v) for v in value)
    if isinstance(value, set):
        return 64 + len(value) * 64
    return 128


class QueryService:
    """Reads fitness data for one account from the local database."""

    def __init__(self, db: Database, user_id: str):
        self.db = db
        self.user_id = user_id
        self._instance_id = next(_QS_INSTANCE_SEQ)
        self._cache = TTLCache("query", budget=(_QUERY_CACHE_BYTES, _estimate_query_weight))
        self._clear_epoch = 0

    def clear_cache(self) -> None:
        self._cache.clear()
        self._clear_epoch += 1

    def cache_stats(self) -> dict[str, Any]:
        return self._cache.stats()

    def _cache_version(self, *, unpinned: bool = False) -> str:
        if not unpinned:
            pinned = _PINNED_CACHE_VERSIONS.get()
            if pinned is not None and self._instance_id in pinned:
                return pinned[self._instance_id]
        token_fn = getattr(self.db, "cache_token", None)
        if token_fn is None:
            return f"0.{timezone_name()}.{local_today_str()}"
        write_seq, data_ver = token_fn()
        return f"{write_seq}.{data_ver}.{timezone_name()}.{local_today_str()}"

    @contextmanager
    def _pin_cache_version(self) -> Iterator[None]:
        """Pin cache_token() once across a compound read to avoid redundant PRAGMA round-trips."""
        current = _PINNED_CACHE_VERSIONS.get()
        if current is not None and self._instance_id in current:
            yield
            return
        version = self._cache_version(unpinned=True)
        updated = {**(current or {}), self._instance_id: version}
        token = _PINNED_CACHE_VERSIONS.set(updated)
        try:
            yield
        finally:
            _PINNED_CACHE_VERSIONS.reset(token)

    @contextmanager
    def _report_snapshot(self) -> Iterator[None]:
        """Pin both the report's SQLite view and the matching cache generation."""
        with self._pin_cache_version(), self.db._read_snapshot() as conn:
            # BEGIN is deferred. Establish a read before accepting even a warm subquery.
            conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            if self._cache_version() == self._cache_version(unpinned=True):
                yield
                return
            # A commit raced the first read. Neither generation is safe to reuse.
            versions = dict(_PINNED_CACHE_VERSIONS.get() or {})
            versions[self._instance_id] = f"snapshot-{next(_QS_INSTANCE_SEQ)}"
            token = _PINNED_CACHE_VERSIONS.set(versions)
            try:
                yield
            finally:
                _PINNED_CACHE_VERSIONS.reset(token)

    def _cached(
        self,
        operation: str,
        params: dict[str, Any],
        end_date: str | None,
        factory: Callable[[], T],
        *,
        force_refresh: bool = False,
    ) -> T:
        key = make_cache_key("query", self.user_id, self._cache_version(), operation, params)
        ttl = ttl_for_date_range(end_date)
        return self._cache.get_or_set(key, factory, ttl, force_refresh=force_refresh)

    def _range_parts(
        self, operation: str, start: str, end: str, read: Callable[[str, str], T],
        *, data_type: str, force_refresh: bool,
    ) -> list[T]:
        """Reuse interior months of sliding windows; keep short and very wide reads single-pass."""
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        # Bound the number of queries/cache entries even for a 0001..9999 request.
        if not (
            180 <= (last - first).days + 1 <= 3660 and cache_enabled()
            # A forced report cannot reuse monthly blocks. Only the multi-zone
            # summary benefits from bounded chunks on a fresh scan.
            and (not force_refresh or operation == "heart_rate_summary")
            and data_type in ("heart_rate", "spo2", "stress") and self.db.has_time_index(data_type)
        ):
            return [self._cached(
                operation, {"s": start, "e": end}, end, lambda: read(start, end),
                force_refresh=force_refresh,
            )]

        version, epoch = self._cache_version(), self._clear_epoch
        parts = []
        while True:
            stop = min(last, first.replace(day=calendar.monthrange(first.year, first.month)[1]))
            a, b = first.isoformat(), stop.isoformat()
            key = make_cache_key("query", self.user_id, version, operation, (a, b, epoch))
            parts.append(self._cache.get_or_set(
                key, lambda a=a, b=b: read(a, b), ttl_for_date_range(b), force_refresh=force_refresh,
            ))
            if stop == last:
                break
            first = stop + timedelta(days=1)
        # A writer may have committed between reads. Never return a mix of
        # versions or publish old blocks under the new version's key.
        if self._cache_version(unpinned=True) != version:
            return [read(start, end)]
        return parts

    # ----------------------------------------------------------- plain readers

    def get_daily_summaries(
        self, start_date: str, end_date: str, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        """每日活动。多台设备同日记录取各列最大值，避免手环+手表的步数重复累加。"""
        _validate_range(start_date, end_date)

        return self._cached(
            "daily_summaries",
            {"s": start_date, "e": end_date},
            end_date,
            lambda: self.db.daily_activity_days(self.user_id, start_date, end_date),
            force_refresh=force_refresh,
        )

    def get_activity_sample_rows(
        self,
        start_date: str,
        end_date: str,
        limit: int | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Minute-level deduplicated intraday step & calorie samples in chronological UTC order."""
        _validate_range(start_date, end_date)
        _validate_limit(limit)

        def _compute() -> list[dict[str, Any]]:
            return self.db.activity_samples_page(
                self.user_id,
                start_date,
                end_date,
                granularity="minute",
                limit=limit,
            )["items"]

        if limit is None or limit > 2000:
            return _compute()
        return self._cached(
            "activity_sample_rows",
            {"s": start_date, "e": end_date, "l": limit},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_activity_samples(
        self,
        start_date: str,
        end_date: str,
        *,
        granularity: str = "30m",
        limit: int | None = None,
        cursor: str | None = None,
        force_refresh: bool = False,
        default_minute_limit: bool = True,
        include_total: bool = True,
    ) -> dict[str, Any]:
        """Intraday steps, distance and active calories at 30m, hour, or minute granularity.

        All granularities support DST-chronological ordering and rowid-independent cursor pagination.
        """
        _validate_range(start_date, end_date)
        if granularity not in ACTIVITY_SAMPLE_GRANULARITIES:
            raise ValueError(f"granularity must be one of {ACTIVITY_SAMPLE_GRANULARITIES}")
        _validate_limit(limit)

        effective_limit = (
            (500 if (limit is None and default_minute_limit) else limit)
            if granularity == "minute"
            else limit
        )
        scope = _cursor_scope(start_date, end_date, {"granularity": granularity})
        after = (
            decode_activity_cursor(cursor, granularity, expected_scope=scope)
            if cursor is not None
            else None
        )

        total_ttl = ttl_for_date_range(end_date)

        def _compute() -> dict[str, Any]:
            token_fn = getattr(self.db, "cache_token", None)
            token_before = token_fn() if (include_total and token_fn is not None) else None
            total_cache_key = (
                make_cache_key(
                    "query",
                    self.user_id,
                    f"{token_before[0]}.{token_before[1]}",
                    "activity_intraday_total",
                    {"s": start_date, "e": end_date, "g": granularity},
                )
                if include_total and token_before is not None
                else None
            )
            cached_total_hit = False
            cached_total: int | None = None
            if include_total and after is not None and not force_refresh and total_cache_key is not None:
                cached_total_hit, cached_total = self._cache.get(total_cache_key, copy=False)
            page = self.db.activity_samples_page(
                self.user_id,
                start_date,
                end_date,
                granularity=granularity,
                limit=effective_limit,
                after=after,
                include_total=include_total,
                cached_total=cached_total if cached_total_hit else None,
                expected_cache_token=token_before if cached_total_hit else None,
            )
            total_available = page.get("total_available")
            if (
                include_total
                and total_available is not None
                and total_cache_key is not None
                and not cached_total_hit
                and token_fn is not None
                and token_fn() == token_before
            ):
                self._cache.set(total_cache_key, total_available, total_ttl, copy=False)
            next_key = page["next_key"]
            next_cursor = (
                encode_activity_cursor(granularity, next_key[0], next_key[1], next_key[2], scope=scope)
                if next_key is not None
                else None
            )
            items = page["items"]
            has_more = bool(page["has_more"])
            result: dict[str, Any] = {
                "granularity": granularity,
                "start_date": start_date,
                "end_date": end_date,
                "unit": {"steps": "steps", "distance_m": "m", "active_kcal": "kcal"},
                "items": items,
                "count": len(items),
                "has_more": has_more,
                "truncated": has_more,
                "next_cursor": next_cursor,
            }
            if total_available is not None:
                result["total_available"] = total_available
            return result

        # Never pin unbounded or large multi-year responses into QueryService._cache.
        if effective_limit is None or effective_limit > 2000:
            return _compute()
        return self._cached(
            "activity_intraday",
            {
                "s": start_date,
                "e": end_date,
                "g": granularity,
                "l": effective_limit,
                "c": cursor,
                "t": include_total,
            },
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    @staticmethod
    def _sleep_padded_bounds(start_date: str, end_date: str) -> tuple[str, str]:
        # Include neighbouring nights across offsets (-12 to +14); clamp at the calendar edges.
        first = date.fromisoformat(start_date).toordinal()
        last = date.fromisoformat(end_date).toordinal()
        return date.fromordinal(max(1, first - 2)).isoformat(), date.fromordinal(min(date.max.toordinal(), last + 2)).isoformat()

    def _sleep_inputs(self, start: str, end: str) -> list[dict[str, Any]]:
        # Only for the interval resolver / select_main_sleep. Both already parse
        # and validate stages. Never expose raw stage JSON via detail endpoints.
        lower, upper = self._sleep_padded_bounds(start, end)
        return self.db.query("sleep", self.user_id, lower, upper, columns=(*_SLEEP_BASE_COLS, "stages"))

    def get_sleep_sessions(
        self,
        start_date: str,
        end_date: str,
        include_naps: bool = True,
        *,
        include_stages: bool = True,
        compact_stages: bool = False,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)

        def _compute() -> list[dict[str, Any]]:
            cols = (*_SLEEP_BASE_COLS, "stages") if include_stages else _SLEEP_BASE_COLS
            sessions = []
            for record in self.db.query(
                "sleep", self.user_id, start_date, end_date, columns=cols
            ):
                is_nap = normalize_is_nap(record.get("is_nap"))
                session: dict[str, Any] = {
                    "sleep_id": record.get("sleep_id"),
                    "start_at": record.get("start_at"),
                    "end_at": record.get("end_at"),
                    "duration_minutes": record.get("duration_minutes"),
                    "time_asleep_minutes": record.get("time_asleep_minutes"),
                    "time_awake_minutes": record.get("time_awake_minutes"),
                    "sleep_score": record.get("sleep_score"),
                    "is_nap": is_nap,
                    "sleep_type": classify_sleep_session({"is_nap": is_nap}),
                }
                if include_stages and record.get("stages"):
                    stages, pairs = _parse_usable_stages(record["stages"], record["duration_minutes"])
                    if stages is not None:
                        check = _validate_sleep_row(session, _preparsed_stages=pairs)
                        if check["stage_mismatch"]:
                            session["stage_mismatch"] = True
                        if stages:
                            session["stages"] = aggregate_sleep_stages(stages) if compact_stages else stages
                sessions.append(session)
            return sessions

        all_sessions = self._cached(
            "sleep_sessions",
            {
                "s": start_date,
                "e": end_date,
                "n": True,
                "st": include_stages,
                "c": compact_stages,
            },
            end_date,
            _compute,
            force_refresh=force_refresh,
        )
        if include_naps:
            return all_sessions
        return [s for s in all_sessions if s.get("is_nap") is False]

    def _workout_sync_health(self, start: str, end: str, check_grace: bool) -> tuple[bool, int]:
        if start > end:
            return False, 0
        failed = self.db.failed_sync_days(self.user_id, "workouts", start, end)
        grace = check_grace and bool(self.db.synced_days(self.user_id, "workouts", start, end, closed_only=False))
        return grace, len(failed)

    def _workout_days(self, start: str, end: str, *, force_refresh: bool) -> tuple[dict, set[str]]:
        return self._cached(
            "workout_days", {"s": start, "e": end}, end,
            lambda: self.db.period_workout_stats(self.user_id, start, end),
            force_refresh=force_refresh,
        )

    def get_workouts(
        self,
        start_date: str,
        end_date: str,
        activity_types: list[str] | None = None,
        min_duration: int | None = None,
        min_distance_km: float | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)
        if min_duration is not None and (type(min_duration) is not int or min_duration < 0):
            raise ValueError("min_duration must be a non-negative integer")
        if min_distance_km is not None and (
            isinstance(min_distance_km, bool)
            or not isinstance(min_distance_km, (int, float))
            or not math.isfinite(min_distance_km)
            or min_distance_km < 0
        ):
            raise ValueError("min_distance_km must be a non-negative number")
        def _compute() -> list[dict[str, Any]]:
            wanted = {t.lower() for t in activity_types or []}
            workouts = []
            for record in self.db.query(
                "workouts", self.user_id, start_date, end_date, columns=_WORKOUT_COLS
            ):
                if wanted and record["activity_type"].lower() not in wanted:
                    continue
                if min_duration and (record.get("duration_minutes") or 0) < min_duration:
                    continue
                if min_distance_km and (record.get("distance_m") or 0) / 1000 < min_distance_km:
                    continue
                workouts.append({key: record.get(key) for key in _WORKOUT_COLS})
            return workouts

        return self._cached(
            "workouts",
            {
                "s": start_date,
                "e": end_date,
                "t": sorted(t.lower() for t in activity_types) if activity_types else None,
                "md": min_duration,
                "mk": min_distance_km,
            },
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def summarize_workouts(
        self, start: str, end: str, workouts: list[dict], *, filtered: bool, count_only: bool,
    ) -> dict:
        # Exclude future-dated workouts from summary aggregations and evidence.
        through = min(end, local_today_str())
        visible = [] if start > through else [w for w in workouts if w["start_at"][:10] <= through]
        # No match for a filter does not prove an empty workout day.
        synced = None if filtered or start > through else set(self.db.synced_days(self.user_id, "workouts", start, through))
        grace_synced, failed = self._workout_sync_health(start, through, synced is not None and not synced and not visible)
        days = {w["start_at"][:10] for w in visible}
        n = len(visible)

        def evidence(unit: str, known: list[dict]) -> dict:
            observed = {w["start_at"][:10] for w in known}
            return workout_evidence(
                start, end, unit, synced, days, observed, total=n, measured=len(known), grace_synced=grace_synced, failed_days=failed
            )

        fields = {"count": evidence("sessions", visible)}
        result = {"count": n, "evidence": fields, "count_scope": "matching_records"}
        if count_only:
            return result
        by_type: dict[str, int] = {}
        for w in visible:
            key = w["activity_type"] or "unknown"
            by_type[key] = by_type.get(key, 0) + 1
        result["by_type"] = by_type
        for key, column, unit in (("total_duration_minutes", "duration_minutes", "min"),
                                  ("total_distance_km", "distance_m", "km"),
                                  ("total_calories_kcal", "calories_kcal", "kcal")):
            known = [w for w in visible if w[column] is not None]
            fields[key] = evidence(unit, known)
            result[key] = workout_total((w[column] for w in known), fields[key])
        return result

    def get_body_measurements(
        self,
        start_date: str,
        end_date: str,
        metrics: list[str] | None = None,
        latest_only: bool = False,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)
        if metrics is not None:
            invalid = sorted(set(metrics) - set(BODY_MEASUREMENT_FIELDS))
            if invalid:
                raise ValueError(f"Unsupported body measurement metrics: {', '.join(invalid)}")

        def _compute() -> list[dict[str, Any]]:
            if metrics:
                valid = {"weight_kg", *OPTIONAL_BODY_FIELDS}
                selected = tuple(dict.fromkeys(("timestamp", *(m for m in metrics if m in valid))))
            else:
                selected = ("timestamp", "weight_kg", *OPTIONAL_BODY_FIELDS)

            read = self.db.query_latest if latest_only else self.db.query
            rows = read(
                "body_measurements",
                self.user_id,
                start_date,
                end_date,
                columns=selected,
            )
            measurements = []
            for record in rows:
                item: dict[str, Any] = {"timestamp": record["timestamp"]}
                if "weight_kg" in record:
                    item["weight_kg"] = record["weight_kg"]
                for k in OPTIONAL_BODY_FIELDS:
                    if k in record and record[k] is not None:
                        item[k] = record[k]
                if metrics:
                    item = {k: v for k, v in item.items() if k == "timestamp" or k in metrics}
                measurements.append(item)
            return measurements

        return self._cached(
            "body_measurements",
            {
                "s": start_date,
                "e": end_date,
                "m": sorted(set(metrics)) if metrics else None,
                "l": latest_only,
            },
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_heart_rate_samples(
        self,
        start_date: str,
        end_date: str,
        sample_type: str | None = None,
        limit: int | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)
        _validate_limit(limit)
        if sample_type is not None and sample_type not in HEART_RATE_SAMPLE_TYPES:
            raise ValueError(f"sample_type must be one of {HEART_RATE_SAMPLE_TYPES}")
        def _compute() -> list[dict[str, Any]]:
            where = {"sample_type": sample_type} if sample_type else None
            return self.db.query(
                "heart_rate",
                self.user_id,
                start_date,
                end_date,
                where=where,
                limit=limit,
                columns=RAW_SAMPLE_COLUMNS["heart_rate"],
            )

        if limit is None or limit > 2000:
            return _compute()
        return self._cached(
            "heart_rate_samples",
            {"s": start_date, "e": end_date, "t": sample_type, "l": limit},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_spo2_samples(
        self,
        start_date: str,
        end_date: str,
        limit: int | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)
        _validate_limit(limit)
        def _compute() -> list[dict[str, Any]]:
            return self.db.query(
                "spo2",
                self.user_id,
                start_date,
                end_date,
                limit=limit,
                columns=RAW_SAMPLE_COLUMNS["spo2"],
            )

        if limit is None or limit > 2000:
            return _compute()
        return self._cached(
            "spo2_samples",
            {"s": start_date, "e": end_date, "l": limit},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_stress_samples(
        self,
        start_date: str,
        end_date: str,
        level: str | None = None,
        limit: int | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)
        _validate_limit(limit)
        if level is not None and level not in STRESS_LEVELS:
            raise ValueError(f"level must be one of {STRESS_LEVELS}")
        def _compute() -> list[dict[str, Any]]:
            where = {"level": level} if level else None
            return self.db.query(
                "stress",
                self.user_id,
                start_date,
                end_date,
                where=where,
                limit=limit,
                columns=RAW_SAMPLE_COLUMNS["stress"],
            )

        if limit is None or limit > 2000:
            return _compute()
        return self._cached(
            "stress_samples",
            {"s": start_date, "e": end_date, "lv": level, "l": limit},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_abnormal_heart_beat_events(
        self,
        start_date: str,
        end_date: str,
        limit: int | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        _validate_range(start_date, end_date)
        _validate_limit(limit)
        def _compute() -> list[dict[str, Any]]:
            return self.db.query(
                "abnormal_heart_beat",
                self.user_id,
                start_date,
                end_date,
                limit=limit,
                columns=RAW_SAMPLE_COLUMNS["abnormal_heart_beat"],
            )

        if limit is None or limit > 2000:
            return _compute()
        return self._cached(
            "abnormal_hr_events",
            {"s": start_date, "e": end_date, "l": limit},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_sample_page(
        self,
        data_type: str,
        start_date: str,
        end_date: str,
        *,
        where: dict[str, Any] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Keyset-paginated read for dense raw sample tables (zero OFFSET scans)."""
        if data_type not in RAW_SAMPLE_COLUMNS:
            raise ValueError(f"Unsupported sample data type: {data_type}")
        _validate_range(start_date, end_date)
        _validate_limit(limit)
        if data_type == "heart_rate" and where and "sample_type" in where:
            st = where["sample_type"]
            if st is not None and st not in HEART_RATE_SAMPLE_TYPES:
                raise ValueError(f"sample_type must be one of {HEART_RATE_SAMPLE_TYPES}")
        if data_type == "stress" and where and "level" in where:
            lv = where["level"]
            if lv is not None and lv not in STRESS_LEVELS:
                raise ValueError(f"level must be one of {STRESS_LEVELS}")
        scope = _cursor_scope(start_date, end_date, where)
        after = decode_cursor(cursor, data_type, expected_scope=scope) if cursor is not None else None
        table = TABLES[data_type]
        columns = RAW_SAMPLE_COLUMNS[data_type]

        def _compute() -> dict[str, Any]:
            if limit is None or limit == MAX_SQLITE_LIMIT:
                fetch_limit = None
            elif limit == 0:
                fetch_limit = 1
            else:
                fetch_limit = limit + 1

            def count_rows() -> int:
                return self.db.count(data_type, self.user_id, start_date, end_date, where=where)

            total = None
            with self.db._read_snapshot():
                rows = self.db.query(
                    data_type,
                    self.user_id,
                    start_date,
                    end_date,
                    where=where,
                    limit=fetch_limit,
                    columns=columns,
                    after=after,
                    include_rowid=True,
                )
                has_more = limit is not None and len(rows) > limit
                if has_more:
                    # The first SELECT fixes the SQLite snapshot. Never mix it with
                    # a total cached before a concurrent commit, or cache it as newer.
                    if self._cache_version(unpinned=True) != self._cache_version():
                        total = count_rows()
                    else:
                        total = self._cached(
                            f"sample_count:{data_type}", {"s": start_date, "e": end_date, "w": where},
                            end_date, count_rows, force_refresh=force_refresh,
                        )
            page = rows[:limit] if has_more else rows
            next_cursor: str | None = None
            if has_more and page:
                last = page[-1]
                next_cursor = encode_cursor(data_type, last[table.time_col], last["_cursor_rowid"], scope=scope)
            items = [{k: v for k, v in row.items() if k != "_cursor_rowid"} for row in page]
            return {
                "items": items,
                "count": len(items),
                "has_more": has_more,
                "next_cursor": next_cursor,
                **({"total_available": total} if has_more else {}),
            }

        with self._pin_cache_version():
            if limit is None or limit > 2000:
                return _compute()
            return self._cached(
                f"sample_page:{data_type}",
                {"s": start_date, "e": end_date, "w": where, "l": limit, "c": cursor},
                end_date,
                _compute,
                force_refresh=force_refresh,
            )

    def get_data_coverage(
        self, data_types: list[str] | None = None, *, force_refresh: bool = False, include_fields: bool = False,
        start_date: str | None = None, end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        if data_types is not None:
            if not data_types:
                raise ValueError("data_types must not be empty")
            if set(data_types) - TABLES.keys():
                raise ValueError("Unsupported data types; choose from: " + ", ".join(TABLES))
        window = None
        if start_date is not None or end_date is not None:
            if start_date is None or end_date is None:
                raise ValueError("Provide both start_date and end_date, or neither")
            _validate_range(start_date, end_date)
            # A future-only range has an empty intersection with the reporting calendar.
            window = start_date, min(end_date, local_today_str())

        def read() -> list[dict[str, Any]]:
            rows = self.db.get_data_coverage(self.user_id, data_types, include_fields=include_fields, window=window)
            if window:
                eligible = max(0, (date.fromisoformat(window[1]) - date.fromisoformat(window[0])).days + 1)
                for row in rows:
                    sync = row["sync"]
                    synced = sync["synced_days"]
                    if not eligible:
                        status = "future"
                    elif sync.get("failed_days"):
                        status = "partial"
                    elif not synced:
                        status = "unknown"
                    else:
                        status = "complete" if synced == eligible else "partial"
                    sync.update(eligible_days=eligible, status=status)
            return rows

        return self._cached(
            "data_coverage",
            {"t": sorted(data_types) if data_types else None, "fields": include_fields, "window": window},
            end_date,
            read,
            force_refresh=force_refresh,
        )

    # ------------------------------------------------------------ time series

    def get_metric_series(
        self,
        metric: str,
        start_date: str,
        end_date: str,
        granularity: str = "day",
        aggregation: str | None = None,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """任意指标的时间序列。aggregation 缺省时用指标自然的方式（步数求和、心率取平均…）。"""
        series, _ = self.get_metric_series_with_evidence(
            metric, start_date, end_date, granularity, aggregation, force_refresh=force_refresh,
        )
        return series

    def get_metric_series_with_evidence(
        self,
        metric: str,
        start_date: str,
        end_date: str,
        granularity: str = "day",
        aggregation: str | None = None,
        *,
        force_refresh: bool = False,
        include_day_mean: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Build the series and its observed-day coverage from the same daily values."""
        _validate_range(start_date, end_date)
        if metric not in SERIES_METRICS:
            raise ValueError(f"metric 必须是 {sorted(SERIES_METRICS)} 之一")
        if granularity not in GRANULARITIES:
            raise ValueError(f"granularity 必须是 {GRANULARITIES} 之一")
        if aggregation is not None and aggregation not in AGGREGATIONS:
            raise ValueError(f"aggregation 必须是 {AGGREGATIONS} 之一")

        data_type, column, natural = SERIES_METRICS[metric]
        how = aggregation or natural
        day_mean = how == "avg" and (
            data_type == "heart_rate" or (granularity != "day" and (include_day_mean or data_type == "sleep"))
        )

        def _compute() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            is_resting = metric == "resting_heart_rate"
            daily_how = natural
            if (
                (granularity == "day" and metric != "max_heart_rate")
                or (data_type == "workouts" and how in ("min", "max", "latest"))
                or (data_type != "daily_activity" and natural != "sum" and how in ("min", "max", "latest"))
            ):
                daily_how = how
            unit = METRIC_UNITS[metric]
            if (natural == "sum" or metric in ("sleep_minutes", "total_sleep_minutes", "nap_sleep_minutes")) and granularity != "day" and how == "avg":
                unit += "/day"

            # Keep the requested end in the evidence, not in the data read. Device clocks can run ahead.
            through = min(end_date, local_today_str())
            fields = {}
            if data_type == "workouts":
                with self._report_snapshot():
                    daily, evidence, fields = self._workout_series(
                        column, start_date, end_date, daily_how, granularity, unit, force_refresh=force_refresh,
                    )
                evidence.update(aggregation=how, daily_aggregation=daily_how)
            else:
                daily = self._daily_values(
                    data_type, column, daily_how, start_date, through,
                    is_resting=is_resting, metric_name=metric, force_refresh=force_refresh,
                ) if start_date <= through else []
                evidence = metric_evidence(start_date, end_date, unit, len(daily), daily[-1][0] if daily else None)
            if day_mean:
                # A one-day partial week must not weigh like seven observed days.
                usable = daily and evidence.get("source") not in ("field_missing", "partial_sync")
                evidence["day_mean"] = _combine([v for _, v in daily], "avg") if usable else None
                if usable and evidence.get("includes_in_progress_day"):
                    today_s = local_today_str()
                    closed_vals = [v for d, v in daily if d < today_s]
                    evidence["closed_day_mean"] = _combine(closed_vals, "avg") if closed_vals else None
                    evidence["day_mean_includes_in_progress_day"] = True
            elif granularity == "day" and daily and evidence.get("includes_in_progress_day"):
                today_s = local_today_str()
                closed_vals = [v for d, v in daily if d < today_s]
                evidence["closed_day_mean"] = _combine(closed_vals, "avg") if closed_vals else None
                evidence["day_mean_includes_in_progress_day"] = True
            if metric == "sleep_minutes":
                evidence.update(aggregation="mean_main_sleep_by_wake_date", sleep_scope="main", wake_date_basis=SLEEP_WAKE_DATE_BASIS)
            elif metric == "total_sleep_minutes":
                evidence.update(aggregation="sum_all_sleep_net_by_wake_date", sleep_scope="total", wake_date_basis=SLEEP_WAKE_DATE_BASIS)
            elif metric == "nap_sleep_minutes":
                evidence.update(aggregation="sum_nap_sleep_net_by_wake_date", sleep_scope="nap", wake_date_basis=SLEEP_WAKE_DATE_BASIS)
            if data_type == "heart_rate":
                evidence.update(source=("resting" if is_resting else "all_samples") if daily else "none",
                                daily_aggregation=daily_how, aggregation=how, quality=_quality_label(evidence["coverage"]))
                if how == "avg":
                    if daily_how == "max":
                        evidence.update(aggregation="mean_of_daily_maxima", weighting="day")
                    elif is_resting or granularity != "day":
                        evidence.update(aggregation="mean_of_daily_means", weighting="day")
                    else:
                        evidence.update(aggregation="mean_of_samples", weighting="sample")

            if granularity == "day":
                points = [{"date": d, "value": _round(v, 2)} for d, v in daily]
                if fields:
                    for p in points:
                        p["field_coverage"] = field_coverage(*fields.get(p["date"], (0, 0)))
                return points, evidence

            buckets: dict[str, list[float]] = {}
            for day, value in daily:
                buckets.setdefault(_bucket(day, granularity), []).append(value)
            points = []
            for key, values in sorted(buckets.items()):
                if key in fields and not fields[key][1]:
                    continue  # Empty synced days must not manufacture a zero for missing sessions.
                day = date.fromisoformat(key)
                if granularity == "week":
                    stop = date.fromordinal(min(day.toordinal() + 6, date.max.toordinal()))
                else:
                    stop = day.replace(day=calendar.monthrange(day.year, day.month)[1])
                first_day = max(key, start_date)
                last_day = min(stop.isoformat(), through)
                if data_type == "workouts" and key not in fields:
                    # With no sessions these points are confirmed rest days. A
                    # subset of them is not evidence of a zero for the bucket.
                    span = (date.fromisoformat(last_day) - date.fromisoformat(first_day)).days + 1
                    if len(values) < span:
                        continue
                points.append({
                    "date": key, "start_date": first_day, "end_date": last_day,
                    "observed_days": len(values), "value": _round(_combine(values, how), 2),
                })
                if fields and evidence["field_coverage"]["missing_records"]:
                    points[-1]["field_coverage"] = field_coverage(*fields.get(key, (0, 0)))
            return points, evidence

        return self._cached(
            "metric_series",
            {"m": metric, "s": start_date, "e": end_date, "g": granularity, "a": aggregation, "mean": day_mean},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def _workout_series(
        self, column: str, start: str, end: str, how: str, granularity: str, unit: str, *, force_refresh: bool,
    ) -> tuple[list[tuple[str, float]], dict, dict]:
        through = min(end, local_today_str())
        rows, synced = self._workout_days(start, through, force_refresh=force_refresh) if start <= through else ({}, set())
        if how == "sum":
            values = dict.fromkeys(synced - rows.keys(), 0)
            values.update((d, r[column]) for d, r in rows.items() if r[column] is not None)
        else:
            values = dict(self._daily_values("workouts", column, how, start, through, force_refresh=force_refresh)) if rows else {}
        total = sum(r["sessions"] for r in rows.values())
        # Duration is measured even when a device omitted calories.
        measured_key = "kcal_count" if column == "calories_kcal" else "sessions"
        measured = total if measured_key == "sessions" else sum(r[measured_key] for r in rows.values())
        grace_synced, failed = self._workout_sync_health(start, through, not synced and not rows)
        ev = workout_evidence(start, end, unit, synced, set(rows), values.keys() & rows.keys(),
                              total=total, measured=measured, additive=how == "sum", grace_synced=grace_synced, failed_days=failed)
        fields = {}
        if measured < total or granularity != "day":
            # Track real sessions (including measured zero) separately from rest days.
            for day, row in rows.items():
                counts = fields.setdefault(_bucket(day, granularity), [0, 0])
                counts[0] += row["sessions"]
                counts[1] += row[measured_key]
            if measured < total and how == "latest":
                # A missing last session must not promote an earlier day's value to "latest".
                last = {_bucket(day, granularity): day for day in rows}
                values = {d: v for d, v in values.items() if last.get(_bucket(d, granularity)) in values}
        return sorted(values.items()), ev, fields

    def _daily_values(
        self,
        data_type: str,
        column: str,
        how: str,
        start_date: str,
        end_date: str,
        *,
        is_resting: bool = False,
        metric_name: str | None = None,
        force_refresh: bool = False,
    ) -> list[tuple[str, float]]:
        if data_type == "daily_activity":
            return [
                (s["date"], s[column])
                for s in self.get_daily_summaries(
                    start_date, end_date, force_refresh=force_refresh
                )
                if s[column] is not None
            ]
        if data_type == "sleep" and column == "time_asleep_minutes":
            sessions = self._sleep_inputs(start_date, end_date)
            if metric_name in ("total_sleep_minutes", "nap_sleep_minutes"):
                days = aggregate_sleep_days(sessions, start_date=start_date, end_date=end_date)
                if metric_name == "total_sleep_minutes":
                    return [(d["date"], d["total_sleep_minutes"]) for d in days if d["has_sleep"] and d["total_sleep_minutes"] is not None]
                return [(d["date"], d["nap_sleep_minutes"]) for d in days if d["nap_count"] > 0 and d["nap_sleep_minutes"] is not None]
            mains = [s for s in sessions if classify_sleep_session(s) == "main"]
            selected = [
                s for s in select_main_sleep(mains)
                if start_date <= str(s.get("end_at") or "")[:10] <= end_date
            ]
            return sorted(main_sleep_by_day(selected).items())
        if how == "latest":
            where = {"sample_type": "resting"} if is_resting else None
            params = {"t": data_type, "c": column, "s": start_date, "e": end_date, "resting": is_resting}
            time_col = TABLES[data_type].time_col
            rows = self._cached(
                "daily_latest", params, end_date,
                lambda: self.db.query_latest(
                    data_type, self.user_id, start_date, end_date,
                    where=where, columns=(time_col, column), daily_metric=column,
                ),
                force_refresh=force_refresh,
            )
            return [
                (r[time_col][:10], r[column])
                for r in rows
                if r[column] is not None and _valid_iso_day(str(r[time_col])[:10])
            ]

        return [
            (r["bucket"], r["sum"] / r["count"] if data_type == "heart_rate" and how == "avg" else r[how])
            for r in self._daily_stats(
                data_type, column, start_date, end_date, is_resting=is_resting, force_refresh=force_refresh,
            )
        ]

    def _daily_stats(
        self, data_type: str, column: str, start_date: str, end_date: str,
        *, is_resting: bool = False, force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Share unrounded counts and sums with reports, not just chart averages."""
        first, last = start_date, end_date
        if not force_refresh and data_type in ("heart_rate", "spo2", "stress") and cache_enabled():
            end = date.fromisoformat(end_date)
            if (end - date.fromisoformat(start_date)).days >= 85:
                first = start_date[:8] + "01"
                last = end.replace(day=calendar.monthrange(end.year, end.month)[1]).isoformat()

        def read(a: str, b: str) -> list[dict[str, Any]]:
            return self.db.aggregate(
                data_type, self.user_id, a, b, column,
                where={"sample_type": "resting"} if is_resting else None, group="day",
            )

        parts = self._range_parts(
            f"daily_stats:{data_type}:{column}:{is_resting}", first, last, read,
            data_type=data_type, force_refresh=force_refresh,
        )
        return [
            r for rows in parts for r in rows
            if r["count"] and start_date <= r["bucket"] <= end_date and _valid_iso_day(r["bucket"])
        ]

    # ------------------------------------------------------------- analytics

    def get_heart_rate_summary(
        self, start_date: str, end_date: str, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """逐日静息/平均/最高心率，以及整段时间在各心率区间的分钟占比。"""
        _validate_range(start_date, end_date)
        through = min(end_date, local_today_str())
        if start_date > through:
            return {
                "days": [],
                "overall": self.db.heart_rate_overall([]),
                "zone_samples": {name: 0 for name, _, _ in HEART_RATE_ZONES},
            }
        def _compute() -> dict[str, Any]:
            parts = self._range_parts(
                "heart_rate_summary", start_date, through,
                lambda a, b: self.db.heart_rate_summary_data(self.user_id, a, b, HEART_RATE_ZONES),
                data_type="heart_rate", force_refresh=force_refresh,
            )
            if len(parts) == 1:
                return parts[0]
            return {
                "days": [day for part in parts for day in part["days"]],
                "overall": self.db.heart_rate_overall([part["overall"] for part in parts]),
                "zone_samples": {
                    name: sum(part["zone_samples"][name] for part in parts)
                    for name, _, _ in HEART_RATE_ZONES
                },
            }

        with self._pin_cache_version():
            return self._cached(
                "heart_rate_summary_merged",
                {"s": start_date, "e": through},
                through,
                _compute,
                force_refresh=force_refresh,
            )
