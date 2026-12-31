"""Connection status and background sync job endpoints."""

import asyncio
import logging
import os
import uuid
from contextlib import suppress
from typing import Any

import anyio
from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel

from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.demo import DEMO_USER_ID
from mi_fitness_mcp.reporting import local_today_str, timezone_name
from mi_fitness_mcp.services.sync_service import (
    ProgressCallback,
    SyncInProgressError,
    validate_gap_request,
)
from mi_fitness_mcp.storage import validate_date

from . import _context as contexts

logger = logging.getLogger(__name__)
MAX_SYNC_TASKS = 100

router = APIRouter()


@router.get("/api/status")
async def get_status(request: Request, deep: bool = False) -> dict:
    """默认只读本地连接状态；显式 deep=true 探测云端，签发的 Key 还须具有 sync 权限。"""
    if deep:
        contexts.require_key_scopes(request, "sync")
    state = request.app.state
    calendar = {"timezone": timezone_name(), "today": local_today_str()}
    if state.demo:
        return {**calendar, "mode": "demo", "connected": False, "user_id": DEMO_USER_ID,
                "message": "演示模式：合成数据，未连接小米云", "sync_in_progress": False}
    header = request.headers.get("x-api-key")
    if state.default_context is None and (
        not header or contexts._secret_equals(header, os.environ.get("MI_FITNESS_API_KEY"))
    ):
        return {
            **calendar, "mode": "not_configured",
            "connected": False,
            "message": "Server not configured.",
            "sync_in_progress": False,
        }
    ctx = await contexts._resolve_context_async(request)
    config = state.config
    adapter = ctx.adapter
    if adapter is None:
        return {
            **calendar, "mode": "not_configured",
            "connected": False,
            "message": "Server not configured.",
            "sync_in_progress": False,
        }
    key_row = getattr(request.state, "_api_key_row", None)
    narrow_key = False
    can_sync = True
    if key_row is not None:
        scopes = contexts.parse_key_scopes(key_row.get("scopes"))
        if not scopes:
            raise HTTPException(status_code=403, detail="API key lacks required scope")
        narrow_key = "read" not in scopes and "sync" not in scopes
        can_sync = "sync" in scopes
    with state.context_lock:
        syncing = bool(
            ctx.sync_running or ctx.user_id in contexts._active_sync_users(state)
            or (ctx.sync_service and ctx.sync_service.sync_in_progress)
        )
    if syncing or not deep:
        connected = adapter.is_connected()
    else:
        try:
            connected = await asyncio.wait_for(
                adapter.health_check(), timeout=config.health_check_timeout_seconds
            )
        except Exception:
            connected = False
    if narrow_key:
        return {
            **calendar, "mode": "mi_fitness_cloud",
            "connected": connected,
            "sync_in_progress": syncing,
            "can_sync": can_sync,
        }
    payload = {
        **calendar, "mode": "mi_fitness_cloud",
        "region": ctx.region,
        "user_id": ctx.user_id,
        "connected": connected,
        "available_data_types": adapter.get_available_data_types() if connected else [],
        "error": None if connected else adapter.last_error,
        "sync_in_progress": syncing,
        "can_sync": can_sync,
    }
    persist_err = getattr(adapter, "last_token_persist_error", None)
    if persist_err:
        payload["last_token_persist_error"] = persist_err
    return payload


class SyncRequest(BaseModel):
    data_types: list[str] | None = None
    start_date: str | None = None
    end_date: str | None = None
    force_full_sync: bool = False
    background: bool = False
    gaps_only: bool = False


async def _run_sync(
    ctx: contexts.UserContext, config, arguments: dict, on_progress: ProgressCallback | None = None
) -> dict:
    if ctx.sync_service is None or ctx.adapter is None:
        raise HTTPException(status_code=503, detail="Sync service not initialized")
    if not ctx.adapter.is_connected() and not await ctx.adapter.connect():
        raise HTTPException(
            status_code=502, detail=ctx.adapter.last_error or "Cannot connect to Mi Fitness cloud"
        )
    try:
        return await ctx.sync_service.sync_many(
            arguments.get("data_types"),
            arguments.get("start_date"),
            arguments.get("end_date"),
            arguments.get("force_full_sync", False),
            timeout_seconds=config.sync_type_timeout_seconds,
            sync_id=arguments["sync_id"],
            on_progress=on_progress,
            gaps_only=arguments.get("gaps_only", False),
        )
    except SyncInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _finish_context_sync(state: Any, ctx: contexts.UserContext) -> None:
    with state.context_lock:
        ctx.sync_running = False
        contexts._active_sync_users(state).discard(ctx.user_id)
        close = ctx.close_on_idle
        ctx.close_on_idle = False
    if close and ctx.adapter is not None:
        with anyio.CancelScope(shield=True), suppress(Exception):
            await ctx.adapter.close()


