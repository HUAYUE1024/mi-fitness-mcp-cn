"""Read-only health queries and streaming exports."""

import asyncio
import gzip
import hashlib
import json
import os
import secrets
from collections.abc import AsyncIterator, Callable, Generator
from contextlib import nullcontext, suppress
from operator import itemgetter
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from mi_fitness_mcp.cache import (
    TTLCache,
    local_today_str,
    make_cache_key,
    readonly_cache_reads,
    ttl_for_date_range,
)
from mi_fitness_mcp.constants import DATA_TYPES, MAX_SQLITE_LIMIT
from mi_fitness_mcp.reporting import timezone_name
from mi_fitness_mcp.services._async import _finish_worker_on_cancel
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.export import EXPORT_SOURCES, SAMPLE_BATCH, _to_csv
from mi_fitness_mcp.services.query_service import (
    ACTIVITY_SAMPLE_GRANULARITIES,
    AGGREGATIONS,
    GRANULARITIES,
    RAW_SAMPLE_COLUMNS,
    SERIES_METRICS,
)
from mi_fitness_mcp.storage import validate_date

from . import _context as contexts

STRESS_LEVELS = ["low", "medium", "high"]

router = APIRouter()


def _response_cache(request: Request) -> TTLCache:
    cache_obj: TTLCache | None = getattr(request.app.state, "response_cache", None)
    if cache_obj is None:
        cache_obj = contexts._new_response_cache()
        request.app.state.response_cache = cache_obj
    return cache_obj


def _json_default(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        default=_json_default,
    ).encode("utf-8")


_GZ_MIN_BYTES = 500
_GZ_ONLY_MAX_BYTES = 256 * 1024


def _accepts_gzip_header(raw: str) -> bool:
    for part in raw.lower().split(","):
        tok, *params = (p.strip() for p in part.split(";"))
        if tok == "gzip":
            for param in params:
                k, sep, v = param.partition("=")
                if sep and k.strip() == "q":
                    try:
                        if float(v.strip()) <= 0:
                            return False
                    except ValueError:
                        pass
            return True
    return False


def _accepts_gzip(request: Request) -> bool:
    return _accepts_gzip_header(request.headers.get("accept-encoding", ""))


