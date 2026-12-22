"""Shared HTTP account, authentication and database lifecycle."""

import asyncio
import hmac
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anyio
from fastapi import FastAPI, Header, HTTPException, Request

from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.auth import load_default_account
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.security import (
    LOOPBACK_HOSTS,
    delete_api_key_secret,
    host_allowed,
    load_api_key_secret,
    store_api_key_secret,
)
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import (
    SyncService,
)
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.storage.migrations import (
    finish_secret_cleanup,
    mark_secret_cleanup,
    migrate_key_ids,
    pending_credential_migrations,
)

logger = logging.getLogger(__name__)
MAX_USER_CONTEXTS = 64
API_KEY_SECRET_TTL_SECONDS = 300.0
LAST_USED_TOUCH_INTERVAL_SECONDS = 60.0
_API_CACHE_MAX_BYTES = 16 * 1024 * 1024
_API_CACHE_MAX_ENTRY_BYTES = 512 * 1024
_DASHBOARD_SESSION_COOKIE = "mif_dash_session"
_DASHBOARD_MAX_SESSIONS = 16
_DASHBOARD_SESSION_TTL_SECONDS = 86400.0
_DASHBOARD_UNLOCK_WINDOW_SECONDS = 300.0
_DASHBOARD_UNLOCK_MAX_FAILS = 10
_LOCAL_DASHBOARD_TOKEN: str | None = None
_LOCAL_DASHBOARD_AUTO_COOKIE: bool = False


def enable_local_dashboard_session(token: str | None = None, *, auto_cookie: bool = True) -> str:
    """Enable an in-memory per-launch session for interactive loopback `dashboard` mode."""
    global _LOCAL_DASHBOARD_TOKEN, _LOCAL_DASHBOARD_AUTO_COOKIE
    value = (token or "").strip() or ("mif_ses_" + secrets.token_urlsafe(24))
    _LOCAL_DASHBOARD_TOKEN = value
    _LOCAL_DASHBOARD_AUTO_COOKIE = auto_cookie
    return value


def clear_local_dashboard_session() -> None:
    global _LOCAL_DASHBOARD_TOKEN, _LOCAL_DASHBOARD_AUTO_COOKIE
    _LOCAL_DASHBOARD_TOKEN = None
    _LOCAL_DASHBOARD_AUTO_COOKIE = False


def local_dashboard_token() -> str | None:
    return _LOCAL_DASHBOARD_TOKEN


def local_dashboard_auto_cookie() -> bool:
    return bool(_LOCAL_DASHBOARD_TOKEN and _LOCAL_DASHBOARD_AUTO_COOKIE)


def _dashboard_sessions(state: Any) -> dict[str, float]:
    sessions = getattr(state, "dashboard_sessions", None)
    if sessions is None:
        state.dashboard_sessions = sessions = {}
    return sessions


def _dashboard_unlock_attempts(state: Any) -> list[float]:
    attempts = getattr(state, "dashboard_unlock_attempts", None)
    if attempts is None:
        state.dashboard_unlock_attempts = attempts = []
    return attempts


def _has_valid_dashboard_session(request: Request) -> bool:
    """True only for direct loopback browsers holding an active HttpOnly dashboard cookie."""
    if not _LOCAL_DASHBOARD_TOKEN or not _direct_local(request):
        return False
    cookie = request.cookies.get(_DASHBOARD_SESSION_COOKIE)
    if not cookie:
        return False
    state = request.app.state
    lock = getattr(state, "context_lock", None)
    now = time.monotonic()
    matched = False
    if lock is not None:
        with lock:
            sessions = _dashboard_sessions(state)
            for sid, exp in list(sessions.items()):
                if exp <= now:
                    sessions.pop(sid, None)
                elif hmac.compare_digest(cookie.encode(), sid.encode()):
                    matched = True
    else:
        sessions = _dashboard_sessions(state)
        for sid, exp in list(sessions.items()):
            if exp <= now:
                sessions.pop(sid, None)
            elif hmac.compare_digest(cookie.encode(), sid.encode()):
                matched = True
    return matched


