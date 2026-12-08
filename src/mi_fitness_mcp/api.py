"""HTTP API for Mi Fitness data (FastAPI).

把同步/查询/分析能力以 REST 形式暴露，供其他程序直接调用。启动：mi-fitness-mcp api

鉴权模型：
- 默认凭据：来自本地配置（config.json + keyring），不带头直接访问即可用（仅建议本机）。
- 静态 Key：设置环境变量 MI_FITNESS_API_KEY 后，所有请求必须带 X-API-Key。
- 发放 Key：管理员调 POST /api/auth/keys，用 userId+passToken 换取 mif_sk_* Key；
  调用方之后只带 Key，不接触小米凭据。Key 记录在主库 api_keys 表，passToken 存系统 keyring。
- 管理端点（发放/列表/吊销/扫码登录）需要 X-Admin-Key 匹配 MI_FITNESS_ADMIN_KEY；
  未设置该变量时仅允许 127.0.0.1 本机调用。

扫码登录（逆向自 account.xiaomi.com 通用 QR 流程，参考 python-miio cloud_qr.py）：
POST /api/auth/qr/start 生成二维码 → 扫码确认 → GET /api/auth/qr/poll 轮询到 confirmed 并自动发放 Key。
"""

import asyncio
import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Generator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from operator import itemgetter
from pathlib import Path
from typing import Annotated, Any

import anyio
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from mi_fitness_mcp import __version__
from mi_fitness_mcp.adapters.mi_fitness_cloud import XIAOMI_USER_AGENT, MiFitnessCloudAdapter
from mi_fitness_mcp.auth import load_mi_fitness_token, save_mi_fitness_token
from mi_fitness_mcp.cache import TTLCache, local_today_str, make_cache_key, ttl_for_date_range
from mi_fitness_mcp.config import Config, config_lock, load_config, save_config
from mi_fitness_mcp.constants import MAX_SQLITE_LIMIT
from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
from mi_fitness_mcp.models import DATA_TYPES
from mi_fitness_mcp.security import (
    LOOPBACK_HOSTS,
    build_async_http_client,
    cors_origins_from_env,
    default_allowed_hosts,
    delete_api_key_secret,
    host_allowed,
    load_api_key_secret,
    store_api_key_secret,
    xiaomi_https_url,
)
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.export import EXPORT_SOURCES, SAMPLE_BATCH, _to_csv
from mi_fitness_mcp.services.query_service import (
    AGGREGATIONS,
    GRANULARITIES,
    RAW_SAMPLE_COLUMNS,
    SERIES_METRICS,
)
from mi_fitness_mcp.services.sync_service import (
    ProgressCallback,
    SyncService,
    _finish_worker_on_cancel,
)
from mi_fitness_mcp.storage import Database, validate_date

logger = logging.getLogger(__name__)
STRESS_LEVELS = ["low", "medium", "high"]
LOGIN_URL_ENDPOINT = "https://account.xiaomi.com/longPolling/loginUrl"
LOGIN_PREFIX = "&&&START&&&"
QR_MAX_SESSIONS = 20
QR_FAILURE_PAUSE = 2.0
MAX_SYNC_TASKS = 100
MAX_USER_CONTEXTS = 64
API_KEY_SECRET_TTL_SECONDS = 300.0
LAST_USED_TOUCH_INTERVAL_SECONDS = 60.0
PACKAGE_DIR = Path(__file__).resolve().parent
WEB_ASSETS_DIR = PACKAGE_DIR / "web_assets"
DASHBOARD_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
_DASHBOARD_CSP_BYTES = DASHBOARD_CSP.encode("ascii")
_BASE_SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
)


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept.lower()


@cache
def _dashboard_html_bytes() -> bytes:
    template = WEB_ASSETS_DIR / "templates" / "index.html"
    if template.is_file():
        return template.read_bytes()
    return b"<h1>Mi Fitness Dashboard</h1>"


def _dashboard_html() -> HTMLResponse:
    return HTMLResponse(content=_dashboard_html_bytes())