def _etag_matches_header(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.removeprefix("W/").strip()
    for candidate in if_none_match.split(","):
        tok = candidate.strip()
        if tok == "*" or tok.removeprefix("W/").strip() == target:
            return True
    return False


def _rest_query_timeout_seconds() -> float | None:
    raw = os.environ.get("MI_FITNESS_QUERY_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return 30.0
    try:
        val = float(raw.strip())
        if not (val == val and val != float("inf")):
            return 30.0
        return val if val > 0 else None
    except ValueError:
        return 30.0


async def _cached_json(
    request: Request,
    op: str,
    params: dict[str, Any],
    end_date: str | None,
    compute: Callable[[AnalyticsService], dict[str, Any]],
) -> Response:
    """Serve pre-serialized + pre-compressed JSON payloads from TTL/Singleflight cache with ETag 304."""
    ctx = await contexts._resolve_context_async(request)
    qs = ctx.query_service
    if qs is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    qs_ver = (
        await anyio.to_thread.run_sync(qs._cache_version)
        if hasattr(qs, "_cache_version")
        else "0"
    )
    clear_epoch = getattr(qs, "_clear_epoch", 0)
    cache_key = make_cache_key(
        "api_json",
        f"{getattr(qs, '_instance_id', id(qs))}:{qs.user_id}",
        f"{qs_ver}.{clear_epoch}",
        op,
        params,
    )
    ttl = ttl_for_date_range(end_date)
    cache_obj = _response_cache(request)
    timeout = _rest_query_timeout_seconds()

    def _build_payload() -> contexts._CachedPayload:
        pin_ctx = qs._pin_cache_version() if hasattr(qs, "_pin_cache_version") else nullcontext()
        qs_db = getattr(qs, "db", None)
        deadline_ctx = (
            qs_db.query_deadline(timeout)
            if timeout is not None and qs_db is not None and hasattr(qs_db, "query_deadline")
            else nullcontext()
        )
        with deadline_ctx, pin_ctx, readonly_cache_reads():
            raw = _json_bytes({**compute(qs), "timezone": timezone_name()})
        etag = f'W/"{hashlib.blake2b(raw, digest_size=8).hexdigest()}"'
        gz = gzip.compress(raw, compresslevel=5) if len(raw) >= _GZ_MIN_BYTES else None
        # Reject caching if a concurrent writer committed mid-compute (torn snapshot protection).
        stale_write = (
            hasattr(qs, "_cache_version")
            and qs._cache_version(unpinned=True) != qs_ver
        )
        if stale_write:
            return contexts._CachedPayload(
                raw=raw, gz=gz, etag=etag, weight=contexts._API_CACHE_MAX_BYTES + 1
            )
        combined = len(raw) + (len(gz) if gz is not None else 0)
        if combined <= contexts._API_CACHE_MAX_ENTRY_BYTES:
            return contexts._CachedPayload(raw=raw, gz=gz, etag=etag, weight=combined)
        if gz is not None and len(gz) <= _GZ_ONLY_MAX_BYTES:
            # Keep compressed-only entry for large, highly compressible JSON (e.g. multi-year sleep).
            return contexts._CachedPayload(raw=None, gz=gz, etag=etag, weight=len(gz))
        return contexts._CachedPayload(raw=raw, gz=gz, etag=etag, weight=combined)

    async def _produce() -> contexts._CachedPayload:
        return await anyio.to_thread.run_sync(_build_payload)

    entry = await cache_obj.get_or_set_async(cache_key, _produce, ttl)
    if _etag_matches_header(request.headers.get("if-none-match"), entry.etag):
        return Response(status_code=304, headers={"ETag": entry.etag, "Vary": "Accept-Encoding"})
    if entry.gz is not None and _accepts_gzip(request):
        return Response(
            content=entry.gz,
            media_type="application/json",
            headers={"Content-Encoding": "gzip", "ETag": entry.etag, "Vary": "Accept-Encoding"},
        )
    raw_bytes = (
        entry.raw
        if entry.raw is not None
        else await anyio.to_thread.run_sync(gzip.decompress, entry.gz)
    )
    return Response(
        content=raw_bytes,
        media_type="application/json",
        headers={"ETag": entry.etag, "Vary": "Accept-Encoding"},
    )


def _listing(data: list) -> dict:
    return {"status": "ok", "count": len(data), "data": data}


def _check_limit(limit: int | None) -> int | None:
    if limit is not None and limit < 0:
        raise HTTPException(status_code=400, detail="limit 不能为负数")
    if limit is not None and limit > MAX_SQLITE_LIMIT:
        raise HTTPException(status_code=400, detail="limit 超出 SQLite 整数范围")
    return limit


Date = Annotated[str, Query(description="YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$")]


@router.get("/api/summary")
async def get_summary(request: Request, start_date: Date, end_date: Date) -> Response:
    contexts.require_key_scopes(request, "read:daily_activity", allow_read_all=True)
    return await _cached_json(
        request,
        "summary",
        {"start_date": start_date, "end_date": end_date},
        end_date,
        lambda qs: _listing(qs.get_daily_summaries(start_date, end_date)),
    )


@router.get("/api/activity-samples")
async def get_activity_samples(
    request: Request,
    start_date: Date,
    end_date: Date,
    granularity: str = "30m",
    limit: int | None = None,
    cursor: str | None = None,
    include_total: bool = True,
) -> Response:
    """日内步数、距离与活动热量明细（支持 30m、hour、minute 三种粒度，均支持游标分页，默认每页 500 条）。"""
    if granularity not in ACTIVITY_SAMPLE_GRANULARITIES:
        raise HTTPException(
            status_code=400, detail=f"granularity 必须是 {list(ACTIVITY_SAMPLE_GRANULARITIES)} 之一"
        )
    contexts.require_key_scopes(request, "read:daily_activity", allow_read_all=True)
    checked_limit = _check_limit(limit)
    effective_limit = 500 if checked_limit is None else checked_limit

    def compute(qs: AnalyticsService) -> dict[str, Any]:
        with qs.db.query_deadline(15.0):
            page = qs.get_activity_samples(
                start_date,
                end_date,
                granularity=granularity,
                limit=effective_limit,
                cursor=cursor,
                include_total=include_total,
            )
        return {
            "status": "ok",
            "granularity": page["granularity"],
            "unit": page["unit"],
            "count": page["count"],
            "has_more": page["has_more"],
            "truncated": page["truncated"],
            "next_cursor": page["next_cursor"],
            **(
                {"total_available": page["total_available"]}
                if "total_available" in page
                else {}
            ),
            "data": page["items"],
        }

    return await _cached_json(
        request,
        "activity_samples",
        {
            "start_date": start_date,
            "end_date": end_date,
            "granularity": granularity,
            "limit": effective_limit,
            "cursor": cursor,
            "include_total": include_total,
        },
        end_date,
        compute,
    )


@router.get("/api/metric-series")
async def get_metric_series(
    request: Request,
    metric: str,
    start_date: Date,
    end_date: Date,
    granularity: str = "day",
    aggregation: str | None = None,
) -> Response:
    if metric not in SERIES_METRICS:
        raise HTTPException(status_code=400, detail=f"metric 必须是 {list(SERIES_METRICS)} 之一")
    if granularity not in GRANULARITIES:
        raise HTTPException(status_code=400, detail=f"granularity 必须是 {list(GRANULARITIES)} 之一")
    if aggregation is not None and aggregation not in AGGREGATIONS:
        raise HTTPException(status_code=400, detail=f"aggregation 必须是 {list(AGGREGATIONS)} 之一")
    contexts.require_key_scopes(request, f"read:{SERIES_METRICS[metric][0]}", allow_read_all=True)

    def compute(qs: AnalyticsService) -> dict:
        series, evidence = qs.get_metric_series_with_evidence(
            metric, start_date, end_date, granularity, aggregation
        )
        return {**_listing(series), "evidence": {metric: evidence}}

    return await _cached_json(
        request,
        "metric_series",
        {
            "metric": metric,
            "start_date": start_date,
            "end_date": end_date,
            "granularity": granularity,
            "aggregation": aggregation,
        },
        end_date,
        compute,
    )


@router.get("/api/heart-rate")
async def get_heart_rate(
    request: Request, start_date: Date, end_date: Date, sample_type: str | None = None, limit: int | None = None
) -> Response:
    contexts.require_key_scopes(request, "read:heart_rate", allow_read_all=True)
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "heart_rate",
        {"start_date": start_date, "end_date": end_date, "sample_type": sample_type, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_heart_rate_samples(start_date, end_date, sample_type, checked_limit)),
    )


@router.get("/api/sleep")
async def get_sleep(
    request: Request,
    start_date: Date,
    end_date: Date,
    include_naps: bool = True,
    include_stages: bool = True,
    compact_stages: bool = False,
    limit: int | None = None,
) -> Response:
    contexts.require_key_scopes(request, "read:sleep", allow_read_all=True)
    checked_limit = _check_limit(limit)

    def _compute(qs: AnalyticsService) -> dict[str, Any]:
        rows = qs.get_sleep_sessions(
            start_date,
            end_date,
            include_naps=include_naps,
            include_stages=include_stages,
            compact_stages=compact_stages,
        )
        if checked_limit is not None:
            total = len(rows)
            truncated = total > checked_limit
            if truncated:
                rows = rows[:checked_limit] if checked_limit > 0 else []
            return {
                **_listing(rows),
                "total_available": total,
                "has_more": truncated,
                "truncated": truncated,
            }
        return _listing(rows)

    return await _cached_json(
        request,
        "sleep",
        {
            "start_date": start_date,
            "end_date": end_date,
            "include_naps": include_naps,
            "include_stages": include_stages,
            "compact_stages": compact_stages,
            "limit": checked_limit,
        },
        end_date,
        _compute,
    )


@router.get("/api/workouts")
async def get_workouts(
    request: Request,
    start_date: Date,
    end_date: Date,
    activity_types: Annotated[list[str] | None, Query()] = None,
    min_duration: int | None = None,
    min_distance_km: float | None = None,
) -> Response:
    contexts.require_key_scopes(request, "read:workouts", allow_read_all=True)
    return await _cached_json(
        request,
        "workouts",
        {
            "start_date": start_date,
            "end_date": end_date,
            "activity_types": activity_types,
            "min_duration": min_duration,
            "min_distance_km": min_distance_km,
        },
        end_date,
        lambda qs: _listing(
            qs.get_workouts(start_date, end_date, activity_types, min_duration, min_distance_km)
        ),
    )


@router.get("/api/body-measurements")
async def get_body_measurements(
    request: Request,
    start_date: Date,
    end_date: Date,
    metrics: Annotated[list[str] | None, Query()] = None,
    latest_only: bool = False,
) -> Response:
    contexts.require_key_scopes(request, "read:body_measurements", allow_read_all=True)
    return await _cached_json(
        request,
        "body_measurements",
        {"start_date": start_date, "end_date": end_date, "metrics": metrics, "latest_only": latest_only},
        end_date,
        lambda qs: _listing(qs.get_body_measurements(start_date, end_date, metrics, latest_only)),
    )


@router.get("/api/spo2")
async def get_spo2(request: Request, start_date: Date, end_date: Date, limit: int | None = None) -> Response:
    contexts.require_key_scopes(request, "read:spo2", allow_read_all=True)
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "spo2",
        {"start_date": start_date, "end_date": end_date, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_spo2_samples(start_date, end_date, checked_limit)),
    )


