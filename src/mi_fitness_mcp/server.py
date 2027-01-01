"""MCP server for Mi Fitness: a tool registry on top of the local database."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any

from mcp.server import Server
from mcp.types import (
    CallToolResult,
    GetPromptResult,
    ListPromptsResult,
    ListToolsResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    TextContent,
    Tool,
    ToolAnnotations,
)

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
    _strict_int,
    _strict_str,
    register_query_tools,
)
from mi_fitness_mcp.reporting import local_now, reporting_time, timezone_name

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

logger = logging.getLogger(__name__)

AGENT_DAY_LIMIT = 31
AGENT_WEEK_LIMIT = 104
AGENT_MONTH_LIMIT = 60
_AGENT_SERIES_LIMITS = (
    f"{AGENT_DAY_LIMIT} days, {AGENT_WEEK_LIMIT} calendar weeks, {AGENT_MONTH_LIMIT} calendar months "
    "or detail='summary' for longer ranges"
)
_AGENT_TOOLS = frozenset({
    "get_health_context", "get_period_report", "get_data_coverage", "query_metric_series", "get_personal_insights",
    "get_anomalies", "sync_recent",
})
_STRUCTURED_TOOLS = frozenset({
    "get_anomalies", "sync_recent",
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
    "get_annual_report",
})
_METRIC_EVIDENCE_SCHEMA = {
    "type": "object",
    "required": ["start_date", "end_date", "data_through", "unit", "coverage"],
    "properties": {
        "start_date": {"type": "string"},
        "end_date": {"type": "string"},
        "data_through": {"type": ["string", "null"]},
        "unit": {"type": "string"},
        "quality": {"enum": ["complete", "partial", "empty", "in_progress", "future"]},
        "stale": {"type": "boolean"},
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
        "error_code": {"type": "string"},
        "retryable": {"type": "boolean"},
    },
    "if": {"properties": {"status": {"const": "ok"}}},
    "then": {"required": ["data"]},
}

_MCP_CACHE_MAX_BYTES = 8 * 1024 * 1024
_MCP_CACHE_MAX_ENTRY_BYTES = 256 * 1024
_DEFAULT_QUERY_TIMEOUT_SECONDS = 30.0


class _WireCachedPayload:
    """Share one computation, retaining only the wire format charged at insertion."""

    __slots__ = ("payload", "wire_key", "formatted", "weight")

    def __init__(self, payload: dict[str, Any], wire_key: str, formatted: tuple[dict[str, Any], str, int]) -> None:
        self.payload = payload
        self.wire_key = wire_key
        self.formatted = formatted
        self.weight = formatted[2]
        # A short summary or compact JSON is not the size of the retained raw data.
        if wire_key == "agent" or formatted[0] is not payload:
            self.weight += len(_serialize(payload).encode("utf-8"))

    def resolve(
        self,
        name: str,
        *,
        for_agent_wire: bool,
        json_text: bool,
        copy_result: bool,
    ) -> tuple[dict[str, Any], str, int]:
        wire_key = ("agent_json" if json_text else "agent") if for_agent_wire else "raw"
        hit = self.formatted
        if wire_key != self.wire_key:
            # Alternate renderings are transient: growing a live entry bypasses the LRU budget.
            raw = self.wire_key == "raw"
            hit = _format_mcp_wire(
                name,
                self.payload,
                hit[1] if raw else None,
                hit[2] if raw else None,
                for_agent_wire=for_agent_wire,
                json_text=json_text,
            )
        out_payload, text, byte_len = hit
        if copy_result:
            out_payload = copy.deepcopy(out_payload)
        return out_payload, text, byte_len


def _mcp_entry_weight(item: Any) -> int:
    if isinstance(item, _WireCachedPayload):
        size = item.weight
    elif isinstance(item, tuple):
        if len(item) >= 3 and isinstance(item[2], int):
            size = item[2]
        elif len(item) >= 2 and isinstance(item[1], str):
            size = len(item[1].encode("utf-8"))
        else:
            size = len(str(item).encode("utf-8"))
    else:
        size = len(str(item).encode("utf-8"))
    if size > _MCP_CACHE_MAX_ENTRY_BYTES:
        return _MCP_CACHE_MAX_BYTES + 1  # Skip caching oversized raw payloads.
    return max(1, size)


def _query_timeout_seconds() -> float | None:
    raw = os.environ.get("MI_FITNESS_QUERY_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return _DEFAULT_QUERY_TIMEOUT_SECONDS
    try:
        val = float(raw.strip())
        if not math.isfinite(val):
            return _DEFAULT_QUERY_TIMEOUT_SECONDS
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
    from mi_fitness_mcp.storage import DatabaseNotReadyError

    if isinstance(exc, (_NotConfiguredError, DatabaseNotReadyError)):
        return "not_configured", str(exc), False
    if isinstance(exc, KeyError):
        return "invalid_argument", f"Missing required parameter: {exc}", False
    if isinstance(exc, (ValueError, TypeError)):
        return "invalid_argument", str(exc), False
    if isinstance(exc, TimeoutError):
        return "timeout", "Query timed out", True
    if type(exc).__name__ == "SyncInProgressError":
        return "sync_in_progress", str(exc), True
    if agent_mode:
        return "internal_error", "Internal error while querying local health data", False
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


def _series_endpoints(data: dict, unit: str) -> str:
    """Give text-only hosts actual observations, without repeating the whole series."""
    if summary := data.get("summary"):
        rows = [summary["first"], summary["last"]][:summary["points"]]
    else:
        rows = data["series"]
    parts = []
    for row in (rows[:1] + rows[-1:] if len(rows) > 1 else rows):
        point = dict(zip(data["columns"], row, strict=True)) if "columns" in data else row
        span = point["date"]
        if "start_date" in point:
            span = f'{point["start_date"]}–{point["end_date"]}（{point["observed_days"]} 天）'
        parts.append(f'{span}={point["value"]} {unit}')
    return "、".join(parts)


def _agent_text(name: str, payload: dict) -> str:
    """Keep evidence legible even when the host ignores structuredContent."""
    data = payload["data"]
    if name == "sync_recent":
        w = data.get("window_data_through") or "无记录"
        h = data.get("local_data_through") or "未知"
        return (
            f'cloud_sync 新增 {data["added_days"]} 天；'
            f'本次范围最新={w}；历史最新={h}；'
            f'synced_at={data.get("synced_at", "")}；'
            f'cloud_verified={data.get("cloud_verified", False)}'
        )
    evidence = data.get("evidence", {})
    comparison = data.get("comparison")
    period = data.get("period") or next(iter(evidence.values()), {})
    span = " – ".join(str(period[k]) for k in ("start_date", "end_date") if k in period)
    parts = []
    if name == "get_personal_insights":
        span = f'目标日 {data["date"]}，基线 {span}'
    if name == "get_data_coverage":
        rows = {r["data_type"]: r for r in data["coverage"]}
        runtime = data["runtime"]
        span = f'{runtime["version"]}@{runtime["build_commit"]}'
    if baseline := data.get("baseline_period"):
        parts.append(f'基线 {baseline["start_date"]}–{baseline["end_date"]}')
    if comparison:
        windows = [comparison[k] for k in ("period", "previous_period") if k in comparison]
        dates = " vs ".join(f'{w["start_date"]}–{w["end_date"]}' for w in windows)
        parts.append(f"已结束日对比 {dates}")
        for group, pair in comparison.get("metric_periods", {}).items():
            spans = (f'{w["start_date"]}–{w["end_date"]}' for w in pair.values())
            parts.append(f"{group} 单独比较 " + " vs ".join(spans))
    elif previous := data.get("previous_period"):
        parts.append(f'上期 {previous["start_date"]}–{previous["end_date"]}')
    for key, ev in evidence.items():
        cov = ev["coverage"]
        item = data.get("metrics", {}).get(key)
        label = (
            "静息心率（按有效日等权）"
            if key == "heart_rate" and (ev.get("source") == "resting" or name in ("get_health_context", "get_anomalies"))
            else key
        )
        value = item.get("value") if isinstance(item, dict) else item
        if name == "query_metric_series":
            value = data.get("summary", {}).get("avg")
            bucket = {"day": "日", "week": "周", "month": "月"}[data["granularity"]]
            method = {"sum": "合计", "avg": "均值", "min": "最小值", "max": "最大值", "latest": "最新值"}
            label += f' {bucket}{method.get(data.get("bucket_aggregation"), "粒度")} {data["count"]} 个点' + (" 均值" if "summary" in data else "")
        if name == "get_personal_insights":
            item = data["baseline"][key]
            label += " 基线"
            value = item["mean"]
        if name == "get_data_coverage":
            label += f' {ev["start_date"]}–{ev["end_date"]}'
            value = cov["observed_days"]
        desc = f'{label}: ' + ("未知" if value is None else f'{value} {ev["unit"]}')
        if name == "query_metric_series" and "summary" not in data and data["count"]:
            desc = f'{label}：{_series_endpoints(data, ev["unit"])}'
        if name == "get_data_coverage":
            row = rows[key]
            desc = f'{label}: {row["record_count"]} 条'
            if row.get("field_counts") and row["record_count"]:
                desc += "，字段有值条数 " + ", ".join(f"{k}={v}" for k, v in row["field_counts"].items())
        denom = cov.get("denominator_days", cov["days_in_range"])
        missing = cov["missing_days"]
        coverage = f"覆盖 {denom - missing}/{denom} 天，缺 {missing} 天" if denom else "暂无可统计覆盖率的日期"
        desc += f'（quality={ev["quality"]}，data_through={ev["data_through"] or "未知"}，{coverage}）'
        if cov.get("in_progress_days"):
            desc += " 今日进行中" + ("（已有记录）" if ev.get("includes_in_progress_day") else "")
        if cov.get("future_days"):
            desc += f' 未来 {cov["future_days"]} 天不计'
        all_sleep = ev.get("sleep_scope") == "total"
        staged = ev.get("total_stage_days" if all_sleep else "stage_nights")
        if staged is not None and cov["observed_days"]:
            desc += f' 分期 {staged}/{cov["observed_days"]} {"天" if all_sleep else "晚"}'
            if not staged:
                desc += "，深睡时长未知"
        if all_sleep:
            desc += " 口径=全天总睡眠（含主睡眠、小睡及未知）"
            if ev.get("avg_main_sleep_minutes") is not None and ev["avg_main_sleep_minutes"] != value:
                desc += f' 主睡眠均值={ev["avg_main_sleep_minutes"]} min/night'
            elif "avg_main_sleep_minutes" in ev and ev["avg_main_sleep_minutes"] is None and cov["observed_days"]:
                desc += " 无主睡眠记录"
        elif ev.get("sleep_scope") == "main":
            desc += " 口径=主睡眠（醒来日）"
            if ev.get("avg_total_sleep_minutes") is not None and ev["avg_total_sleep_minutes"] != value:
                desc += f' 全天总睡眠均值={ev["avg_total_sleep_minutes"]} min/day'
        if ev.get("overlap_uncertain_days"):
            desc += f' 重叠或分期不确定 {ev["overlap_uncertain_days"]} 天'
        if name == "get_health_context" and key == "heart_rate" and item.get("avg_heart_rate") is not None:
            desc += f' 全部心率（按样本平均）={item["avg_heart_rate"]} bpm'
        if comparison and name == "get_period_report" and key in comparison["metrics"]:
            pair = (comparison["metrics"][key], comparison["previous_metrics"][key])
            desc += " 对比值=" + " vs ".join("未知" if v is None else str(v) for v in pair)
        if not comparison and "previous_period" in data:
            prior = item.get("previous_value") if isinstance(item, dict) else data.get("previous_metrics", {}).get(key)
            desc += f' 上期={prior if prior is not None else "未知"}'
        if (ev["stale"] and ev["quality"] != "future" and ev.get("source") != "field_missing"
                and not ("sync" in ev and not cov["observed_days"])):
            desc += " 数据非最新" if ev["data_through"] else " 本区间无记录，可核对同步范围"
        if cov.get("grace_days"):
            desc += f' 上传宽限期 {cov["grace_days"]} 天不参与对比'
        if cov.get("not_applicable_days"):
            desc += f' {cov["not_applicable_days"]} 天已同步无运动'
        if name == "query_metric_series" and "summary" in data:
            desc += " 按有效日等权" if data["summary"]["avg_weighting"] == "day" else " 按周期等权"
            if data["granularity"] != "day" and value is not None:
                desc += " 实际区间：" + _series_endpoints(data, ev["unit"])
        elif ev.get("weighting") and (label == key or name == "query_metric_series"):
            desc += " 按有效日等权" if ev["weighting"] == "day" else " 按样本平均"
        if name == "get_personal_insights":
            desc += " 当日未知" if item["value"] is None else f' 当日={item["value"]} {ev["unit"]}'
            if item.get("delta") is not None:
                desc += f' 差值={item["delta"]:+g} {ev["unit"]}'
        if isinstance(item, dict):
            for field in ("comparison_value", "comparison_previous_value", "change_pct", "change_pct_suppressed",
                          "baseline_mean", "baseline_delta", "baseline_days", "delta_suppressed", "baseline_delta_suppressed",
                          "workout_minutes_baseline_mean", "deviation_pct", "reason"):
                if item.get(field) is not None:
                    desc += f" {field}={item[field]}"
        if key in data.get("change_pct", {}):
            desc += f' change_pct={data["change_pct"][key]}'
        if key in data.get("change_pct_suppressed", {}):
            desc += f' change_pct_suppressed={data["change_pct_suppressed"][key]}'
        if "sync" in ev:
            sync = ev["sync"]
            if not sync["eligible_days"]:
                desc += " 未来日期不计入同步覆盖"
            else:
                if sync["status"] == "unknown":
                    desc += " 暂无逐日同步凭据"
                else:
                    desc += f' 同步 {sync["synced_days"]}/{sync["eligible_days"]} 天（已过补传期确认 {sync["closed_days"]} 天）'
                if sync.get("failed_days"):
                    desc += f' {sync["failed_days"]} 天同步未完成'
                if not cov["observed_days"]:
                    desc += " 无本地记录，不代表测量值为零"
        if ev.get("note"):
            desc += " " + ev["note"]
            fc = ev.get("field_coverage")
            if isinstance(fc, dict) and fc.get("total_records") and name in ("get_period_report", "query_metric_series"):
                desc += f'（{fc["observed_records"]}/{fc["total_records"]} 次）'
        parts.append(desc)
    if name == "get_health_context" and data.get("detail") == "full" and "sleep" in evidence:
        sleep = data.get("sleep") or {}
        if evidence["sleep"].get("sleep_scope") == "main" and sleep.get("nights"):
            if sleep.get("avg_bedtime") and sleep.get("avg_wake_time"):
                parts.append(f'主睡眠平均入睡 {sleep["avg_bedtime"]}、醒来 {sleep["avg_wake_time"]}（设备当地时间）')
            if sleep.get("bedtime_variability_minutes") is not None:
                parts.append(f'入睡时间标准差 {sleep["bedtime_variability_minutes"]} 分钟')
            parts.append(f'不足 6 小时 {sleep["short_nights_under_6h"]}/{sleep["nights"]} 晚')
    if name in ("get_personal_insights", "get_health_context") and data.get("associations"):
        for pair in data["associations"]:
            lag = "次日" if pair["lag_days"] else "同日"
            result = "数值恒定" if pair["reason"] == "constant" else "配对不足"
            if pair["pearson_r"] is not None:
                result = f'r={pair["pearson_r"]}'
            parts.append(f'{pair["left"]} 与{lag} {pair["right"]}：{pair["pairs"]} 对，{result}')
        assoc_note = data.get("association_note") or data.get("note")
        if assoc_note:
            parts.append(assoc_note.rstrip("。"))
    if name == "get_health_context" and "workouts" in evidence:
        workout = data["metrics"]["workouts"]
        if workout["workout_minutes"] is not None:
            parts.append(f'运动时长 {workout["workout_minutes"]} min')
        kcal = workout["workout_kcal"]
        field = evidence["workouts"]["fields"]["workout_kcal"]
        parts.append("运动热量未知" if kcal is None else f"运动热量 {kcal} kcal")
        if field.get("note"):
            counts = field["field_coverage"]
            parts.append(f'{field["note"]}（{counts["observed_records"]}/{counts["total_records"]} 次）')
    if name == "get_anomalies":
        changes = []
        for anomaly in data["anomalies"]:
            pct = anomaly["deviation_pct"]
            delta = f'{pct:+g}%' if pct is not None else f'{anomaly["baseline_delta"]:+g} {anomaly["unit"]}'
            changes.append(f'{anomaly["metric"]} {delta}（观测 {anomaly["observed_days"]} 天）')
        unassessed = any(item.get("reason") in {
            "day_not_closed", "insufficient_observations", "insufficient_baseline", "zero_baseline",
        } for item in data.get("metrics", {}).values())
        if changes or not unassessed:
            parts.append("偏离个人基线：" + ("、".join(changes) or "未检出符合条件的偏离"))
        if unassessed:
            parts.append("有指标证据不足，不能判断是否偏离")
    if zone := payload.get("timezone"):
        span += f" ({zone})"
    return f'{payload["data_mode"]} {span} · {"；".join(parts) or "暂无记录"}。'


def _compact_context(data: dict) -> dict:
    """Trim duplicate Agent evidence without modifying the shared cached response."""
    result = {k: v for k, v in data.items() if k != "sleep"}  # Stage breakdown is full-only.
    repeated = {"unit", "coverage", "observed_days", "missing_days", "source", "aggregation", "weighting"}
    metrics = result["metrics"] = {
        name: {k: v for k, v in item.items() if k not in repeated}
        for name, item in data["metrics"].items()
    }
    period = result["period"] = dict(data["period"])
    comparison = data.get("comparison", {})
    if windows := comparison.get("metric_periods"):
        # Completed nights and point readings can use the untrimmed display windows.
        full = [name for name, pair in windows.items() if pair["period"]["end_date"] == period["end_date"]]
        if full:
            result["comparison"] = {**comparison, "full_period_metrics": full,
                                    "metric_periods": {k: v for k, v in windows.items() if k not in full}}
            for name in full:
                metrics[name].pop("comparison_value", None)
                metrics[name].pop("comparison_previous_value", None)

    result["evidence"] = {}
    for name, evidence in data["evidence"].items():
        ev = {k: v for k, v in evidence.items() if k not in ("stale", "staleness_days", "freshness")}
        if ev.get("completeness") == ev.get("quality") or (
            ev.get("quality") == "in_progress" and ev.get("completeness") == "complete"
        ):
            ev.pop("completeness", None)
        if not ev.get("includes_in_progress_day"):
            ev.pop("includes_in_progress_day", None)
        # Calendar boundaries apply to every metric; leave metric-specific counts in place.
        cov = ev["coverage"] = dict(ev["coverage"])
        for key in ("in_progress_days", "future_days"):
            if key in cov:
                period[key] = cov.pop(key)
        if "denominator_days" in cov:
            closed = period["days"] - period.get("in_progress_days", 0) - period.get("future_days", 0)
            if cov["denominator_days"] == closed:
                period["denominator_days"] = cov.pop("denominator_days")
        if "fields" in ev:
            ev["fields"] = {}
            for field, sub in evidence["fields"].items():
                # Keep incomplete readings self-contained. Other fields inherit identical evidence.
                ev["fields"][field] = sub if sub.get("field_coverage", {}).get("missing_records") else {
                    k: v for k, v in sub.items() if k == "unit" or v != evidence.get(k)
                    or (k == "field_coverage" and field == "workout_kcal")
                }
        if name == "sleep":
            # Keep compact Agent payloads well within the 6 KB token budget while preserving non-zero/non-default sleep evidence.
            for k in ("wake_date_basis", "stage_coverage_ratio"):
                ev.pop(k, None)
            if ev.get("sleep_scope") == "main":
                ev.pop("total_stage_days", None)
                ev.pop("avg_main_sleep_minutes", None)
            if ev.get("total_overlap_excluded") == ev.get("overlap_excluded"):
                ev.pop("total_overlap_excluded", None)
            for k in ("overlap_uncertain_days", "nap_count", "unknown_count"):
                if not ev.get(k):
                    ev.pop(k, None)
            if ev.get("avg_total_sleep_minutes") == metrics["sleep"].get("value"):
                ev.pop("avg_total_sleep_minutes", None)
        result["evidence"][name] = ev
    if "baseline_evidence" in data:
        result["baseline_evidence"] = {
            k: {"quality": ev["quality"], "data_through": ev["data_through"],
                "observed_days": ev["coverage"]["observed_days"], "missing_days": ev["coverage"]["missing_days"]}
            for k, ev in data["baseline_evidence"].items()
        }
    if "gaps" in data:
        result["gaps"] = [g for g in data["gaps"] if g["missing_days"]]
    return result


async def _on_call_tool(_ctx: Any, params: Any) -> CallToolResult:
    payload, text = await _call_tool_payload(
        params.name, params.arguments, for_agent_wire=agent_mode, copy_result=False
    )
    content = [TextContent(type="text", text=text)]
    is_error = payload.get("status") in {"error", "incomplete", "partial", "cancelled"}
    if params.name in _STRUCTURED_TOOLS:
        return CallToolResult(content=content, structured_content=payload, is_error=is_error)
    return CallToolResult(content=content, is_error=is_error)


_PROMPTS = {
    "morning_brief": ("晨报：昨晚主睡眠、昨日步数和静息心率。", "date", "醒来日期 YYYY-MM-DD，默认今天"),
    "weekly_review": ("周报：对比前一周和个人基线。", "end_date", "结束日期 YYYY-MM-DD，默认昨天"),
    "sleep_audit": ("睡眠时长、规律和分期覆盖。", "days", "天数 1–365，默认 30"),
    "training_load_check": ("训练量、步数与恢复趋势。", "days", "天数 1–365，默认 14"),
    "annual_review": ("年度健康回顾：按记录覆盖情况总结指定年份。", "year", "年份 YYYY，默认报告时区的当年"),
}


async def _on_list_prompts(_ctx: Any, _params: Any) -> ListPromptsResult:
    return ListPromptsResult(prompts=[
        Prompt(name=name, description=desc, arguments=[PromptArgument(name=arg, description=hint, required=False)])
        for name, (desc, arg, hint) in _PROMPTS.items()
    ])


async def _on_get_prompt(_ctx: Any, params: Any) -> GetPromptResult:
    name = params.name
    if name not in _PROMPTS:
        raise ValueError("Unknown prompt")
    desc, arg, _ = _PROMPTS[name]
    args = {} if params.arguments is None else params.arguments
    if not isinstance(args, dict) or args.keys() - {arg}:
        raise ValueError(f"Only {arg} is supported")
    with reporting_time(getattr(config, "timezone", "UTC")):
        today = date.fromisoformat(local_today_str())
    yesterday = today - timedelta(days=1)
    if arg == "year":
        raw = args.get(arg, str(today.year))
        if (
            not isinstance(raw, str)
            or len(raw) != 4
            or not raw.isascii()
            or not raw.isdecimal()
            or not 1970 <= int(raw) <= 2100
        ):
            raise ValueError("year must be a 4-digit year between 1970 and 2100")
        target_year = int(raw)
        if agent_mode:
            end = min(today, date(target_year, 12, 31))
            text = (
                f'get_period_report(start_date="{target_year}-01-01", end_date="{end}", '
                'compare="none", sleep_scope="total", detail="summary")。'
                '按需用 query_metric_series 查询相同日期范围的单项月趋势（granularity="month"）。'
                '说明统计区间、时区与各项覆盖天数。全天睡眠含小睡；进行中日期不是完整日，缺测不当零，不作诊断。'
            ) if target_year <= today.year else f"{target_year} 年尚未开始，不查询其他年份代替。"
        else:
            text = (
                f"get_annual_report(year={target_year}, detail=\"summary\") 获取 {target_year} 年的年度健康回顾、"
                "真实里程碑与专属健康人格。请以克制细腻的中文呈现年度故事，标明覆盖天数、时区与缺测边界，"
                "不编造未记录指标，不作医学诊断；仅在用户明确要求导出并确认目标路径后，才可用 save_html=true 保存（同名文件将被替换）。"
            )
        return GetPromptResult(description=desc, messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))])
    if arg == "days":
        raw = args.get(arg, "30" if name == "sleep_audit" else "14")
        if (not isinstance(raw, str) or not 1 <= len(raw) <= 3 or not raw.isascii()
                or not raw.isdecimal() or not 1 <= int(raw) <= 365):
            raise ValueError("days must be an integer between 1 and 365")
        days = int(raw)
        end = yesterday
    else:
        raw = args.get(arg, (today if name == "morning_brief" else yesterday).isoformat())
        try:
            end = date.fromisoformat(raw)
        except (ValueError, TypeError):
            raise ValueError(f"{arg} must be YYYY-MM-DD") from None
        required = 32 if name == "morning_brief" else 37
        if end.isoformat() != raw or end > today or end.toordinal() < required:
            raise ValueError(f"{arg} must be YYYY-MM-DD, not in the future and allow a 30-day baseline")
        days = 7

    if name == "morning_brief":
        text = (
            f'get_health_context(days=1, end_date="{end}", metrics=["sleep"], compare="none", '
            'include_baseline=true, detail="full") '
            f'查询该醒来日的主睡眠、30 天基线与分期覆盖；get_anomalies(days=1, end_date="{end - timedelta(days=1)}", '
            'metrics=["steps","heart_rate"]) 查看昨日步数和静息心率相对各自此前 30 天均值的变化。'
        )
    elif name == "sleep_audit":
        text = (
            f'get_health_context(days={days}, end_date="{end}", metrics=["sleep"], sleep_scope="main", '
            'detail="full", compare="none", include_baseline=false) '
            '按醒来日说明主睡眠时长、作息、短睡晚数和分期覆盖。分期占比不是时长，缺少分期不能说深睡为零。'
        )
    else:
        weekly = name == "weekly_review"
        metrics = ["steps", "sleep", "heart_rate"]
        if weekly:
            metrics += ["stress", "spo2"]
        text = (
            f'get_health_context(days={days}, end_date="{end}", metrics={json.dumps([*metrics, "workouts"])}, '
            f'compare="previous_period") 对比上期；get_anomalies(days={min(days, 7)}, end_date="{end}", '
            f'metrics={json.dumps(metrics)}) '
            '检查相对个人基线的偏离。运动需区分已同步无运动、缺测和补传期。'
        )
    text = f"{desc} 请调用 {text} 用中文标明日期、单位、有效天数和数据截至日。缺测不补零，不作医学诊断。"
    return GetPromptResult(description=desc, messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))])


def _server_instructions(*, agent: bool = False, allow_recent_sync: bool = False, demo: bool = False) -> str:
    """Guide the host using only capabilities exposed by this stdio session."""
    if demo:
        access = "演示模式：标明是模拟数据，不代表本人，不同步。"
    elif agent and not allow_recent_sync:
        access = "仅查本地，不能同步；近期记录不足时建议用户先在本机核对同步。"
    else:
        sync = "sync_recent（最近 1–7 天）" if agent else "sync_data"
        access = f"仅在用户明确授权范围后用 {sync}，成功后重查；force_refresh 只刷新查询缓存。"
    charts = (
        f"日图最多 {AGENT_DAY_LIMIT} 天，长区间省略 chart_metric，趋势用周（最多 {AGENT_WEEK_LIMIT} 周）"
        f"或月（最多 {AGENT_MONTH_LIMIT} 月）粒度。"
    ) if agent else ""
    return (
        "你是个人运动记录助手。用用户的语言先回答问题，再列区间、单位、有效天数及各项截至日；证据不足先说明。"
        "只查所问指标，不主动导出或分享，不索要凭据，不作诊断。"
        "优先 structuredContent；按返回的 timezone 和 period 解读今天，不把 generated_at 当 data_through。"
        "日常用 get_health_context，例如近一周睡眠 days=7,metrics=['sleep'],compare='none',include_baseline=false；"
        "指定日期用 start_date + end_date，不再传 days。主睡眠按醒来日，含小睡用 sleep_scope='total'。"
        "周报用 get_period_report，趋势用 query_metric_series，年度用 annual_review 提示词或无图区间报告。"
        f"{charts}"
        "个人基线用 get_personal_insights；偏离用 get_anomalies，先看 reason，空列表不代表正常。"
        "上期对比用 compare='previous_period'，只引用返回的 change_pct；有 change_pct_suppressed 不自行补算，今日累计不当整天。"
        "核对 metrics 的 stale 和 evidence.coverage；stale=false 不等于完整。缺测不补零，不拿旧记录冒充今天。"
        "排查缺口用 get_data_coverage 限定起止日和 data_types（步数 daily_activity），看 sync；字段用 include_fields=true。"
        "运动热量看 field_coverage，普通心率不代替静息心率，不混用按天与按样本均值。"
        f"{access}"
    )


app = Server(
    "mi-fitness-mcp",
    version=__version__,
    instructions=_server_instructions(),
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
    on_list_prompts=_on_list_prompts,
    on_get_prompt=_on_get_prompt,
)

config = None
db = None
adapter = None
sync_service = None
query_service = None
demo_mode = False
agent_mode = False
recent_sync_enabled = False
_lazy_credentials: tuple[str, str] | None = None
sync_tasks: dict[str, dict[str, Any]] = {}
sync_active = False
_active_sync_id: str | None = None
MAX_SYNC_TASKS = 100
DEFAULT_SAMPLE_LIMIT = 500
_mcp_response_cache = TTLCache(
    "mcp_json",
    copy_on_read=True,
    budget=(_MCP_CACHE_MAX_BYTES, _mcp_entry_weight),
)
_query_pool: ThreadPoolExecutor | None = None
_CACHEABLE_TOOLS = frozenset(
    {
        "get_daily_summary",
        "query_metric_series",
        "query_activity_samples",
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
        "get_anomalies",
        "get_period_report",
        "get_sleep_summary",
        "get_heart_rate_summary",
        "get_personal_insights",
        "get_personal_records",
        "find_data_gaps",
        "get_annual_report",
    }
)


def _ensure_cloud_services() -> None:
    """Materialize cloud adapter and SyncService lazily on first cloud/sync tool call."""
    global adapter, sync_service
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
        from mi_fitness_mcp.auth import persist_default_token_rotation

        built = MiFitnessCloudAdapter(
            user_id=user_id, pass_token=pass_token, region=config.region
        )
        built.http_timeout = config.http_timeout_seconds
        built.request_retries = config.request_retries
        built.max_pages = config.max_pages

        def _on_server_rotated(new_uid: str, new_token: str, *, expected_old_token: str | None = None) -> bool:
            global _lazy_credentials
            if new_uid != user_id:
                return False
            persisted = persist_default_token_rotation(
                new_uid, new_token, expected_old_token=expected_old_token
            )
            if persisted and _lazy_credentials is not None and _lazy_credentials[0] == new_uid:
                _lazy_credentials = (new_uid, new_token)
            return persisted

        setter = getattr(built, "set_token_rotation_handler", None)
        if callable(setter):
            setter(_on_server_rotated)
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
        properties = {}
        for k, prop in self.properties.items():
            value = prop
            if agent_mode and name == "query_metric_series" and k == "granularity":
                value = {**prop, "description": f"Bucket size. Agent limits: {_AGENT_SERIES_LIMITS}."}
            if agent_mode and name == "get_period_report" and k == "chart_metric":
                value = {**prop, "description": (
                    f"Optional daily comparison (1–{AGENT_DAY_LIMIT} days). For longer ranges omit chart_metric "
                    "or use query_metric_series with granularity 'week' or 'month'. Null points are missing, not zero."
                )}
            if k in self.required:
                properties[k] = value
            else:
                opt_prop: dict[str, Any] = {"anyOf": [value, {"type": "null"}]}
                if isinstance(value, dict):
                    if "description" in value:
                        opt_prop["description"] = value["description"]
                    if "default" in value:
                        opt_prop["default"] = value["default"]
                properties[k] = opt_prop
        schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        output = _TRUSTED_OUTPUT if name in _STRUCTURED_TOOLS else None
        if name == "get_data_coverage":
            output = {"type": "object", "required": ["status"], "properties": {
                "status": {"enum": ["ok", "error"]},
                "data": {"type": "object", "required": ["coverage"], "properties": {"coverage": {"type": "array"}}},
            }}
        if name == "sync_recent":
            output = {"type": "object", "required": ["status"], "properties": {
                "status": {"enum": ["ok", "error"]},
                "error": {"type": "string"},
                "error_code": {"type": "string"},
                "retryable": {"type": "boolean"},
                "retry_after_seconds": {"type": "integer", "minimum": 1},
                "retry_after_truncated": {"type": "boolean"},
                "data": {"type": "object", "required": ["added_days", "data_through"],
                         "properties": {
                             "added_days": {"type": "integer", "minimum": 0},
                             "data_through": {"type": ["string", "null"]},
                             "window": {
                                 "type": "object",
                                 "required": ["start_date", "end_date"],
                                 "properties": {
                                     "start_date": {"type": "string"},
                                     "end_date": {"type": "string"},
                                 },
                                 "additionalProperties": False,
                             },
                             "window_data_through": {"type": ["string", "null"]},
                             "local_data_through": {"type": ["string", "null"]},
                             "synced_at": {"type": "string"},
                             "cloud_verified": {"type": "boolean"},
                         },
                         "additionalProperties": False},
            }}
        # Hints apply to every invocation: save_html can replace an existing file.
        can_export = name == "get_annual_report"
        is_mutating = can_export or name in {"sync_data", "sync_recent", "cancel_sync", "clear_cache"}
        is_open_world = name in {"sync_data", "sync_recent", "get_connection_status"}
        annotations = ToolAnnotations(
            readOnlyHint=not is_mutating,
            destructiveHint=can_export,
            idempotentHint=not can_export and name not in {"sync_data", "sync_recent"},
            openWorldHint=is_open_world,
        )
        return Tool(
            name=name, description=self.description, input_schema=schema,
            output_schema=output,
            annotations=annotations,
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
    if name == "sync_recent":
        return agent_mode and recent_sync_enabled
    return not agent_mode or name in _AGENT_TOOLS


async def list_tools() -> list[Tool]:
    return [
        spec.tool(name)
        for name, spec in TOOLS.items()
        if _enabled(name) and not (name == "sync_recent" and demo_mode)
    ]


def _serialize(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _tool_cache_end_date(name: str, arguments: dict[str, Any]) -> str | None:
    if name == "get_personal_records":
        return None
    if name == "get_annual_report":
        yr = arguments.get("year")
        return f"{yr}-12-31" if type(yr) is int else local_today_str()
    if name == "get_health_overview":
        return arguments.get("date") or local_today_str()
    if name == "get_health_context":
        return arguments.get("end_date") or local_today_str()
    return arguments.get("end_date") or arguments.get("date")


def _format_mcp_wire(
    name: str,
    payload: dict[str, Any],
    raw_text: str | None,
    raw_bytes: int | None,
    *,
    for_agent_wire: bool,
    json_text: bool,
) -> tuple[dict[str, Any], str, int]:
    if not (for_agent_wire and payload.get("status") == "ok"):
        text = raw_text if raw_text is not None else _serialize(payload)
        byte_len = raw_bytes if raw_bytes is not None else len(text.encode("utf-8"))
        return payload, text, byte_len
    out_payload = payload
    text = None if json_text else _agent_text(name, payload)
    if name == "get_health_context" and payload["data"]["detail"] != "full":
        out_payload = {**payload, "data": _compact_context(payload["data"])}
    if text is None:
        text = raw_text if (raw_text is not None and out_payload is payload) else _serialize(out_payload)
    byte_len = raw_bytes if (raw_bytes is not None and text is raw_text) else len(text.encode("utf-8"))
    return out_payload, text, byte_len


async def _call_tool_payload(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    for_agent_wire: bool = False,
    copy_result: bool = True,
) -> tuple[dict[str, Any], str]:
    try:
        tz_ctx = reporting_time(getattr(config, "timezone", "UTC"))
        with tz_ctx:
            return await _invoke_tool(
                name, arguments, for_agent_wire=for_agent_wire, copy_result=copy_result
            )
    except ValueError as exc:
        payload = _error(str(exc), code="invalid_argument", retryable=False)
        return payload, _serialize(payload)


async def _invoke_tool(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    for_agent_wire: bool = False,
    copy_result: bool = True,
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
    json_text = for_agent_wire and os.environ.get("MI_FITNESS_MCP_TEXT") == "json"
    try:
        if args.keys() - spec.properties.keys():
            raise ValueError(f"unknown argument; use only: {', '.join(spec.properties)}")
        args = {k: v for k, v in args.items() if v is not None or k in spec.required}
        missing_req = [k for k in spec.required if k not in args or args[k] is None]
        if missing_req:
            raise ValueError(f"Missing required parameter: {missing_req[0]}")
        start, end = args.get("start_date"), args.get("end_date")
        if isinstance(start, str) and isinstance(end, str):
            try:
                first, last = date.fromisoformat(start), date.fromisoformat(end)
            except ValueError:
                raise ValueError("日期格式应为 YYYY-MM-DD，例 2026-04-01") from None
            if first > last:
                raise ValueError("日期顺序错误：start_date must not be after end_date，例 2026-04-01 至 2026-04-07")
        if agent_mode and (
            (name == "query_metric_series" and args.get("detail") != "summary")
            or (name == "get_period_report" and "chart_metric" in args)
        ):
            if not isinstance(start, str) or not isinstance(end, str):
                raise ValueError("start_date and end_date are required; e.g. 2026-04-01 to 2026-04-07")
            granularity = args.get("granularity", "day")
            if granularity == "day" and (last - first).days >= AGENT_DAY_LIMIT:
                if name == "get_period_report":
                    raise ValueError(
                        f"chart_metric 最多 {AGENT_DAY_LIMIT} 天。请省略 chart_metric 获取无图报告，"
                        "或改用 query_metric_series，指定 granularity='week' 或 'month' 获取趋势。"
                    )
                raise ValueError(f"agent daily series limit: {AGENT_DAY_LIMIT} days; use week, month or detail=summary")
            if granularity == "week" and (last - first).days + first.weekday() >= AGENT_WEEK_LIMIT * 7:
                raise ValueError(f"agent weekly series limit: {AGENT_WEEK_LIMIT} weeks; use month or summary")
            if granularity == "month" and (last.year - first.year) * 12 + last.month - first.month >= AGENT_MONTH_LIMIT:
                raise ValueError(f"agent monthly series limit: {AGENT_MONTH_LIMIT} months; use detail=summary")
        force_refresh = _strict_bool(args.get("force_refresh"), "force_refresh", default=False)
        timeout = _query_timeout_seconds()
        use_cache = (
            name in _CACHEABLE_TOOLS
            and query_service is not None
            and not (name == "get_annual_report" and args.get("save_html"))
        )

        wire_key = ("agent_json" if json_text else "agent") if for_agent_wire else "raw"

        async def _run_and_encode() -> _WireCachedPayload:
            if iscoroutinefunction(spec.handler):
                res = await spec.handler(args)
                formatted = _format_mcp_wire(
                    name, res, None, None, for_agent_wire=for_agent_wire, json_text=json_text
                )
                return _WireCachedPayload(res, wire_key, formatted)

            cancel_event = threading.Event()
            req_started = time.monotonic()

            def read() -> _WireCachedPayload:
                qs_db = getattr(query_service, "db", None)
                rem_timeout = (
                    max(0.001, timeout - (time.monotonic() - req_started))
                    if timeout is not None
                    else None
                )
                deadline_ctx = (
                    qs_db.query_deadline(rem_timeout, cancel_event=cancel_event)
                    if qs_db is not None and hasattr(qs_db, "query_deadline")
                    else nullcontext()
                )
                with deadline_ctx:
                    res = spec.handler(args)
                    formatted = _format_mcp_wire(
                        name, res, None, None, for_agent_wire=for_agent_wire, json_text=json_text
                    )
                    return _WireCachedPayload(res, wire_key, formatted)

            if _query_pool is None:
                return read()
            fut = asyncio.get_running_loop().run_in_executor(_query_pool, copy_context().run, read)
            try:
                if timeout is not None:
                    return await asyncio.wait_for(fut, timeout=timeout)
                return await fut
            except BaseException:
                cancel_event.set()
                raise

        if use_cache:
            if hasattr(query_service, "_cache_version"):
                if _query_pool is not None:
                    ver_fut = asyncio.get_running_loop().run_in_executor(
                        _query_pool, copy_context().run, query_service._cache_version
                    )
                    qs_ver = (
                        await asyncio.wait_for(ver_fut, timeout=timeout)
                        if timeout is not None
                        else await ver_fut
                    )
                else:
                    qs_ver = query_service._cache_version()
            else:
                qs_ver = "0"
            clear_epoch = getattr(query_service, "_clear_epoch", 0)
            cache_params = {k: v for k, v in args.items() if k != "force_refresh"}
            if (
                name == "get_personal_records"
                or (name == "get_annual_report" and not cache_params.get("year"))
                or (name == "get_health_overview" and not cache_params.get("date"))
                or (name in {"get_health_context", "get_personal_insights", "get_anomalies"} and not cache_params.get("end_date"))
            ):
                cache_params["_today"] = local_today_str()
            cache_key = make_cache_key(
                "mcp_json",
                f"{getattr(query_service, '_instance_id', id(query_service))}:{getattr(query_service, 'user_id', 'unknown')}",
                f"{qs_ver}.{clear_epoch}",
                name,
                cache_params,
            )
            ttl = ttl_for_date_range(_tool_cache_end_date(name, args))
            entry = await _mcp_response_cache.get_or_set_async(
                cache_key,
                _run_and_encode,
                ttl,
                force_refresh=force_refresh,
                coalesce_refresh=True,
                copy=False,
            )
            payload, text, byte_len = entry.resolve(
                name, for_agent_wire=for_agent_wire, json_text=json_text, copy_result=copy_result
            )
            is_err = payload.get("status") in {"error", "incomplete", "partial", "cancelled"}
            _tool_stats.record(name, (time.perf_counter() - t0) * 1000, byte_len, is_err)
            return payload, text

        if name in _CACHEABLE_TOOLS and not iscoroutinefunction(spec.handler):
            entry = await _run_and_encode()
            payload, text, byte_len = entry.resolve(
                name, for_agent_wire=for_agent_wire, json_text=json_text, copy_result=copy_result
            )
            is_err = payload.get("status") in {"error", "incomplete", "partial", "cancelled"}
            _tool_stats.record(name, (time.perf_counter() - t0) * 1000, byte_len, is_err)
            return payload, text

        result = spec.handler(args)
        if isinstance(result, Awaitable):
            result = await result
    except Exception as exc:
        code, message, retryable = _classify_error(exc)
        if code == "internal_error":
            logger.exception("Mi Fitness tool error")
        result = _error(message, code=code, retryable=retryable)

    result, text, byte_len = _format_mcp_wire(
        name, result, None, None,
        for_agent_wire=for_agent_wire, json_text=json_text,
    )
    is_err = result.get("status") in {"error", "incomplete", "partial", "cancelled"}
    _tool_stats.record(name, (time.perf_counter() - t0) * 1000, byte_len, is_err)
    return result, text


async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
    _, text = await _call_tool_payload(name, arguments)
    return [TextContent(type="text", text=text)]


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "ok",
        "source": "cache",
        "data_mode": "demo" if demo_mode else "local",
        "generated_at": local_now().isoformat(),
        "timezone": timezone_name(),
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
            "status": "ok",
            "mode": "demo",
            "connected": False,
            "local_db_readable": db is not None,
            "local_synced_types": list(DATA_TYPES),
            "available_data_types": list(DATA_TYPES),
            "sync_health": "demo",
            "message": "演示模式：数据为合成数据，未连接小米云。",
            "connection_state": "demo",
            "sync_in_progress": False,
        }
    if not config or config.mode == "not_configured":
        return {
            "status": "ok",
            "mode": "not_configured",
            "connected": False,
            "local_db_readable": False,
            "local_synced_types": [],
            "local_data_through": None,
            "available_data_types": [],
            "sync_health": "not_configured",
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
                logger.warning("Connection health check failed: %s", type(exc).__name__)
    last_sync, synced_types = None, []
    local_data_through: str | None = None
    adapter_uid_fn = getattr(adapter, "get_user_id", None) if adapter is not None else None
    local_uid = (
        (adapter_uid_fn() if callable(adapter_uid_fn) else None)
        or (query_service.user_id if query_service is not None else None)
    )
    local_readable = bool(db is not None and local_uid)
    if db is not None and local_uid:
        def _read_local_status() -> tuple[list[str], datetime | None, str | None]:
            timeout_s = _query_timeout_seconds()
            dl_ctx = db.query_deadline(timeout_s) if hasattr(db, "query_deadline") else nullcontext()
            with dl_ctx:
                if hasattr(db, "get_all_sync_states"):
                    states = db.get_all_sync_states(local_uid)
                else:
                    states = {
                        dt: st for dt in DATA_TYPES if (st := db.get_sync_state(local_uid, dt)) is not None
                    }
                s_types: list[str] = []
                l_sync: datetime | None = None
                for data_type in DATA_TYPES:
                    state = states.get(data_type)
                    if state and state.get("last_sync_at"):
                        s_types.append(data_type)
                        when = datetime.fromisoformat(state["last_sync_at"])
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=UTC)
                        l_sync = when if l_sync is None or when > l_sync else l_sync
                l_through: str | None = None
                if hasattr(db, "latest_dates"):
                    with suppress(Exception):
                        dates = [d for d in db.latest_dates(local_uid).values() if d]
                        l_through = max(dates) if dates else None
                elif hasattr(db, "get_data_coverage"):
                    with suppress(Exception):
                        cov = db.get_data_coverage(local_uid)
                        dates = [c["last_date"] for c in cov if c.get("last_date")]
                        l_through = max(dates) if dates else None
                return s_types, l_sync, l_through

        if _query_pool is not None:
            synced_types, last_sync, local_data_through = await asyncio.get_running_loop().run_in_executor(
                _query_pool, copy_context().run, _read_local_status
            )
        else:
            synced_types, last_sync, local_data_through = await asyncio.to_thread(_read_local_status)
    cloud_types = adapter.get_available_data_types() if connected and adapter is not None else []
    sync_health = "syncing" if syncing else ("ready" if connected else ("local_only" if local_readable else "unknown"))
    result: dict[str, Any] = {
        "status": "ok",
        "mode": config.mode,
        "connected": connected,
        "local_db_readable": local_readable,
        "local_synced_types": synced_types,
        "local_data_through": local_data_through,
        "cloud_data_types": cloud_types,
        "available_data_types": cloud_types if connected else synced_types,
        "sync_health": sync_health,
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
    persist_err = getattr(adapter, "last_token_persist_error", None)
    if persist_err:
        result["last_token_persist_error"] = persist_err
    return result


async def _background_sync(sync_id: str, arguments: dict) -> None:
    global sync_active, _active_sync_id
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
            "error": "Background sync failed; check server logs for details",
            "retryable": False,
        }
    finally:
        if _active_sync_id == sync_id:
            sync_active = False
            _active_sync_id = None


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
    global sync_active, _active_sync_id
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
    if data_types is not None:
        if not data_types:
            raise ValueError("data_types must not be empty")
        unknown = sorted(set(data_types) - set(DATA_TYPES))
        if unknown:
            raise ValueError(f"Unsupported data types: {', '.join(unknown)}")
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
    sync_id = str(uuid.uuid4())
    sync_active = True
    _active_sync_id = sync_id

    if background:
        try:
            _prune_sync_tasks()
            sync_tasks[sync_id] = {
                "sync_id": sync_id,
                "status": "queued",
                "created_at": datetime.now(UTC).isoformat(),
            }
            task = asyncio.create_task(
                _background_sync(sync_id, {**arguments, "background": False})
            )
            if not task.done():
                sync_tasks[sync_id]["task"] = task

            def _on_sync_done(done_task: asyncio.Task[None], *, _sid: str = sync_id) -> None:
                global sync_active, _active_sync_id
                entry = sync_tasks.get(_sid)
                if done_task.cancelled() and (entry is None or entry.get("status") in {"queued", "running"}):
                    sync_tasks[_sid] = {"sync_id": _sid, "status": "cancelled"}
                if _active_sync_id == _sid:
                    sync_active = False
                    _active_sync_id = None

            task.add_done_callback(_on_sync_done)
            return {"status": "accepted", "sync_id": sync_id}
        except Exception:
            if _active_sync_id == sync_id:
                sync_active = False
                _active_sync_id = None
            raise
    try:
        return await _run_sync_data(arguments)
    finally:
        if _active_sync_id == sync_id:
            sync_active = False
            _active_sync_id = None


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
        return _ok({"profile": {"user_id": "demo", "timezone": timezone_name(), "devices": []}})
    _ensure_cloud_services()
    uid = (
        (adapter.get_user_id() if adapter is not None else None)
        or (query_service.user_id if query_service is not None else None)
    )
    if not uid:
        return _error("Not connected to data source", code="not_connected", retryable=True)
    return {
        **_ok({"profile": {"user_id": uid, "timezone": timezone_name(), "devices": []}}),
        "source": "local",
    }


_last_recent_retry_after: int = 60
_last_recent_retry_after_truncated: bool = False
_MAX_PERSISTED_RETRY_AFTER_SECONDS = 30 * 86400


async def _recent_cloud_sync(query: AnalyticsService, types: list[str], start: str, end: str) -> bool:
    global _lazy_credentials, adapter, sync_service, _last_recent_retry_after, _last_recent_retry_after_truncated
    from mi_fitness_mcp.auth import load_default_account
    from mi_fitness_mcp.security import clear_vault_cache

    _last_recent_retry_after = 60
    _last_recent_retry_after_truncated = False
    try:
        current, uid, token = await asyncio.to_thread(load_default_account)
        if not token or uid != query.user_id or current.database_path != config.database_path or current.region != config.region:
            return False
        _lazy_credentials = (uid, token)
        result = await _run_sync_data({"data_types": types, "start_date": start, "end_date": end})
        ok = result.get("status") == "ok"
        if not ok and adapter is not None:
            from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

            rem_fn = getattr(adapter, "cooldown_remaining_seconds", None)
            has_rem_fn = callable(rem_fn)
            rem = rem_fn() if has_rem_fn else 0.0
            active_cooldown = (not has_rem_fn) or (isinstance(rem, (int, float)) and rem > 0)
            raw_wait = getattr(adapter, "last_retry_after", None) if active_cooldown else None
            truncated = bool(getattr(adapter, "retry_after_truncated", False)) if active_cooldown else False
            candidates = [60.0]
            if isinstance(adapter, MiFitnessCloudAdapter) and has_rem_fn:
                # Real adapters already track remaining time up to 30 days; never re-add elapsed time.
                if isinstance(raw_wait, (int, float)) and raw_wait > _MAX_PERSISTED_RETRY_AFTER_SECONDS:
                    truncated = True
                wait_sources: tuple[Any, ...] = (rem,)
            else:
                wait_sources = (raw_wait, rem)
            for val in wait_sources:
                if isinstance(val, (int, float)) and val > 0:
                    if val > _MAX_PERSISTED_RETRY_AFTER_SECONDS:
                        truncated = True
                        candidates.append(float(_MAX_PERSISTED_RETRY_AFTER_SECONDS))
                    else:
                        candidates.append(float(val))
            _last_recent_retry_after = min(
                _MAX_PERSISTED_RETRY_AFTER_SECONDS,
                int(max(candidates) + 0.999),
            )
            _last_recent_retry_after_truncated = truncated
        return ok
    finally:
        client = adapter
        adapter = sync_service = _lazy_credentials = None
        clear_vault_cache()
        if client is not None:
            with suppress(Exception):
                await asyncio.shield(client.close())


@tool(
    "sync_recent",
    "受限同步：only after authorization. Sync 1–7 days including today. Success: 1/hour; failure: 60s cooldown. "
    "Respect retry_after_seconds and query again after success. "
    "Defaults to steps, main sleep and heart rate. Never request login secrets.",
    {"days": {"type": "integer", "minimum": 1, "maximum": 7, "default": 3},
     "data_types": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": list(DATA_TYPES)}}},
)
async def _handle_sync_recent(arguments: dict) -> dict:
    if not agent_mode or not recent_sync_enabled or demo_mode:
        return _error("仅显式授权的本地 Agent 支持此操作", code="not_configured")
    days = _strict_int(arguments.get("days"), "days", default=3, minimum=1, maximum=7)
    types = _optional_str_list(arguments.get("data_types"), "data_types")
    if types is None:
        types = ["daily_activity", "sleep", "heart_rate"]
    if not types or not set(types).issubset(DATA_TYPES):
        raise ValueError("data_types must select supported types, e.g. ['sleep']")
    types = list(dict.fromkeys(types))
    query = _need_query()
    end = local_today_str()
    start = (date.fromisoformat(end) - timedelta(days=days - 1)).isoformat()

    def recorded():
        found: set[tuple[str, str]] = set()
        for kind in types:
            for d in query.db.distinct_dates(kind, query.user_id, start, end):
                if len(d) != 10 or not (start <= d <= end):
                    continue
                try:
                    if date.fromisoformat(d).isoformat() == d:
                        found.add((kind, d))
                except ValueError:
                    continue
        return found

    from mi_fitness_mcp.security import FileLockBusyError

    failure = _error("同步未完成，请用户在本机检查登录或手动同步；不要索要密码。", code="sync_failed")
    try:
        # Independent of the cloud writer lock: keep the budget reserved even during a long login.
        with query.db.sync_lock(query.user_id, recent=True):
            wait = await asyncio.to_thread(query.db.recent_sync_wait, query.user_id)
            if wait:
                return {**_error("同步冷却中，请稍后再试", code="rate_limited", retryable=True),
                        "retry_after_seconds": wait}
            before = await asyncio.to_thread(recorded)
            success = False
            retry_after_seconds = 60
            retry_after_truncated = False
            try:
                success = bool(await _recent_cloud_sync(query, types, start, end))
                if not success:
                    retry_after_seconds = max(60, _last_recent_retry_after)
                    retry_after_truncated = bool(_last_recent_retry_after_truncated)
            finally:
                with suppress(Exception):
                    def _finish() -> None:
                        try:
                            query.db.finish_recent_sync(query.user_id, success, retry_after_seconds=retry_after_seconds)
                        except TypeError:
                            query.db.finish_recent_sync(query.user_id, success)

                    await asyncio.shield(asyncio.to_thread(_finish))
            if not success:
                if retry_after_truncated:
                    return {
                        **_error(
                            f"同步失败或冷却中（上游等待时间超出 30 天上限，已按 {retry_after_seconds} 秒封顶）",
                            code="rate_limited",
                            retryable=True,
                        ),
                        "retry_after_seconds": retry_after_seconds,
                        "retry_after_truncated": True,
                    }
                return {**failure, "retry_after_seconds": retry_after_seconds}
            after = await asyncio.to_thread(recorded)
    except FileLockBusyError:
        return {**_error("同步进行中", code="sync_in_progress", retryable=True), "retry_after_seconds": 60}
    except Exception:
        return {**failure, "retry_after_seconds": 60}  # Never expose upstream errors or credentials.
    synced_at = datetime.now(UTC).isoformat(timespec="seconds")
    window_through = max((day for _, day in after), default=None)
    local_through = window_through
    if hasattr(query.db, "latest_dates"):
        with suppress(Exception):
            latest_map = await asyncio.to_thread(
                query.db.latest_dates, query.user_id, types, start_date="0001-01-01", end_date=end
            )
            if latest_map:
                local_through = max(latest_map.values())
    elif hasattr(query.db, "get_data_coverage"):
        with suppress(Exception):
            cov = await asyncio.to_thread(
                query.db.get_data_coverage, query.user_id, types, window=("0001-01-01", end)
            )
            wanted_dates = [c["last_date"] for c in cov if c.get("data_type") in types and c.get("last_date")]
            if wanted_dates:
                local_through = max(wanted_dates)
    return {
        **_ok(
            {
                "added_days": len({day for _, day in after - before}),
                "data_through": window_through,
                "window": {"start_date": start, "end_date": end},
                "window_data_through": window_through,
                "local_data_through": local_through,
                "synced_at": synced_at,
                "cloud_verified": True,
            }
        ),
        "source": "cloud_sync",
    }


def _annual_reports_dir():
    from pathlib import Path

    from platformdirs import user_data_dir

    return Path(user_data_dir("mi-fitness-mcp")) / "reports"


@tool(
    "get_annual_report",
    "Generate a year-end health review with real activity, cross-midnight sleep, workout, vitals, milestones, "
    "and a data-derived annual persona. Returns compact structured JSON; set save_html=true to export a standalone "
    "offline HTML report inside the local reports directory without embedding raw HTML in tool output.",
    {
        "year": {"type": "integer", "minimum": 1970, "maximum": 2100, "description": "Calendar year YYYY; defaults to current year or latest year with records"},
        "step_goal": {"type": "integer", "minimum": 1, "maximum": 1_000_000, "default": 8000, "description": "Daily step goal for streak statistics"},
        "theme": {"type": "string", "enum": ["moonlight", "paper"], "default": "moonlight", "description": "Visual theme for optional HTML export"},
        "detail": {"type": "string", "enum": ["summary", "full"], "default": "summary", "description": "summary omits monthly arrays and includes chapter excerpts; full includes monthly breakdowns and full prose"},
        "save_html": {"type": "boolean", "default": False, "description": "Only on explicit request: write a standalone HTML report inside the local reports directory, replacing the target if it exists"},
        "output_path": {"type": "string", "description": "Optional .html filename inside the local reports directory when save_html is true"},
        **FORCE_REFRESH,
    },
)
def _handle_get_annual_report(arguments: dict) -> dict:
    from mi_fitness_mcp.annual import (
        MAX_STEP_GOAL,
        build_annual_report,
        compact_report_for_mcp,
        export_annual_html,
        list_themes,
        validate_year,
    )

    qs = _need_query()
    raw_year = arguments.get("year")
    year = validate_year(_strict_int(raw_year, "year", minimum=1970, maximum=2100)) if raw_year is not None else None
    step_goal = _strict_int(arguments.get("step_goal"), "step_goal", default=8000, minimum=1, maximum=MAX_STEP_GOAL)
    raw_theme = arguments.get("theme")
    theme = "moonlight" if raw_theme is None else _strict_str(raw_theme, "theme")
    if theme not in list_themes():
        raise ValueError(f"theme must be one of {list(list_themes())}")
    raw_detail = arguments.get("detail")
    detail = "summary" if raw_detail is None else _strict_str(raw_detail, "detail")
    if detail not in ("summary", "full"):
        raise ValueError("detail must be 'summary' or 'full'")
    save_html = _strict_bool(arguments.get("save_html"), "save_html", default=False)
    output_path = arguments.get("output_path")
    if output_path is not None:
        output_path = _strict_str(output_path, "output_path")
        if not save_html:
            raise ValueError("output_path requires save_html=true")
    force_refresh = _strict_bool(arguments.get("force_refresh"), "force_refresh", default=False)

    full_report = build_annual_report(
        qs,
        year=year,
        step_goal=step_goal,
        theme=theme,
        source="demo" if demo_mode else "local",
        force_refresh=force_refresh,
    )
    payload = compact_report_for_mcp(full_report, detail=detail)
    if save_html:
        reports_root = _annual_reports_dir()
        written = export_annual_html(full_report, output_path, theme=theme, allowed_root=reports_root)
        payload["html_export"] = {
            "filename": written.name,
            "path": str(written),
            "theme": theme,
            "bytes": written.stat().st_size,
        }
    return _ok(payload)


register_query_tools(tool, _need_query, _ok, _default_sample_limit)


# ------------------------------------------------------------------ lifecycle


def configure_demo() -> None:
    global db, query_service, demo_mode
    from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
    from mi_fitness_mcp.services.analytics import AnalyticsService

    db = demo_database()
    query_service = AnalyticsService(db, DEMO_USER_ID)
    demo_mode = True


async def main(demo: bool = False, *, agent: bool = False, allow_recent_sync: bool = False):
    global config, db, adapter, sync_service, query_service, demo_mode, _query_pool, _lazy_credentials
    global agent_mode, recent_sync_enabled
    from mcp.server.stdio import stdio_server

    from mi_fitness_mcp.config import Config
    from mi_fitness_mcp.security import WEB_CREDENTIALS

    if allow_recent_sync and not agent:
        raise ValueError("--allow-recent-sync 只能配合 --agent 使用")
    agent_mode = agent
    recent_sync_enabled = allow_recent_sync
    demo_mode = False
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    db = adapter = sync_service = query_service = None
    _lazy_credentials = None
    pool = None
    # MCP stdio is strictly non-interactive: never allow interactive keyring prompts to hang/corrupt JSON-RPC.
    non_interactive_marker = WEB_CREDENTIALS.set(True)
    try:
        if demo:
            config = Config()
            with reporting_time(config.timezone):
                configure_demo()
        else:
            from mi_fitness_mcp.auth import load_default_account
            from mi_fitness_mcp.security import clear_vault_cache
            from mi_fitness_mcp.services.analytics import AnalyticsService
            from mi_fitness_mcp.storage import Database

            try:
                if agent:
                    config, user_id, _ = await asyncio.to_thread(load_default_account, local_only=True)
                    pass_token = ""
                else:
                    config, user_id, pass_token = await asyncio.to_thread(load_default_account)
            finally:
                clear_vault_cache()
            if user_id or not agent:
                with reporting_time(config.timezone):
                    if agent and not allow_recent_sync:
                        db = Database(config.database_path, read_only=True)
                    else:
                        db = Database(config.database_path)
                query_service = AnalyticsService(db, user_id or "unknown")
            if not agent and config.mode == "mi_fitness_cloud" and user_id and pass_token:
                _lazy_credentials = (user_id, pass_token)
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mi-fitness-query")
        _query_pool = pool
        async with stdio_server() as (read_stream, write_stream):
            options = app.create_initialization_options()
            if agent or demo_mode:
                options.instructions = _server_instructions(
                    agent=agent, allow_recent_sync=allow_recent_sync, demo=demo_mode,
                )
            await app.run(read_stream, write_stream, options)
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
            WEB_CREDENTIALS.reset(non_interactive_marker)
            agent_mode = recent_sync_enabled = False
            if db and hasattr(db, "close"):
                db.close()


__all__ = ["__version__", "app", "clear_caches", "get_cache_stats", "main"]
