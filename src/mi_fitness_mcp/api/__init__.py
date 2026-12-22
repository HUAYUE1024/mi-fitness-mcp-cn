"""HTTP API for Mi Fitness data (FastAPI).

把同步/查询/分析能力以 REST 形式暴露，供其他程序直接调用。启动：mi-fitness-mcp api

鉴权模型：
- 默认凭据：来自本地配置。无静态 Key 时，需显式 MI_FITNESS_TRUST_LOOPBACK=1 才允许无头本机直连。
- 静态 Key：设置环境变量 MI_FITNESS_API_KEY 后，所有请求必须带 X-API-Key。
- 发放 Key：管理员调 POST /api/auth/keys，用 userId+passToken 换取 mif_sk_* Key；
  调用方之后只带 Key，不接触小米凭据。Key 记录在主库 api_keys 表，passToken 存系统 keyring。
- 管理端点（发放/列表/吊销/扫码登录）需要 X-Admin-Key 匹配 MI_FITNESS_ADMIN_KEY；
  未设置该变量时管理端点关闭。

扫码登录（逆向自 account.xiaomi.com 通用 QR 流程，参考 python-miio cloud_qr.py）：
POST /api/auth/qr/start 生成二维码 → 扫码确认 → GET /api/auth/qr/poll 轮询到 confirmed 并自动发放 Key。
"""

from functools import cache
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware

from mi_fitness_mcp import __version__, build_commit
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.reporting import reporting_time, timezone_name
from mi_fitness_mcp.security import (
    LOOPBACK_HOSTS,
    cors_origins_from_env,
    default_allowed_hosts,
    host_allowed,
)
from mi_fitness_mcp.services.query_service import SERIES_METRICS
from mi_fitness_mcp.storage import SCHEMA_VERSION

from . import _auth, _queries, _sync
from ._context import _gate, _trusted_tls_proxy, _wants_html, lifespan

PACKAGE_DIR = Path(__file__).resolve().parent.parent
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


@cache
def _dashboard_html_bytes() -> bytes:
    template = WEB_ASSETS_DIR / "templates" / "index.html"
    if template.is_file():
        return template.read_bytes()
    return b"<h1>Mi Fitness Dashboard</h1>"


def _dashboard_html(request: Request | None = None) -> HTMLResponse:
    response = HTMLResponse(content=_dashboard_html_bytes())
    if request is not None:
        _auth._maybe_attach_local_dashboard_cookie(request, response)
    return response


app = FastAPI(
    title="Mi Fitness API",
    version=__version__,
    description="小米运动健康数据 REST API（多 Key 鉴权 + 扫码登录 + 本地 SQLite 缓存 + 健康分析）",
    lifespan=lifespan,
    dependencies=[Depends(_gate)],
)
_CORS_ORIGINS = cors_origins_from_env()
app.add_middleware(
    CORSMiddleware,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_origins=_CORS_ORIGINS,
)


def _allowed_origin(scope, host: str) -> bool:
    headers = Headers(scope=scope)
    origins = headers.getlist("origin")
    if not origins:
        return headers.get("sec-fetch-site") not in ("cross-site", "same-site")
    if len(origins) != 1:
        return False
    scheme = "https" if _trusted_tls_proxy(Request(scope)) else scope["scheme"]
    authority = host.strip().lower().removesuffix(":443" if scheme == "https" else ":80")
    if origins[0] == f"{scheme}://{authority}":
        return headers.get("sec-fetch-site") not in ("cross-site", "same-site")
    return origins[0] in _CORS_ORIGINS and (
        scope["method"] == "OPTIONS" or bool(headers.get("x-api-key"))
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
        is_auth_boot = path.startswith("/auth/")
        if (is_docs or path.startswith("/api/")) and not _allowed_origin(scope, host):
            await JSONResponse({"detail": "Origin not allowed"}, status_code=403)(scope, receive, send)
            return

        # FastAPI's built-in schema and documentation routes skip global dependencies.
        if is_docs:
            request = Request(scope)
            try:
                await _gate(request, request.headers.get("x-api-key"))
            except HTTPException as exc:
                await JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )(scope, receive, send)
                return
        no_store = is_docs or is_auth_boot or path in ("/", "/dashboard") or path.startswith("/api/")
        immutable_vendor = not no_store and path.startswith("/static/vendor/")
        revalidate_static = not no_store and not immutable_vendor and path.startswith("/static/")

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
                headers.append((b"cache-control", b"public, max-age=86400, immutable"))
            elif revalidate_static and b"cache-control" not in present:
                headers.append((b"cache-control", b"public, max-age=0, must-revalidate"))
            await send({**message, "headers": headers})

        config = getattr(app.state, "config", None)
        with reporting_time(getattr(config, "timezone", "UTC")):
            await self.app(scope, receive, send_with_headers)


HostAllowlistMiddleware = LocalSecurityMiddleware


class _SelectiveGZipMiddleware:
    """Compress responses with balanced level=5 while bypassing secret-bearing /api/auth/* routes."""

    def __init__(self, app, minimum_size: int = 500, compresslevel: int = 5):
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and str(scope.get("path", "")).startswith(("/api/auth/", "/auth/")):
            await self.app(scope, receive, send)
            return
        await self._gzip(scope, receive, send)


app.add_middleware(_SelectiveGZipMiddleware, minimum_size=500, compresslevel=5)
app.add_middleware(LocalSecurityMiddleware)

_STATIC_DIR = WEB_ASSETS_DIR / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.exception_handler(ValueError)
async def _value_error(_: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # Strip raw `input` and `ctx` so failed auth requests never reflect plaintext passwords/passTokens.
    sanitized = [
        {"type": err.get("type", "value_error"), "loc": err.get("loc", ()), "msg": err.get("msg", "Invalid input")}
        for err in exc.errors()
    ]
    return JSONResponse({"detail": sanitized}, status_code=422)


app.include_router(_auth.session_router)
app.include_router(_auth.router)


def _service_info() -> dict[str, Any]:
    return {
        "service": "mi-fitness-api",
        "version": __version__,
        "build_commit": build_commit(),
        "schema_version": getattr(app.state, "schema_version", None),
        "target_schema_version": SCHEMA_VERSION,
        "timezone": timezone_name(),
        "docs": "/docs",
        "dashboard": "/",
        "data_types": list(DATA_TYPES),
        "metrics": list(SERIES_METRICS),
    }


@app.get("/", response_model=None)
async def root(request: Request) -> Response | dict[str, Any]:
    """浏览器访问返回 Web 仪表盘，API/curl 客户端返回服务元数据 JSON。"""
    if _wants_html(request):
        return _dashboard_html(request)
    return _service_info()


@app.get("/dashboard", include_in_schema=False)
async def dashboard_page(request: Request) -> HTMLResponse:
    """始终返回 Web 仪表盘页面。"""
    return _dashboard_html(request)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    """轻量存活探针（供 Docker HEALTHCHECK 使用，不暴露健康或账号信息）。"""
    return {"status": "ok"}


@app.get("/api/info")
async def api_info() -> dict[str, Any]:
    """服务元数据（与 JSON 访问 / 一致）。"""
    return _service_info()


app.include_router(_sync.router)
app.include_router(_queries.router)