# ---------------------------------------------------------------- 用户上下文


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
    for key in list(contexts):
        if len(contexts) <= MAX_USER_CONTEXTS:
            break
        candidate = contexts[key]
        if candidate.sync_running:
            continue
        candidate.retired = True
        evicted.append(contexts.pop(key))
    if evicted:
        retired = getattr(state, "retired_contexts", None)
        if retired is not None:
            retired.extend(evicted)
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
    with db._write_lock, db._get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute("SELECT key, pass_token FROM api_keys WHERE pass_token != ''"):
            if store_api_key_secret(row["key"], row["pass_token"]):
                conn.execute("UPDATE api_keys SET pass_token = '' WHERE key = ?", (row["key"],))
        revoked = [r["key"] for r in conn.execute("SELECT key FROM api_keys WHERE revoked = 1")]
        conn.commit()
    for key in revoked:
        delete_api_key_secret(key)


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = load_config()
    demo = os.environ.get("MI_FITNESS_DEMO") == "1"
    db = demo_database() if demo else Database(config.database_path)
    _migrate_key_secrets(db)

    default_context = None
    if demo:
        default_context = UserContext(DEMO_USER_ID, "cn", query_service=AnalyticsService(db, DEMO_USER_ID))
    elif config.mode == "mi_fitness_cloud":
        user_id, pass_token = load_mi_fitness_token()
        if user_id and pass_token:
            default_context = _build_context(db, config, user_id, pass_token, config.region)

    app.state.config = config
    app.state.db = db
    app.state.demo = demo
    app.state.default_context = default_context
    app.state.contexts = OrderedDict()
    app.state.retired_contexts = []
    app.state.context_lock = threading.Lock()
    app.state.default_setup_lock = asyncio.Lock()
    app.state.active_sync_users = set()
    app.state.sync_tasks = {}
    app.state.qr_sessions = {}
    app.state.qr_failures = 0.0
    app.state.secret_cache = TTLCache("api_secrets", max_entries=128)
    app.state.response_cache = TTLCache("api_json", copy_on_read=False)
    app.state.key_last_touched = {}
    app.state.qr_http_client = None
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
                contexts = [
                    *app.state.contexts.values(),
                    *app.state.retired_contexts,
                    app.state.default_context,
                ]
                app.state.contexts.clear()
                app.state.retired_contexts.clear()
            for ctx in filter(None, contexts):
                if ctx.adapter:
                    with suppress(Exception):
                        await ctx.adapter.close()
            if app.state.qr_http_client is not None:
                with suppress(Exception):
                    await app.state.qr_http_client.aclose()
                app.state.qr_http_client = None
        finally:
            if hasattr(db, "close"):
                await asyncio.to_thread(db.close)


def _get_qr_http_client(state: Any) -> httpx.AsyncClient:
    client = getattr(state, "qr_http_client", None)
    if client is None:
        client = build_async_http_client(
            follow_redirects=False,
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0),
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=10, keepalive_expiry=60.0),
            headers={"User-Agent": XIAOMI_USER_AGENT},
        )
        state.qr_http_client = client
    return client


def _secret_equals(provided: str | None, expected: str | None) -> bool:
    return bool(provided and expected) and hmac.compare_digest(provided.encode(), expected.encode())


