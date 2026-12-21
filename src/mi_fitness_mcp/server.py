"""MCP server for Mi Fitness: a tool registry on top of the local database."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any

from mcp.server import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

from mi_fitness_mcp import __version__
from mi_fitness_mcp.cache import (
    TTLCache,
    local_today_str,
    make_cache_key,
    ttl_for_date_range,
)
from mi_fitness_mcp.constants import (
    DATA_TYPES,
    MAX_SQLITE_LIMIT,
)
from mi_fitness_mcp.mcp_queries import (
    FORCE_REFRESH,
    RANGE,
    _optional_str_list,
    _strict_bool,
    _strict_str,
    register_query_tools,
)

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

logger = logging.getLogger(__name__)

_AGENT_TOOLS = frozenset({
    "get_health_context", "get_period_report", "get_data_coverage", "query_metric_series", "get_personal_insights",
})
_STRUCTURED_TOOLS = frozenset({
    "get_data_coverage",
    "get_health_overview",
    "get_health_context",
    "get_period_report",
    "get_personal_insights",
    "query_metric_series",
    "query_workouts",
    "get_sleep_summary",
    "get_heart_rate_summary",
    "get_personal_records",
    "find_data_gaps",
})
_METRIC_EVIDENCE_SCHEMA = {
    "type": "object",
    "required": ["start_date", "end_date", "data_through", "unit", "coverage"],
    "properties": {
        "start_date": {"type": "string", "format": "date"},
        "end_date": {"type": "string", "format": "date"},
        "data_through": {"type": ["string", "null"], "format": "date"},
        "unit": {"type": "string"},
        "source": {"type": ["string", "null"]},
        "quality": {"type": "string", "enum": ["complete", "partial", "empty", "in_progress", "future"]},
        "sample_count": {"type": "integer", "minimum": 0},
        "aggregation": {"type": "string"},
        "fields": {"type": "object", "description": "Per-field evidence; a complete count does not prove calorie coverage."},
        "note": {"type": "string"},
        "weighting": {"enum": ["day", "sample"]},
        "day_mean": {"type": ["number", "null"], "description": "Equal-day mean across the requested range."},
        "field_coverage": {
            "type": "object",
            "required": ["total_records", "observed_records", "missing_records", "ratio"],
            "properties": {
                "total_records": {"type": "integer", "minimum": 0},
                "observed_records": {"type": "integer", "minimum": 0},
                "missing_records": {"type": "integer", "minimum": 0},
                "ratio": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
            },
        },
        "coverage": {
            "type": "object",
            "required": ["days_in_range", "observed_days", "missing_days", "ratio"],
            "properties": {
                "days_in_range": {"type": "integer", "minimum": 1},
                "observed_days": {"type": "integer", "minimum": 0},
                "missing_days": {"type": "integer", "minimum": 0},
                "synced_days": {"type": "integer", "minimum": 0},
                "synced_empty_days": {"type": "integer", "minimum": 0},
                "not_applicable_days": {"type": "integer", "minimum": 0},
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
        "error_code": {"type": "string"},
        "retryable": {"type": "boolean"},
    },
    "if": {"properties": {"status": {"const": "ok"}}},
    "then": {"required": ["data"]},
}

_MCP_CACHE_MAX_BYTES = 8 * 1024 * 1024
_MCP_CACHE_MAX_ENTRY_BYTES = 256 * 1024
_DEFAULT_QUERY_TIMEOUT_SECONDS = 30.0


def _mcp_entry_weight(item: Any) -> int:
    text = item[1] if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], str) else str(item)
    size = len(text.encode("utf-8"))
    if size > _MCP_CACHE_MAX_ENTRY_BYTES:
        return _MCP_CACHE_MAX_BYTES + 1  # Skip caching oversized raw payloads.
    return max(1, size)


def _query_timeout_seconds() -> float | None:
    raw = os.environ.get("MI_FITNESS_QUERY_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return _DEFAULT_QUERY_TIMEOUT_SECONDS
    try:
        val = float(raw.strip())
        return val if val > 0 else None
    except ValueError:
        return _DEFAULT_QUERY_TIMEOUT_SECONDS


def _error(message: str, *, code: str = "internal_error", retryable: bool = False) -> dict[str, Any]:
    return {
        "status": "error",
        "error": message,
        "error_code": code,
        "retryable": retryable,
    }


class _NotConfiguredError(RuntimeError):
    """Raised when the local query service has not been initialized."""


def _classify_error(exc: BaseException) -> tuple[str, str, bool]:
    if isinstance(exc, _NotConfiguredError):
        return "not_configured", str(exc), False
    if isinstance(exc, KeyError):
        return "invalid_argument", f"Missing required parameter: {exc}", False
    if isinstance(exc, (ValueError, TypeError)):
        return "invalid_argument", str(exc), False
    if isinstance(exc, TimeoutError):
        return "timeout", "Query timed out", True
    if type(exc).__name__ == "SyncInProgressError":
        return "sync_in_progress", str(exc), True
    return "internal_error", str(exc), False


class _ToolStats:
    """Thread-safe per-tool latency, response size, and error telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_tool: dict[str, dict[str, Any]] = {}

    def record(self, name: str, elapsed_ms: float, payload_bytes: int, is_error: bool) -> None:
        with self._lock:
            entry = self._by_tool.get(name)
            if entry is None:
                entry = {
                    "calls": 0,
                    "errors": 0,
                    "total_bytes": 0,
                    "latencies_ms": deque(maxlen=128),
                }
                self._by_tool[name] = entry
            entry["calls"] += 1
            if is_error:
                entry["errors"] += 1
            entry["total_bytes"] += payload_bytes
            entry["latencies_ms"].append(elapsed_ms)

    def clear(self) -> None:
        with self._lock:
            self._by_tool.clear()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {}
            for name, entry in self._by_tool.items():
                lats = sorted(entry["latencies_ms"])
                calls = entry["calls"]
                p50 = lats[len(lats) // 2] if lats else 0.0
                p95 = lats[min(len(lats) - 1, int(len(lats) * 0.95))] if lats else 0.0
                out[name] = {
                    "calls": calls,
                    "errors": entry["errors"],
                    "avg_bytes": round(entry["total_bytes"] / calls) if calls else 0,
                    "p50_ms": round(p50, 2),
                    "p95_ms": round(p95, 2),
                }
            return out


_tool_stats = _ToolStats()


async def _on_list_tools(_ctx: Any, _params: Any) -> ListToolsResult:
    return ListToolsResult(tools=await list_tools())


async def _on_call_tool(_ctx: Any, params: Any) -> CallToolResult:
    payload, text = await _call_tool_payload(params.name, params.arguments)
    if agent_mode and payload.get("status") == "ok" and os.environ.get("MI_FITNESS_MCP_TEXT") != "json":
        data = payload["data"]
        period = data.get("period", params.arguments or {})
        span = " – ".join(str(period[k]) for k in ("start_date", "end_date") if k in period)
        parts = []
        if params.name == "get_health_context":
            for key, item in data["metrics"].items():
                value = "未知" if item["value"] is None else f'{item["value"]} {item["unit"]}'
                label = "静息心率（按样本）" if key == "heart_rate" else key
                parts.append(f'{label}: {value}（覆盖 {item["observed_days"]} 天，缺 {item["missing_days"]} 天）')
            if "workouts" in data["metrics"]:
                kcal = data["metrics"]["workouts"]["workout_kcal"]
                field = data["evidence"]["workouts"]["fields"]["workout_kcal"]
                parts.append("运动热量未知" if kcal is None else f"运动热量 {kcal} kcal")
                if field.get("note"):
                    coverage = field["field_coverage"]
                    parts.append(f'{field["note"]}（{coverage["observed_records"]}/{coverage["total_records"]} 次）')
        elif params.name == "query_metric_series":
            metric = data["metric"]
            ev = data["evidence"][metric]
            cov = ev["coverage"]
            parts.append(f'{metric}: {data["count"]} 个点，缺 {cov["missing_days"]} 天')
            if ev.get("weighting"):
                by_day = data.get("summary", {}).get("avg_weighting") == "day" or ev["weighting"] == "day"
                parts.append("按有效日等权" if by_day else "按样本平均")
            if cov.get("not_applicable_days"):
                parts.append(f'{cov["not_applicable_days"]} 天已同步无运动')
            if ev.get("note"):
                parts.append(ev["note"])
        else:
            parts.append("结果见 structuredContent")
            if params.name == "get_period_report":
                if "avg_resting_heart_rate" in data["metrics"]:
                    parts.append("心率按样本平均")
                if note := data["evidence"].get("workout_kcal", {}).get("note"):
                    parts.append(note)
        text = f'{payload["data_mode"]} {span} · {"；".join(parts)}。'
    content = [TextContent(type="text", text=text)]
    is_error = payload.get("status") in {"error", "incomplete", "partial", "cancelled"}
    if params.name in _STRUCTURED_TOOLS:
        return CallToolResult(content=content, structured_content=payload, is_error=is_error)
    return CallToolResult(content=content, is_error=is_error)


app = Server(
    "mi-fitness-mcp",
    version=__version__,
    instructions=(
        "Local history. Prefer get_health_context(metrics, start_date OR days, end_date). For current data only "
        "set compare='none' and include_baseline=false. Use structuredContent. Agent daily series/charts: 31 days max. "
        "Use get_data_coverage(include_fields=true) for field availability. Report dates, units, observed days "
        "and data_through. Missing is not zero. Check field_coverage before quoting workout totals. "
        "Do not substitute all HR for resting HR or mix sample- and day-weighted means. "
        "Never ask for login secrets. Do not diagnose from these data."
    ),
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
)

config = None
db = None
adapter = None
sync_service = None
query_service = None
demo_mode = False
agent_mode = False
_lazy_credentials: tuple[str, str] | None = None
sync_tasks: dict[str, dict[str, Any]] = {}
sync_active = False
MAX_SYNC_TASKS = 100
DEFAULT_SAMPLE_LIMIT = 500
_mcp_response_cache = TTLCache(
    "mcp_json",
    copy_on_read=False,
    budget=(_MCP_CACHE_MAX_BYTES, _mcp_entry_weight),
)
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
        "get_health_context",
        "get_period_report",
        "get_sleep_summary",
        "get_heart_rate_summary",
        "get_personal_insights",
        "get_personal_records",
        "find_data_gaps",
    }
)


