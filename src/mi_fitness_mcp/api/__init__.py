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

import gzip
import hashlib
import logging
import mimetypes
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Any

import anyio
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware

from mi_fitness_mcp import __version__, build_commit
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.reporting import reporting_time, timezone_name
from mi_fitness_mcp.security import (
    LOOPBACK_HOSTS,
    WEB_CREDENTIALS,
    cors_origins_from_env,
    default_allowed_hosts,
    host_allowed,
    public_origin_from_env,
)
from mi_fitness_mcp.services.query_service import SERIES_METRICS
from mi_fitness_mcp.storage import SCHEMA_VERSION, DatabaseNotReadyError

from . import _auth, _context, _queries, _sync
from ._context import _gate, _trusted_tls_proxy, _wants_html, lifespan

PACKAGE_DIR = Path(__file__).resolve().parent.parent
WEB_ASSETS_DIR = PACKAGE_DIR / "web_assets"
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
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


_ASSET_VERSION_RE = re.compile(r"^[a-f0-9]{12}$")
_STATIC_VERSION_LOCK = threading.Lock()
_STATIC_VERSION_CACHE: tuple[tuple[tuple[str, int, int, int, int], ...], str, str] | None = None
_DEFAULT_WEB_ASSETS_DIR = WEB_ASSETS_DIR
_INSTALLED_PACKAGE_REVISION = (PACKAGE_DIR / "_revision.txt").is_file()
_INSTALLED_STATIC_VERSION: str | None = None
_HTML_TEMPLATE_LOCK = threading.Lock()
_HTML_TEMPLATE_CACHE: tuple[tuple[int, int, int] | None, bytes] | None = None
_FILE_ETAG_CACHE: dict[tuple[str, int, int, int, int], str] = {}
_STATIC_ASSET_CACHE: dict[tuple[str, int, int, int, int], tuple[bytes, bytes | None, str]] = {}
_STATIC_COMPRESSIBLE_SUFFIXES = frozenset({".js", ".css", ".svg", ".json", ".html", ".txt"})
_STATIC_ASSET_MAX_BYTES = 512 * 1024