@router.get("/api/stress")
async def get_stress(
    request: Request, start_date: Date, end_date: Date, level: str | None = None, limit: int | None = None
) -> Response:
    if level and level not in STRESS_LEVELS:
        raise HTTPException(status_code=400, detail=f"level 必须是 {STRESS_LEVELS} 之一")
    contexts.require_key_scopes(request, "read:stress", allow_read_all=True)
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "stress",
        {"start_date": start_date, "end_date": end_date, "level": level, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_stress_samples(start_date, end_date, level, checked_limit)),
    )


@router.get("/api/abnormal-heart-beat")
async def get_abnormal_heart_beat(
    request: Request, start_date: Date, end_date: Date, limit: int | None = None
) -> Response:
    contexts.require_key_scopes(request, "read:abnormal_heart_beat", allow_read_all=True)
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "abnormal_heart_beat",
        {"start_date": start_date, "end_date": end_date, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_abnormal_heart_beat_events(start_date, end_date, checked_limit)),
    )


@router.get("/api/coverage")
async def get_coverage(
    request: Request, data_types: Annotated[list[str] | None, Query()] = None, include_fields: bool = False,
    start_date: Date | None = None, end_date: Date | None = None,
) -> Response:
    contexts.require_data_types_scopes(request, data_types, DATA_TYPES)
    params = {"data_types": data_types, "include_fields": include_fields, "start_date": start_date, "end_date": end_date}
    cache_params = {**params, **({"_today": local_today_str()} if end_date is None else {})}
    return await _cached_json(request, "coverage", cache_params, end_date, lambda qs: _listing(qs.get_data_coverage(**params)))


