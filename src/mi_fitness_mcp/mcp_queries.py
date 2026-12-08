"""Local query and analytics MCP tools; the server owns runtime state and registration."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp.constants import (
    AGGREGATIONS,
    DATA_TYPES,
    GRANULARITIES,
    MAX_SQLITE_LIMIT,
    SERIES_METRICS,
)

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService


DATE = {"type": "string", "description": "YYYY-MM-DD"}
START = {"start_date": {**DATE, "description": "Start date (YYYY-MM-DD)"}}
RANGE = {**START, "end_date": {**DATE, "description": "End date (YYYY-MM-DD)"}}
LIMIT = {
    "limit": {
        "type": "integer",
        "minimum": 0,
        "description": "Max records (chronological)",
    }
}
FORCE_REFRESH = {
    "force_refresh": {
        "type": "boolean",
        "description": "Bypass cache",
    }
}


def _compact_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _resolve_sample_limit(raw_limit: Any, default_sample_limit: Callable[[], int | None]) -> tuple[int | None, bool]:
    """Return (effective_limit, applied_default_cap)."""
    if raw_limit is not None:
        if isinstance(raw_limit, bool):
            raise ValueError("limit must be a non-negative integer")
        parsed = int(raw_limit)
        if parsed < 0:
            raise ValueError("limit must not be negative")
        if parsed > MAX_SQLITE_LIMIT:
            raise ValueError("limit exceeds the SQLite integer range")
        return parsed, False
    default_cap = default_sample_limit()
    return default_cap, default_cap is not None


def _optional_str_list(value: Any, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be an array of strings")
    return value


def _apply_sample_cap(
    items: list[dict[str, Any]],
    *,
    effective_limit: int | None,
    applied_default: bool,
    total_fn: Callable[[], int],
    hint: str,
) -> dict[str, Any]:
    if applied_default and effective_limit is not None and len(items) > effective_limit:
        trimmed = items[:effective_limit]
        return {
            "items": trimmed,
            "count": len(trimmed),
            "truncated": True,
            "limit_applied": effective_limit,
            "total_available": total_fn(),
            "hint": hint,
        }
    return {"items": items, "count": len(items)}


def register_query_tools(
    tool: Callable[..., Any],
    _need_query: Callable[[], AnalyticsService],
    _ok: Callable[[dict[str, Any]], dict[str, Any]],
    default_sample_limit: Callable[[], int | None],
) -> None:
    """Register query tools in the published order."""
    @tool(
        "get_daily_summary",
        "Get daily steps, distance, and calories for a date or start_date..end_date.",
        {"date": DATE, **RANGE, **FORCE_REFRESH},
    )
    def _handle_get_daily_summary(arguments: dict) -> dict:
        start = arguments.get("date") or arguments.get("start_date")
        end = arguments.get("date") or arguments.get("end_date")
        if not start or not end:
            return {"status": "error", "error": "date or start_date/end_date required"}
        summaries = _need_query().get_daily_summaries(
            start, end, force_refresh=bool(arguments.get("force_refresh", False))
        )
        return _ok({"summaries": summaries})


    @tool(
        "query_metric_series",
        "Query a time series for any metric (uses natural default aggregation, e.g. sum for steps, avg for HR).",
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
                "description": "Override default aggregation",
            },
            **FORCE_REFRESH,
        },
        ("metric", "start_date", "end_date"),
    )
    def _handle_query_metric_series(arguments: dict) -> dict:
        series, evidence = _need_query().get_metric_series_with_evidence(
            arguments["metric"],
            arguments["start_date"],
            arguments["end_date"],
            arguments.get("granularity") or "day",
            arguments.get("aggregation"),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        metric = arguments["metric"]
        return _ok({"metric": metric, "series": series, "count": len(series), "evidence": {metric: evidence}})


    @tool(
        "query_heart_rate",
        "Query raw heart rate samples (default cap 500; prefer get_heart_rate_summary for daily stats).",
        {
            **RANGE,
            "sample_type": {
                "type": "string",
                "enum": ["resting", "active", "passive", "workout"],
                "description": "Sample type filter",
            },
            **LIMIT,
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_heart_rate(arguments: dict) -> dict:
        qs = _need_query()
        eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"), default_sample_limit)
        fetch_limit = eff_limit + 1 if (applied_default and eff_limit is not None) else eff_limit
        sample_type = arguments.get("sample_type")
        samples = qs.get_heart_rate_samples(
            arguments["start_date"],
            arguments["end_date"],
            sample_type,
            fetch_limit,
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        where = {"sample_type": sample_type} if sample_type else None
        packed = _apply_sample_cap(
            samples,
            effective_limit=eff_limit,
            applied_default=applied_default,
            total_fn=lambda: qs.db.count(
                "heart_rate", qs.user_id, arguments["start_date"], arguments["end_date"], where=where
            ),
            hint="Truncated to default safety limit. Pass an explicit limit or use get_heart_rate_summary for aggregated stats.",
        )
        body: dict[str, Any] = {"samples": packed["items"], "count": packed["count"]}
        for extra in ("truncated", "limit_applied", "total_available", "hint"):
            if extra in packed:
                body[extra] = packed[extra]
        return _ok(body)


    @tool(
        "query_body_measurements",
        "Query weight and body composition measurements.",
        {
            **RANGE,
            "metrics": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [
                        "weight_kg",
                        "bmi",
                        "body_fat_pct",
                        "muscle_mass_kg",
                        "water_pct",
                        "bone_mass_kg",
                        "visceral_fat_score",
                        "basal_metabolism_kcal",
                        "metabolic_age",
                    ],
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
        items = _need_query().get_body_measurements(
            arguments["start_date"],
            arguments["end_date"],
            _optional_str_list(arguments.get("metrics"), "metrics"),
            bool(arguments.get("latest_only")),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        return _ok({"measurements": items, "count": len(items)})


    @tool(
        "query_sleep",
        "Query sleep sessions (duration, times, score, stages; prefer get_sleep_summary for trends).",
        {
            **RANGE,
            "include_naps": {
                "type": "boolean",
                "default": True,
                "description": "Include naps",
            },
            "raw_stages": {
                "type": "boolean",
                "default": False,
                "description": "Raw segments instead of stage totals",
            },
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_sleep(arguments: dict) -> dict:
        raw_naps = arguments.get("include_naps")
        sessions = _need_query().get_sleep_sessions(
            arguments["start_date"],
            arguments["end_date"],
            True if raw_naps is None else bool(raw_naps),
            compact_stages=not bool(arguments.get("raw_stages", False)),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        compact = [_compact_dict(s) for s in sessions]
        return _ok({"sessions": compact, "count": len(compact)})


    @tool(
        "query_workouts",
        "Query workouts filtered by activity type, duration, or distance.",
        {
            **RANGE,
            "activity_types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Activity type filter (case-insensitive)",
            },
            "min_duration": {"type": "integer", "description": "Min duration (minutes)"},
            "min_distance_km": {"type": "number", "description": "Min distance (km)"},
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_workouts(arguments: dict) -> dict:
        workouts = _need_query().get_workouts(
            arguments["start_date"],
            arguments["end_date"],
            _optional_str_list(arguments.get("activity_types"), "activity_types"),
            arguments.get("min_duration"),
            arguments.get("min_distance_km"),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        compact = [_compact_dict(w) for w in workouts]
        return _ok({"workouts": compact, "count": len(compact)})


    @tool(
        "query_spo2",
        "Query raw SpO2 samples (default cap 500).",
        {**RANGE, **LIMIT, **FORCE_REFRESH},
        ("start_date", "end_date"),
    )
    def _handle_query_spo2(arguments: dict) -> dict:
        qs = _need_query()
        eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"), default_sample_limit)
        fetch_limit = eff_limit + 1 if (applied_default and eff_limit is not None) else eff_limit
        samples = qs.get_spo2_samples(
            arguments["start_date"],
            arguments["end_date"],
            fetch_limit,
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        packed = _apply_sample_cap(
            samples,
            effective_limit=eff_limit,
            applied_default=applied_default,
            total_fn=lambda: qs.db.count(
                "spo2", qs.user_id, arguments["start_date"], arguments["end_date"]
            ),
            hint="Truncated to default safety limit. Pass an explicit limit or use query_metric_series(metric='spo2').",
        )
        body: dict[str, Any] = {"samples": packed["items"], "count": packed["count"]}
        for extra in ("truncated", "limit_applied", "total_available", "hint"):
            if extra in packed:
                body[extra] = packed[extra]
        return _ok(body)


    @tool(
        "query_stress",
        "Query raw stress samples (0-100, default cap 500).",
        {
            **RANGE,
            "level": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "Stress level filter",
            },
            **LIMIT,
            **FORCE_REFRESH,
        },
        ("start_date", "end_date"),
    )
    def _handle_query_stress(arguments: dict) -> dict:
        qs = _need_query()
        eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"), default_sample_limit)
        fetch_limit = eff_limit + 1 if (applied_default and eff_limit is not None) else eff_limit
        level = arguments.get("level")
        samples = qs.get_stress_samples(
            arguments["start_date"],
            arguments["end_date"],
            level,
            fetch_limit,
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        where = {"level": level} if level else None
        packed = _apply_sample_cap(
            samples,
            effective_limit=eff_limit,
            applied_default=applied_default,
            total_fn=lambda: qs.db.count(
                "stress", qs.user_id, arguments["start_date"], arguments["end_date"], where=where
            ),
            hint="Truncated to default safety limit. Pass an explicit limit or use query_metric_series(metric='stress').",
        )
        body: dict[str, Any] = {"samples": packed["items"], "count": packed["count"]}
        for extra in ("truncated", "limit_applied", "total_available", "hint"):
            if extra in packed:
                body[extra] = packed[extra]
        return _ok(body)


    @tool(
        "query_abnormal_heart_beat",
        "Query abnormal heart beat events.",
        {**RANGE, **LIMIT, **FORCE_REFRESH},
        ("start_date", "end_date"),
    )
    def _handle_query_abnormal_heart_beat(arguments: dict) -> dict:
        qs = _need_query()
        eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"), default_sample_limit)
        fetch_limit = eff_limit + 1 if (applied_default and eff_limit is not None) else eff_limit
        events = qs.get_abnormal_heart_beat_events(
            arguments["start_date"],
            arguments["end_date"],
            fetch_limit,
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        packed = _apply_sample_cap(
            events,
            effective_limit=eff_limit,
            applied_default=applied_default,
            total_fn=lambda: qs.db.count(
                "abnormal_heart_beat", qs.user_id, arguments["start_date"], arguments["end_date"]
            ),
            hint="Truncated to default safety limit. Pass an explicit limit to retrieve more events.",
        )
        body: dict[str, Any] = {"events": packed["items"], "count": packed["count"]}
        for extra in ("truncated", "limit_applied", "total_available", "hint"):
            if extra in packed:
                body[extra] = packed[extra]
        return _ok(body)


    @tool(
        "get_data_coverage",
        "Get local SQLite date range, day count, and row count per data type.",
        {
            "data_types": {
                "type": "array",
                "items": {"type": "string", "enum": list(DATA_TYPES)},
                "description": "Types to inspect (default: all)",
            },
            **FORCE_REFRESH,
        },
    )
    def _handle_get_data_coverage(arguments: dict) -> dict:
        coverage = _need_query().get_data_coverage(
            _optional_str_list(arguments.get("data_types"), "data_types"),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        return _ok({"coverage": coverage})


    # ------------------------------------------------------------------ analytics


    @tool(
        "get_health_overview",
        "Single-day health snapshot (default today): steps, last night's sleep, resting HR, latest SpO2/stress/weight, and 7-day averages.",
        {"date": {**DATE, "description": "YYYY-MM-DD (default today)"}, **FORCE_REFRESH},
    )
    def _handle_get_health_overview(arguments: dict) -> dict:
        as_of = arguments.get("date")
        if as_of is not None and not isinstance(as_of, str):
            raise ValueError("date must be a YYYY-MM-DD string")
        return _ok(
            _need_query().get_overview(
                as_of,
                force_refresh=bool(arguments.get("force_refresh", False)),
            )
        )


    @tool(
        "get_period_report",
        "Period health report (activity, sleep, HR, SpO2, stress, workouts, weight) with change_pct vs prior period.",
        {**RANGE, **FORCE_REFRESH},
        ("start_date", "end_date"),
    )
    def _handle_get_period_report(arguments: dict) -> dict:
        return _ok(
            _need_query().get_period_report(
                arguments["start_date"],
                arguments["end_date"],
                force_refresh=bool(arguments.get("force_refresh", False)),
            )
        )


    @tool(
        "get_sleep_summary",
        "Sleep analysis: avg duration/score, bedtime/wake times, regularity, stage shares, and nights <6h.",
        {**RANGE, **FORCE_REFRESH},
        ("start_date", "end_date"),
    )
    def _handle_get_sleep_summary(arguments: dict) -> dict:
        return _ok(
            _need_query().get_sleep_summary(
                arguments["start_date"],
                arguments["end_date"],
                force_refresh=bool(arguments.get("force_refresh", False)),
            )
        )


    @tool(
        "get_heart_rate_summary",
        "Heart rate analysis: daily resting/min/avg/max BPM and sample counts per intensity zone.",
        {**RANGE, **FORCE_REFRESH},
        ("start_date", "end_date"),
    )
    def _handle_get_heart_rate_summary(arguments: dict) -> dict:
        return _ok(
            _need_query().get_heart_rate_summary(
                arguments["start_date"],
                arguments["end_date"],
                force_refresh=bool(arguments.get("force_refresh", False)),
            )
        )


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
        raw_goal = arguments.get("step_goal")
        if isinstance(raw_goal, bool):
            raise ValueError("step_goal must be a positive integer")
        goal = 8000 if raw_goal is None else int(raw_goal)
        return _ok(
            _need_query().get_personal_records(
                goal,
                force_refresh=bool(arguments.get("force_refresh", False)),
            )
        )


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
        gaps = _need_query().find_data_gaps(
            arguments["start_date"],
            arguments["end_date"],
            _optional_str_list(arguments.get("data_types"), "data_types"),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
        return _ok({"gaps": gaps})