def _issue_dashboard_session(state: Any) -> str:
    now = time.monotonic()
    sid = secrets.token_urlsafe(32)
    lock = getattr(state, "context_lock", None)

    def _store() -> None:
        sessions = _dashboard_sessions(state)
        for old_sid, exp in list(sessions.items()):
            if exp <= now:
                sessions.pop(old_sid, None)
        while len(sessions) >= _DASHBOARD_MAX_SESSIONS:
            oldest = min(sessions, key=sessions.get)
            sessions.pop(oldest, None)
        sessions[sid] = now + _DASHBOARD_SESSION_TTL_SECONDS

    if lock is not None:
        with lock:
            _store()
    else:
        _store()
    return sid


def _revoke_dashboard_session(request: Request) -> None:
    cookie = request.cookies.get(_DASHBOARD_SESSION_COOKIE)
    if not cookie:
        return
    state = request.app.state
    lock = getattr(state, "context_lock", None)

    def _remove() -> None:
        sessions = _dashboard_sessions(state)
        for sid in list(sessions):
            if hmac.compare_digest(cookie.encode(), sid.encode()):
                sessions.pop(sid, None)

    if lock is not None:
        with lock:
            _remove()
    else:
        _remove()


def _verify_dashboard_unlock_token(request: Request, candidate: str) -> None:
    expected = _LOCAL_DASHBOARD_TOKEN
    if not expected or not _direct_local(request):
        raise HTTPException(status_code=403, detail="当前服务未启用本机仪表盘解锁会话")
    state = request.app.state
    now = time.monotonic()
    attempts = _dashboard_unlock_attempts(state)
    attempts[:] = [ts for ts in attempts if now - ts < _DASHBOARD_UNLOCK_WINDOW_SECONDS]
    if len(attempts) >= _DASHBOARD_UNLOCK_MAX_FAILS:
        retry_after = max(1, int(attempts[0] + _DASHBOARD_UNLOCK_WINDOW_SECONDS - now) + 1)
        raise HTTPException(
            status_code=429,
            detail="解锁失败次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    if not _secret_equals(candidate, expected):
        attempts.append(now)
        raise HTTPException(status_code=401, detail="会话口令无效，请核对终端输出的口令")
    attempts.clear()


def _api_entry_weight(payload: Any) -> int:
    size = len(payload) if isinstance(payload, (bytes, bytearray)) else len(str(payload).encode("utf-8"))
    if size > _API_CACHE_MAX_ENTRY_BYTES:
        return _API_CACHE_MAX_BYTES + 1
    return max(1, size)


def _context_cache_key(user_id: str, pass_token: str, region: str) -> tuple[str, str, str]:
    return (user_id, pass_token, region)


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept.lower()


@dataclass
class UserContext:
    """一套小米凭据对应的运行时上下文（适配器/服务/同步状态），按凭据缓存。"""

    user_id: str
    region: str
    adapter: MiFitnessCloudAdapter | None = None
    sync_service: SyncService | None = None
    query_service: AnalyticsService | None = None
    sync_running: bool = False
    close_on_idle: bool = False
    retired: bool = False


def _active_sync_users(state: Any) -> set[str]:
    """Access under context_lock; direct callers may not run the ASGI lifespan."""
    users = getattr(state, "active_sync_users", None)
    if users is None:
        state.active_sync_users = users = set()
    return users


def _evict_excess_contexts_locked(state: Any) -> list[UserContext]:
    """Keep cached UserContexts bounded; never evict contexts with active syncs."""
    contexts = state.contexts
    evicted: list[UserContext] = []
    if len(contexts) <= MAX_USER_CONTEXTS:
        return evicted
    default_ctx = getattr(state, "default_context", None)
    for key in list(contexts):
        if len(contexts) <= MAX_USER_CONTEXTS:
            break
        candidate = contexts[key]
        if candidate.sync_running or candidate is default_ctx:
            continue
        candidate.retired = True
        evicted.append(contexts.pop(key))
    if evicted:
        retired = getattr(state, "retired_contexts", None)
        if retired is not None:
            retired.extend(evicted)
    if len(contexts) > MAX_USER_CONTEXTS:
        logger.warning(
            "user contexts over cap (%d > %d) with all remaining contexts syncing; growth is temporary",
            len(contexts), MAX_USER_CONTEXTS,
        )
    return evicted


async def _close_contexts(state: Any, contexts: list[UserContext]) -> None:
    for ctx in contexts:
        if ctx.adapter is None:
            continue
        with state.context_lock:
            if ctx.sync_running:
                ctx.close_on_idle = True
                continue
        with anyio.CancelScope(shield=True), suppress(Exception):
            await ctx.adapter.close()


async def _drain_retired_contexts(state: Any) -> None:
    retired = getattr(state, "retired_contexts", None)
    if not retired:
        return
    with state.context_lock:
        to_close = list(retired)
        retired.clear()
    await _close_contexts(state, to_close)


def _build_context(db: Database, config, user_id: str, pass_token: str, region: str) -> UserContext:
    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=region)
    adapter.http_timeout = config.http_timeout_seconds
    adapter.request_retries = config.request_retries
    adapter.max_pages = config.max_pages
    return UserContext(
        user_id=user_id,
        region=region,
        adapter=adapter,
        sync_service=SyncService(adapter, db, config.default_lookback_days, config.sync_chunk_days),
        query_service=AnalyticsService(db, user_id),
    )