# ---------------------------------------------------------------- 分析接口


@router.get("/api/overview")
async def get_overview(request: Request, date: str | None = None) -> Response:
    """某天（默认今天）的健康快照：当日数据、昨晚睡眠、最新心率/血氧/压力/体重与近 7 天均值。"""
    contexts.require_key_scopes(request, "read")
    if date is not None:
        validate_date(date, "date")
    target_date = date or local_today_str()
    return await _cached_json(
        request,
        "overview",
        {"date": target_date},
        target_date,
        lambda qs: {"status": "ok", "data": qs.get_overview(target_date)},
    )


@router.get("/api/dashboard")
async def get_dashboard(request: Request, start_date: Date, end_date: Date, compact: bool = False) -> Response:
    """总览页一次读取。compact 仅保留首页展示的报告指标和步数基线。"""
    contexts.require_key_scopes(request, "read")
    def compute(qs: AnalyticsService) -> dict:
        qs_db = getattr(qs, "db", None)
        snap_ctx = (
            qs_db._read_snapshot()
            if qs_db is not None and hasattr(qs_db, "_read_snapshot")
            else nullcontext()
        )
        with snap_ctx:
            report = (
                {"metrics": qs.get_dashboard_metrics(start_date, end_date)}
                if compact else qs.get_period_report(start_date, end_date, for_dashboard=True)
            )
            series, evidence = {}, {}
            for metric in ("steps", "resting_heart_rate", "sleep_minutes", "spo2", "stress"):
                series[metric], evidence[metric] = qs.get_metric_series_with_evidence(
                    metric, start_date, end_date,
                )
            total_sleep_series, total_sleep_evidence = qs.get_metric_series_with_evidence(
                "total_sleep_minutes", start_date, end_date,
            )
            return {"status": "ok", "data": {
                "overview": qs.get_overview(end_date), "report": report,
                "series": series, "evidence": evidence,
                "total_sleep_series": total_sleep_series,
                "total_sleep_evidence": total_sleep_evidence,
                "personal": (
                    qs.get_personal_insights(end_date, steps_only=compact) if end_date >= "0001-01-31" else None
                ),
            }}

    return await _cached_json(
        request, "dashboard", {"start_date": start_date, "end_date": end_date, "compact": compact},
        end_date, compute,
    )