async def _gate(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """入口闸门：环境静态 Key 设置时强制带头；发了 Key 则校验有效性并缓存到 request.state。"""
    # 浏览器打开仪表盘壳页面与容器 liveness 探针本身不含健康数据，放行以便在 UI 内输入 API Key 或供 Docker HEALTHCHECK 使用
    if request.method == "GET" and (
        request.url.path in ("/dashboard", "/healthz")
        or (request.url.path == "/" and _wants_html(request))
    ):
        return
    env_key = os.environ.get("MI_FITNESS_API_KEY")
    if x_api_key is None:
        if env_key:
            raise HTTPException(status_code=401, detail="Missing X-API-Key header")
        return
    if _secret_equals(x_api_key, env_key):
        return
    row = await anyio.to_thread.run_sync(request.app.state.db.api_key_row, x_api_key)
    if row is None or row["revoked"]:
        raise HTTPException(status_code=401, detail="Invalid API key")
    request.state._api_key_row = dict(row)


app = FastAPI(
    title="Mi Fitness API",
    version=__version__,
    description="小米运动健康数据 REST API（多 Key 鉴权 + 扫码登录 + 本地 SQLite 缓存 + 健康分析）",
    lifespan=lifespan,
    dependencies=[Depends(_gate)],
)
app.add_middleware(
    CORSMiddleware,
    allow_methods=["*"],
    allow_headers=["*"],
    **cors_origins_from_env(default_regex=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$"),
)


class LocalSecurityMiddleware:
    """Single-pass Host allowlist (DNS rebinding guard) + strict CSP & security headers."""

    def __init__(self, app, allowed_hosts: set[str] | None = None):
        self.app = app
        self.allowed_hosts = allowed_hosts if allowed_hosts is not None else default_allowed_hosts()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        hosts = [v.decode("latin-1") for k, v in scope.get("headers", ()) if k == b"host"]
        if len(hosts) != 1:
            await JSONResponse({"detail": "Host not allowed"}, status_code=403)(scope, receive, send)
            return
        host = hosts[0]
        path = scope.get("path", "")
        method = scope.get("method", "")
        is_loopback_healthz = (
            method == "GET" and path == "/healthz" and host_allowed(host, LOOPBACK_HOSTS)
        )
        if not is_loopback_healthz and not host_allowed(host, self.allowed_hosts):
            await JSONResponse({"detail": "Host not allowed"}, status_code=403)(
                scope, receive, send
            )
            return

        is_docs = path.startswith(("/docs", "/redoc", "/openapi.json"))
        no_store = path in ("/", "/dashboard") or path.startswith("/api/")
        immutable_vendor = not no_store and path.startswith("/static/vendor/")

        async def send_with_headers(message):
            if message["type"] != "http.response.start":
                await send(message)
                return
            headers = list(message.get("headers", ()))
            present = {k.lower() for k, _ in headers}
            for name, value in _BASE_SECURITY_HEADERS:
                if name not in present:
                    headers.append((name, value))
                    present.add(name)
            if not is_docs and b"content-security-policy" not in present:
                headers.append((b"content-security-policy", _DASHBOARD_CSP_BYTES))
            if no_store:
                if b"cache-control" in present:
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                headers.append((b"cache-control", b"no-store"))
            elif immutable_vendor and b"cache-control" not in present:
                headers.append((b"cache-control", b"public, max-age=86400"))
            await send({**message, "headers": headers})

        await self.app(scope, receive, send_with_headers)


HostAllowlistMiddleware = LocalSecurityMiddleware

app.add_middleware(LocalSecurityMiddleware)

_STATIC_DIR = WEB_ASSETS_DIR / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.exception_handler(ValueError)
async def _value_error(_: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=400)


def _resolve_context(request: Request) -> UserContext:
    """根据 X-API-Key 解析出对应用户上下文；静态 Key/无头 → 默认凭据。"""
    state = request.app.state
    header = request.headers.get("x-api-key")
    ctx = state.default_context
    if header and not _secret_equals(header, os.environ.get("MI_FITNESS_API_KEY")):
        row = getattr(request.state, "_api_key_row", None)
        if row is None:
            db_row = state.db.api_key_row(header)
            row = dict(db_row) if db_row is not None else None
        if row is None or row["revoked"]:
            raise HTTPException(status_code=401, detail="Invalid API key")
        # passToken 优先读内存短 TTL 缓存 → 系统 keyring → DB 降级列
        secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
        hit, cached_secret = (
            secret_cache.get(header) if secret_cache is not None else (False, None)
        )
        if hit:
            pass_token = cached_secret
        else:
            pass_token = load_api_key_secret(header) or row["pass_token"]
            if pass_token and secret_cache is not None:
                secret_cache.set(header, pass_token, API_KEY_SECRET_TTL_SECONDS)
        if not pass_token:
            raise HTTPException(status_code=401, detail="API key credentials unavailable")
        cache_key = (row["user_id"], pass_token, row["region"])
        with state.context_lock:
            ctx = state.contexts.get(cache_key)
        if ctx is None:
            # Serialize a cache miss's publication against revocation, without
            # reading credentials or SQLite under the context-map lock.
            with state.db._write_lock:
                current = state.db.api_key_row(header)
                if current is None or current["revoked"]:
                    if secret_cache is not None:
                        secret_cache.delete(header)
                    raise HTTPException(status_code=401, detail="Invalid API key")
                with state.context_lock:
                    ctx = state.contexts.get(cache_key)
                    if ctx is None:
                        ctx = _build_context(state.db, state.config, *cache_key)
                        state.contexts[cache_key] = ctx
                        _evict_excess_contexts_locked(state)
        with state.context_lock:
            if isinstance(state.contexts, OrderedDict) and state.contexts.get(cache_key) is ctx:
                state.contexts.move_to_end(cache_key)
            now_mono = time.monotonic()
            touched = state.key_last_touched
            should_touch = now_mono - touched.get(header, 0.0) >= LAST_USED_TOUCH_INTERVAL_SECONDS
            if should_touch:
                touched[header] = now_mono
        if should_touch:
            with state.db._write_lock, state.db._get_connection() as conn:
                conn.execute(
                    "UPDATE api_keys SET last_used_at = ? WHERE key = ?",
                    (datetime.now(UTC).isoformat(), header),
                )
                conn.commit()
    if ctx is None or ctx.query_service is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    return ctx


def _require_admin(request: Request) -> None:
    env_key = os.environ.get("MI_FITNESS_ADMIN_KEY")
    if env_key:
        if not _secret_equals(request.headers.get("x-admin-key"), env_key):
            raise HTTPException(status_code=401, detail="Invalid X-Admin-Key")
        return
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(
            status_code=403, detail="非本机调用管理端点需要先设置环境变量 MI_FITNESS_ADMIN_KEY"
        )


def _qs(request: Request) -> AnalyticsService:
    return _resolve_context(request).query_service


async def _resolve_context_async(request: Request) -> UserContext:
    if request.headers.get("x-api-key"):
        ctx = await anyio.to_thread.run_sync(_resolve_context, request)
    else:
        ctx = _resolve_context(request)
    await _drain_retired_contexts(request.app.state)
    return ctx


def _response_cache(request: Request) -> TTLCache:
    cache_obj: TTLCache | None = getattr(request.app.state, "response_cache", None)
    if cache_obj is None:
        cache_obj = TTLCache("api_json", copy_on_read=False)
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


async def _cached_json(
    request: Request,
    op: str,
    params: dict[str, Any],
    end_date: str | None,
    compute: Callable[[AnalyticsService], dict[str, Any]],
) -> Response:
    """Serve pre-serialized JSON bytes from TTL/Singleflight cache; offload misses to a worker."""
    ctx = await _resolve_context_async(request)
    qs = ctx.query_service
    if qs is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    qs_ver = qs._cache_version() if hasattr(qs, "_cache_version") else "0"
    clear_epoch = getattr(qs, "_clear_epoch", 0)
    cache_key = make_cache_key(
        "api_json",
        f"{id(qs)}:{qs.user_id}",
        f"{qs_ver}.{clear_epoch}",
        op,
        params,
    )
    ttl = ttl_for_date_range(end_date)
    cache_obj = _response_cache(request)

    def _build_bytes() -> bytes:
        return _json_bytes(compute(qs))

    async def _produce() -> bytes:
        return await anyio.to_thread.run_sync(_build_bytes)

    payload = await cache_obj.get_or_set_async(cache_key, _produce, ttl)
    return Response(content=payload, media_type="application/json")


def _listing(data: list) -> dict:
    return {"status": "ok", "count": len(data), "data": data}


def _check_limit(limit: int | None) -> int | None:
    if limit is not None and limit < 0:
        raise HTTPException(status_code=400, detail="limit 不能为负数")
    if limit is not None and limit > MAX_SQLITE_LIMIT:
        raise HTTPException(status_code=400, detail="limit 超出 SQLite 整数范围")
    return limit


# ---------------------------------------------------------------- Key 管理


class CreateKeyRequest(BaseModel):
    user_id: str
    pass_token: str
    region: str = "cn"
    label: str | None = None


def _require_real_login(state: Any) -> None:
    if getattr(state, "demo", False):
        raise HTTPException(status_code=400, detail="演示模式不连接小米云，不支持发放或扫码创建真实 Key")


def _create_key_record(
    db: Database, user_id: str, pass_token: str, region: str, label: str | None
) -> str:
    key = "mif_sk_" + secrets.token_hex(20)
    if not store_api_key_secret(key, pass_token):
        raise HTTPException(status_code=503, detail="系统 keyring 不可用，未发放 API Key")
    try:
        with db._write_lock, db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at) "
                "VALUES (?,?,?,'',?,?)",
                (key, label, user_id, region, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except Exception:
        delete_api_key_secret(key)
        raise
    return key


def _mask(key: str) -> str:
    return key[:12] + "…" + key[-4:]


@app.post("/api/auth/keys")
async def create_key(body: CreateKeyRequest, request: Request) -> dict:
    """用小米凭据换取 API Key。会真实登录一次验证凭据有效性。"""
    _require_admin(request)
    state = request.app.state
    _require_real_login(state)
    region = body.region or "cn"
    MiFitnessCloudAdapter._base_url(region)
    adapter = MiFitnessCloudAdapter(
        user_id=body.user_id, pass_token=body.pass_token, region=region
    )
    adapter.http_timeout = state.config.http_timeout_seconds
    adapter.request_retries = state.config.request_retries
    adapter.max_pages = state.config.max_pages
    kept = False
    try:
        connected = await adapter.connect()
        error = adapter.last_error
        if not connected:
            raise HTTPException(status_code=400, detail=f"凭据验证失败：{error or 'cannot login'}")
        key = await anyio.to_thread.run_sync(
            _create_key_record, state.db, body.user_id, body.pass_token, region, body.label
        )
        # 复用已通过登录验证的热连接上下文，避免新 Key 首次调用时二次登录
        cache_key = (body.user_id, body.pass_token, region)
        with state.context_lock:
            kept = cache_key not in state.contexts
            if kept:
                state.contexts[cache_key] = UserContext(
                    user_id=body.user_id,
                    region=region,
                    adapter=adapter,
                    sync_service=SyncService(
                        adapter, state.db, state.config.default_lookback_days, state.config.sync_chunk_days
                    ),
                    query_service=AnalyticsService(state.db, body.user_id),
                )
                _evict_excess_contexts_locked(state)
    finally:
        if not kept:
            with anyio.CancelScope(shield=True), suppress(Exception):
                await adapter.close()
    await _drain_retired_contexts(state)
    return {
        "api_key": key,
        "user_id": body.user_id,
        "region": region,
        "label": body.label,
        "note": "完整 Key 只显示这一次，请妥善保存",
    }


@app.get("/api/auth/keys")
def list_keys(request: Request) -> dict:
    _require_admin(request)
    with request.app.state.db._get_connection() as conn:
        rows = conn.execute(
            "SELECT key, label, user_id, region, created_at, last_used_at, revoked "
            "FROM api_keys ORDER BY created_at DESC"
        ).fetchall()
    return _listing(
        [
            {
                "key_masked": _mask(r["key"]),
                "prefix": r["key"][:16],
                "label": r["label"],
                "user_id": r["user_id"],
                "region": r["region"],
                "created_at": r["created_at"],
                "last_used_at": r["last_used_at"],
                "revoked": bool(r["revoked"]),
            }
            for r in rows
        ]
    )


@app.delete("/api/auth/keys/{key_prefix}")
async def revoke_key(key_prefix: str, request: Request) -> dict:
    """按前缀吊销。前缀至少 12 位，且必须唯一匹配，避免 `mif_` 一次吊销全部 Key。"""
    _require_admin(request)
    if len(key_prefix) < 12:
        raise HTTPException(status_code=400, detail="前缀至少 12 位（mif_sk_ 之后再取几位）")
    state = request.app.state
    db = state.db

    def _revoke_sync() -> tuple[str, list[UserContext]]:
        with db._write_lock, db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active_rows = conn.execute(
                "SELECT key, user_id, pass_token, region FROM api_keys WHERE revoked = 0"
            ).fetchall()
            matches = [r for r in active_rows if r["key"].startswith(key_prefix)]
            if not matches:
                conn.rollback()
                raise HTTPException(status_code=404, detail="没有匹配的 Key")
            if len(matches) > 1:
                conn.rollback()
                raise HTTPException(status_code=409, detail="前缀匹配了多个 Key，请提供更长的前缀")
            target = matches[0]
            target_key = target["key"]
            conn.execute("UPDATE api_keys SET revoked = 1 WHERE key = ?", (target_key,))
            remaining_rows = [
                r
                for r in active_rows
                if r["key"] != target_key
                and r["user_id"] == target["user_id"]
                and r["region"] == target["region"]
            ]
            conn.commit()

        secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
        revoked_token: str | None = None
        if secret_cache is not None:
            hit, cached = secret_cache.get(target_key)
            if hit:
                revoked_token = cached
        if not revoked_token:
            revoked_token = load_api_key_secret(target_key) or target["pass_token"] or None

        delete_api_key_secret(target_key)
        if secret_cache is not None:
            secret_cache.delete(target_key)

        other_tokens = set()
        if revoked_token:
            for other in remaining_rows:
                hit, token = secret_cache.get(other["key"]) if secret_cache is not None else (False, None)
                other_tokens.add(token if hit else load_api_key_secret(other["key"]) or other["pass_token"])

        evicted: list[UserContext] = []
        contexts = getattr(state, "contexts", None)
        lock = getattr(state, "context_lock", None)
        if lock is not None:
            with lock:
                touched = getattr(state, "key_last_touched", None)
                if touched is not None:
                    touched.pop(target_key, None)
                if contexts is not None and revoked_token and revoked_token not in other_tokens:
                    ctx = contexts.pop((target["user_id"], revoked_token, target["region"]), None)
                    if ctx is not None:
                        ctx.retired = True
                        evicted.append(ctx)
        return target_key, evicted

    revoked_key, evicted_contexts = await anyio.to_thread.run_sync(_revoke_sync)
    await _close_contexts(state, evicted_contexts)
    await _drain_retired_contexts(state)
    return {"status": "ok", "revoked": [_mask(revoked_key)]}


# ---------------------------------------------------------------- 扫码登录


def _parse_login_payload(text: str) -> dict:
    if text.startswith(LOGIN_PREFIX):
        text = text[len(LOGIN_PREFIX) :]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("小米登录响应须为 JSON 对象")
    return parsed


def _prune_qr_sessions(sessions: dict[str, dict]) -> None:
    now = time.time()
    for token in [t for t, s in sessions.items() if now - s["created_at"] > s["expires_in"] + 60]:
        sessions.pop(token, None)
    for token in sorted(sessions, key=lambda t: sessions[t]["created_at"])[:-QR_MAX_SESSIONS]:
        sessions.pop(token, None)


@app.post("/api/auth/qr/start")
async def qr_start(request: Request, region: str = "cn") -> dict:
    """生成小米扫码登录二维码（sid=xiaomiio，与米家/小米账号 App 扫码兼容）。"""
    _require_admin(request)
    state = request.app.state
    _require_real_login(state)
    region = region or "cn"
    MiFitnessCloudAdapter._base_url(region)
    _prune_qr_sessions(state.qr_sessions)
    params = {
        "_qrsize": "480",
        "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
        "callback": "https://sts.api.io.mi.com/sts",
        "_hasLogo": "false",
        "sid": "xiaomiio",
        "serviceParam": "",
        "_locale": "zh_CN",
        "_dc": str(int(time.time() * 1000)),
    }
    client = _get_qr_http_client(state)
    try:
        resp = await client.get(LOGIN_URL_ENDPOINT, params=params)
        data = _parse_login_payload(resp.text)
        if "qr" not in data or "lp" not in data:
            raise HTTPException(status_code=502, detail=f"小米未返回二维码: {list(data)[:8]}")
        expires_in = int(data.get("timeout") or 300)
        poll_url = xiaomi_https_url(data["lp"])
        login_url = data.get("loginUrl", "") or ""
        if login_url:
            xiaomi_https_url(login_url)
        qr_resp = await client.get(xiaomi_https_url(data["qr"]))
        qr_resp.raise_for_status()
        png = qr_resp.content
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="请求小米登录服务失败") from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(status_code=502, detail="小米返回了意外的登录响应") from exc

    token = uuid.uuid4().hex
    state.qr_sessions[token] = {
        "lp": poll_url,
        "region": region,
        "created_at": time.time(),
        "expires_in": expires_in,
        "status": "waiting",
        "png": png,
    }
    return {
        "qr_token": token,
        "qr_image": f"/api/auth/qr/{token}.png",
        "login_url": login_url,
        "expires_in": expires_in,
        "instruction": "用小米运动健康/小米账号 App 扫码，或在浏览器打开 login_url 确认；然后轮询 /api/auth/qr/poll?token=...",
    }


@app.get("/api/auth/qr/{token}.png")
async def qr_png(token: str, request: Request) -> Response:
    _require_admin(request)
    sess = request.app.state.qr_sessions.get(token)
    png = sess.get("png") if sess is not None else None
    if png is None:
        raise HTTPException(status_code=404, detail="二维码不存在或已过期")
    return Response(content=png, media_type="image/png")


@app.get("/api/auth/qr/poll")
async def qr_poll(token: str, request: Request) -> dict:
    _require_admin(request)
    state = request.app.state
    _require_real_login(state)
    sess = state.qr_sessions.get(token)
    if sess is None:
        raise HTTPException(status_code=404, detail="Unknown qr_token")
    if sess["status"] == "confirmed":
        # Key 只在确认那一次返回，之后再轮询不会重复泄露
        return {"status": "confirmed", "user_id": sess.get("user_id"), "api_key": None}
    if sess["status"] == "issuing":
        return {"status": "waiting"}
    if time.time() - sess["created_at"] > sess["expires_in"] + 10:
        sess["status"] = "expired"
        sess.pop("png", None)
        return {"status": "expired"}

    try:
        client = _get_qr_http_client(state)
        resp = await client.get(sess["lp"], timeout=15)
        body = _parse_login_payload(resp.text) if resp.status_code == 200 else {}
    except httpx.HTTPError:
        return {"status": "waiting"}
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="小米返回了意外的登录响应") from exc
    if not (body.get("code") == 0 and body.get("userId")):
        return {"status": "waiting"}
    # Another poll may have issued (or started issuing) a key during the network await.
    if sess["status"] == "confirmed":
        return {"status": "confirmed", "user_id": sess.get("user_id"), "api_key": None}
    if sess["status"] == "issuing":
        return {"status": "waiting"}

    user_id, pass_token = str(body["userId"]), body.get("passToken", "")
    if not pass_token:
        sess.update(status="confirmed", user_id=user_id)
        return {
            "status": "confirmed",
            "user_id": user_id,
            "api_key": None,
            "note": "小米未在扫码结果中返回 passToken，请改用 POST /api/auth/keys 手动发放",
        }
    sess["status"] = "issuing"
    try:
        key = await anyio.to_thread.run_sync(
            _create_key_record, state.db, user_id, pass_token, sess["region"], "qr-login"
        )
    except BaseException:
        sess["status"] = "waiting"
        raise
    sess.update(status="confirmed", user_id=user_id)
    sess.pop("png", None)
    if getattr(state, "config", None) is not None and state.config.mode == "not_configured":
        async with state.default_setup_lock:
            if state.config.mode == "not_configured" and state.default_context is None:
                def configure_default() -> tuple[Config, UserContext | None]:
                    with config_lock():
                        config = load_config(initialize=False)
                        uid, token = load_mi_fitness_token()
                        if config.mode == "not_configured" and not (uid and token):
                            config = config.model_copy(update={
                                "mode": "mi_fitness_cloud", "region": sess["region"],
                            })
                            save_mi_fitness_token(user_id, pass_token)
                            save_config(config)
                            uid, token = user_id, pass_token
                    default = _build_context(state.db, config, uid, token, config.region) if uid and token else None
                    return config, default

                try:
                    config, default = await anyio.to_thread.run_sync(configure_default)
                except Exception as exc:
                    logger.warning("扫码已签发 Key，但未保存默认配置 (%s)", type(exc).__name__)
                else:
                    state.config, state.default_context = config, default
    return {"status": "confirmed", "api_key": key, "user_id": user_id}