async def _background_sync(app: FastAPI, sync_id: str, ctx: contexts.UserContext, arguments: dict) -> None:
    entry: dict[str, Any] | None = None
    try:
        entry = app.state.sync_tasks[sync_id]
        entry["status"] = "running"
        progress = entry["progress"] = {}

        def on_progress(chunk: dict) -> None:
            data_type = chunk["data_type"]
            completed = progress.get(data_type, {}).get("completed_chunks", 0)
            progress[data_type] = {
                **chunk, "completed_chunks": completed + (chunk["status"] == "ok"),
            }

        entry.update(await _run_sync(ctx, app.state.config, {**arguments, "sync_id": sync_id}, on_progress))
    except HTTPException as exc:
        if entry is not None:
            entry.update({"status": "error", "error": exc.detail})
    except asyncio.CancelledError:
        if entry is not None:
            entry["status"] = "cancelled"
        raise
    except Exception as exc:
        logger.error("Background API sync failed (%s)", type(exc).__name__)
        if entry is not None:
            safe_msg = str(exc) if isinstance(exc, ValueError) else "同步失败，请稍后重试或检查连接状态"
            entry.update({"status": "error", "error": safe_msg})
    finally:
        if entry is not None:
            entry.pop("task", None)
        await _finish_context_sync(app.state, ctx)


@router.post("/api/sync")
async def post_sync(req: SyncRequest, request: Request) -> dict:
    """触发一次同步。不传日期则按增量游标/最近30天回溯；长任务建议 background=true。"""
    contexts.require_key_scopes(request, "sync")
    for value, name in ((req.start_date, "start_date"), (req.end_date, "end_date")):
        if value is not None:
            validate_date(value, name)
    if req.start_date is not None and req.end_date is not None and req.start_date > req.end_date:
        raise ValueError("start_date must not be after end_date")
    if req.gaps_only:
        validate_gap_request(req.data_types, req.start_date, req.end_date, req.force_full_sync)
    if req.data_types is not None and not req.data_types:
        raise ValueError("data_types must not be empty")
    unknown = sorted(set(req.data_types or ()) - set(DATA_TYPES))
    if unknown:
        raise ValueError(f"Unsupported data types: {', '.join(unknown)}")
    state = request.app.state
    ctx = await anyio.to_thread.run_sync(contexts._resolve_context, request)
    with state.context_lock:
        if ctx.retired:
            raise HTTPException(status_code=401, detail="Sync context retired; retry with a current API key")
        if ctx.sync_service is None:
            raise HTTPException(status_code=503, detail="Sync service not initialized")
        active_users = contexts._active_sync_users(state)
        if ctx.sync_running or ctx.user_id in active_users:
            raise HTTPException(status_code=409, detail="Another synchronization is in progress")
        ctx.sync_running = True
        active_users.add(ctx.user_id)
    handed_off = False
    try:
        arguments = req.model_dump(exclude={"background"})
        sync_id = str(uuid.uuid4())
        await contexts._drain_retired_contexts(state)
        if req.background:
            tasks = state.sync_tasks
            for old in [i for i, e in tasks.items() if "task" not in e][: max(0, len(tasks) - MAX_SYNC_TASKS + 1)]:
                tasks.pop(old, None)
            tasks[sync_id] = {
                "sync_id": sync_id, "status": "queued", "owner": (ctx.user_id, ctx.region),
            }
            try:
                task = asyncio.create_task(_background_sync(request.app, sync_id, ctx, arguments))
            except BaseException:
                tasks.pop(sync_id, None)
                raise
            handed_off = True
            if not task.done():
                tasks[sync_id]["task"] = task
            return {"status": "accepted", "sync_id": sync_id}
        return await _run_sync(ctx, state.config, {**arguments, "sync_id": sync_id})
    finally:
        if not handed_off:
            await _finish_context_sync(state, ctx)


@router.get("/api/sync/{sync_id}")
async def get_sync_status(sync_id: str, request: Request) -> dict:
    contexts.require_key_scopes(request, "sync")
    entry = request.app.state.sync_tasks.get(sync_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Unknown sync_id")
    ctx = await contexts._resolve_context_async(request)
    if entry["owner"] != (ctx.user_id, ctx.region):
        raise HTTPException(status_code=404, detail="Unknown sync_id")
    return {key: value for key, value in entry.items() if key not in ("owner", "task")}