@router.get("/api/personal-insights")
async def personal_insights(request: Request, end_date: Date | None = None, window: int = 30) -> Response:
    """指定日（默认昨天）与此前 30 或 90 天个人均值比较，并返回配对天数和本地相关性。"""
    contexts.require_key_scopes(request, "read")
    cache_params = {"end_date": end_date, "window": window, **({"_today": local_today_str()} if end_date is None else {})}
    return await _cached_json(
        request, "personal_insights", cache_params, end_date,
        lambda qs: {"status": "ok", "data": qs.get_personal_insights(end_date, window)},
    )


@router.get("/api/report")
async def get_report(
    request: Request, start_date: Date, end_date: Date, chart_metric: str | None = None, metrics: str | None = None,
    sleep_scope: str = "main", include_previous_evidence: bool = False,
) -> Response:
    """区间指标和等长上期对比；可单独请求上期证据，无需逐日图表。"""
    if set(request.query_params) - {"start_date", "end_date", "metrics", "chart_metric", "sleep_scope",
                                    "include_previous_evidence"}:
        raise HTTPException(400, "unknown report parameter")
    if sleep_scope not in ("main", "total"):
        raise HTTPException(400, "sleep_scope 必须是 main 或 total")
    contexts.require_report_scopes(
        request,
        [m.strip() for m in metrics.split(",")] if metrics is not None else None,
        chart_metric=chart_metric,
    )
    return await _cached_json(
        request,
        "report",
        {"start_date": start_date, "end_date": end_date, "chart_metric": chart_metric, "metrics": metrics,
         "sleep_scope": sleep_scope, "include_previous_evidence": include_previous_evidence},
        end_date,
        lambda qs: {"status": "ok", "data": qs.get_period_report(
            start_date, end_date, chart_metric=chart_metric,
            metrics=[m.strip() for m in metrics.split(",")] if metrics is not None else None,
            sleep_scope=sleep_scope, include_previous_evidence=include_previous_evidence,
        )},
    )