# ---------------------------------------------------------------- 状态与同步


def _service_info() -> dict[str, Any]:
    return {
        "service": "mi-fitness-api",
        "version": __version__,
        "docs": "/docs",
        "dashboard": "/",
        "data_types": list(DATA_TYPES),
        "metrics": list(SERIES_METRICS),
    }


@app.get("/", response_model=None)
async def root(request: Request) -> Response | dict[str, Any]:
    """浏览器访问返回 Web 仪表盘，API/curl 客户端返回服务元数据 JSON。"""
    if _wants_html(request):
        return _dashboard_html()
    return _service_info()


@app.get("/dashboard", include_in_schema=False)
async def dashboard_page() -> HTMLResponse:
    """始终返回 Web 仪表盘页面。"""
    return _dashboard_html()


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    """轻量存活探针（供 Docker HEALTHCHECK 使用，不暴露健康或账号信息）。"""
    return {"status": "ok"}


@app.get("/api/info")
async def api_info() -> dict[str, Any]:
    """服务元数据（与 JSON 访问 / 一致）。"""
    return _service_info()


@app.get("/api/status")
async def get_status(request: Request, deep: bool = True) -> dict:
    """连接状态。deep=true 时真实请求小米云做健康检查。"""
    state = request.app.state
    if state.demo:
        return {"mode": "demo", "connected": False, "user_id": DEMO_USER_ID,
                "message": "演示模式：合成数据，未连接小米云", "sync_in_progress": False}
    header = request.headers.get("x-api-key")
    if state.default_context is None and (
        not header or _secret_equals(header, os.environ.get("MI_FITNESS_API_KEY"))
    ):
        return {
            "mode": "not_configured",
            "connected": False,
            "message": "Server not configured.",
            "sync_in_progress": False,
        }
    ctx = await _resolve_context_async(request)
    config = state.config
    adapter = ctx.adapter
    if adapter is None:
        return {
            "mode": "not_configured",
            "connected": False,
            "message": "Server not configured.",
            "sync_in_progress": False,
        }
    with state.context_lock:
        syncing = bool(
            ctx.sync_running or ctx.user_id in _active_sync_users(state)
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
    return {
        "mode": "mi_fitness_cloud",
        "region": ctx.region,
        "user_id": ctx.user_id,
        "connected": connected,
        "available_data_types": adapter.get_available_data_types() if connected else [],
        "error": None if connected else adapter.last_error,
        "sync_in_progress": syncing,
    }


class SyncRequest(BaseModel):
    data_types: list[str] | None = None
    start_date: str | None = None
    end_date: str | None = None
    force_full_sync: bool = False
    background: bool = False


async def _run_sync(
    ctx: UserContext, config, arguments: dict, on_progress: ProgressCallback | None = None
) -> dict:
    if ctx.sync_service is None or ctx.adapter is None:
        raise HTTPException(status_code=503, detail="Sync service not initialized")
    if not ctx.adapter.is_connected() and not await ctx.adapter.connect():
        raise HTTPException(
            status_code=502, detail=ctx.adapter.last_error or "Cannot connect to Mi Fitness cloud"
        )
    return await ctx.sync_service.sync_many(
        arguments.get("data_types"),
        arguments.get("start_date"),
        arguments.get("end_date"),
        arguments.get("force_full_sync", False),
        timeout_seconds=config.sync_type_timeout_seconds,
        sync_id=arguments["sync_id"],
        on_progress=on_progress,
    )


async def _finish_context_sync(state: Any, ctx: UserContext) -> None:
    with state.context_lock:
        ctx.sync_running = False
        _active_sync_users(state).discard(ctx.user_id)
        close = ctx.close_on_idle
        ctx.close_on_idle = False
    if close and ctx.adapter is not None:
        with anyio.CancelScope(shield=True), suppress(Exception):
            await ctx.adapter.close()


async def _background_sync(app: FastAPI, sync_id: str, ctx: UserContext, arguments: dict) -> None:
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
        if entry is not None:
            entry.update({"status": "error", "error": str(exc)})
    finally:
        if entry is not None:
            entry.pop("task", None)
        await _finish_context_sync(app.state, ctx)


@app.post("/api/sync")
async def post_sync(req: SyncRequest, request: Request) -> dict:
    """触发一次同步。不传日期则按增量游标/最近30天回溯；长任务建议 background=true。"""
    for value, name in ((req.start_date, "start_date"), (req.end_date, "end_date")):
        if value is not None:
            validate_date(value, name)
    if req.start_date is not None and req.end_date is not None and req.start_date > req.end_date:
        raise ValueError("start_date must not be after end_date")
    if req.data_types is not None and not req.data_types:
        raise ValueError("data_types must not be empty")
    unknown = sorted(set(req.data_types or ()) - set(DATA_TYPES))
    if unknown:
        raise ValueError(f"Unsupported data types: {', '.join(unknown)}")
    state = request.app.state
    ctx = await anyio.to_thread.run_sync(_resolve_context, request)
    with state.context_lock:
        if ctx.retired:
            raise HTTPException(status_code=401, detail="Sync context retired; retry with a current API key")
        if ctx.sync_service is None:
            raise HTTPException(status_code=503, detail="Sync service not initialized")
        active_users = _active_sync_users(state)
        if ctx.sync_running or ctx.user_id in active_users:
            raise HTTPException(status_code=409, detail="Another synchronization is in progress")
        ctx.sync_running = True
        active_users.add(ctx.user_id)
    handed_off = False
    try:
        arguments = req.model_dump(exclude={"background"})
        sync_id = str(uuid.uuid4())
        await _drain_retired_contexts(state)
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


@app.get("/api/sync/{sync_id}")
async def get_sync_status(sync_id: str, request: Request) -> dict:
    entry = request.app.state.sync_tasks.get(sync_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Unknown sync_id")
    ctx = await anyio.to_thread.run_sync(_resolve_context, request)
    if entry["owner"] != (ctx.user_id, ctx.region):
        raise HTTPException(status_code=404, detail="Unknown sync_id")
    return {key: value for key, value in entry.items() if key not in ("owner", "task")}


# ---------------------------------------------------------------- 数据接口

Date = Annotated[str, Query(description="YYYY-MM-DD", pattern=r"^\d{4}-\d{2}-\d{2}$")]


@app.get("/api/summary")
async def get_summary(request: Request, start_date: Date, end_date: Date) -> Response:
    return await _cached_json(
        request,
        "summary",
        {"start_date": start_date, "end_date": end_date},
        end_date,
        lambda qs: _listing(qs.get_daily_summaries(start_date, end_date)),
    )


@app.get("/api/metric-series")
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
        lambda qs: _listing(qs.get_metric_series(metric, start_date, end_date, granularity, aggregation)),
    )


@app.get("/api/heart-rate")
async def get_heart_rate(
    request: Request, start_date: Date, end_date: Date, sample_type: str | None = None, limit: int | None = None
) -> Response:
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "heart_rate",
        {"start_date": start_date, "end_date": end_date, "sample_type": sample_type, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_heart_rate_samples(start_date, end_date, sample_type, checked_limit)),
    )


