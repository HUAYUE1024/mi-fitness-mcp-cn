"""Local query and analytics MCP tools; the server owns runtime state and registration."""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp import __version__, build_commit
from mi_fitness_mcp.constants import (
    AGGREGATIONS,
    ANOMALY_SERIES,
    BASELINE_SERIES,
    DATA_TYPES,
    GRANULARITIES,
    HEALTH_CONTEXT_METRICS,
    MAX_SQLITE_LIMIT,
    REPORT_CHARTS,
    SERIES_METRICS,
)
from mi_fitness_mcp.reporting import local_today_str
from mi_fitness_mcp.services.query_service import (
    ACTIVITY_SAMPLE_GRANULARITIES,
    BODY_MEASUREMENT_FIELDS,
    HEART_RATE_SAMPLE_TYPES,
    RAW_SAMPLE_COLUMNS,
    STRESS_LEVELS,
    metric_evidence,
)
from mi_fitness_mcp.storage.schema import TABLES

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService


DATE = {"type": "string", "description": "YYYY-MM-DD"}
START = {"start_date": {**DATE, "description": "Start date (YYYY-MM-DD)"}}
RANGE = {**START, "end_date": {**DATE, "description": "End date (YYYY-MM-DD)"}}
COMPARE = {
    "type": "string", "enum": ["previous_period", "none"], "default": "previous_period",
    "description": "Use none to skip the previous period, including its chart points.",
}
LIMIT = {
    "limit": {
        "type": "integer",
        "minimum": 0,
        "description": "Max records per page",
    }
}
CURSOR = {
    "cursor": {
        "type": "string",
        "description": "Pagination cursor from previous response",
    }
}
DETAIL = {
    "detail": {
        "type": "string",
        "enum": ["summary", "compact", "full"],
        "default": "full",
        "description": "Response verbosity (summary, compact, or full)",
    }
}
FORCE_REFRESH = {
    "force_refresh": {
        "type": "boolean",
        "description": "Bypass cache",
    }
}
_DETAIL_LEVELS = ("summary", "compact", "full")
_ACTIVITY_SAMPLE_FIELDS = (
    "date", "timestamp", "bucket_start", "sid", "steps", "distance_m", "active_kcal", "sample_minutes",
)
_DAILY_SUMMARY_FIELDS = ("date", "steps", "distance_m", "active_kcal", "total_kcal", "floors", "active_minutes")
_SLEEP_FIELDS = (
    "sleep_id", "start_at", "end_at", "duration_minutes", "time_asleep_minutes",
    "time_awake_minutes", "sleep_score", "is_nap", "sleep_type", "stages",
)
_WORKOUT_FIELDS = (
    "workout_id", "activity_type", "start_at", "end_at", "duration_minutes",
    "distance_m", "calories_kcal", "avg_heart_rate_bpm", "max_heart_rate_bpm",
    "avg_pace_sec_per_km", "max_pace_sec_per_km", "total_steps",
)