@router.get("/api/sleep-summary")
async def get_sleep_summary(
    request: Request, start_date: Date, end_date: Date, include_daily: bool = False,
    include_timeline: bool = False,
) -> Response:
    contexts.require_key_scopes(request, "read:sleep", allow_read_all=True)
    effective_daily = include_daily or include_timeline
    return await _cached_json(
        request,
        "sleep_summary",
        {"start_date": start_date, "end_date": end_date, "include_daily": effective_daily, "include_timeline": include_timeline},
        end_date,
        lambda qs: {"status": "ok", "data": qs.get_sleep_summary(start_date, end_date, include_daily=effective_daily, include_timeline=include_timeline)},
    )


@router.get("/api/heart-rate-summary")
async def get_heart_rate_summary(request: Request, start_date: Date, end_date: Date) -> Response:
    contexts.require_key_scopes(request, "read:heart_rate", allow_read_all=True)
    return await _cached_json(
        request,
        "heart_rate_summary",
        {"start_date": start_date, "end_date": end_date},
        end_date,
        lambda qs: {"status": "ok", "data": qs.get_heart_rate_summary(start_date, end_date)},
    )


@router.get("/api/annual-report")
async def get_annual_report_api(
    request: Request,
    year: int | None = Query(None, ge=1970, le=2100),
    step_goal: int = Query(8000, ge=1, le=1_000_000),
    theme: str = "moonlight",
    detail: str = "full",
) -> Response:
    """年度健康报告 JSON（基于真实本地记录，数据缺失自然降级）。"""
    from mi_fitness_mcp.annual import build_annual_report, compact_report_for_mcp, list_themes

    contexts.require_key_scopes(request, "read")
    if theme not in list_themes():
        raise HTTPException(status_code=400, detail=f"theme 必须是 {list(list_themes())} 之一")
    if detail not in ("summary", "full"):
        raise HTTPException(status_code=400, detail="detail 必须是 summary 或 full")
    is_demo = bool(getattr(request.app.state, "demo", False))
    end_date = f"{year}-12-31" if year is not None else local_today_str()
    cache_params = {
        "year": year,
        "step_goal": step_goal,
        "theme": theme,
        "detail": detail,
        "demo": is_demo,
        **({"_today": local_today_str()} if year is None else {}),
    }

    def compute(qs: AnalyticsService) -> dict:
        report = build_annual_report(
            qs,
            year=year,
            step_goal=step_goal,
            theme=theme,
            source="demo" if is_demo else "local",
        )
        return {"status": "ok", "data": compact_report_for_mcp(report, detail=detail)}

    return await _cached_json(request, "annual_report", cache_params, end_date, compute)