@app.get("/api/sleep")
async def get_sleep(request: Request, start_date: Date, end_date: Date, include_naps: bool = True) -> Response:
    return await _cached_json(
        request,
        "sleep",
        {"start_date": start_date, "end_date": end_date, "include_naps": include_naps},
        end_date,
        lambda qs: _listing(qs.get_sleep_sessions(start_date, end_date, include_naps)),
    )


@app.get("/api/workouts")
async def get_workouts(
    request: Request,
    start_date: Date,
    end_date: Date,
    activity_types: Annotated[list[str] | None, Query()] = None,
    min_duration: int | None = None,
    min_distance_km: float | None = None,
) -> Response:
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


@app.get("/api/body-measurements")
async def get_body_measurements(
    request: Request,
    start_date: Date,
    end_date: Date,
    metrics: Annotated[list[str] | None, Query()] = None,
    latest_only: bool = False,
) -> Response:
    return await _cached_json(
        request,
        "body_measurements",
        {"start_date": start_date, "end_date": end_date, "metrics": metrics, "latest_only": latest_only},
        end_date,
        lambda qs: _listing(qs.get_body_measurements(start_date, end_date, metrics, latest_only)),
    )


@app.get("/api/spo2")
async def get_spo2(request: Request, start_date: Date, end_date: Date, limit: int | None = None) -> Response:
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "spo2",
        {"start_date": start_date, "end_date": end_date, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_spo2_samples(start_date, end_date, checked_limit)),
    )