def _compact_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _strict_bool(value: Any, name: str, *, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _strict_int(
    value: Any,
    name: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    if value is None:
        return default
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _strict_number(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return float(value)


def _strict_enum(
    value: Any,
    name: str,
    allowed: Iterable[str],
    *,
    default: str | None = None,
) -> str | None:
    if value is None:
        return default
    choices = tuple(allowed)
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{name} must be one of {choices}")
    return value


def _strict_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _optional_str_list(value: Any, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be an array of strings")
    return value


def _parse_fields(value: Any, allowed: Iterable[str]) -> list[str] | None:
    fields = _optional_str_list(value, "fields")
    if fields is None:
        return None
    if not fields:
        raise ValueError("fields must not be empty")
    valid = set(allowed)
    unknown = sorted(set(fields) - valid)
    if unknown:
        raise ValueError(f"Unsupported fields: {', '.join(unknown)}")
    return list(dict.fromkeys(fields))


def _project_rows(rows: list[dict[str, Any]], fields: list[str] | None) -> list[dict[str, Any]]:
    if not fields:
        return rows
    keep = set(fields)
    return [{k: v for k, v in row.items() if k in keep} for row in rows]


def _resolve_sample_limit(
    raw_limit: Any, default_sample_limit: Callable[[], int | None]
) -> tuple[int | None, bool]:
    """Return (effective_limit, applied_default_cap)."""
    if raw_limit is not None:
        if type(raw_limit) is not int:
            raise ValueError("limit must be a non-negative integer")
        if raw_limit < 0:
            raise ValueError("limit must not be negative")
        if raw_limit > MAX_SQLITE_LIMIT:
            raise ValueError("limit exceeds the SQLite integer range")
        return raw_limit, False
    default_cap = default_sample_limit()
    return default_cap, default_cap is not None


def _pack_sample_page(
    qs: AnalyticsService,
    data_type: str,
    items_key: str,
    start_date: str,
    end_date: str,
    *,
    where: dict[str, Any] | None,
    raw_limit: Any,
    cursor: Any,
    fields: list[str] | None,
    force_refresh: bool,
    default_sample_limit: Callable[[], int | None],
    hint: str,
) -> dict[str, Any]:
    eff_limit, _ = _resolve_sample_limit(raw_limit, default_sample_limit)
    if cursor is not None and not isinstance(cursor, str):
        raise ValueError("cursor must be a string")
    page = qs.get_sample_page(
        data_type,
        start_date,
        end_date,
        where=where,
        limit=eff_limit,
        cursor=cursor,
        force_refresh=force_refresh,
    )
    items = _project_rows(page["items"], fields)
    body: dict[str, Any] = {
        items_key: items,
        "count": page["count"],
        "has_more": page["has_more"],
    }
    if page["has_more"]:
        body["truncated"] = True
        body["limit_applied"] = eff_limit
        if hasattr(qs, "_cached"):
            body["total_available"] = qs._cached(
                f"sample_count:{data_type}",
                {"s": start_date, "e": end_date, "w": where},
                end_date,
                lambda: qs.db.count(data_type, qs.user_id, start_date, end_date, where=where),
                force_refresh=force_refresh,
            )
        else:
            body["total_available"] = qs.db.count(data_type, qs.user_id, start_date, end_date, where=where)
        if page["next_cursor"] is not None:
            body["next_cursor"] = page["next_cursor"]
            body["hint"] = hint
        else:
            body["hint"] = "More records exist. Pass limit >= 1 to fetch records."
    return body


def register_query_tools(
    tool: Callable[..., Any],
    _need_query: Callable[[], AnalyticsService],
    _ok: Callable[[dict[str, Any]], dict[str, Any]],
    default_sample_limit: Callable[[], int | None],
) -> None:
    """Register query tools in the published order."""
    # Lazily pin the running build on first runtime-info lookup to avoid git subprocesses at import time.
    pinned_revision: list[str] = []

    def _revision() -> str:
        if not pinned_revision:
            pinned_revision.append(build_commit())
        return pinned_revision[0]

    @tool(
        "get_daily_summary",
        "Daily steps, distance, and calories for a date or date range.",
        {
            "date": DATE,
            **RANGE,
            **DETAIL,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(_DAILY_SUMMARY_FIELDS)},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
    )
    def _handle_get_daily_summary(arguments: dict) -> dict:
        date_arg = arguments.get("date")
        if date_arg is not None and not isinstance(date_arg, str):
            raise ValueError("date must be a YYYY-MM-DD string")
        start = date_arg or arguments.get("start_date")
        end = date_arg or arguments.get("end_date")
        if not start or not end:
            raise ValueError("date or start_date/end_date required")
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="full")
        fields = _parse_fields(arguments.get("fields"), _DAILY_SUMMARY_FIELDS)
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        summaries = _need_query().get_daily_summaries(start, end, force_refresh=force)
        if detail == "summary":
            today = local_today_str()
            visible = [s for s in summaries if s["date"] <= today]
            step_vals = [s["steps"] for s in visible if s.get("steps") is not None]
            dist_vals = [s["distance_m"] for s in visible if s.get("distance_m") is not None]
            kcal_vals = [s["active_kcal"] for s in visible if s.get("active_kcal") is not None]
            return _ok({
                "start_date": start,
                "end_date": end,
                "days": len(visible),
                "steps_days": len(step_vals),
                "total_steps": sum(step_vals) if step_vals else None,
                "avg_steps": round(statistics.fmean(step_vals)) if step_vals else None,
                "total_distance_m": round(sum(dist_vals), 1) if dist_vals else None,
                "total_active_kcal": round(sum(kcal_vals), 1) if kcal_vals else None,
            })
        rows = [_compact_dict(s) for s in summaries] if detail == "compact" else summaries
        return _ok({"summaries": _project_rows(rows, fields)})

    @tool(
        "query_metric_series",
        "趋势：metric='steps', granularity='week'. Resting HR never substitutes other samples; avg_heart_rate includes all. "
        "For summary.avg, daily points and weekly/monthly means weight observed days equally; other buckets "
        "have equal weight per point. Check workout field_coverage before using totals. "
        "Use detail='summary' or granularity='month' for long ranges.",
        {
            "metric": {
                "type": "string",
                "enum": list(SERIES_METRICS),
                "description": "Metric name",
            },
            **RANGE,
            "granularity": {
                "type": "string",
                "enum": list(GRANULARITIES),
                "default": "day",
                "description": "Bucket size",
            },
            "aggregation": {
                "type": "string",
                "enum": list(AGGREGATIONS),
                "description": "Defaults to mean for resting HR. Workout sums include synced empty days; latest requires a session.",
            },
            **DETAIL,
            **FORCE_REFRESH,
        },
        ("metric", "start_date", "end_date"),
    )
    def _handle_query_metric_series(arguments: dict) -> dict:
        metric = _strict_enum(arguments["metric"], "metric", SERIES_METRICS)
        granularity = _strict_enum(arguments.get("granularity"), "granularity", GRANULARITIES, default="day")
        aggregation = _strict_enum(arguments.get("aggregation"), "aggregation", AGGREGATIONS)
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="full")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        series, evidence = _need_query().get_metric_series_with_evidence(
            metric,
            arguments["start_date"],
            arguments["end_date"],
            granularity,
            aggregation,
            force_refresh=force,
            include_day_mean=detail == "summary",
        )
        result = {"metric": metric, "granularity": granularity, "count": len(series), "evidence": {metric: evidence}}
        if granularity != "day":
            result["bucket_aggregation"] = aggregation or SERIES_METRICS[metric][2]
        if detail == "summary":
            vals = [p["value"] for p in series if p.get("value") is not None]
            if evidence.get("source") in ("field_missing", "partial_sync"):
                vals = []  # Only verified rest days have points; these cannot establish a period total.
            summary = {
                "points": len(series),
                "min": min(vals) if vals else None,
                "max": max(vals) if vals else None,
                "avg": evidence["day_mean"] if "day_mean" in evidence else (round(statistics.fmean(vals), 2) if vals else None),
                "avg_weighting": "day" if granularity == "day" or "day_mean" in evidence else "bucket",
                "sum": round(sum(vals), 2) if vals else None,
                "first": series[0] if series else None,
                "last": series[-1] if series else None,
            }
            return _ok({**result, "summary": summary})
        if detail == "compact":
            columns = ["date", "value"]
            if granularity != "day":
                columns += ["start_date", "end_date", "observed_days"]
            if series and "field_coverage" in series[0]:
                columns.append("field_coverage")
            compact_rows = [[p[c] for c in columns] for p in series]
            return _ok({**result, "columns": columns, "series": compact_rows})
        return _ok({**result, "series": series})

    @tool(
        "query_activity_samples",
        "Intraday steps, distance, and active calories at 30-minute, hourly, or 1-minute resolution "
        "(deduplicated across phone and band sources) with cursor pagination for all granularities. "
        "Prefer granularity='30m' or 'hour' for compact intraday profiles; use get_daily_summary for daily totals.",
        {
            **RANGE,
            "granularity": {
                "type": "string",
                "enum": list(ACTIVITY_SAMPLE_GRANULARITIES),
                "default": "30m",
                "description": "Bucket resolution: 30m (default), hour, or minute",
            },
            **LIMIT,
            **CURSOR,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(_ACTIVITY_SAMPLE_FIELDS)},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_activity_samples(arguments: dict) -> dict:
        qs = _need_query()
        granularity = _strict_enum(
            arguments.get("granularity"), "granularity", ACTIVITY_SAMPLE_GRANULARITIES, default="30m"
        )
        allowed_fields_by_granularity = {
            "minute": ("date", "timestamp", "bucket_start", "sid", "steps", "distance_m", "active_kcal"),
            "30m": ("date", "bucket_start", "sid", "steps", "distance_m", "active_kcal", "sample_minutes"),
            "hour": ("date", "bucket_start", "steps", "distance_m", "active_kcal", "sample_minutes"),
        }
        fields = _parse_fields(arguments.get("fields"), allowed_fields_by_granularity[granularity])
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        start, end = arguments["start_date"], arguments["end_date"]
        eff_limit, _ = _resolve_sample_limit(arguments.get("limit"), default_sample_limit)
        cursor = arguments.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise ValueError("cursor must be a string")
        page = qs.get_activity_samples(
            start,
            end,
            granularity=granularity,
            limit=eff_limit,
            cursor=cursor,
            force_refresh=force,
            default_minute_limit=False,
        )
        items = _project_rows(page["items"], fields)
        items_key = "samples" if granularity == "minute" else "buckets"
        out: dict[str, Any] = {
            "granularity": granularity,
            "start_date": start,
            "end_date": end,
            "unit": page["unit"],
            items_key: items,
            "count": page["count"],
            "has_more": page["has_more"],
        }
        if page["has_more"]:
            out["truncated"] = True
            out["limit_applied"] = eff_limit
            if "total_available" in page:
                out["total_available"] = page["total_available"]
            if page["next_cursor"] is not None:
                out["next_cursor"] = page["next_cursor"]
                out["hint"] = (
                    "More minute samples exist. Pass next_cursor to continue paging or use granularity='30m' or 'hour'."
                    if granularity == "minute"
                    else "More activity buckets exist. Pass next_cursor to continue paging, use a narrower date range, or use get_daily_summary for daily totals."
                )
            else:
                out["hint"] = "More records exist. Pass limit >= 1 to fetch records."
        return _ok(out)

    @tool(
        "query_heart_rate",
        "Raw heart rate samples with cursor pagination (prefer get_heart_rate_summary for stats).",
        {
            **RANGE,
            "sample_type": {
                "type": "string",
                "enum": list(HEART_RATE_SAMPLE_TYPES),
                "description": "Sample type filter",
            },
            **LIMIT,
            **CURSOR,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(RAW_SAMPLE_COLUMNS["heart_rate"])},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_heart_rate(arguments: dict) -> dict:
        qs = _need_query()
        sample_type = _strict_enum(arguments.get("sample_type"), "sample_type", HEART_RATE_SAMPLE_TYPES)
        fields = _parse_fields(arguments.get("fields"), RAW_SAMPLE_COLUMNS["heart_rate"])
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        where = {"sample_type": sample_type} if sample_type else None
        return _ok(
            _pack_sample_page(
                qs,
                "heart_rate",
                "samples",
                arguments["start_date"],
                arguments["end_date"],
                where=where,
                raw_limit=arguments.get("limit"),
                cursor=arguments.get("cursor"),
                fields=fields,
                force_refresh=force,
                default_sample_limit=default_sample_limit,
                hint="More records exist. Pass next_cursor to continue paging or use get_heart_rate_summary for aggregated stats.",
            )
        )

    @tool(
        "query_body_measurements",
        "Weight and body composition measurements.",
        {
            **RANGE,
            "metrics": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": list(BODY_MEASUREMENT_FIELDS),
                },
                "description": "Fields to include",
            },
            "latest_only": {
                "type": "boolean",
                "description": "Latest entry only",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_body_measurements(arguments: dict) -> dict:
        metrics = _optional_str_list(arguments.get("metrics"), "metrics")
        if metrics is not None and not metrics:
            raise ValueError("metrics must not be empty")
        latest_only = _strict_bool(arguments.get("latest_only"), "latest_only")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        items = _need_query().get_body_measurements(
            arguments["start_date"],
            arguments["end_date"],
            metrics,
            latest_only,
            force_refresh=force,
        )
        return _ok({"measurements": items, "count": len(items)})

    @tool(
        "query_sleep",
        "Sleep sessions (duration, times, score, sleep_type main/nap/unknown, stages; prefer get_sleep_summary for stats).",
        {
            **RANGE,
            "include_naps": {
                "type": "boolean",
                "default": True,
                "description": "Include naps (and unknown records unless include_unknown=false)",
            },
            "include_unknown": {
                "type": "boolean",
                "default": True,
                "description": "Include records whose upstream classification is unknown (is_nap=null)",
            },
            "raw_stages": {
                "type": "boolean",
                "default": False,
                "description": "Raw segments instead of stage totals",
            },
            **DETAIL,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(_SLEEP_FIELDS)},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_sleep(arguments: dict) -> dict:
        include_naps = _strict_bool(arguments.get("include_naps"), "include_naps", default=True)
        include_unknown = _strict_bool(arguments.get("include_unknown"), "include_unknown", default=True)
        raw_stages = _strict_bool(arguments.get("raw_stages"), "raw_stages", default=False)
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="full")
        fields = _parse_fields(arguments.get("fields"), _SLEEP_FIELDS)
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        qs = _need_query()
        if detail == "summary":
            from mi_fitness_mcp.services.sleep_metrics import summarize_sleep_days

            today = local_today_str()
            start, end = arguments["start_date"], min(arguments["end_date"], today)
            if include_naps and include_unknown:
                # Short-circuit directly to cached sleep_summary without a second SQLite scan.
                summary = qs.get_sleep_summary(
                    start if start <= end else arguments["start_date"],
                    end if start <= end else arguments["end_date"],
                    force_refresh=force,
                )
                return _ok({
                    "summary": summary,
                    "total_sleep_days": summary.get("total_sleep_days", 0),
                    "avg_total_sleep_minutes": summary.get("avg_total_sleep_minutes"),
                    "nap_count": summary.get("nap_count", 0),
                    "unknown_count": summary.get("unknown_count", 0),
                    "overlap_excluded": summary.get("total_overlap_excluded", 0),
                    "overlap_uncertain_days": summary.get("overlap_uncertain_days", 0),
                    "count": int(summary.get("total_session_count", 0)),
                })
            if start <= end:
                pad_start, pad_end = qs._sleep_padded_bounds(start, end)
                padded = qs.get_sleep_sessions(
                    pad_start, pad_end, include_naps=True, compact_stages=False, force_refresh=force
                )
            else:
                padded = []
            if not include_naps:
                padded = [s for s in padded if s.get("is_nap") is not True]
            if not include_unknown:
                padded = [s for s in padded if s.get("is_nap") is not None]
            summary = summarize_sleep_days(
                padded,
                start_date=start if start <= end else arguments["start_date"],
                end_date=end if start <= end else arguments["end_date"],
                main_summary_builder=qs._summarize_sleep_sessions,
            )
            return _ok({
                "summary": summary,
                "total_sleep_days": summary.get("total_sleep_days", 0),
                "avg_total_sleep_minutes": summary.get("avg_total_sleep_minutes"),
                "nap_count": summary.get("nap_count", 0),
                "unknown_count": summary.get("unknown_count", 0),
                "overlap_excluded": summary.get("total_overlap_excluded", 0),
                "overlap_uncertain_days": summary.get("overlap_uncertain_days", 0),
                "count": int(summary.get("total_session_count", 0)),
            })
        # Fetch all when unknown records might be requested separately from naps.
        fetch_all = include_naps or include_unknown
        sessions = qs.get_sleep_sessions(
            arguments["start_date"],
            arguments["end_date"],
            include_naps=fetch_all,
            compact_stages=not raw_stages,
            force_refresh=force,
        )
        if not include_naps:
            sessions = [s for s in sessions if s.get("is_nap") is not True]
        if not include_unknown:
            sessions = [s for s in sessions if s.get("is_nap") is not None]
        compact = [_compact_dict(s) for s in sessions]
        if detail == "compact" and fields is None:
            compact = [
                {k: v for k, v in s.items() if k != "stages"} for s in compact
            ]
        return _ok({"sessions": _project_rows(compact, fields), "count": len(compact)})

    @tool(
        "query_workouts",
        "Workouts filtered by activity type, duration, or distance. Compact returns type, start, "
        "duration, distance and calories; explicit fields override the compact preset. "
        "Summary count is matching rows, not proof of inactivity. Totals exclude missing fields; see evidence.",
        {
            **RANGE,
            "activity_types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Activity type filter (case-insensitive)",
            },
            "min_duration": {"type": "integer", "minimum": 0, "description": "Min duration (minutes)"},
            "min_distance_km": {"type": "number", "minimum": 0, "description": "Min distance (km)"},
            **DETAIL,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(_WORKOUT_FIELDS)},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_workouts(arguments: dict) -> dict:
        activity_types = _optional_str_list(arguments.get("activity_types"), "activity_types")
        if activity_types is not None and not activity_types:
            raise ValueError("activity_types must not be empty")
        min_duration = _strict_int(arguments.get("min_duration"), "min_duration", minimum=0)
        min_distance_km = _strict_number(arguments.get("min_distance_km"), "min_distance_km", minimum=0.0)
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="full")
        fields = _parse_fields(arguments.get("fields"), _WORKOUT_FIELDS)
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        start, end = arguments["start_date"], arguments["end_date"]
        query = _need_query()
        workouts = query.get_workouts(
            start, end,
            activity_types,
            min_duration,
            min_distance_km,
            force_refresh=force,
        )
        result = query.summarize_workouts(
            start, end, workouts, filtered=bool(activity_types or min_duration or min_distance_km),
            count_only=detail != "summary",
        )
        if detail == "summary":
            return _ok(result)
        through = min(end, local_today_str())
        visible_workouts = [] if start > through else [w for w in workouts if str(w.get("start_at") or "")[:10] <= through]
        if detail == "compact" and fields is None:
            fields = ["activity_type", "start_at", "duration_minutes", "distance_m", "calories_kcal"]
        rows = _project_rows(visible_workouts, fields)
        if detail == "compact":
            rows = [_compact_dict(w) for w in rows]
        return _ok({**result, "workouts": rows})

    @tool(
        "query_spo2",
        "Raw SpO2 samples with cursor pagination.",
        {
            **RANGE,
            **LIMIT,
            **CURSOR,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(RAW_SAMPLE_COLUMNS["spo2"])},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_spo2(arguments: dict) -> dict:
        qs = _need_query()
        fields = _parse_fields(arguments.get("fields"), RAW_SAMPLE_COLUMNS["spo2"])
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        return _ok(
            _pack_sample_page(
                qs,
                "spo2",
                "samples",
                arguments["start_date"],
                arguments["end_date"],
                where=None,
                raw_limit=arguments.get("limit"),
                cursor=arguments.get("cursor"),
                fields=fields,
                force_refresh=force,
                default_sample_limit=default_sample_limit,
                hint="More records exist. Pass next_cursor to continue paging or use query_metric_series(metric='spo2').",
            )
        )

    @tool(
        "query_stress",
        "Raw stress samples (0-100) with cursor pagination.",
        {
            **RANGE,
            "level": {
                "type": "string",
                "enum": list(STRESS_LEVELS),
                "description": "Stress level filter",
            },
            **LIMIT,
            **CURSOR,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(RAW_SAMPLE_COLUMNS["stress"])},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_stress(arguments: dict) -> dict:
        qs = _need_query()
        level = _strict_enum(arguments.get("level"), "level", STRESS_LEVELS)
        fields = _parse_fields(arguments.get("fields"), RAW_SAMPLE_COLUMNS["stress"])
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        where = {"level": level} if level else None
        return _ok(
            _pack_sample_page(
                qs,
                "stress",
                "samples",
                arguments["start_date"],
                arguments["end_date"],
                where=where,
                raw_limit=arguments.get("limit"),
                cursor=arguments.get("cursor"),
                fields=fields,
                force_refresh=force,
                default_sample_limit=default_sample_limit,
                hint="More records exist. Pass next_cursor to continue paging or use query_metric_series(metric='stress').",
            )
        )

    @tool(
        "query_abnormal_heart_beat",
        "Abnormal heart beat events with cursor pagination.",
        {
            **RANGE,
            **LIMIT,
            **CURSOR,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(RAW_SAMPLE_COLUMNS["abnormal_heart_beat"])},
                "description": "Optional field subset",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_abnormal_heart_beat(arguments: dict) -> dict:
        qs = _need_query()
        fields = _parse_fields(arguments.get("fields"), RAW_SAMPLE_COLUMNS["abnormal_heart_beat"])
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        return _ok(
            _pack_sample_page(
                qs,
                "abnormal_heart_beat",
                "events",
                arguments["start_date"],
                arguments["end_date"],
                where=None,
                raw_limit=arguments.get("limit"),
                cursor=arguments.get("cursor"),
                fields=fields,
                force_refresh=force,
                default_sample_limit=default_sample_limit,
                hint="More events exist. Pass next_cursor to retrieve the next page.",
            )
        )

    @tool(
        "get_data_coverage",
        "数据覆盖/缺记录：可同时传 start_date、end_date，按类型区分本地记录与同步凭据。"
        "Omit both for all-time history. Empty local results do not prove no activity. "
        "runtime identifies the running server build, not the newest installed package.",
        {
            **RANGE,
            "data_types": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "enum": list(TABLES.keys())},
                "description": "Types to inspect (default: all)",
            },
            "include_fields": {
                "type": "boolean",
                "description": "Include field_counts: non-null local row counts per numeric field, not days. "
                "Steps require recorded values. Storage defaults elsewhere may count; not a device capability claim.",
            },
            **FORCE_REFRESH,
        },
    )
    def _handle_get_data_coverage(arguments: dict) -> dict:
        data_types = _optional_str_list(arguments.get("data_types"), "data_types")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        fields = _strict_bool(arguments.get("include_fields"), "include_fields")
        start, end = arguments.get("start_date"), arguments.get("end_date")
        rows = _need_query().get_data_coverage(
            data_types, start_date=start, end_date=end, force_refresh=force, include_fields=fields,
        )
        evidence = {}
        coverage = []
        for row in rows:
            coverage.append({k: v for k, v in row.items() if k != "sync"})
            try:
                ev = metric_evidence(
                    start or row["first_date"], end or row["last_date"], "days", row["days_with_data"], row["last_date"],
                )
            except (ValueError, TypeError):
                continue  # Keep legacy date issues visible in coverage, not invalid date fields.
            if "sync" in row:
                ev["sync"] = row["sync"]
            evidence[row["data_type"]] = ev
        return _ok({"coverage": coverage, "evidence": evidence,
                    "runtime": {"version": __version__, "build_commit": _revision()}})

    # ------------------------------------------------------------------ analytics

    @tool(
        "get_health_overview",
        "Single-day health snapshot (default today): steps, sleep_last_night (main only), sleep_summary (all-day total + breakdown), resting HR, SpO2/stress/weight, and 7-day averages.",
        {"date": {**DATE, "description": "YYYY-MM-DD (default today)"}, **FORCE_REFRESH},
    )
    def _handle_get_health_overview(arguments: dict) -> dict:
        as_of = arguments.get("date")
        if as_of is not None and not isinstance(as_of, str):
            raise ValueError("date must be a YYYY-MM-DD string")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        return _ok(_need_query().get_overview(as_of, force_refresh=force))

    @tool(
        "get_health_context",
        "日常/睡眠：metrics=['sleep']; 近一周比前一周：days=7, compare='previous_period'. "
        "Use start_date OR days; compare='none' skips previous, include_baseline controls baseline. "
        "For sleep stages use stage_nights (main) or total_stage_days (total); no stages does not mean zero deep sleep. "
        "Steps are daily mean; heart_rate.value weights measured resting days equally, "
        "avg_heart_rate is separate. Check evidence.workouts.fields.workout_kcal for missing calories.",
        {
            "start_date": {**DATE, "description": "Inclusive start; omit days if provided"},
            "end_date": {**DATE, "description": "Inclusive end (default today)"},
            "include_baseline": {"type": "boolean", "description": "Independent pre-period baseline; defaults off for compare=none, on otherwise"},
            "days": {
                "type": "integer",
                "minimum": 1,
                "maximum": 365,
                "description": "Window length (30 if both days and start_date are omitted). Never combine with start_date.",
            },
            "metrics": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "enum": list(HEALTH_CONTEXT_METRICS)},
                "description": "Metrics to include (default: sleep, steps, heart_rate, stress, spo2)",
            },
            "compare": COMPARE,
            "baseline_window": {
                "type": "integer",
                "enum": [30, 90],
                "default": 30,
                "description": "Personal baseline days",
            },
            "sleep_scope": {
                "type": "string",
                "enum": ["main", "total"],
                "default": "main",
                "description": "Sleep statistic scope: 'main' (night/main sleep, default) or 'total' (all-day net sleep incl. naps/unknown)",
            },
            "detail": {
                "type": "string",
                "enum": list(_DETAIL_LEVELS),
                "default": "compact",
                "description": "Verbosity (summary, compact, or full)",
            },
            **FORCE_REFRESH,
        },
    )
    def _handle_get_health_context(arguments: dict) -> dict:
        end_date = arguments.get("end_date")
        if end_date is not None and not isinstance(end_date, str):
            raise ValueError("end_date must be a YYYY-MM-DD string")
        days = _strict_int(arguments.get("days"), "days", default=30, minimum=1, maximum=365) if "days" in arguments else None
        metrics = _optional_str_list(arguments.get("metrics"), "metrics")
        compare = _strict_enum(arguments.get("compare"), "compare", ("previous_period", "none"), default="previous_period")
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="compact")
        baseline_window = _strict_int(arguments.get("baseline_window"), "baseline_window", default=30)
        sleep_scope = _strict_enum(arguments.get("sleep_scope"), "sleep_scope", ("main", "total"), default="main")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        return _ok(
            _need_query().get_health_context(
                start_date=arguments.get("start_date"), end_date=end_date,
                include_baseline=_strict_bool(arguments.get("include_baseline"), "include_baseline", default=compare != "none"),
                days=days,
                metrics=metrics,
                compare=compare,
                detail=detail,
                baseline_window=baseline_window,
                sleep_scope=sleep_scope,
                force_refresh=force,
            )
        )

    @tool(
        "get_anomalies",
        "最近怎么样/异常提醒：偏离个人基线。Compare daily means to the prior 30 days, default through yesterday. "
        "Report observed days and per-metric thresholds; one day needs a large deviation. Not a diagnosis. Inspect metrics.reason.",
        {"end_date": DATE, "days": {"type": "integer", "minimum": 1, "maximum": 31, "default": 7},
         "metrics": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": list(ANOMALY_SERIES)}},
         **FORCE_REFRESH},
    )
    def _handle_anomalies(arguments: dict) -> dict:
        return _ok(_need_query().get_anomalies(
            end_date=arguments.get("end_date"), days=_strict_int(arguments.get("days"), "days", default=7),
            metrics=_optional_str_list(arguments.get("metrics"), "metrics"),
            force_refresh=_strict_bool(arguments.get("force_refresh"), "force_refresh"),
        ))

    @tool(
        "get_personal_insights",
        "个人基线：默认昨天，window=30. Optional end_date defaults to yesterday. Compare a day against its prior 30/90 days with non-causal correlations.",
        {"end_date": DATE, "window": {"type": "integer", "enum": [30, 90], "default": 30},
         "metrics": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": list(BASELINE_SERIES)}},
         **FORCE_REFRESH},
    )
    def _handle_personal_insights(arguments: dict) -> dict:
        window = _strict_int(arguments.get("window"), "window", default=30)
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        groups = _optional_str_list(arguments.get("metrics"), "metrics")
        if groups is not None and (not groups or set(groups) - BASELINE_SERIES.keys()):
            raise ValueError("unsupported personal insight metrics")
        selected = tuple(BASELINE_SERIES[k] for k in dict.fromkeys(groups)) if groups else None
        return _ok(_need_query().get_personal_insights(
            arguments.get("end_date"), window, force_refresh=force, selected=selected,
        ))

    @tool(
        "get_period_report",
        "区间报告/周报：start_date + end_date. All HR weights samples; resting HR and stress weight observed days. Missing workout calories are not zero; "
        "check evidence.workout_kcal.field_coverage. A single chart scopes the report unless metrics are supplied.",
        {
            **RANGE, **DETAIL, **FORCE_REFRESH,
            "compare": COMPARE,
            "metrics": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": list(HEALTH_CONTEXT_METRICS)}},
            "sleep_scope": {
                "type": "string",
                "enum": ["main", "total"],
                "default": "main",
                "description": "Sleep statistic scope: 'main' (default) or 'total' (all-day net sleep incl. naps/unknown)",
            },
            "chart_metric": {
                "type": "string", "enum": [*REPORT_CHARTS, "all"],
                "description": "Optional daily comparison (1–366 days). Index 0 is each period's start. "
                "Null means no record, not zero. Prefer a single metric.",
            },
        },
        ("start_date", "end_date"),
    )
    def _handle_get_period_report(arguments: dict) -> dict:
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="full")
        compare = _strict_enum(arguments.get("compare"), "compare", ("previous_period", "none"), default="previous_period")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        chart = _strict_enum(arguments.get("chart_metric"), "chart_metric", (*REPORT_CHARTS, "all"))
        sleep_scope = _strict_enum(arguments.get("sleep_scope"), "sleep_scope", ("main", "total"), default="main")
        report = _need_query().get_period_report(
            arguments["start_date"],
            arguments["end_date"],
            force_refresh=force,
            chart_metric=chart, metrics=_optional_str_list(arguments.get("metrics"), "metrics"),
            sleep_scope=sleep_scope, compare=compare == "previous_period",
        )
        if detail != "full":
            keys = ["period", "metrics", "evidence"]
            if "previous_period" in report:
                keys.extend(("previous_period", "change_pct", "change_pct_suppressed"))
                # Include the actual operands, not a second pair of untrimmed values.
                keys.append("comparison" if "comparison" in report else "previous_metrics")
            if detail == "compact" and "sleep" in report:
                keys.append("sleep")
            if chart:
                keys.append("daily")
            return _ok({key: report[key] for key in keys})
        return _ok(report)

    @tool(
        "get_sleep_summary",
        "Unified sleep summary by device-local wake date: preserves main-sleep fields (nights, avg_asleep_minutes, regularity) "
        "and adds all-day net sleep (avg_total_sleep_minutes, daily_total), naps, unknown classification, dedup & stage coverage.",
        {
            **RANGE,
            "include_daily": {"type": "boolean", "default": False, "description": "Include daily, daily_total, and daily_breakdown"},
            "include_timeline": {"type": "boolean", "default": False, "description": "Include per-day session timeline in daily_breakdown"},
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_get_sleep_summary(arguments: dict) -> dict:
        qs = _need_query()
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        include_daily = _strict_bool(arguments.get("include_daily"), "include_daily", default=False)
        include_timeline = _strict_bool(arguments.get("include_timeline"), "include_timeline", default=False)
        effective_daily = include_daily or include_timeline
        start, end = arguments["start_date"], arguments["end_date"]
        summary = dict(
            qs.get_sleep_summary(
                start, end, force_refresh=force, include_daily=effective_daily, include_timeline=include_timeline
            )
        )
        span_days = max(1, (date.fromisoformat(end) - date.fromisoformat(start)).days + 1)
        observed = min(int(summary.get("nights") or 0), span_days)
        main_through = summary.get("main_data_through")
        if main_through is None and effective_daily:
            daily = summary.get("daily") or []
            days = [
                p["date"]
                for p in daily
                if isinstance(p, dict) and isinstance(p.get("date"), str) and start <= p["date"] <= end
            ]
            main_through = days[-1] if days else None
        ev = metric_evidence(start, end, "min/night", observed, main_through)
        for k in ("stage_nights", "overlap_excluded", "aggregation", "wake_date_basis", "total_overlap_excluded", "overlap_uncertain_days", "stage_coverage_ratio", "nap_count", "unknown_count"):
            if k in summary:
                ev[k] = summary[k]
        total_observed = min(int(summary.get("total_sleep_days") or 0), span_days)
        total_through = summary.get("total_data_through")
        if total_through is None and effective_daily:
            daily_total = summary.get("daily_total") or []
            total_days = [
                p["date"]
                for p in daily_total
                if isinstance(p, dict) and isinstance(p.get("date"), str) and start <= p["date"] <= end
            ]
            total_through = total_days[-1] if total_days else None
        ev_total = metric_evidence(start, end, "min/day", total_observed, total_through)
        ev_total.update(
            aggregation="sum_all_sleep_net_by_wake_date",
            sleep_scope="total",
            wake_date_basis=summary.get("wake_date_basis", "device_local_wake_date"),
            overlap_excluded=summary.get("total_overlap_excluded", 0),
            overlap_uncertain_days=summary.get("overlap_uncertain_days", 0),
            stage_coverage_ratio=summary.get("stage_coverage_ratio"),
        )
        return _ok({**summary, "evidence": {"sleep": ev, "total_sleep": ev_total}})

    @tool(
        "get_heart_rate_summary",
        "Heart rate: daily resting mean (resting samples only), all-sample min/avg/max and zone counts.",
        {**RANGE, **DETAIL, **FORCE_REFRESH},
        ("start_date", "end_date"),
    )
    def _handle_get_heart_rate_summary(arguments: dict) -> dict:
        detail = _strict_enum(arguments.get("detail"), "detail", _DETAIL_LEVELS, default="full")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        start, end = arguments["start_date"], arguments["end_date"]
        summary = _need_query().get_heart_rate_summary(start, end, force_refresh=force)
        days = summary.get("days") or []
        valid_days: list[str] = []
        for item in days:
            d = item.get("date")
            try:
                if isinstance(d, str) and date.fromisoformat(d).isoformat() == d and start <= d <= end:
                    valid_days.append(d)
            except ValueError:
                continue
        ev = metric_evidence(start, end, "bpm", len(valid_days), valid_days[-1] if valid_days else None)
        ev.update(source="all_samples" if valid_days else "none", aggregation="mean_of_samples", weighting="sample",
                  resting_bpm_aggregation="mean_of_resting_samples")
        if detail == "summary":
            return _ok({
                "overall": summary.get("overall"),
                "zone_samples": summary.get("zone_samples"),
                "days_count": len(days),
                "evidence": {"heart_rate": ev},
            })
        if detail == "compact":
            cols = ["date", "resting_bpm", "min_bpm", "avg_bpm", "max_bpm", "samples"]
            return _ok({
                "overall": summary.get("overall"),
                "zone_samples": summary.get("zone_samples"),
                "columns": cols,
                "days": [[d.get(c) for c in cols] for d in days],
                "evidence": {"heart_rate": ev},
            })
        return _ok({**summary, "evidence": {"heart_rate": ev}})

    @tool(
        "get_personal_records",
        "All-time personal records (steps, workouts, sleep, resting HR, weight) and step-goal streaks.",
        {
            "step_goal": {
                "type": "integer",
                "default": 8000,
                "minimum": 1,
                "description": "Daily step target for streaks",
            },
            **FORCE_REFRESH,
        },
    )
    def _handle_get_personal_records(arguments: dict) -> dict:
        from mi_fitness_mcp.cache import local_today_str

        goal = _strict_int(arguments.get("step_goal"), "step_goal", default=8000, minimum=1)
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        qs = _need_query()
        records = qs.get_personal_records(goal, force_refresh=force)
        ev = None
        daily_steps_fn = getattr(getattr(qs, "db", None), "daily_max_steps", None)
        if callable(daily_steps_fn):
            today_str = local_today_str()
            step_days = []
            try:
                rows_iter = daily_steps_fn(qs.user_id, end_date=today_str)
            except TypeError:
                rows_iter = daily_steps_fn(qs.user_id)
            for day_str, _ in rows_iter:
                try:
                    if day_str <= today_str and date.fromisoformat(day_str).isoformat() == day_str:
                        step_days.append(day_str)
                except (TypeError, ValueError):
                    continue
            if step_days:
                first_d = date.fromisoformat(step_days[0])
                last_d = date.fromisoformat(step_days[-1])
                span_days = max(1, (last_d - first_d).days + 1)
                ev = metric_evidence(
                    first_d.isoformat(),
                    last_d.isoformat(),
                    "steps",
                    min(len(step_days), span_days),
                    last_d.isoformat(),
                )
        elif hasattr(qs, "get_data_coverage"):
            cov = qs.get_data_coverage(["daily_activity"], force_refresh=force)
            act = cov[0] if cov else None
            if act and act.get("first_date") and act.get("last_date"):
                try:
                    first_d = date.fromisoformat(act["first_date"])
                    last_d = date.fromisoformat(act["last_date"])
                    if first_d <= last_d:
                        span_days = max(1, (last_d - first_d).days + 1)
                        ev = metric_evidence(
                            first_d.isoformat(),
                            last_d.isoformat(),
                            "steps",
                            min(int(act["days_with_data"]), span_days),
                            last_d.isoformat(),
                        )
                except (TypeError, ValueError):
                    ev = None
        if ev is None:
            today = local_today_str()
            ev = metric_evidence(today, today, "steps", 0, None)
        return _ok({**records, "evidence": {"steps": ev}})

    @tool(
        "find_data_gaps",
        "Find missing-data dates merged into ranges.",
        {
            **RANGE,
            "data_types": {
                "type": "array",
                "items": {"type": "string", "enum": list(DATA_TYPES)},
                "description": "Types to check (default: core 5)",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_find_data_gaps(arguments: dict) -> dict:
        data_types = _optional_str_list(arguments.get("data_types"), "data_types")
        if data_types is not None:
            if not data_types:
                raise ValueError("data_types must not be empty")
            unknown = sorted(set(data_types) - set(DATA_TYPES))
            if unknown:
                raise ValueError(f"Unsupported data types: {', '.join(unknown)}")
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh")
        start, end = arguments["start_date"], arguments["end_date"]
        qs = _need_query()
        gaps = qs.find_data_gaps(start, end, data_types, force_refresh=force)
        evidence: dict[str, Any] = {}
        for g in gaps:
            dt = g["data_type"]
            if g["days_with_data"]:
                last_gap = g["gaps"][-1] if g["gaps"] else None
                if last_gap and last_gap["end_date"] == end:
                    data_through = (date.fromisoformat(last_gap["start_date"]) - timedelta(days=1)).isoformat()
                else:
                    data_through = end
            else:
                data_through = None
            evidence[dt] = metric_evidence(start, end, "days", g["days_with_data"], data_through)
        return _ok({"gaps": gaps, "evidence": evidence})
