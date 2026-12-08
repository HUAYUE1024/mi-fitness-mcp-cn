"""Query service: reads the local database and builds the analyses exposed by MCP, REST and CLI."""

import json
from collections.abc import Callable
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import Any, TypeVar

from mi_fitness_mcp.cache import TTLCache, make_cache_key, ttl_for_date_range
from mi_fitness_mcp.constants import (
    AGGREGATIONS,
    GRANULARITIES,
    HEART_RATE_ZONES,
    MAX_SQLITE_LIMIT,
    METRIC_UNITS,
    OPTIONAL_BODY_FIELDS,
    SERIES_METRICS,
)
from mi_fitness_mcp.storage import Database, validate_date
from mi_fitness_mcp.storage.schema import TABLES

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
    "heart_rate": ("timestamp", "bpm", "sample_type"),
    "spo2": ("timestamp", "spo2_pct"),
    "stress": ("timestamp", "stress_score", "level"),
    "abnormal_heart_beat": ("event_id", "start_at", "end_at", "duration_seconds"),
}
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


def _validate_range(start_date: str, end_date: str) -> None:
    validate_date(start_date, "start_date")
    validate_date(end_date, "end_date")
    if start_date > end_date:
        raise ValueError("start_date must not be after end_date")


def metric_evidence(
    start: str, end: str, unit: str, observed_days: int, data_through: str | None,
) -> dict[str, Any]:
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    return {
        "start_date": start, "end_date": end, "data_through": data_through, "unit": unit,
        "coverage": {
            "days_in_range": days, "observed_days": observed_days, "missing_days": days - observed_days,
            "ratio": observed_days / days,
        },
    }


def _validate_limit(limit: int | None) -> None:
    if limit is not None and limit < 0:
        raise ValueError("limit must not be negative")
    if limit is not None and limit > MAX_SQLITE_LIMIT:
        raise ValueError("limit exceeds the SQLite integer range")


def _ts_sort_key(iso: str) -> tuple[int, float, str]:
    """Chronological sort key robust to mixed UTC offsets (westward travel / DST fall-back)."""
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            return (1, dt.timestamp(), iso)
    except (TypeError, ValueError):
        pass
    return (0, 0.0, str(iso or ""))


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


