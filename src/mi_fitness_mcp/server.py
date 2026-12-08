"""MCP server for Mi Fitness: a tool registry on top of the local database."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any

from mcp.server import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from mi_fitness_mcp import __version__
from mi_fitness_mcp.cache import (
    TTLCache,
    local_today_str,
    make_cache_key,
    ttl_for_date_range,
)
from mi_fitness_mcp.constants import (
    AGGREGATIONS,
    DATA_TYPES,
    GRANULARITIES,
    MAX_SQLITE_LIMIT,
    SERIES_METRICS,
)

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

logger = logging.getLogger(__name__)

_STRUCTURED_TOOLS = frozenset({"get_health_overview", "get_period_report", "query_metric_series"})
_SYNC_RESULT_TOOLS = frozenset({"sync_data", "get_sync_status"})
_METRIC_EVIDENCE_SCHEMA = {
    "type": "object",
    "required": ["start_date", "end_date", "data_through", "unit", "coverage"],
    "properties": {
        "start_date": {"type": "string", "format": "date"},
        "end_date": {"type": "string", "format": "date"},
        "data_through": {"type": ["string", "null"], "format": "date"},
        "unit": {"type": "string"},
        "coverage": {
            "type": "object",
            "required": ["days_in_range", "observed_days", "missing_days", "ratio"],
            "properties": {
                "days_in_range": {"type": "integer", "minimum": 1},
                "observed_days": {"type": "integer", "minimum": 0},
                "missing_days": {"type": "integer", "minimum": 0},
                "ratio": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
    },
}
_TRUSTED_OUTPUT = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"enum": ["ok", "error"]},
        "data": {
            "type": "object",
            "required": ["evidence"],
            "properties": {"evidence": {"type": "object", "additionalProperties": _METRIC_EVIDENCE_SCHEMA}},
        },
        "error": {"type": "string"},
    },
    "if": {"properties": {"status": {"const": "ok"}}},
    "then": {"required": ["data"]},
}


async def _on_list_tools(_ctx: Any, _params: Any) -> ListToolsResult:
    return ListToolsResult(tools=await list_tools())


async def _on_call_tool(_ctx: Any, params: Any) -> CallToolResult:
    content = await call_tool(params.name, params.arguments)
    if params.name in _STRUCTURED_TOOLS:
        payload = json.loads(content[0].text)
        return CallToolResult(content=content, structured_content=payload, is_error=payload["status"] == "error")
    if params.name in _SYNC_RESULT_TOOLS:
        status = json.loads(content[0].text)["status"]
        return CallToolResult(content=content, is_error=status in {"error", "incomplete", "partial", "cancelled"})
    return CallToolResult(content=content)


app = Server(
    "mi-fitness-mcp",
    version=__version__,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
)

config = None
db = None
adapter = None
sync_service = None
query_service = None
demo_mode = False
sync_tasks: dict[str, dict[str, Any]] = {}
sync_active = False
MAX_SYNC_TASKS = 100
DEFAULT_SAMPLE_LIMIT = 500
_mcp_response_cache = TTLCache("mcp_json", copy_on_read=False)
_query_pool: ThreadPoolExecutor | None = None
_CACHEABLE_TOOLS = frozenset(
    {
        "get_daily_summary",
        "query_metric_series",
        "query_heart_rate",
        "query_body_measurements",
        "query_sleep",
        "query_workouts",
        "query_spo2",
        "query_stress",
        "query_abnormal_heart_beat",
        "get_data_coverage",
        "get_health_overview",
        "get_period_report",
        "get_sleep_summary",
        "get_heart_rate_summary",
        "get_personal_records",
        "find_data_gaps",
    }
)


def _default_sample_limit() -> int | None:
    raw = os.environ.get("MI_FITNESS_DEFAULT_SAMPLE_LIMIT")
    if raw is None or not raw.strip():
        return DEFAULT_SAMPLE_LIMIT
    try:
        val = int(raw.strip())
        if val > MAX_SQLITE_LIMIT:
            return DEFAULT_SAMPLE_LIMIT
        return val if val > 0 else None
    except ValueError:
        return DEFAULT_SAMPLE_LIMIT


def clear_caches() -> None:
    """Clear MCP response, query service, and cloud adapter caches."""
    _mcp_response_cache.clear()
    if query_service is not None and hasattr(query_service, "clear_cache"):
        query_service.clear_cache()
    if adapter is not None and hasattr(adapter, "clear_cache"):
        adapter.clear_cache()


def get_cache_stats() -> dict[str, Any]:
    """Return observability metrics for every active cache layer."""
    stats: dict[str, Any] = {"mcp_response": _mcp_response_cache.stats()}
    if query_service is not None and hasattr(query_service, "cache_stats"):
        stats["query_service"] = query_service.cache_stats()
    if adapter is not None and hasattr(adapter, "cache_stats"):
        stats["cloud_adapter"] = adapter.cache_stats()
    return stats


def _prune_sync_tasks() -> None:
    finished = [i for i, s in sync_tasks.items() if s.get("status") not in {"queued", "running"}]
    for sync_id in finished[: max(0, len(sync_tasks) - MAX_SYNC_TASKS + 1)]:
        sync_tasks.pop(sync_id, None)


def _compact_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _compact_sync_result(result: dict[str, Any]) -> dict[str, Any]:
    """Fold large all-ok chunk arrays in sync_data output while preserving all error details."""
    raw_results = result.get("results")
    if not isinstance(raw_results, list):
        return result
    compact_items: list[dict[str, Any]] = []
    for item in raw_results:
        if not isinstance(item, dict):
            compact_items.append(item)
            continue
        chunks = item.get("chunks")
        if (
            isinstance(chunks, list)
            and len(chunks) > 2
            and all(c.get("status") == "ok" for c in chunks)
        ):
            compact_item = {k: v for k, v in item.items() if k != "chunks"}
            compact_item["chunks_ok"] = len(chunks)
        else:
            compact_item = dict(item)
        if isinstance(compact_item.get("duration_seconds"), float):
            compact_item["duration_seconds"] = round(compact_item["duration_seconds"], 3)
        compact_items.append(compact_item)
    return {**result, "results": compact_items}


# ------------------------------------------------------------------ tool registry


@dataclass(frozen=True)
class ToolSpec:
    description: str
    properties: dict[str, Any]
    required: tuple[str, ...]
    handler: Callable[[dict], dict | Awaitable[dict]]

    def tool(self, name: str) -> Tool:
        schema: dict[str, Any] = {"type": "object", "properties": self.properties}
        if self.required:
            schema["required"] = list(self.required)
        return Tool(
            name=name, description=self.description, input_schema=schema,
            output_schema=_TRUSTED_OUTPUT if name in _STRUCTURED_TOOLS else None,
        )


TOOLS: dict[str, ToolSpec] = {}


def tool(
    name: str,
    description: str,
    properties: dict[str, Any] | None = None,
    required: tuple[str, ...] = (),
):
    def register(fn: Callable[[dict], dict | Awaitable[dict]]):
        TOOLS[name] = ToolSpec(description, properties or {}, required, fn)
        return fn

    return register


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


async def list_tools() -> list[Tool]:
    return [spec.tool(name) for name, spec in TOOLS.items()]


def _serialize(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":"))


def _tool_cache_end_date(name: str, arguments: dict[str, Any]) -> str | None:
    if name in {"get_data_coverage", "get_personal_records"}:
        return None
    if name == "get_health_overview":
        return arguments.get("date") or local_today_str()
    return arguments.get("end_date") or arguments.get("date")


async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
    spec = TOOLS.get(name)
    args = arguments or {}
    if spec is None:
        return [TextContent(type="text", text=_serialize({"status": "error", "error": f"Unknown tool: {name}"}))]

    try:
        force_refresh = bool(args.get("force_refresh", False))
        if name in _CACHEABLE_TOOLS and query_service is not None:
            qs_ver = query_service._cache_version() if hasattr(query_service, "_cache_version") else "0"
            clear_epoch = getattr(query_service, "_clear_epoch", 0)
            cache_params = {k: v for k, v in args.items() if k != "force_refresh"}
            if name == "get_personal_records" or (name == "get_health_overview" and not cache_params.get("date")):
                cache_params["_today"] = local_today_str()
            cache_key = make_cache_key(
                "mcp_json",
                f"{id(query_service)}:{getattr(query_service, 'user_id', 'unknown')}",
                f"{qs_ver}.{clear_epoch}",
                name,
                cache_params,
            )
            ttl = ttl_for_date_range(_tool_cache_end_date(name, args))

            async def _run_and_encode() -> str:
                if iscoroutinefunction(spec.handler):
                    return _serialize(await spec.handler(args))

                def read() -> str:
                    return _serialize(spec.handler(args))

                if _query_pool is None:
                    return read()
                return await asyncio.get_running_loop().run_in_executor(_query_pool, read)

            text = await _mcp_response_cache.get_or_set_async(
                cache_key, _run_and_encode, ttl, force_refresh=force_refresh
            )
            return [TextContent(type="text", text=text)]

        result = spec.handler(args)
        if isinstance(result, Awaitable):
            result = await result
    except (ValueError, KeyError) as exc:
        message = f"Missing required parameter: {exc}" if isinstance(exc, KeyError) else str(exc)
        result = {"status": "error", "error": message}
    except Exception as exc:
        logger.exception("Mi Fitness tool error")
        result = {"status": "error", "error": str(exc)}
    return [TextContent(type="text", text=_serialize(result))]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "ok",
        "source": "cache",
        "generated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
        "timezone": config.timezone if config else "UTC",
        "data": data,
    }


def _need_query() -> AnalyticsService:
    if query_service is None:
        raise ValueError("Query service not initialized")
    return query_service


def _resolve_sample_limit(raw_limit: Any) -> tuple[int | None, bool]:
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
    default_cap = _default_sample_limit()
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


# ------------------------------------------------------------------ connection & sync


@tool(
    "get_connection_status",
    "Check Mi Fitness cloud connection, region, last sync time, and active sync state.",
    {**FORCE_REFRESH},
)
async def _handle_get_connection_status(arguments: dict | None = None) -> dict:
    args = arguments or {}
    if demo_mode:
        return {
            "mode": "demo",
            "connected": False,
            "available_data_types": list(DATA_TYPES),
            "sync_health": "unknown",
            "message": "演示模式：数据为合成数据，未连接小米云。",
            "connection_state": "demo",
            "sync_in_progress": False,
        }
    if not config or config.mode == "not_configured":
        return {
            "mode": "not_configured",
            "connected": False,
            "available_data_types": [],
            "sync_health": "unknown",
            "message": "Server not configured.",
        }

    force = bool(args.get("force_refresh", False))
    connected = False
    syncing = bool(sync_active or (sync_service and sync_service.sync_in_progress))
    if adapter is not None:
        if syncing:
            connected = adapter.is_connected()
        else:
            try:
                coro = adapter.health_check(force=True) if force else adapter.health_check()
                connected = await asyncio.wait_for(
                    coro, timeout=config.health_check_timeout_seconds
                )
            except Exception as exc:
                logger.warning("Connection health check failed: %s", exc)
    last_sync, synced_types = None, []
    if db and adapter:
        uid = adapter.get_user_id() or "unknown"
        if hasattr(db, "get_all_sync_states"):
            states = db.get_all_sync_states(uid)
        else:
            states = {
                dt: st for dt in DATA_TYPES if (st := db.get_sync_state(uid, dt)) is not None
            }
        for data_type in DATA_TYPES:
            state = states.get(data_type)
            if state and state.get("last_sync_at"):
                synced_types.append(data_type)
                when = datetime.fromisoformat(state["last_sync_at"])
                last_sync = when if last_sync is None or when > last_sync else last_sync
    result: dict[str, Any] = {
        "mode": config.mode,
        "connected": connected,
        "available_data_types": adapter.get_available_data_types() if connected else synced_types,
        "sync_health": "unknown",
        "connection_state": "connected" if connected else "disconnected",
        "region": config.region,
        "sync_in_progress": syncing,
    }
    if last_sync is not None:
        result["last_sync_at"] = last_sync.isoformat()
    last_hc = getattr(adapter, "last_health_check_at", None)
    if last_hc is not None:
        result["last_health_check_at"] = last_hc.isoformat() if isinstance(last_hc, datetime) else last_hc
    last_err = getattr(adapter, "last_error", None)
    if not connected and last_err:
        result["message"] = last_err
        result["last_connection_error"] = last_err
    return result


async def _background_sync(sync_id: str, arguments: dict) -> None:
    global sync_active
    try:
        sync_tasks[sync_id].update(status="running", started_at=datetime.now(UTC).isoformat())
        sync_tasks[sync_id] = await _run_sync_data(arguments, sync_id)
    except asyncio.CancelledError:
        sync_tasks[sync_id] = {"sync_id": sync_id, "status": "cancelled"}
        raise
    except Exception as exc:
        logger.exception("Background synchronization failed")
        sync_tasks[sync_id] = {
            "sync_id": sync_id,
            "status": "error",
            "error_code": type(exc).__name__,
            "error": str(exc),
        }
    finally:
        sync_active = False


@tool(
    "sync_data",
    "Sync Mi Fitness cloud data into local SQLite (incremental by default; last 30 days on first run). Set background=true for wide ranges and poll get_sync_status.",
    {
        "data_types": {
            "type": "array",
            "items": {"type": "string", "enum": list(DATA_TYPES)},
            "description": "Types to sync (default: all)",
        },
        **RANGE,
        "force_full_sync": {
            "type": "boolean",
            "description": "Ignore cursor; re-fetch range",
        },
        "background": {
            "type": "boolean",
            "default": False,
            "description": "Run async and return sync_id",
        },
        **FORCE_REFRESH,
    },
)
async def _handle_sync_data(arguments: dict) -> dict:
    global sync_active
    if demo_mode:
        return {"status": "error", "error": "演示模式不连接小米云，无需同步"}
    if sync_active:  # 检查与占位之间没有 await，前台/后台预占是原子的
        return {"status": "error", "error": "Another synchronization is in progress"}
    sync_active = True

    if arguments.get("background"):
        try:
            _prune_sync_tasks()
            sync_id = str(uuid.uuid4())
            sync_tasks[sync_id] = {
                "sync_id": sync_id,
                "status": "queued",
                "created_at": datetime.now(UTC).isoformat(),
            }
            sync_tasks[sync_id]["task"] = asyncio.create_task(
                _background_sync(sync_id, {**arguments, "background": False})
            )
            return {"status": "accepted", "sync_id": sync_id}
        except Exception:
            sync_active = False
            raise
    try:
        return await _run_sync_data(arguments)
    finally:
        sync_active = False


def _handle_get_sync_status(arguments: dict) -> dict:
    state = sync_tasks.get(arguments.get("sync_id"))
    if state is None:
        return {"status": "error", "error": "Unknown sync_id"}
    return {key: value for key, value in state.items() if key != "task"}


@tool(
    "get_sync_status",
    "Get progress and result of a background sync job.",
    {"sync_id": {"type": "string", "description": "Job ID from sync_data"}},
    ("sync_id",),
)
async def _get_sync_status_tool(arguments: dict) -> dict:
    return _handle_get_sync_status(arguments)


async def _run_sync_data(arguments: dict, sync_id: str | None = None) -> dict:
    from mi_fitness_mcp.services.sync_service import SyncInProgressError

    if not sync_service:
        return {"status": "error", "error": "Sync service not initialized"}
    data_types = _optional_str_list(arguments.get("data_types"), "data_types")
    if data_types == []:
        return {"status": "error", "error": "data_types must not be empty"}
    if not adapter.is_connected() and not await adapter.connect():
        return {"status": "error", "error": getattr(adapter, "last_error", None) or "Not connected"}
    force = bool(arguments.get("force_full_sync", False) or arguments.get("force_refresh", False))
    try:
        raw = await sync_service.sync_many(
            data_types or None,
            arguments.get("start_date"),
            arguments.get("end_date"),
            force,
            timeout_seconds=config.sync_type_timeout_seconds,
            sync_id=sync_id,
        )
        return _compact_sync_result(raw)
    except (ValueError, SyncInProgressError) as exc:
        return {"status": "error", "error": str(exc)}


@tool("get_profile", "Get account user ID and configured timezone.")
async def _handle_get_profile(_: dict | None = None) -> dict:
    if demo_mode:
        return _ok({"profile": {"user_id": "demo", "timezone": "Asia/Shanghai", "devices": []}})
    if not adapter or not adapter.is_connected():
        return {"status": "error", "error": "Not connected to data source"}
    return {
        "status": "ok",
        "source": config.mode if config else "unknown",
        "generated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
        "timezone": config.timezone if config else "UTC",
        "data": {
            "profile": {
                "user_id": adapter.get_user_id() or "unknown",
                "timezone": config.timezone if config else "UTC",
                "devices": [],
            }
        },
    }


# ------------------------------------------------------------------ raw queries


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
    eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"))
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
    eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"))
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
    eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"))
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
    eff_limit, applied_default = _resolve_sample_limit(arguments.get("limit"))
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


# ------------------------------------------------------------------ lifecycle


def configure_demo() -> None:
    global db, query_service, demo_mode
    from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = demo_database()
    query_service = AnalyticsService(db, DEMO_USER_ID)
    demo_mode = True


async def main(demo: bool = False):
    global config, db, adapter, sync_service, query_service, demo_mode, _query_pool
    from mcp.server.stdio import stdio_server

    from mi_fitness_mcp.config import load_config

    demo_mode = False
    db = adapter = sync_service = query_service = None
    pool = None
    try:
        if demo:
            config = load_config()
            configure_demo()
        else:
            from mi_fitness_mcp.auth import load_default_account
            from mi_fitness_mcp.services.analytics import AnalyticsService
            from mi_fitness_mcp.storage import Database

            config, user_id, pass_token = await asyncio.to_thread(load_default_account)
            db = Database(config.database_path)
            if user_id and pass_token:
                from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
                from mi_fitness_mcp.services.sync_service import SyncService

                adapter = MiFitnessCloudAdapter(
                    user_id=user_id, pass_token=pass_token, region=config.region
                )
                adapter.http_timeout = config.http_timeout_seconds
                adapter.request_retries = config.request_retries
                adapter.max_pages = config.max_pages
                # MCP stdio 必须先可用，状态/同步工具按需连接。
                sync_service = SyncService(
                    adapter, db, config.default_lookback_days, config.sync_chunk_days
                )
            query_service = AnalyticsService(
                db, (adapter.get_user_id() if adapter else None) or "unknown"
            )
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mi-fitness-query")
        _query_pool = pool
        async with stdio_server() as (read_stream, write_stream):
            await app.run(read_stream, write_stream, app.create_initialization_options())
    finally:
        _query_pool = None
        try:
            pending = [s.get("task") for s in sync_tasks.values() if s.get("task") is not None]
            for task in pending:
                if not task.done():
                    task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if pool is not None:
                await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)
            if adapter:
                with suppress(Exception):
                    await adapter.close()
        finally:
            if db and hasattr(db, "close"):
                db.close()


__all__ = ["__version__", "app", "clear_caches", "get_cache_stats", "main"]