def _ensure_cloud_services() -> None:
    """Materialize cloud adapter and SyncService lazily on first cloud/sync tool call."""
    global adapter, sync_service, _lazy_credentials
    if demo_mode or (adapter is not None and sync_service is not None):
        return
    if config is None or db is None or _lazy_credentials is None:
        return
    user_id, pass_token = _lazy_credentials
    if not (user_id and pass_token):
        return
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.services.sync_service import SyncService

    if adapter is None:
        built = MiFitnessCloudAdapter(
            user_id=user_id, pass_token=pass_token, region=config.region
        )
        built.http_timeout = config.http_timeout_seconds
        built.request_retries = config.request_retries
        built.max_pages = config.max_pages
        adapter = built
    if sync_service is None:
        sync_service = SyncService(
            adapter, db, config.default_lookback_days, config.sync_chunk_days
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
    """Return observability metrics for every active cache layer and tool telemetry."""
    stats: dict[str, Any] = {
        "mcp_response": _mcp_response_cache.stats(),
        "tools": _tool_stats.snapshot(),
    }
    if query_service is not None and hasattr(query_service, "cache_stats"):
        stats["query_service"] = query_service.cache_stats()
    if adapter is not None and hasattr(adapter, "cache_stats"):
        stats["cloud_adapter"] = adapter.cache_stats()
    return stats


def _prune_sync_tasks() -> None:
    finished = [i for i, s in sync_tasks.items() if s.get("status") not in {"queued", "running"}]
    for sync_id in finished[: max(0, len(sync_tasks) - MAX_SYNC_TASKS + 1)]:
        sync_tasks.pop(sync_id, None)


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
        schema: dict[str, Any] = {"type": "object", "properties": self.properties, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        output = _TRUSTED_OUTPUT if name in _STRUCTURED_TOOLS else None
        if name == "get_data_coverage":
            output = {"type": "object", "required": ["status"], "properties": {
                "status": {"enum": ["ok", "error"]},
                "data": {"type": "object", "required": ["coverage"], "properties": {"coverage": {"type": "array"}}},
            }}
        return Tool(
            name=name, description=self.description, input_schema=schema,
            output_schema=output,
            annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
            if name in _AGENT_TOOLS else None,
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


def _enabled(name: str) -> bool:
    return not agent_mode or name in _AGENT_TOOLS


async def list_tools() -> list[Tool]:
    return [spec.tool(name) for name, spec in TOOLS.items() if _enabled(name)]


def _serialize(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str, ensure_ascii=False, separators=(",", ":"))


def _tool_cache_end_date(name: str, arguments: dict[str, Any]) -> str | None:
    if name in {"get_data_coverage", "get_personal_records"}:
        return None
    if name == "get_health_overview":
        return arguments.get("date") or local_today_str()
    if name == "get_health_context":
        return arguments.get("end_date") or local_today_str()
    return arguments.get("end_date") or arguments.get("date")


async def _call_tool_payload(
    name: str, arguments: dict[str, Any] | None
) -> tuple[dict[str, Any], str]:
    t0 = time.perf_counter()
    # Enforce the same allowlist on direct calls, before any cache lookup.
    spec = TOOLS.get(name) if _enabled(name) else None
    if spec is None:
        payload = _error(f"Unknown tool: {name}", code="unknown_tool", retryable=False)
        text = _serialize(payload)
        _tool_stats.record(name, (time.perf_counter() - t0) * 1000, len(text.encode("utf-8")), True)
        return payload, text

    if arguments is not None and not isinstance(arguments, dict):
        payload = _error("Tool arguments must be a JSON object", code="invalid_argument", retryable=False)
        text = _serialize(payload)
        _tool_stats.record(name, (time.perf_counter() - t0) * 1000, len(text.encode("utf-8")), True)
        return payload, text

    args = arguments or {}
    try:
        if args.keys() - spec.properties.keys():
            raise ValueError("unknown argument; check tool input schema")
        if name in _AGENT_TOOLS and any(args[k] is None for k in ("start_date", "end_date", "days", "metrics") if k in args):
            raise ValueError("omit optional date/metric arguments instead of sending null")
        if agent_mode and (
            (name == "query_metric_series" and args.get("granularity") in (None, "day")
             and args.get("detail", "full") != "summary")
            or (name == "get_period_report" and "chart_metric" in args)
        ):
            start, end = args.get("start_date"), args.get("end_date")
            if not isinstance(start, str) or not isinstance(end, str):
                raise ValueError("start_date and end_date are required")
            if (date.fromisoformat(end) - date.fromisoformat(start)).days >= 31:
                raise ValueError("agent daily series limit: 31 days per period; use week, month or summary")
        force_refresh = _strict_bool(args.get("force_refresh"), "force_refresh", default=False)
        timeout = _query_timeout_seconds()
        if name in _CACHEABLE_TOOLS and query_service is not None:
            qs_ver = query_service._cache_version() if hasattr(query_service, "_cache_version") else "0"
            clear_epoch = getattr(query_service, "_clear_epoch", 0)
            cache_params = {k: v for k, v in args.items() if k != "force_refresh"}
            if (
                name == "get_personal_records"
                or (name == "get_health_overview" and not cache_params.get("date"))
                or (name == "get_health_context" and not cache_params.get("end_date"))
            ):
                cache_params["_today"] = local_today_str()
            cache_key = make_cache_key(
                "mcp_json",
                f"{id(query_service)}:{getattr(query_service, 'user_id', 'unknown')}",
                f"{qs_ver}.{clear_epoch}",
                name,
                cache_params,
            )
            ttl = ttl_for_date_range(_tool_cache_end_date(name, args))

            async def _run_and_encode() -> tuple[dict[str, Any], str]:
                if iscoroutinefunction(spec.handler):
                    res = await spec.handler(args)
                    return res, _serialize(res)

                def read() -> tuple[dict[str, Any], str]:
                    qs_db = getattr(query_service, "db", None)
                    deadline_ctx = (
                        qs_db.query_deadline(timeout)
                        if qs_db is not None and hasattr(qs_db, "query_deadline")
                        else nullcontext()
                    )
                    with deadline_ctx:
                        res = spec.handler(args)
                        return res, _serialize(res)

                if _query_pool is None:
                    return read()
                fut = asyncio.get_running_loop().run_in_executor(_query_pool, read)
                if timeout is not None:
                    return await asyncio.wait_for(fut, timeout=timeout)
                return await fut

            payload, text = await _mcp_response_cache.get_or_set_async(
                cache_key,
                _run_and_encode,
                ttl,
                force_refresh=force_refresh,
                coalesce_refresh=True,
            )
            is_err = payload.get("status") in {"error", "incomplete", "partial", "cancelled"}
            _tool_stats.record(name, (time.perf_counter() - t0) * 1000, len(text.encode("utf-8")), is_err)
            return payload, text

        result = spec.handler(args)
        if isinstance(result, Awaitable):
            result = await result
    except Exception as exc:
        code, message, retryable = _classify_error(exc)
        if code == "internal_error":
            logger.exception("Mi Fitness tool error")
        result = _error(message, code=code, retryable=retryable)

    text = _serialize(result)
    is_err = result.get("status") in {"error", "incomplete", "partial", "cancelled"}
    _tool_stats.record(name, (time.perf_counter() - t0) * 1000, len(text.encode("utf-8")), is_err)
    return result, text


async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
    _, text = await _call_tool_payload(name, arguments)
    return [TextContent(type="text", text=text)]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "ok",
        "source": "cache",
        "data_mode": "demo" if demo_mode else "local",
        "generated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(),
        "timezone": config.timezone if config else "UTC",
        "data": data,
    }


def _need_query() -> AnalyticsService:
    if query_service is None:
        if agent_mode:
            raise _NotConfiguredError("Set up and sync locally, then restart the agent server, or use --demo")
        raise _NotConfiguredError("Query service not initialized")
    return query_service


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

    _ensure_cloud_services()
    force = _strict_bool(args.get("force_refresh"), "force_refresh", default=False)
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
        progress: dict[str, Any] = {}
        sync_tasks[sync_id].update(
            status="running", started_at=datetime.now(UTC).isoformat(), progress=progress,
        )

        def on_progress(chunk: dict[str, Any]) -> None:
            dt = chunk["data_type"]
            done = progress.get(dt, {}).get("completed_chunks", 0)
            progress[dt] = {**chunk, "completed_chunks": done + (chunk.get("status") == "ok")}

        if _run_sync_data is _DEFAULT_RUN_SYNC_DATA:
            result = await _run_sync_data(arguments, sync_id, on_progress=on_progress)
        else:
            result = await _run_sync_data(arguments, sync_id)
        if progress and "progress" not in result:
            result = {**result, "progress": progress}
        sync_tasks[sync_id] = result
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
            "retryable": False,
        }
    finally:
        sync_active = False


@tool(
    "sync_data",
    "Sync Mi Fitness cloud data into local SQLite. Supports gaps_only, preview_only (no cloud calls), and background jobs.",
    {
        "data_types": {
            "type": "array",
            "items": {"type": "string", "enum": list(DATA_TYPES)},
            "description": "Types to sync (default: all)",
        },
        **RANGE,
        "force_full_sync": {
            "type": "boolean",
            "description": "Ignore cursor and re-fetch range",
        },
        "gaps_only": {
            "type": "boolean",
            "default": False,
            "description": "Sync only missing whole-day gaps (1-90 days, core 5 types)",
        },
        "preview_only": {
            "type": "boolean",
            "default": False,
            "description": "Preview missing-day gaps locally without connecting to cloud",
        },
        "background": {
            "type": "boolean",
            "default": False,
            "description": "Run async and return sync_id",
        },
    },
)
async def _handle_sync_data(arguments: dict) -> dict:
    global sync_active
    from mi_fitness_mcp.storage import validate_date

    preview_only = _strict_bool(arguments.get("preview_only"), "preview_only", default=False)
    gaps_only = _strict_bool(arguments.get("gaps_only"), "gaps_only", default=False)
    background = _strict_bool(arguments.get("background"), "background", default=False)
    force_full = _strict_bool(arguments.get("force_full_sync"), "force_full_sync", default=False)
    if not force_full and arguments.get("force_refresh") is not None:
        force_full = _strict_bool(arguments.get("force_refresh"), "force_refresh", default=False)

    start_arg = arguments.get("start_date")
    end_arg = arguments.get("end_date")
    if start_arg is not None:
        if not isinstance(start_arg, str):
            raise ValueError("start_date must be a YYYY-MM-DD string")
        validate_date(start_arg, "start_date")
    if end_arg is not None:
        if not isinstance(end_arg, str):
            raise ValueError("end_date must be a YYYY-MM-DD string")
        validate_date(end_arg, "end_date")
    if start_arg is not None and end_arg is not None and start_arg > end_arg:
        raise ValueError("start_date must not be after end_date")

    data_types = _optional_str_list(arguments.get("data_types"), "data_types")
    if data_types is not None and not data_types:
        raise ValueError("data_types must not be empty")
    if gaps_only:
        from mi_fitness_mcp.services.sync_service import validate_gap_request

        validate_gap_request(data_types, start_arg, end_arg, force_full)

    if preview_only:
        qs = _need_query()
        if not start_arg or not end_arg:
            raise ValueError("preview_only requires explicit start_date and end_date")
        gaps = qs.find_data_gaps(start_arg, end_arg, data_types)
        return _ok({
            "preview": True,
            "start_date": start_arg,
            "end_date": end_arg,
            "gaps_only": gaps_only,
            "missing_days_total": sum(g["missing_days"] for g in gaps),
            "gaps": gaps,
        })

    if demo_mode:
        return _error("演示模式不连接小米云，无需同步", code="not_configured", retryable=False)

    if sync_active:  # 检查与占位之间没有 await，前台/后台预占是原子的
        return _error("Another synchronization is in progress", code="sync_in_progress", retryable=True)
    sync_active = True

    if background:
        try:
            _prune_sync_tasks()
            sync_id = str(uuid.uuid4())
            sync_tasks[sync_id] = {
                "sync_id": sync_id,
                "status": "queued",
                "created_at": datetime.now(UTC).isoformat(),
            }
            task = asyncio.create_task(
                _background_sync(sync_id, {**arguments, "background": False})
            )
            sync_tasks[sync_id]["task"] = task

            def _on_sync_done(done_task: asyncio.Task[None], *, _sid: str = sync_id) -> None:
                global sync_active
                entry = sync_tasks.get(_sid)
                if done_task.cancelled() and (entry is None or entry.get("status") in {"queued", "running"}):
                    sync_tasks[_sid] = {"sync_id": _sid, "status": "cancelled"}
                sync_active = False

            task.add_done_callback(_on_sync_done)
            return {"status": "accepted", "sync_id": sync_id}
        except Exception:
            sync_active = False
            raise
    try:
        return await _run_sync_data(arguments)
    finally:
        sync_active = False


def _handle_get_sync_status(arguments: dict) -> dict:
    sync_id = _strict_str(arguments.get("sync_id"), "sync_id")
    state = sync_tasks.get(sync_id)
    if state is None:
        return _error("Unknown sync_id", code="not_found", retryable=False)
    return {key: value for key, value in state.items() if key != "task"}


@tool(
    "get_sync_status",
    "Get live progress and result of a background sync job.",
    {"sync_id": {"type": "string", "description": "Job ID from sync_data"}},
    ("sync_id",),
)
async def _get_sync_status_tool(arguments: dict) -> dict:
    return _handle_get_sync_status(arguments)


@tool(
    "cancel_sync",
    "Cancel an active background sync job by sync_id.",
    {"sync_id": {"type": "string", "description": "Job ID from sync_data"}},
    ("sync_id",),
)
async def _handle_cancel_sync(arguments: dict) -> dict:
    sync_id = _strict_str(arguments.get("sync_id"), "sync_id")
    state = sync_tasks.get(sync_id)
    if state is None:
        return _error("Unknown sync_id", code="not_found", retryable=False)
    task = state.get("task")
    if task is None or task.done():
        return {"status": "ok", "sync_id": sync_id, "cancelled": False, "job_status": state.get("status")}
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task
    final_status = sync_tasks.get(sync_id, {}).get("status")
    return {
        "status": "ok",
        "sync_id": sync_id,
        "cancelled": final_status == "cancelled",
        "job_status": final_status,
    }


async def _run_sync_data(
    arguments: dict,
    sync_id: str | None = None,
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict:
    from mi_fitness_mcp.services.sync_service import SyncInProgressError, validate_gap_request

    _ensure_cloud_services()
    if not sync_service:
        return _error("Sync service not initialized", code="not_configured", retryable=False)
    data_types = _optional_str_list(arguments.get("data_types"), "data_types")
    if data_types == []:
        return _error("data_types must not be empty", code="invalid_argument", retryable=False)
    gaps_only = _strict_bool(arguments.get("gaps_only"), "gaps_only", default=False)
    force = _strict_bool(arguments.get("force_full_sync"), "force_full_sync", default=False)
    if not force and arguments.get("force_refresh") is not None:
        force = _strict_bool(arguments.get("force_refresh"), "force_refresh", default=False)
    if gaps_only:
        validate_gap_request(data_types, arguments.get("start_date"), arguments.get("end_date"), force)
    if not adapter.is_connected() and not await adapter.connect():
        return _error(
            getattr(adapter, "last_error", None) or "Not connected",
            code="connection_failed",
            retryable=True,
        )
    try:
        kwargs: dict[str, Any] = {
            "timeout_seconds": config.sync_type_timeout_seconds,
            "sync_id": sync_id,
            "gaps_only": gaps_only,
        }
        if on_progress is not None:
            kwargs["on_progress"] = on_progress
        raw = await sync_service.sync_many(
            data_types or None,
            arguments.get("start_date"),
            arguments.get("end_date"),
            force,
            **kwargs,
        )
        return _compact_sync_result(raw)
    except SyncInProgressError as exc:
        return _error(str(exc), code="sync_in_progress", retryable=True)
    except ValueError as exc:
        return _error(str(exc), code="invalid_argument", retryable=False)


_DEFAULT_RUN_SYNC_DATA = _run_sync_data


@tool("get_profile", "Get account user ID and configured timezone.")
async def _handle_get_profile(_: dict | None = None) -> dict:
    if demo_mode:
        return _ok({"profile": {"user_id": "demo", "timezone": "Asia/Shanghai", "devices": []}})
    _ensure_cloud_services()
    if not adapter or not adapter.is_connected():
        return _error("Not connected to data source", code="not_connected", retryable=True)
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


register_query_tools(tool, _need_query, _ok, _default_sample_limit)


# ------------------------------------------------------------------ lifecycle


def configure_demo() -> None:
    global db, query_service, demo_mode
    from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = demo_database()
    query_service = AnalyticsService(db, DEMO_USER_ID)
    demo_mode = True


async def main(demo: bool = False, *, agent: bool = False):
    global config, db, adapter, sync_service, query_service, demo_mode, _query_pool, _lazy_credentials
    global agent_mode
    from mcp.server.stdio import stdio_server

    from mi_fitness_mcp.config import load_config

    agent_mode = agent
    demo_mode = False
    db = adapter = sync_service = query_service = None
    _lazy_credentials = None
    pool = None
    try:
        if demo:
            try:
                config = load_config(initialize=False)
            except TypeError:
                config = load_config()
            configure_demo()
        else:
            from mi_fitness_mcp.auth import load_default_account
            from mi_fitness_mcp.services.analytics import AnalyticsService
            from mi_fitness_mcp.storage import Database

            if agent:
                config, user_id, _ = await asyncio.to_thread(load_default_account, local_only=True)
            else:
                config, user_id, pass_token = await asyncio.to_thread(load_default_account)
                if user_id and pass_token:
                    _lazy_credentials = (user_id, pass_token)
            if user_id or not agent:
                db = Database(config.database_path)
                query_service = AnalyticsService(db, user_id or "unknown")
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mi-fitness-query")
        _query_pool = pool
        async with stdio_server() as (read_stream, write_stream):
            await app.run(read_stream, write_stream, app.create_initialization_options())
    finally:
        _query_pool = None
        _lazy_credentials = None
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
            agent_mode = False
            if db and hasattr(db, "close"):
                db.close()


__all__ = ["__version__", "app", "clear_caches", "get_cache_stats", "main"]