def _migrate_key_secrets(db: Database) -> None:
    """历史版本把 passToken 明文存在 api_keys 表：移入系统 keyring 并清空列，已吊销的一并清理。"""
    with db._write_connection() as conn:
        migrate_key_ids(conn)
        for row in conn.execute("SELECT key, pass_token, revoked FROM api_keys WHERE pass_token != ''").fetchall():
            if row["revoked"] or store_api_key_secret(row["key"], row["pass_token"]):
                mark_secret_cleanup(conn)
                conn.execute("UPDATE api_keys SET pass_token = '' WHERE key = ?", (row["key"],))
        pending = pending_credential_migrations(conn)
        if pending:
            logger.warning("仍有 %d 条旧凭据待迁移，原记录已保留。请修复凭据库并重启，再运行 doctor --offline。", pending)
        revoked = [r["key"] for r in conn.execute("SELECT key FROM api_keys WHERE revoked = 1")]
        conn.commit()
        finish_secret_cleanup(conn)
    for key in revoked:
        delete_api_key_secret(key)


@asynccontextmanager
async def lifespan(app: FastAPI):
    demo = os.environ.get("MI_FITNESS_DEMO") == "1"
    if demo:
        config = Config()
        user_id = pass_token = None
    else:
        config, user_id, pass_token = await anyio.to_thread.run_sync(load_default_account)
    with reporting_time(config.timezone):
        db = demo_database() if demo else Database(config.database_path)
    try:
        _migrate_key_secrets(db)
    except RuntimeError as exc:
        if "WAL" in str(exc):
            logger.warning("%s（已延迟至后续启动重试）", exc)
        else:
            db.close()
            raise
    except BaseException:
        db.close()
        raise

    default_context = None
    default_credentials = None
    if demo:
        default_context = UserContext(DEMO_USER_ID, "cn", query_service=AnalyticsService(db, DEMO_USER_ID))
    elif user_id and pass_token:
        default_context = _build_context(db, config, user_id, pass_token, config.region)
        default_credentials = _context_cache_key(user_id, pass_token, config.region)

    app.state.config = config
    app.state.db = db
    with db._get_connection() as conn:
        app.state.schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
    app.state.demo = demo
    app.state.default_context = default_context
    app.state.default_credentials = default_credentials
    app.state.contexts = OrderedDict()
    app.state.retired_contexts = []
    app.state.context_lock = threading.Lock()
    app.state.default_setup_lock = asyncio.Lock()
    app.state.active_sync_users = set()
    app.state.sync_tasks = {}
    app.state.qr_sessions = {}
    app.state.login_attempts = {}
    app.state.login_verifications = {}
    app.state.dashboard_sessions = {}
    app.state.dashboard_unlock_attempts = []
    app.state.secret_cache = TTLCache("api_secrets", max_entries=128)
    app.state.response_cache = TTLCache(
        "api_json",
        copy_on_read=False,
        budget=(_API_CACHE_MAX_BYTES, _api_entry_weight),
    )
    app.state.key_last_touched = {}
    try:
        yield
    finally:
        try:
            tasks = [e.get("task") for e in app.state.sync_tasks.values() if e.get("task")]
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            with app.state.context_lock:
                raw_contexts = [
                    *app.state.contexts.values(),
                    *app.state.retired_contexts,
                    app.state.default_context,
                ]
                app.state.contexts.clear()
                app.state.retired_contexts.clear()
            seen_ids: set[int] = set()
            for ctx in filter(None, raw_contexts):
                if id(ctx) in seen_ids:
                    continue
                seen_ids.add(id(ctx))
                if ctx.adapter:
                    with suppress(Exception):
                        await ctx.adapter.close()
            app.state.login_verifications.clear()
            app.state.dashboard_sessions.clear()
            for session in app.state.qr_sessions.values():
                if client := session.get("client"):
                    with suppress(Exception):
                        await client.aclose()
        finally:
            if hasattr(db, "close"):
                await asyncio.to_thread(db.close)