class QueryService:
    """Reads fitness data for one account from the local database."""

    def __init__(self, db: Database, user_id: str):
        self.db = db
        self.user_id = user_id
        self._cache = TTLCache("query")
        self._clear_epoch = 0

    def clear_cache(self) -> None:
        self._cache.clear()
        self._clear_epoch += 1

    def cache_stats(self) -> dict[str, Any]:
        return self._cache.stats()

    def _cache_version(self) -> str:
        token_fn = getattr(self.db, "cache_token", None)
        if token_fn is None:
            return "0"
        write_seq, data_ver = token_fn()
        return f"{write_seq}.{data_ver}"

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
            where = {"is_nap": 0} if not include_naps else None
            sessions = []
            for record in self.db.query(
                "sleep", self.user_id, start_date, end_date, where=where, columns=cols
            ):
                if not include_naps and record.get("is_nap"):
                    continue
                session: dict[str, Any] = {
                    "sleep_id": record.get("sleep_id"),
                    "start_at": record.get("start_at"),
                    "end_at": record.get("end_at"),
                    "duration_minutes": record.get("duration_minutes"),
                    "time_asleep_minutes": record.get("time_asleep_minutes"),
                    "time_awake_minutes": record.get("time_awake_minutes"),
                    "sleep_score": record.get("sleep_score"),
                    "is_nap": bool(record.get("is_nap")),
                }
                if include_stages and record.get("stages"):
                    with suppress(json.JSONDecodeError, TypeError):
                        parsed = json.loads(record["stages"])
                        if isinstance(parsed, list):
                            session["stages"] = (
                                aggregate_sleep_stages(parsed) if compact_stages else parsed
                            )
                sessions.append(session)
            return sessions

        return self._cached(
            "sleep_sessions",
            {
                "s": start_date,
                "e": end_date,
                "n": include_naps,
                "st": include_stages,
                "c": compact_stages,
            },
            end_date,
            _compute,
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

        def _compute() -> list[dict[str, Any]]:
            if metrics:
                valid = {"weight_kg", *OPTIONAL_BODY_FIELDS}
                selected = tuple(dict.fromkeys(("timestamp", *(m for m in metrics if m in valid))))
            else:
                selected = ("timestamp", "weight_kg", *OPTIONAL_BODY_FIELDS)

            rows = self.db.query(
                "body_measurements",
                self.user_id,
                start_date,
                end_date,
                limit=8 if latest_only else None,
                descending=latest_only,
                columns=selected,
            )
            if latest_only and len(rows) > 1:
                rows = [max(rows, key=lambda r: _ts_sort_key(r["timestamp"]))]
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
                "m": list(metrics) if metrics else None,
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

        return self._cached(
            "abnormal_hr_events",
            {"s": start_date, "e": end_date, "l": limit},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_data_coverage(
        self, data_types: list[str] | None = None, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        return self._cached(
            "data_coverage",
            {"t": sorted(data_types) if data_types else None},
            None,
            lambda: self.db.get_data_coverage(self.user_id, data_types),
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
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Build the series and its observed-day coverage from the same daily values."""
        _validate_range(start_date, end_date)
        if metric not in SERIES_METRICS:
            raise ValueError(f"metric 必须是 {sorted(SERIES_METRICS)} 之一")
        if granularity not in GRANULARITIES:
            raise ValueError(f"granularity 必须是 {GRANULARITIES} 之一")
        if aggregation is not None and aggregation not in AGGREGATIONS:
            raise ValueError(f"aggregation 必须是 {AGGREGATIONS} 之一")

        def _compute() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            data_type, column, natural = SERIES_METRICS[metric]
            is_resting = metric == "resting_heart_rate"
            if granularity == "day":
                daily_how = aggregation or natural
            elif (
                data_type != "daily_activity"
                and natural != "sum"
                and aggregation in ("min", "max", "latest")
            ):
                daily_how = aggregation
            else:
                daily_how = natural
            daily = self._daily_values(
                data_type,
                column,
                daily_how,
                start_date,
                end_date,
                is_resting=is_resting,
                force_refresh=force_refresh,
            )
            unit = "steps/day" if metric == "steps" and granularity != "day" and aggregation == "avg" else METRIC_UNITS[metric]
            evidence = metric_evidence(start_date, end_date, unit, len(daily), daily[-1][0] if daily else None)
            if granularity == "day":
                return [{"date": d, "value": _round(v, 2)} for d, v in daily], evidence

            buckets: dict[str, list[float]] = {}
            for day, value in daily:
                dt = _date(day)
                key = (
                    _day(dt - timedelta(days=dt.weekday()))
                    if granularity == "week"
                    else day[:7] + "-01"
                )
                buckets.setdefault(key, []).append(value)
            how = aggregation or ("sum" if natural == "sum" else natural)
            return [
                {"date": k, "value": _round(_combine(v, how), 2)}
                for k, v in sorted(buckets.items())
            ], evidence

        return self._cached(
            "metric_series",
            {"m": metric, "s": start_date, "e": end_date, "g": granularity, "a": aggregation},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def _daily_values(
        self,
        data_type: str,
        column: str,
        how: str,
        start_date: str,
        end_date: str,
        *,
        is_resting: bool = False,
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
        where = {"sample_type": "resting"} if is_resting else None
        if how == "latest":
            time_col = TABLES[data_type].time_col
            rows = self.db.query(
                data_type,
                self.user_id,
                start_date,
                end_date,
                where=where,
                columns=(time_col, column),
            )
            if is_resting and not rows:
                rows = self.db.query(
                    data_type,
                    self.user_id,
                    start_date,
                    end_date,
                    columns=(time_col, column),
                )
            last: dict[str, tuple[tuple[int, float, str], float]] = {}
            for row in rows:
                if row.get(column) is not None:
                    ts = row[time_col]
                    day_key = ts[:10]
                    sort_key = _ts_sort_key(ts)
                    prev = last.get(day_key)
                    if prev is None or sort_key >= prev[0]:
                        last[day_key] = (sort_key, row[column])
            return [(day, pair[1]) for day, pair in sorted(last.items())]
        rows = self.db.aggregate(
            data_type, self.user_id, start_date, end_date, column, where=where, group="day"
        )
        if is_resting and not rows:  # 没有静息心率样本时退化为当日最低值
            rows = self.db.aggregate(
                data_type, self.user_id, start_date, end_date, column, group="day"
            )
        key = {"sum": "sum", "avg": "avg", "min": "min", "max": "max"}[how]
        return [(r["bucket"], r[key]) for r in rows if r["count"]]

    # ------------------------------------------------------------- analytics

    def get_heart_rate_summary(
        self, start_date: str, end_date: str, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """逐日静息/平均/最高心率，以及整段时间在各心率区间的分钟占比。"""
        _validate_range(start_date, end_date)
        return self._cached(
            "heart_rate_summary",
            {"s": start_date, "e": end_date},
            end_date,
            lambda: self.db.heart_rate_summary_data(
                self.user_id, start_date, end_date, HEART_RATE_ZONES
            ),
            force_refresh=force_refresh,
        )