@app.get("/api/stress")
async def get_stress(
    request: Request, start_date: Date, end_date: Date, level: str | None = None, limit: int | None = None
) -> Response:
    if level and level not in STRESS_LEVELS:
        raise HTTPException(status_code=400, detail=f"level 必须是 {STRESS_LEVELS} 之一")
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "stress",
        {"start_date": start_date, "end_date": end_date, "level": level, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_stress_samples(start_date, end_date, level, checked_limit)),
    )


@app.get("/api/abnormal-heart-beat")
async def get_abnormal_heart_beat(
    request: Request, start_date: Date, end_date: Date, limit: int | None = None
) -> Response:
    checked_limit = _check_limit(limit)
    return await _cached_json(
        request,
        "abnormal_heart_beat",
        {"start_date": start_date, "end_date": end_date, "limit": checked_limit},
        end_date,
        lambda qs: _listing(qs.get_abnormal_heart_beat_events(start_date, end_date, checked_limit)),
    )


@app.get("/api/coverage")
async def get_coverage(request: Request, data_types: Annotated[list[str] | None, Query()] = None) -> Response:
    return await _cached_json(
        request,
        "coverage",
        {"data_types": data_types},
        None,
        lambda qs: _listing(qs.get_data_coverage(data_types)),
    )


# ---------------------------------------------------------------- 分析接口