def _scan_static_entries(static_dir: Path) -> list[tuple[str, int, int, int, int]]:
    """Fast os.scandir walk ignoring dangling symlinks and non-regular files."""
    out: list[tuple[str, int, int, int, int]] = []
    stack: list[tuple[str, str]] = [(str(static_dir), "")]
    while stack:
        cur_dir, prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    rel = f"{prefix}{entry.name}" if not prefix else f"{prefix}/{entry.name}"
                    try:
                        # Use os.stat (not entry.stat) so st_ino matches Path.stat() on Windows.
                        st = os.stat(entry.path)
                    except OSError:
                        # Ignore dangling symlinks or transient vanished files instead of freezing the cache hash.
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append((entry.path, rel))
                    elif stat.S_ISREG(st.st_mode):
                        out.append((rel, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    out.sort(key=lambda item: item[0])
    return out


def _extra_version_entries() -> list[tuple[str, int, int, int, int]]:
    """Include renderer.py and templates/index.html in sig so edits always bust _STATIC_VERSION_CACHE."""
    extras: list[tuple[str, int, int, int, int]] = []
    for label, path in (
        ("__annual_renderer__", PACKAGE_DIR / "annual" / "renderer.py"),
        ("__index_template__", WEB_ASSETS_DIR / "templates" / "index.html"),
    ):
        try:
            st = path.stat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            extras.append((label, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size))
    return extras


def _annual_renderer_digest() -> str:
    """Hash annual/renderer.py on disk without eagerly importing the annual package on API boot."""
    renderer_file = PACKAGE_DIR / "annual" / "renderer.py"
    try:
        return hashlib.sha256(renderer_file.read_bytes()).hexdigest()[:16]
    except OSError:
        return __version__


def _static_version_and_sig() -> str:
    """Compute a content-hash version bound to build_commit + all static files (thread-safe, TOCTOU-resilient)."""
    global _STATIC_VERSION_CACHE, _INSTALLED_STATIC_VERSION
    if (
        _INSTALLED_PACKAGE_REVISION
        and WEB_ASSETS_DIR == _DEFAULT_WEB_ASSETS_DIR
        and _STATIC_VERSION_CACHE is not None
        and _INSTALLED_STATIC_VERSION is not None
    ):
        return _INSTALLED_STATIC_VERSION
    static_dir = WEB_ASSETS_DIR / "static"
    with _STATIC_VERSION_LOCK:
        # Concurrent cold requests must not each launch Git before the first cache fill.
        commit = build_commit() or __version__
        if not static_dir.is_dir():
            return hashlib.sha256(f"{__version__}:{commit}:{_annual_renderer_digest()}".encode()).hexdigest()[:12]
        for _attempt in range(3):
            static_entries = _scan_static_entries(static_dir)
            extra_entries = _extra_version_entries()
            sig = (*static_entries, *extra_entries)
            # Guard against racy same-tick same-length edits without rehashing future mtimes forever.
            now_ns = time.time_ns()
            racy = any(0 <= now_ns - max(e[2], e[3]) < 1_000_000_000 for e in sig)
            cached = _STATIC_VERSION_CACHE
            if not racy and cached is not None and cached[0] == sig and cached[1] == commit:
                if _INSTALLED_PACKAGE_REVISION and WEB_ASSETS_DIR == _DEFAULT_WEB_ASSETS_DIR:
                    _INSTALLED_STATIC_VERSION = cached[2]
                return cached[2]
            h = hashlib.sha256()
            h.update(f"{__version__}:{commit}:{_annual_renderer_digest()}\n".encode())
            changed = False
            try:
                for rel, ino, ctime_ns, mtime_ns, size in static_entries:
                    target = static_dir / rel
                    data = target.read_bytes()
                    st_after = target.stat()
                    if (st_after.st_ino, st_after.st_ctime_ns, st_after.st_mtime_ns, st_after.st_size) != (
                        ino, ctime_ns, mtime_ns, size
                    ):
                        changed = True
                        break
                    h.update(rel.encode("utf-8"))
                    h.update(b"\0")
                    h.update(data)
                    h.update(b"\0")
                if not changed:
                    tpl_path = WEB_ASSETS_DIR / "templates" / "index.html"
                    if tpl_path.is_file():
                        h.update(b"__index_template__\0")
                        h.update(tpl_path.read_bytes())
                        h.update(b"\0")
            except OSError:
                continue
            if changed:
                continue
            digest = h.hexdigest()[:12]
            _STATIC_VERSION_CACHE = (sig, commit, digest)
            if _INSTALLED_PACKAGE_REVISION and WEB_ASSETS_DIR == _DEFAULT_WEB_ASSETS_DIR:
                _INSTALLED_STATIC_VERSION = digest
            return digest
        cached = _STATIC_VERSION_CACHE
        if cached is not None and cached[1] == commit:
            return cached[2]
        return hashlib.sha256(f"{__version__}:{commit}:{_annual_renderer_digest()}".encode()).hexdigest()[:12]


_DEFAULT_STATIC_VERSION_AND_SIG = _static_version_and_sig


def _dashboard_html_template() -> bytes:
    global _HTML_TEMPLATE_CACHE
    template = WEB_ASSETS_DIR / "templates" / "index.html"
    try:
        st = template.stat()
        key: tuple[int, int, int] | None = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    with _HTML_TEMPLATE_LOCK:
        cached = _HTML_TEMPLATE_CACHE
        if cached is not None and cached[0] == key:
            return cached[1]
        data = template.read_bytes() if key is not None else b"<h1>Mi Fitness Dashboard</h1>"
        _HTML_TEMPLATE_CACHE = (key, data)
        return data


def _dashboard_html() -> HTMLResponse:
    version = _static_version_and_sig()
    html = _dashboard_html_template().decode("utf-8")
    # Rewrite /static/... URLs to /static/v/<hash>/... so CSS, vendor Chart.js,
    # app.js, and every relative ES module import/lazy view automatically bust cache on upgrade.
    versioned = html.replace('"/static/', f'"/static/v/{version}/')
    # Authenticated Blob previews inherit the dashboard policy, not the API's nonce header.
    from mi_fitness_mcp.annual.renderer import ANNUAL_SCRIPT_HASH

    policy = DASHBOARD_CSP.replace("script-src 'self'", f"script-src 'self' '{ANNUAL_SCRIPT_HASH}'")
    return HTMLResponse(content=versioned, headers={"X-Asset-Version": version, "Content-Security-Policy": policy})


def _weak_etag_for_file(target: Path, asset_version: str) -> str:
    st = target.stat()
    cache_key = (str(target), st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
    with _STATIC_VERSION_LOCK:
        digest = _FILE_ETAG_CACHE.get(cache_key)
    if digest is None:
        raw = target.read_bytes()
        st_after = target.stat()
        digest = hashlib.sha256(raw).hexdigest()[:12]
        if (st_after.st_ino, st_after.st_ctime_ns, st_after.st_mtime_ns, st_after.st_size) == (
            st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size
        ):
            with _STATIC_VERSION_LOCK:
                if len(_FILE_ETAG_CACHE) > 256:
                    _FILE_ETAG_CACHE.clear()
                _FILE_ETAG_CACHE[cache_key] = digest
    # Weak ETag always reflects the caller's asset_version and stays valid across identity/gzip (RFC 9110).
    return f'W/"{asset_version}-{digest}"'


def _cached_static_asset(target: Path) -> tuple[bytes, bytes | None, str] | None:
    """Return (raw_bytes, gz_bytes, digest12) for small compressible assets, cached in RAM."""
    if target.suffix.lower() not in _STATIC_COMPRESSIBLE_SUFFIXES:
        return None
    st = target.stat()
    if st.st_size > _STATIC_ASSET_MAX_BYTES:
        return None
    cache_key = (str(target), st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
    with _STATIC_VERSION_LOCK:
        cached = _STATIC_ASSET_CACHE.get(cache_key)
        if cached is not None:
            return cached
    raw = target.read_bytes()
    st_after = target.stat()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    gz = gzip.compress(raw, compresslevel=6) if len(raw) >= 500 else None
    entry = (raw, gz, digest)
    if (st_after.st_ino, st_after.st_ctime_ns, st_after.st_mtime_ns, st_after.st_size) == (
        st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size
    ):
        with _STATIC_VERSION_LOCK:
            if len(_STATIC_ASSET_CACHE) >= 64:
                _STATIC_ASSET_CACHE.clear()
            if len(_FILE_ETAG_CACHE) > 256:
                _FILE_ETAG_CACHE.clear()
            _STATIC_ASSET_CACHE[cache_key] = entry
            _FILE_ETAG_CACHE[cache_key] = digest
    return entry


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target_val = etag.removeprefix("W/").strip()
    for candidate in if_none_match.split(","):
        tok = candidate.strip()
        if tok == "*":
            return True
        if tok.removeprefix("W/").strip() == target_val:
            return True
    return False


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


_EARLY_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def _is_cross_site_fetch(headers: Headers) -> bool:
    return any(
        value.strip().lower() in ("cross-site", "same-site")
        for value in headers.getlist("sec-fetch-site")
    )


def _allowed_origin(scope, host: str, public_origin: str = "") -> bool:
    headers = Headers(scope=scope)
    origins = headers.getlist("origin")
    if not origins:
        return not _is_cross_site_fetch(headers)
    if len(origins) != 1:
        return False
    trusted = _trusted_tls_proxy(Request(scope))
    scheme = "https" if trusted else scope["scheme"]
    authority = host.strip().lower().removesuffix(":443" if scheme == "https" else ":80")
    if ":" in authority and not authority.startswith("[") and authority.count(":") >= 2:
        authority = f"[{authority}]"
    # A trusted terminator may rewrite Host. Pin *instead of* also accepting its internal address.
    expected = public_origin if trusted and public_origin else f"{scheme}://{authority}"
    if origins[0] == expected:
        return not _is_cross_site_fetch(headers)
    # Never allow cross-origin access to auth endpoints via CORS regardless of public_origin.
    if scope["path"].startswith("/api/auth/"):
        return False
    return origins[0] in _CORS_ORIGINS and (
        scope["method"] == "OPTIONS" or bool(headers.get("x-api-key"))
    )


class LocalSecurityMiddleware:
    """Single-pass Host allowlist (DNS rebinding guard) + strict CSP & security headers."""

    def __init__(self, app, allowed_hosts: set[str] | None = None):
        self.app = app
        self.allowed_hosts = allowed_hosts if allowed_hosts is not None else default_allowed_hosts()
        self.public_origin = public_origin_from_env()

    async def __call__(self, scope, receive, send):
        # Include lifespan: an existing account may be read before the first HTTP request.
        marker = WEB_CREDENTIALS.set(True)
        try:
            await self._dispatch(scope, receive, send)
        finally:
            WEB_CREDENTIALS.reset(marker)

    async def _dispatch(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        hosts = [v.decode("latin-1") for k, v in scope.get("headers", ()) if k == b"host"]
        if len(hosts) != 1:
            await JSONResponse(
                {"detail": "Host not allowed"},
                status_code=403,
                headers=_EARLY_SECURITY_HEADERS,
            )(scope, receive, send)
            return
        host = hosts[0]
        path = scope.get("path", "")
        method = scope.get("method", "")
        is_loopback_healthz = (
            method == "GET" and path == "/healthz" and host_allowed(host, LOOPBACK_HOSTS)
        )
        if not is_loopback_healthz and not host_allowed(host, self.allowed_hosts):
            await JSONResponse(
                {
                    "detail": "Host not allowed",
                    "hint": "请核对访问域名与 MI_FITNESS_ALLOWED_HOSTS（只填主机名，不带协议或端口）。",
                },
                status_code=403,
                headers=_EARLY_SECURITY_HEADERS,
            )(scope, receive, send)
            return

        is_docs = path.startswith(("/docs", "/redoc", "/openapi.json"))
        accept_hdr = b""
        if path == "/":
            for k, v in scope.get("headers", ()):
                if k.lower() == b"accept":
                    accept_hdr = v.lower()
                    break
        is_root_json = path == "/" and b"text/html" not in accept_hdr
        if (is_docs or is_root_json or path.startswith("/api/")) and not _allowed_origin(
            scope, host, self.public_origin
        ):
            request = Request(scope)
            if _is_cross_site_fetch(request.headers):
                hint = "请直接打开仪表盘，从同一来源操作，不要在其他站点内嵌或跨站调用。"
            elif _trusted_tls_proxy(request):
                hint = ("请核对 MI_FITNESS_PUBLIC_ORIGIN 与浏览器地址的协议、域名和端口。"
                        if self.public_origin else
                        "代理已识别。请保留外部 Host（含端口），或设置 MI_FITNESS_PUBLIC_ORIGIN。")
            else:
                hint = ("请从同源页面操作。HTTPS 反代需覆盖 X-Forwarded-Proto: https，"
                        "核对 MI_FITNESS_ADMIN_VIA_PROXY 和 MI_FITNESS_ADMIN_PROXY_IPS。")
            await JSONResponse(
                {"detail": "Origin not allowed", "hint": hint},
                status_code=403,
                headers=_EARLY_SECURITY_HEADERS,
            )(scope, receive, send)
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
                    headers={**_EARLY_SECURITY_HEADERS, **(exc.headers or {})},
                )(scope, receive, send)
                return
        no_store = is_docs or path in ("/", "/dashboard") or path.startswith("/api/")
        versioned_static = not no_store and path.startswith("/static/v/")
        immutable_vendor = not no_store and not versioned_static and path.startswith("/static/vendor/")
        revalidate_static = not no_store and not versioned_static and not immutable_vendor and path.startswith("/static/")
        include_asset_ver = (path in ("/", "/dashboard") or path.startswith("/api/") or versioned_static)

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
            # HTML, service info and versioned assets already computed the version.
            if include_asset_ver and b"x-asset-version" not in present:
                if (
                    _static_version_and_sig is _DEFAULT_STATIC_VERSION_AND_SIG
                    and _INSTALLED_PACKAGE_REVISION
                    and WEB_ASSETS_DIR == _DEFAULT_WEB_ASSETS_DIR
                    and _STATIC_VERSION_CACHE is not None
                    and _INSTALLED_STATIC_VERSION is not None
                ):
                    version = _INSTALLED_STATIC_VERSION
                else:
                    version = await anyio.to_thread.run_sync(_static_version_and_sig)
                headers.append((b"x-asset-version", version.encode("ascii")))
                present.add(b"x-asset-version")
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
    """Compress responses with balanced level=5 while bypassing /api/auth/* and explicit gzip;q=0."""

    def __init__(self, app, minimum_size: int = 500, compresslevel: int = 5):
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            if str(scope.get("path", "")).startswith("/api/auth/"):
                await self.app(scope, receive, send)
                return
            accept_enc = ",".join(
                v.decode("latin-1") for k, v in scope.get("headers", ()) if k == b"accept-encoding"
            )
            if not _queries._accepts_gzip_header(accept_enc):
                async def send_with_vary(message):
                    if message["type"] == "http.response.start":
                        headers = list(message.get("headers", ()))
                        vary_idx = next((i for i, (k, _) in enumerate(headers) if k.lower() == b"vary"), None)
                        if vary_idx is None:
                            headers.append((b"vary", b"Accept-Encoding"))
                        else:
                            cur = headers[vary_idx][1].decode("latin-1")
                            tokens = {t.strip().lower() for t in cur.split(",") if t.strip()}
                            if "accept-encoding" not in tokens and "*" not in tokens:
                                headers[vary_idx] = (headers[vary_idx][0], f"{cur}, Accept-Encoding".encode("latin-1"))
                        message = {**message, "headers": headers}
                    await send(message)

                await self.app(scope, receive, send_with_vary)
                return
        await self._gzip(scope, receive, send)


app.add_middleware(_SelectiveGZipMiddleware, minimum_size=500, compresslevel=5)
app.add_middleware(LocalSecurityMiddleware)

_STATIC_DIR = WEB_ASSETS_DIR / "static"


@app.api_route(
    "/static/v/{asset_version}/{asset_path:path}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
def serve_versioned_static(asset_version: str, asset_path: str, request: Request) -> Response:
    """Serve static assets under a content-hash path; never mix old and new JS/CSS versions."""
    no_store_hdrs = {"Cache-Control": "no-store"}
    if not _ASSET_VERSION_RE.fullmatch(asset_version) or not _STATIC_DIR.is_dir():
        return JSONResponse({"detail": "Not found"}, status_code=404, headers=no_store_hdrs)
    current_version = _static_version_and_sig()
    if asset_version != current_version:
        # Never serve newer bytes under an older version prefix (prevents mixed-version ES modules).
        return JSONResponse(
            {"detail": "Asset version expired; reload required", "asset_version": current_version},
            status_code=410,
            headers={"Cache-Control": "no-store", "X-Asset-Version": current_version},
        )
    root_dir = _STATIC_DIR.resolve()
    target = (root_dir / asset_path).resolve()
    if not target.is_relative_to(root_dir) or not target.is_file():
        return JSONResponse(
            {"detail": "Not found"},
            status_code=404,
            headers={"Cache-Control": "no-store", "X-Asset-Version": current_version},
        )
    cached_asset = _cached_static_asset(target)
    etag = (
        f'W/"{current_version}-{cached_asset[2]}"'
        if cached_asset is not None
        else _weak_etag_for_file(target, current_version)
    )
    resp_headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "ETag": etag,
        "Vary": "Accept-Encoding",
        "X-Asset-Version": current_version,
    }
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=resp_headers)
    media_type, _ = mimetypes.guess_type(target.name)
    if target.suffix == ".js":
        media_type = "text/javascript"
    elif target.suffix == ".svg":
        media_type = "image/svg+xml"
    resolved_media = media_type or "application/octet-stream"
    if cached_asset is not None:
        raw_bytes, gz_bytes, _ = cached_asset
        if gz_bytes is not None and _queries._accepts_gzip(request):
            return Response(
                content=b"" if request.method == "HEAD" else gz_bytes,
                media_type=resolved_media,
                headers={
                    **resp_headers,
                    "Content-Encoding": "gzip",
                    "Content-Length": str(len(gz_bytes)),
                },
            )
        return Response(
            content=b"" if request.method == "HEAD" else raw_bytes,
            media_type=resolved_media,
            headers={**resp_headers, "Content-Length": str(len(raw_bytes))},
        )
    return FileResponse(
        path=target,
        media_type=resolved_media,
        headers=resp_headers,
    )


if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.exception_handler(ValueError)
async def _value_error(_: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(TimeoutError)
async def _timeout_error(_: Request, exc: TimeoutError) -> JSONResponse:
    return JSONResponse({"detail": str(exc) or "Query timed out"}, status_code=504)


@app.exception_handler(DatabaseNotReadyError)
async def _db_not_ready_error(_: Request, exc: DatabaseNotReadyError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=503)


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


def _service_info(response: Response) -> dict[str, Any]:
    version = _static_version_and_sig()
    response.headers["X-Asset-Version"] = version
    return {
        "service": "mi-fitness-api",
        "version": __version__,
        "build_commit": build_commit(),
        "asset_version": version,
        "schema_version": getattr(app.state, "schema_version", None),
        "target_schema_version": SCHEMA_VERSION,
        "timezone": timezone_name(),
        "docs": "/docs",
        "dashboard": "/",
        "data_types": list(DATA_TYPES),
        "metrics": list(SERIES_METRICS),
    }


@app.get("/", response_model=None)
def root(request: Request, response: Response) -> Response | dict[str, Any]:
    """浏览器访问返回 Web 仪表盘，API/curl 客户端返回服务元数据 JSON。"""
    if _wants_html(request):
        return _dashboard_html()
    return _service_info(response)


@app.get("/dashboard", include_in_schema=False)
def dashboard_page() -> HTMLResponse:
    """始终返回 Web 仪表盘页面。"""
    return _dashboard_html()


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    """轻量存活探针（供 Docker HEALTHCHECK 使用，不暴露健康或账号信息）。"""
    return {"status": "ok"}


@app.get("/api/info")
def api_info(request: Request, response: Response) -> dict[str, Any]:
    """服务元数据（与 JSON 访问 / 一致）。"""
    key_row = getattr(request.state, "_api_key_row", None)
    if key_row is not None and not _context.parse_key_scopes(key_row.get("scopes")):
        raise HTTPException(status_code=403, detail="API key lacks required scope")
    return _service_info(response)


app.include_router(_sync.router)
app.include_router(_queries.router)