@router.get("/api/annual-report/html", response_model=None)
async def get_annual_report_html(
    request: Request,
    year: int | None = Query(None, ge=1970, le=2100),
    step_goal: int = Query(8000, ge=1, le=1_000_000),
    theme: str = "moonlight",
    download: bool = False,
) -> Response:
    """单文件沉浸式年度健康报告 HTML（零外链、离线可用、内置海报导出）。"""
    from mi_fitness_mcp.annual import build_annual_report, list_themes, render_annual_html

    contexts.require_key_scopes(request, "read")
    if theme not in list_themes():
        raise HTTPException(status_code=400, detail=f"theme 必须是 {list(list_themes())} 之一")
    ctx = await contexts._resolve_context_async(request)
    qs = ctx.query_service
    if qs is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    is_demo = bool(getattr(request.app.state, "demo", False))
    nonce = secrets.token_urlsafe(16)

    # Coalesce concurrent full-year report builds via async Singleflight; render fresh nonce HTML off-loop.
    qs_ver = (
        await anyio.to_thread.run_sync(qs._cache_version)
        if hasattr(qs, "_cache_version")
        else "0"
    )
    clear_epoch = getattr(qs, "_clear_epoch", 0)
    end_date = f"{year}-12-31" if year is not None else local_today_str()
    cache_params = {
        "year": year,
        "step_goal": step_goal,
        "demo": is_demo,
        **({"_today": local_today_str()} if year is None else {}),
    }
    cache_key = make_cache_key(
        "api_annual_report_raw",
        f"{getattr(qs, '_instance_id', id(qs))}:{qs.user_id}",
        f"{qs_ver}.{clear_epoch}",
        "annual_report_raw",
        cache_params,
    )
    ttl = ttl_for_date_range(end_date)
    cache_obj = _response_cache(request)

    def _compute_report() -> contexts._WeightedCacheValue:
        qs_db = getattr(qs, "db", None)
        deadline_ctx = (
            qs_db.query_deadline(30.0)
            if qs_db is not None and hasattr(qs_db, "query_deadline")
            else nullcontext()
        )
        with deadline_ctx:
            built = build_annual_report(
                qs,
                year=year,
                step_goal=step_goal,
                theme="moonlight",
                source="demo" if is_demo else "local",
            )
        stale_write = hasattr(qs, "_cache_version") and qs._cache_version(unpinned=True) != qs_ver
        if stale_write:
            return contexts._WeightedCacheValue(value=built, weight=contexts._API_CACHE_MAX_BYTES + 1)
        # Measure weight off the event loop so _api_entry_weight never serializes on asyncio's loop thread.
        est_weight = len(_json_bytes(built))
        return contexts._WeightedCacheValue(value=built, weight=est_weight)

    async def _produce_report() -> contexts._WeightedCacheValue:
        return await anyio.to_thread.run_sync(_compute_report)

    entry = await cache_obj.get_or_set_async(cache_key, _produce_report, ttl, copy=False)
    report = entry.value if isinstance(entry, contexts._WeightedCacheValue) else entry
    resolved_year = int(report["year"])
    want_gz = _accepts_gzip(request)

    def _render_bytes() -> tuple[bytes, bool]:
        raw_html = render_annual_html(report, theme=theme, csp_nonce=nonce).encode("utf-8")
        if want_gz and len(raw_html) >= _GZ_MIN_BYTES:
            return gzip.compress(raw_html, compresslevel=5), True
        return raw_html, False

    body_bytes, is_gz = await anyio.to_thread.run_sync(_render_bytes)
    headers = {
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
            "img-src data: blob:; font-src 'none'; connect-src 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Cache-Control": "no-store",
        "Vary": "Accept-Encoding",
    }
    if is_gz:
        headers["Content-Encoding"] = "gzip"
    if download:
        headers["Content-Disposition"] = f'attachment; filename="mi-fitness-annual-{resolved_year}.html"'
    return Response(content=body_bytes, media_type="text/html; charset=utf-8", headers=headers)


@router.get("/api/records")
async def get_records(request: Request, step_goal: int = Query(8000, ge=1, le=1_000_000)) -> Response:
    """历史个人纪录与步数目标连续达成天数。"""
    contexts.require_key_scopes(request, "read")
    return await _cached_json(
        request,
        "records",
        {"step_goal": step_goal, "_today": local_today_str()},
        None,
        lambda qs: {"status": "ok", "data": qs.get_personal_records(step_goal)},
    )


@router.get("/api/gaps")
async def get_gaps(
    request: Request,
    start_date: Date,
    end_date: Date,
    data_types: Annotated[list[str] | None, Query()] = None,
) -> Response:
    """区间内缺数据的日期（合并为连续区间）。"""
    contexts.require_data_types_scopes(request, data_types, ("daily_activity", "heart_rate", "sleep", "spo2", "stress"))
    return await _cached_json(
        request,
        "gaps",
        {"start_date": start_date, "end_date": end_date, "data_types": data_types},
        end_date,
        lambda qs: _listing(qs.find_data_gaps(start_date, end_date, data_types)),
    )


# ---------------------------------------------------------------- 导出


