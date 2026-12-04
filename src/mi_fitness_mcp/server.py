"""MCP server for Mi Fitness: a tool registry on top of the local database."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any

from mcp.server import Server
from mcp.types import TextContent, Tool

from mi_fitness_mcp import __version__
from mi_fitness_mcp.cache import (
    TTLCache,
    local_today_str,
    make_cache_key,
    ttl_for_date_range,
)
from mi_fitness_mcp.constants import AGGREGATIONS, DATA_TYPES, GRANULARITIES, SERIES_METRICS

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

logger = logging.getLogger(__name__)

app = Server("mi-fitness-mcp")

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
        return Tool(name=name, description=self.description, inputSchema=schema)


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
START = {"start_date": {**DATE, "description": "起始日期（含），YYYY-MM-DD"}}
RANGE = {**START, "end_date": {**DATE, "description": "结束日期（含），YYYY-MM-DD"}}
LIMIT = {"limit": {"type": "integer", "minimum": 0, "description": "最多返回条数，按时间从早到晚"}}
FORCE_REFRESH = {
    "force_refresh": {
        "type": "boolean",
        "description": "设为 true 可跳过内存缓存，强制重新查询/探活",
    }
}


@app.list_tools()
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


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
    spec = TOOLS.get(name)
    args = arguments or {}
    if spec is None:
        return [TextContent(type="text", text=_serialize({"status": "error", "error": f"Unknown tool: {name}"}))]

    force_refresh = bool(args.get("force_refresh", False))
    if name in _CACHEABLE_TOOLS and query_service is not None:
        qs_ver = query_service._cache_version() if hasattr(query_service, "_cache_version") else "0"
        cache_params = {k: v for k, v in args.items() if k != "force_refresh"}
        if name in {"get_health_overview", "get_personal_records"} and "date" not in cache_params:
            cache_params["_today"] = local_today_str()
        cache_key = make_cache_key(
            "mcp_json",
            f"{id(query_service)}:{getattr(query_service, 'user_id', 'unknown')}",
            qs_ver,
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

        try:
            text = await _mcp_response_cache.get_or_set_async(
                cache_key, _run_and_encode, ttl, force_refresh=force_refresh
            )
            return [TextContent(type="text", text=text)]
        except (ValueError, KeyError) as exc:
            message = f"缺少参数 {exc}" if isinstance(exc, KeyError) else str(exc)
            return [TextContent(type="text", text=_serialize({"status": "error", "error": message}))]
        except Exception as exc:
            logger.exception("Mi Fitness tool error")
            return [TextContent(type="text", text=_serialize({"status": "error", "error": str(exc)}))]

    try:
        result = spec.handler(args)
        if isinstance(result, Awaitable):
            result = await result
    except (ValueError, KeyError) as exc:
        message = f"缺少参数 {exc}" if isinstance(exc, KeyError) else str(exc)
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
        return int(raw_limit), False
    default_cap = _default_sample_limit()
    return default_cap, default_cap is not None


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
    "检查小米云连接状态、区域、上次同步时间以及是否正在同步。先调用它判断数据新不新。",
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
    if adapter is not None:
        if sync_service and sync_service.sync_in_progress:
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
        "sync_in_progress": bool(sync_service and sync_service.sync_in_progress),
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
    "从小米云同步数据到本地库。不传日期时从上次断点增量续传（首次为最近 30 天）；"
    "大范围同步建议 background=true，再用 get_sync_status 轮询。其它查询工具只读本地库，需先同步。",
    {
        "data_types": {"type": "array", "items": {"type": "string", "enum": list(DATA_TYPES)}},
        **RANGE,
        "force_full_sync": {"type": "boolean", "description": "忽略增量游标，按给定/默认区间重拉"},
        "background": {"type": "boolean", "default": False},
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
    "查询后台同步任务进度与结果。",
    {"sync_id": {"type": "string"}},
    ("sync_id",),
)
async def _get_sync_status_tool(arguments: dict) -> dict:
    return _handle_get_sync_status(arguments)


async def _run_sync_data(arguments: dict, sync_id: str | None = None) -> dict:
    if not sync_service:
        return {"status": "error", "error": "Sync service not initialized"}
    if not adapter.is_connected() and not await adapter.connect():
        return {"status": "error", "error": getattr(adapter, "last_error", "Not connected")}
    data_types = arguments.get("data_types")
    if data_types == []:
        return {"status": "error", "error": "data_types must not be empty"}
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
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}


@tool("get_profile", "当前账号的基本信息（账号 ID、时区）。")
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
    "每日活动汇总（步数、距离、活动卡路里）。传 date 查单日，或传 start_date+end_date 查区间。",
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
    "任意指标的时间序列，用于画趋势图或做同比分析。aggregation 缺省时按指标自然方式聚合"
    "（步数求和、心率取平均）。可用指标：" + "、".join(SERIES_METRICS) + "。",
    {
        "metric": {"type": "string", "enum": list(SERIES_METRICS)},
        **RANGE,
        "granularity": {"type": "string", "enum": list(GRANULARITIES), "default": "day"},
        "aggregation": {"type": "string", "enum": list(AGGREGATIONS)},
        **FORCE_REFRESH,
    },
    ("metric", "start_date", "end_date"),
)
def _handle_query_metric_series(arguments: dict) -> dict:
    series = _need_query().get_metric_series(
        arguments["metric"],
        arguments["start_date"],
        arguments["end_date"],
        arguments.get("granularity", "day"),
        arguments.get("aggregation"),
        force_refresh=bool(arguments.get("force_refresh", False)),
    )
    return _ok({"metric": arguments["metric"], "series": series, "count": len(series)})


@tool(
    "query_heart_rate",
    "原始心率样本（逐分钟量级，未传 limit 时默认最多返回 500 条；要看趋势请用 get_heart_rate_summary）。",
    {
        **RANGE,
        "sample_type": {"type": "string", "enum": ["resting", "active", "passive", "workout"]},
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
        hint="已按默认安全上限截断，如需更多样本请显式传 limit，或改用 get_heart_rate_summary。",
    )
    body: dict[str, Any] = {"samples": packed["items"], "count": packed["count"]}
    for extra in ("truncated", "limit_applied", "total_available", "hint"):
        if extra in packed:
            body[extra] = packed[extra]
    return _ok(body)


@tool(
    "query_body_measurements",
    "体重/体成分记录（需体脂秤）。latest_only=true 只取区间内最近一次。",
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
        },
        "latest_only": {"type": "boolean"},
        **FORCE_REFRESH,
    },
    ("start_date", "end_date"),
)
def _handle_query_body_measurements(arguments: dict) -> dict:
    items = _need_query().get_body_measurements(
        arguments["start_date"],
        arguments["end_date"],
        arguments.get("metrics"),
        bool(arguments.get("latest_only")),
        force_refresh=bool(arguments.get("force_refresh", False)),
    )
    return _ok({"measurements": items, "count": len(items)})


@tool(
    "query_sleep",
    "睡眠记录（时长、入睡/醒来时间、评分、深/浅/REM 分期）。要看均值与作息规律请用 get_sleep_summary。",
    {
        **RANGE,
        "include_naps": {"type": "boolean", "default": True},
        "raw_stages": {
            "type": "boolean",
            "default": False,
            "description": "设为 true 返回逐段原始分期片段；默认按深/浅/REM/清醒合并以压缩体积",
        },
        **FORCE_REFRESH,
    },
    ("start_date", "end_date"),
)
def _handle_query_sleep(arguments: dict) -> dict:
    sessions = _need_query().get_sleep_sessions(
        arguments["start_date"],
        arguments["end_date"],
        arguments.get("include_naps", True),
        compact_stages=not bool(arguments.get("raw_stages", False)),
        force_refresh=bool(arguments.get("force_refresh", False)),
    )
    compact = [_compact_dict(s) for s in sessions]
    return _ok({"sessions": compact, "count": len(compact)})


@tool(
    "query_workouts",
    "运动记录，可按类型/最短时长/最短距离过滤。",
    {
        **RANGE,
        "activity_types": {"type": "array", "items": {"type": "string"}},
        "min_duration": {"type": "integer", "description": "最短时长（分钟）"},
        "min_distance_km": {"type": "number"},
        **FORCE_REFRESH,
    },
    ("start_date", "end_date"),
)
def _handle_query_workouts(arguments: dict) -> dict:
    workouts = _need_query().get_workouts(
        arguments["start_date"],
        arguments["end_date"],
        arguments.get("activity_types"),
        arguments.get("min_duration"),
        arguments.get("min_distance_km"),
        force_refresh=bool(arguments.get("force_refresh", False)),
    )
    compact = [_compact_dict(w) for w in workouts]
    return _ok({"workouts": compact, "count": len(compact)})


@tool(
    "query_spo2",
    "血氧（SpO₂）原始样本（未传 limit 时默认最多返回 500 条）。",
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
        hint="已按默认安全上限截断，如需更多样本请显式传 limit，或改用 query_metric_series(metric='spo2')。",
    )
    body: dict[str, Any] = {"samples": packed["items"], "count": packed["count"]}
    for extra in ("truncated", "limit_applied", "total_available", "hint"):
        if extra in packed:
            body[extra] = packed[extra]
    return _ok(body)


@tool(
    "query_stress",
    "压力原始样本（0-100 分与低/中/高等级；未传 limit 时默认最多返回 500 条）。",
    {
        **RANGE,
        "level": {"type": "string", "enum": ["low", "medium", "high"]},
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
        hint="已按默认安全上限截断，如需更多样本请显式传 limit，或改用 query_metric_series(metric='stress')。",
    )
    body: dict[str, Any] = {"samples": packed["items"], "count": packed["count"]}
    for extra in ("truncated", "limit_applied", "total_available", "hint"):
        if extra in packed:
            body[extra] = packed[extra]
    return _ok(body)


@tool(
    "query_abnormal_heart_beat",
    "异常心跳事件（起止时间与时长）。",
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
        hint="已按默认安全上限截断，如需更多事件请显式传 limit。",
    )
    body: dict[str, Any] = {"events": packed["items"], "count": packed["count"]}
    for extra in ("truncated", "limit_applied", "total_available", "hint"):
        if extra in packed:
            body[extra] = packed[extra]
    return _ok(body)


@tool(
    "get_data_coverage",
    "本地库里每类数据的首末日期、有数据天数与记录数。判断「能查多久以前的数据」时用。",
    {
        "data_types": {"type": "array", "items": {"type": "string", "enum": list(DATA_TYPES)}},
        **FORCE_REFRESH,
    },
)
def _handle_get_data_coverage(arguments: dict) -> dict:
    coverage = _need_query().get_data_coverage(
        arguments.get("data_types"),
        force_refresh=bool(arguments.get("force_refresh", False)),
    )
    return _ok({"coverage": coverage})


# ------------------------------------------------------------------ analytics


@tool(
    "get_health_overview",
    "一次拿到某天（默认今天）的健康快照：当日步数、昨晚睡眠、静息心率、最新血氧/压力/体重，"
    "以及近 7 天均值。用户问「我今天/最近怎么样」时优先用它。",
    {"date": {**DATE, "description": "快照日期，默认今天"}, **FORCE_REFRESH},
)
def _handle_get_health_overview(arguments: dict) -> dict:
    return _ok(
        _need_query().get_overview(
            arguments.get("date"),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
    )


@tool(
    "get_period_report",
    "周报/月报：指定区间的活动、睡眠、心率、血氧、压力、运动与体重汇总，并与紧邻的等长上一区间对比（change_pct）。",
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
    "睡眠分析：平均时长/评分、平均入睡与起床时间、入睡时间波动（越小越规律）、深浅 REM 占比、不足 6 小时的夜数。",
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
    "心率分析：逐日静息/最低/平均/最高心率，以及整段时间落在各心率区间（rest/light/moderate/vigorous）的样本数。",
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
    "历史个人纪录：最多步数日、最长/最远/最耗能运动、最佳睡眠评分、最低静息心率、最低体重，以及连续达成步数目标的天数。",
    {"step_goal": {"type": "integer", "default": 8000, "minimum": 1}, **FORCE_REFRESH},
)
def _handle_get_personal_records(arguments: dict) -> dict:
    return _ok(
        _need_query().get_personal_records(
            int(arguments.get("step_goal", 8000)),
            force_refresh=bool(arguments.get("force_refresh", False)),
        )
    )


@tool(
    "find_data_gaps",
    "找出区间内缺失数据的日期（合并为连续区间）。用来判断是没戴手环、没开监测还是没同步，避免把「没数据」误读为「数值为 0」。",
    {
        **RANGE,
        "data_types": {"type": "array", "items": {"type": "string", "enum": list(DATA_TYPES)}},
        **FORCE_REFRESH,
    },
    ("start_date", "end_date"),
)
def _handle_find_data_gaps(arguments: dict) -> dict:
    gaps = _need_query().find_data_gaps(
        arguments["start_date"],
        arguments["end_date"],
        arguments.get("data_types"),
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
    global config, db, adapter, sync_service, query_service, _query_pool
    from mcp.server.stdio import stdio_server

    from mi_fitness_mcp.config import load_config

    config = load_config()
    if demo:
        configure_demo()
    else:
        from mi_fitness_mcp.services.analytics import AnalyticsService
        from mi_fitness_mcp.storage import Database

        db = Database(config.database_path)
        if config.mode == "mi_fitness_cloud":
            from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
            from mi_fitness_mcp.auth import load_mi_fitness_token
            from mi_fitness_mcp.services.sync_service import SyncService

            user_id, pass_token = await asyncio.to_thread(load_mi_fitness_token)
            if user_id and pass_token:
                adapter = MiFitnessCloudAdapter(
                    user_id=user_id, pass_token=pass_token, region=config.region
                )
                adapter.http_timeout = config.http_timeout_seconds
                adapter.request_retries = config.request_retries
                adapter.max_pages = config.max_pages
                # 不在这里连接：小米登录慢时 MCP stdio 也必须先可用，状态/同步工具按需连接
                sync_service = SyncService(
                    adapter, db, config.default_lookback_days, config.sync_chunk_days
                )
        query_service = AnalyticsService(
            db, (adapter.get_user_id() if adapter else None) or "unknown"
        )
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mi-fitness-query")
    _query_pool = pool
    try:
        async with stdio_server() as (read_stream, write_stream):
            await app.run(read_stream, write_stream, app.create_initialization_options())
    finally:
        _query_pool = None
        pending = [s.get("task") for s in sync_tasks.values() if s.get("task") is not None]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)
        if adapter:
            await adapter.close()
        if db and hasattr(db, "close"):
            db.close()


__all__ = ["__version__", "app", "clear_caches", "get_cache_stats", "main"]