def _secret_equals(provided: str | None, expected: str | None) -> bool:
    p = provided.strip() if isinstance(provided, str) else ""
    e = expected.strip() if isinstance(expected, str) else ""
    return bool(p and e) and hmac.compare_digest(p.encode(), e.encode())


def _direct_local(request: Request) -> bool:
    return (
        request.client is not None
        and request.client.host in ("127.0.0.1", "::1")
        and host_allowed(request.headers.get("host", ""), LOOPBACK_HOSTS)
        and not any(
            name.startswith("x-forwarded-") or name in {
                "forwarded", "x-real-ip", "via", "cf-connecting-ip", "true-client-ip",
            }
            for name in request.headers
        )
    )


async def _gate(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """入口闸门：环境静态 Key 设置时强制带头；发了 Key 则校验有效性并缓存到 request.state。"""
    # 浏览器打开仪表盘壳页面、本机会话引导端点与容器 liveness 探针本身不含健康数据
    if (
        (
            request.method == "GET"
            and (
                request.url.path in ("/dashboard", "/healthz", "/auth/session", "/api/auth/session")
                or (request.url.path == "/" and _wants_html(request))
            )
        )
        or (
            request.method == "POST"
            and request.url.path in ("/api/auth/session/unlock", "/api/auth/session/logout")
        )
    ):
        return
    env_key = os.environ.get("MI_FITNESS_API_KEY")
    if not (env_key or "").strip():
        env_key = None
    if x_api_key is None:
        if env_key:
            raise HTTPException(status_code=401, detail="Missing X-API-Key header")
        if _has_valid_dashboard_session(request):
            return
        default_trust = "1" if getattr(request.app.state, "demo", False) else "0"
        if os.getenv("MI_FITNESS_TRUST_LOOPBACK", default_trust) == "1" and _direct_local(request):
            return
        if _LOCAL_DASHBOARD_TOKEN and _direct_local(request):
            raise HTTPException(
                status_code=401,
                detail="请点击终端输出的「一键打开」链接，或在「接入」页输入本次启动的会话口令解锁本机仪表盘",
            )
        raise HTTPException(403, "请配置 MI_FITNESS_API_KEY 或提供已签发的 X-API-Key")
    if _secret_equals(x_api_key, env_key):
        return
    row = await anyio.to_thread.run_sync(request.app.state.db.api_key_row, x_api_key)
    if row is None or row["revoked"]:
        if env_key is None and _has_valid_dashboard_session(request):
            # Browser holds a valid HttpOnly local dashboard session; ignore stale localStorage key.
            request.state._ignore_stale_api_key = True
            return
        raise HTTPException(status_code=401, detail="Invalid API key")
    request.state._api_key_row = dict(row)


def _resolve_context(request: Request) -> UserContext:
    """根据 X-API-Key 解析出对应用户上下文；静态 Key/无头 → 默认凭据。"""
    state = request.app.state
    header = None if getattr(request.state, "_ignore_stale_api_key", False) else request.headers.get("x-api-key")
    ctx = state.default_context
    if header and not _secret_equals(header, os.environ.get("MI_FITNESS_API_KEY")):
        row = getattr(request.state, "_api_key_row", None)
        if row is None:
            db_row = state.db.api_key_row(header)
            row = dict(db_row) if db_row is not None else None
        if row is None or row["revoked"]:
            raise HTTPException(status_code=401, detail="Invalid API key")
        identifier = row["key"]
        # passToken 优先读内存短 TTL 缓存 → 系统 keyring → DB 降级列
        secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
        if secret_cache is not None:
            pass_token = secret_cache.get_or_set(
                identifier,
                lambda: load_api_key_secret(identifier) or row["pass_token"],
                API_KEY_SECRET_TTL_SECONDS,
            )
        else:
            pass_token = load_api_key_secret(identifier) or row["pass_token"]
        if not pass_token:
            raise HTTPException(status_code=401, detail="API key credentials unavailable")
        cache_key = _context_cache_key(row["user_id"], pass_token, row["region"])
        with state.context_lock:
            ctx = state.contexts.get(cache_key)
        if ctx is None:
            # Serialize a cache miss's publication against revocation, without
            # reading credentials or SQLite under the context-map lock.
            with state.db._write_lock:
                current = state.db.api_key_row(header)
                if current is None or current["revoked"]:
                    if secret_cache is not None:
                        secret_cache.delete(identifier)
                    raise HTTPException(status_code=401, detail="Invalid API key")
                with state.context_lock:
                    ctx = state.contexts.get(cache_key)
                    if ctx is None:
                        default_ctx = getattr(state, "default_context", None)
                        if default_ctx is not None and getattr(state, "default_credentials", None) == cache_key:
                            ctx = default_ctx
                        else:
                            ctx = _build_context(state.db, state.config, row["user_id"], pass_token, row["region"])
                        state.contexts[cache_key] = ctx
                        _evict_excess_contexts_locked(state)
        with state.context_lock:
            if isinstance(state.contexts, OrderedDict) and state.contexts.get(cache_key) is ctx:
                state.contexts.move_to_end(cache_key)
            now_mono = time.monotonic()
            touched = state.key_last_touched
            should_touch = now_mono - touched.get(identifier, 0.0) >= LAST_USED_TOUCH_INTERVAL_SECONDS
            if should_touch:
                touched[identifier] = now_mono
        if should_touch:
            with state.db._write_connection() as conn:
                conn.execute(
                    "UPDATE api_keys SET last_used_at = ? WHERE key = ?",
                    (datetime.now(UTC).isoformat(), identifier),
                )
    if ctx is None or ctx.query_service is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    return ctx


def _trusted_tls_proxy(request: Request) -> bool:
    if os.getenv("MI_FITNESS_ADMIN_VIA_PROXY") != "1" or request.client is None:
        return False
    # Match the socket peer, never a forwarded client IP. Require a single rewritten scheme.
    peers = os.getenv("MI_FITNESS_ADMIN_PROXY_IPS", "127.0.0.1,::1").split(",")
    return (request.client.host in {ip.strip() for ip in peers if ip.strip()}
            and [v.lower() for v in request.headers.getlist("x-forwarded-proto")] == ["https"])


def _require_admin(request: Request) -> None:
    env_key = os.environ.get("MI_FITNESS_ADMIN_KEY")
    if not (env_key or "").strip():
        if _has_valid_dashboard_session(request):
            return
        if _LOCAL_DASHBOARD_TOKEN and _direct_local(request):
            raise HTTPException(
                status_code=401,
                detail="请先在「接入」页输入本次启动的会话口令解锁本机仪表盘",
            )
        raise HTTPException(status_code=403, detail="管理端点已关闭，请配置 MI_FITNESS_ADMIN_KEY 后重启")
    via_http_proxy = request.scope["scheme"] != "https" and not _direct_local(request)
    if via_http_proxy and not _trusted_tls_proxy(request):
        raise HTTPException(status_code=403, detail="管理操作需要本机直连或受信任的 TLS 反代")
    if not _secret_equals(request.headers.get("x-admin-key"), env_key):
        raise HTTPException(status_code=403 if via_http_proxy else 401, detail="Invalid X-Admin-Key")


def _qs(request: Request) -> AnalyticsService:
    return _resolve_context(request).query_service


async def _resolve_context_async(request: Request) -> UserContext:
    if request.headers.get("x-api-key"):
        ctx = await anyio.to_thread.run_sync(_resolve_context, request)
    else:
        ctx = _resolve_context(request)
    await _drain_retired_contexts(request.app.state)
    return ctx