@app.get("/api/overview")
async def get_overview(request: Request, date: str | None = None) -> Response:
    """某天（默认今天）的健康快照：当日数据、昨晚睡眠、最新心率/血氧/压力/体重与近 7 天均值。"""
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


@app.get("/api/report")
async def get_report(request: Request, start_date: Date, end_date: Date) -> Response:
    """周报/月报：区间指标 + 与上一等长区间的对比。"""
    return await _cached_json(
        request,
        "report",
        {"start_date": start_date, "end_date": end_date},
        end_date,
        lambda qs: {"status": "ok", "data": qs.get_period_report(start_date, end_date)},
    )


@app.get("/api/sleep-summary")
async def get_sleep_summary(request: Request, start_date: Date, end_date: Date) -> Response:
    return await _cached_json(
        request,
        "sleep_summary",
        {"start_date": start_date, "end_date": end_date},
        end_date,
        lambda qs: {"status": "ok", "data": qs.get_sleep_summary(start_date, end_date)},
    )


@app.get("/api/heart-rate-summary")
async def get_heart_rate_summary(request: Request, start_date: Date, end_date: Date) -> Response:
    return await _cached_json(
        request,
        "heart_rate_summary",
        {"start_date": start_date, "end_date": end_date},
        end_date,
        lambda qs: {"status": "ok", "data": qs.get_heart_rate_summary(start_date, end_date)},
    )


@app.get("/api/records")
async def get_records(request: Request, step_goal: int = Query(8000, ge=1)) -> Response:
    """历史个人纪录与步数目标连续达成天数。"""
    return await _cached_json(
        request,
        "records",
        {"step_goal": step_goal, "_today": local_today_str()},
        None,
        lambda qs: {"status": "ok", "data": qs.get_personal_records(step_goal)},
    )


@app.get("/api/gaps")
async def get_gaps(
    request: Request,
    start_date: Date,
    end_date: Date,
    data_types: Annotated[list[str] | None, Query()] = None,
) -> Response:
    """区间内缺数据的日期（合并为连续区间）。"""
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


@app.get("/api/export", response_model=None)
async def export_data(
    request: Request, data_type: str, start_date: Date, end_date: Date, format: str = "json"
) -> Response:
    """导出本地数据（JSON 或 CSV）。仅读本地 SQLite，不触发任何网络请求。"""
    if data_type not in EXPORT_SOURCES:
        raise HTTPException(status_code=400, detail=f"data_type 必须是 {sorted(EXPORT_SOURCES)} 之一")
    if format not in ("json", "csv"):
        raise HTTPException(status_code=400, detail="format 必须是 json 或 csv")
    ctx = await _resolve_context_async(request)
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