class _ExportStream(StreamingResponse):
    """Explicitly close the SQLite snapshot even when ASGI stops iterating."""

    def __init__(self, chunks: Generator[bytes, None, None], **kwargs: Any):
        self._chunks = chunks
        self._read_job: asyncio.Future[bytes | None] | None = None
        super().__init__(self._batches(), **kwargs)

    async def _batches(self) -> AsyncIterator[bytes]:
        loop = asyncio.get_running_loop()
        while True:
            self._read_job = loop.run_in_executor(None, next, self._chunks, None)
            chunk = await asyncio.shield(self._read_job)
            self._read_job = None
            if chunk is None:
                return
            yield chunk

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # ASGI can cancel the await on next() while SQLite is still executing
            # it. Drain that exact job before handing the generator to close().
            with anyio.CancelScope(shield=True):
                try:
                    if self._read_job is not None:
                        with suppress(Exception):
                            await _finish_worker_on_cancel(self._read_job)
                finally:
                    self._read_job = None
                    close = asyncio.get_running_loop().run_in_executor(None, self._chunks.close)
                    await _finish_worker_on_cancel(close)


_FIRST_COL = itemgetter(0)


def _stream_samples(qs: AnalyticsService, data_type: str, start: str, end: str, format: str, headers: dict) -> Response:
    columns = RAW_SAMPLE_COLUMNS[data_type]
    is_json = format == "json"
    snapshot = qs.db.export_rows(
        data_type, qs.user_id, start, end, columns, include_count=is_json, as_json=is_json, as_csv=not is_json
    )

    def chunks() -> Generator[bytes, None, None]:
        first = _FIRST_COL
        with snapshot as (count, cursor):
            if is_json:
                yield f'{{"status":"ok","count":{count},"data":['.encode()
                separator = ""
                while rows := cursor.fetchmany(SAMPLE_BATCH):
                    yield (separator + ",".join(map(first, rows))).encode()
                    separator = ","
                yield b"]}"
            else:
                rows = cursor.fetchmany(SAMPLE_BATCH)
                if not rows:
                    yield b"\xef\xbb\xbf\r\n"
                    return
                yield ("\ufeff" + ",".join(columns) + "\r\n").encode()
                while rows:
                    yield ("\r\n".join(map(first, rows)) + "\r\n").encode()
                    rows = cursor.fetchmany(SAMPLE_BATCH)

    media_type = "application/json" if is_json else "text/csv; charset=utf-8"
    return _ExportStream(chunks(), media_type=media_type, headers=headers)


@router.get("/api/export", response_model=None)
async def export_data(
    request: Request, data_type: str, start_date: Date, end_date: Date, format: str = "json"
) -> Response:
    """导出本地数据（JSON 或 CSV）。仅读本地 SQLite，不触发任何网络请求。"""
    if data_type not in EXPORT_SOURCES:
        raise HTTPException(status_code=400, detail=f"data_type 必须是 {sorted(EXPORT_SOURCES)} 之一")
    if format not in ("json", "csv"):
        raise HTTPException(status_code=400, detail="format 必须是 json 或 csv")
    contexts.require_key_scopes(request, contexts.scope_for_data_type(data_type), allow_read_all=True)
    ctx = await contexts._resolve_context_async(request)
    qs = ctx.query_service
    if qs is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    headers = {} if format == "json" else {
        "Content-Disposition": f'attachment; filename="mi_fitness_{data_type}_{start_date}_{end_date}.csv"'
    }
    if data_type in RAW_SAMPLE_COLUMNS:
        return _stream_samples(qs, data_type, start_date, end_date, format, headers)

    # Keep the existing aggregation/normalization for the low-frequency export sources.
    def _build_low_freq() -> tuple[bytes, str]:
        data = EXPORT_SOURCES[data_type](qs, start_date, end_date)
        if format == "json":
            return _json_bytes(_listing(data)), "application/json"
        return _to_csv(data).encode("utf-8"), "text/csv; charset=utf-8"

    content, media_type = await anyio.to_thread.run_sync(_build_low_freq)
    return Response(content=content, media_type=media_type, headers=headers)
