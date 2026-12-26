"""Key management and QR login endpoints."""

import asyncio
import hashlib
import json
import logging
import math
import os
import secrets
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from mi_fitness_mcp.adapters.mi_fitness_cloud import KNOWN_REGIONS, XIAOMI_USER_AGENT
from mi_fitness_mcp.auth import save_default_account
from mi_fitness_mcp.auth.password_login import (
    PasswordLoginError,
    _login_device_id,
    _normalize_xiaomi_user_id,
    login_with_password,
)
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.security import (
    FileLockBusyError,
    ProxyConfigurationError,
    api_key_id,
    build_async_http_client,
    load_secret,
    secret_vault_configured,
    web_keyring_problem,
    xiaomi_https_url,
)
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import (
    SyncService,
)
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.storage.migrations import (
    begin_write,
    finish_secret_cleanup,
    mark_secret_cleanup,
    pending_credential_migrations,
)

from . import _context as contexts
from ._queries import _listing

logger = logging.getLogger(__name__)
LOGIN_URL_ENDPOINT = "https://account.xiaomi.com/longPolling/loginUrl"
LOGIN_PREFIX = "&&&START&&&"
QR_MAX_SESSIONS = 20
QR_FAILURE_PAUSE = 2.0

session_router = APIRouter()
router = APIRouter(dependencies=[Depends(contexts._require_admin)])


class DashboardUnlockRequest(BaseModel):
    token: str = Field(repr=False, min_length=1, max_length=256)


def _set_dashboard_cookie(response: Response, session_id: str) -> None:
    response.set_cookie(
        key=contexts._DASHBOARD_SESSION_COOKIE,
        value=session_id,
        max_age=int(contexts._DASHBOARD_SESSION_TTL_SECONDS),
        httponly=True,
        samesite="strict",
        path="/",
    )


@session_router.get("/api/auth/session", include_in_schema=False)
async def get_dashboard_session_state(request: Request) -> dict[str, bool]:
    """返回不含任何密钥或账号信息的访问鉴权能力标记，用于前端准确引导解锁或登录。"""
    direct_local = contexts._direct_local(request)
    if not direct_local:
        # Minimize deployment capability disclosure for remote/unauthenticated callers.
        return {
            "unlocked": False,
            "can_unlock": False,
            "direct_local": False,
            "auth_required": True,
        }
    demo = bool(getattr(request.app.state, "demo", False))
    env_api_key = bool((os.environ.get("MI_FITNESS_API_KEY") or "").strip())
    env_admin_key = bool((os.environ.get("MI_FITNESS_ADMIN_KEY") or "").strip())
    default_trust = "1" if demo else "0"
    trust_loopback = os.getenv("MI_FITNESS_TRUST_LOOPBACK", default_trust) == "1"
    can_unlock = bool(contexts.local_dashboard_token())
    unlocked = contexts._has_valid_dashboard_session(request)
    stale_api_key = False
    header = request.headers.get("x-api-key")
    if unlocked and not env_api_key and header:
        row = await anyio.to_thread.run_sync(request.app.state.db.api_key_row, header)
        stale_api_key = row is None or bool(row["revoked"]) or contexts._is_key_expired(dict(row))
    return {
        "unlocked": unlocked,
        "can_unlock": can_unlock,
        "env_api_key": env_api_key,
        "env_admin_key": env_admin_key,
        "trust_loopback": trust_loopback,
        "demo": demo,
        "direct_local": direct_local,
        "stale_api_key": stale_api_key,
    }


@session_router.post("/api/auth/session/unlock", include_in_schema=False)
async def unlock_dashboard_session(body: DashboardUnlockRequest, request: Request) -> JSONResponse:
    """在「接入」页输入终端输出的本次会话口令，解锁本机仪表盘会话。"""
    contexts._verify_dashboard_unlock_token(request, body.token)
    contexts._revoke_dashboard_session(request)
    sid = contexts._issue_dashboard_session(request.app.state)
    response = JSONResponse({"status": "ok", "unlocked": True})
    _set_dashboard_cookie(response, sid)
    return response


@session_router.post("/api/auth/session/logout", include_in_schema=False)
async def logout_dashboard_session(request: Request) -> JSONResponse:
    """注销当前浏览器的本机仪表盘解锁会话。"""
    contexts._revoke_dashboard_session(request)
    response = JSONResponse({"status": "ok", "unlocked": False})
    response.delete_cookie(key=contexts._DASHBOARD_SESSION_COOKIE, path="/")
    return response


def _normalize_region(region: str | None) -> str:
    adapter_cls = contexts.MiFitnessCloudAdapter
    if hasattr(adapter_cls, "normalize_region"):
        return adapter_cls.normalize_region(region or "cn")
    normalized = (region or "cn").strip().lower() or "cn"
    adapter_cls._base_url(normalized)
    return normalized


def _get_qr_http_client(session: dict) -> httpx.AsyncClient:
    if "client" not in session:
        cookies = httpx.Cookies()
        cookies.set("deviceId", session["device_id"], domain="account.xiaomi.com")
        session["client"] = build_async_http_client(
            follow_redirects=False, cookies=cookies,
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0),
            headers={"User-Agent": XIAOMI_USER_AGENT},
        )
    return session["client"]


async def _close_qr(session: dict) -> None:
    session.pop("png", None)
    session.pop("lp", None)
    client = session.pop("client", None)
    if client is not None:
        with suppress(httpx.HTTPError):
            await client.aclose()


class CreateKeyRequest(BaseModel):
    user_id: str
    pass_token: str = Field(repr=False)
    region: str = "cn"
    label: str | None = None
    scopes: list[str] | None = None
    expires_at: str | None = None
    expires_in_days: int | None = None
    rate_limit_rpm: int | None = None


class CreateSessionKeyRequest(BaseModel):
    label: str | None = None
    scopes: list[str] | None = None
    expires_at: str | None = None
    expires_in_days: int | None = None
    rate_limit_rpm: int | None = None


class TokenLoginRequest(BaseModel):
    user_id: str
    pass_token: str = Field(repr=False)
    region: str = "cn"


class PasswordLoginRequest(BaseModel):
    username: str
    password: str = Field(repr=False)
    verification_id: str | None = Field(default=None, repr=False, min_length=1, max_length=64)
    region: str = "cn"
    label: str | None = None
    issue_key: bool = True
    scopes: list[str] | None = None
    expires_at: str | None = None
    expires_in_days: int | None = None
    rate_limit_rpm: int | None = None


def _require_real_login(state: Any) -> None:
    if getattr(state, "demo", False):
        raise HTTPException(status_code=400, detail="演示模式不连接小米云，不支持发放、密码或扫码登录创建真实 Key")


def _require_default_access(request: Request) -> None:
    # An issued key keeps selecting its own account. Only a local session can drop it after login.
    if getattr(request.state, "_api_key_row", None) is not None and not contexts._has_valid_dashboard_session(request):
        raise HTTPException(409, "当前 Key 绑定了指定账号，请改用静态访问密钥或解锁本机仪表盘后再切换默认账号")


def _create_key_record(
    db: Database,
    user_id: str,
    pass_token: str,
    region: str,
    label: str | None,
    *,
    scopes: list[str] | tuple[str, ...] | None = None,
    expires_at: str | None = None,
    rate_limit_rpm: int | None = None,
) -> str:
    effective_scopes = contexts.normalize_requested_scopes(list(scopes) if scopes is not None else None)
    checked_rpm = contexts.normalize_rate_limit(rate_limit_rpm)
    key = "mif_sk_" + secrets.token_hex(20)
    identifier = api_key_id(key)
    if not contexts.store_api_key_secret(identifier, pass_token):
        try:
            contexts.delete_api_key_secret(identifier)
        except Exception:
            logger.warning("凭据写入失败后清理未发放密钥失败（未写入数据库）")
        else:
            with suppress(Exception):
                if contexts.load_api_key_secret(identifier) is not None:
                    logger.warning("凭据写入失败后读回仍存在残留（未发放 API Key，请检查系统凭据库）")
        raise HTTPException(503, "未发放 API Key：凭据保存失败。请检查系统 keyring 或加密凭据库的解锁状态和写入权限。")
    if contexts.load_api_key_secret(identifier) != pass_token:
        contexts.delete_api_key_secret(identifier)
        raise HTTPException(status_code=503, detail="系统凭据库读回校验失败，未发放 API Key")
    try:
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, scopes, expires_at, rate_limit_rpm) "
                "VALUES (?,?,?,'',?,?,?,?,?)",
                (
                    identifier,
                    label,
                    user_id,
                    region,
                    datetime.now(UTC).isoformat(),
                    json.dumps(effective_scopes, separators=(",", ":")),
                    expires_at,
                    checked_rpm,
                ),
            )
    except Exception:
        contexts.delete_api_key_secret(identifier)
        raise
    return key


def _mask(key: str) -> str:
    return key[:16] + "…"


async def _verify_xiaomi_adapter(
    state: Any, user_id: str, pass_token: str, region: str, *, bind_user: bool = False
) -> tuple[Any, str, str, str]:
    """Validate `(user_id, pass_token, region)` against Xiaomi Cloud and return a connected adapter."""
    cleaned_uid = user_id.strip()
    cleaned_token = pass_token.strip()
    if not cleaned_uid or not cleaned_token:
        raise HTTPException(status_code=400, detail="user_id 与 pass_token 不能为空")
    region = _normalize_region(region)
    adapter = contexts.MiFitnessCloudAdapter(
        user_id=cleaned_uid, pass_token=cleaned_token, region=region
    )
    adapter.http_timeout = state.config.http_timeout_seconds
    adapter.request_retries = state.config.request_retries
    adapter.max_pages = state.config.max_pages
    try:
        connected = await adapter.connect()
        if not connected:
            raise HTTPException(status_code=400, detail="凭据验证失败，请检查账号、区域和连接。")
        raw_uid = getattr(adapter, "user_id", None)
        raw_token = getattr(adapter, "pass_token", None)
        if bind_user and (raw_uid != cleaned_uid or not isinstance(raw_token, str) or not raw_token.strip()):
            raise HTTPException(502, "登录账号与运动健康服务会话不一致，未保存登录")
        canonical_uid = raw_uid.strip() if isinstance(raw_uid, str) and raw_uid.strip() else cleaned_uid
        canonical_token = raw_token.strip() if isinstance(raw_token, str) and raw_token.strip() else cleaned_token
        return adapter, canonical_uid, canonical_token, region
    except BaseException:
        with anyio.CancelScope(shield=True), suppress(Exception):
            await adapter.close()
        raise


async def _activate_default_account(
    state: Any,
    user_id: str,
    pass_token: str,
    region: str,
    *,
    adapter: Any | None = None,
) -> tuple[str, str]:
    """Save verified Xiaomi credentials as the local active account and switch live default_context."""
    adopted = False
    try:
        async with state.default_setup_lock:
            try:
                config, uid, token = await anyio.to_thread.run_sync(
                    lambda: save_default_account(user_id, pass_token, region, first_setup=False)
                )
            except Exception:
                raise HTTPException(status_code=503, detail="保存本机登录凭据失败，请检查本机配置和凭据库。") from None

            default_key = contexts._context_cache_key(uid, token, config.region)
            if adapter is not None:
                new_ctx = contexts.UserContext(
                    user_id=uid,
                    region=config.region,
                    adapter=adapter,
                    sync_service=SyncService(
                        adapter, state.db, config.default_lookback_days, config.sync_chunk_days
                    ),
                    query_service=AnalyticsService(state.db, uid),
                )
                contexts._attach_rotation_handler(adapter, state, state.db, new_ctx, is_default=True)
                adopted = True
            else:
                new_ctx = contexts._build_context(state.db, config, uid, token, config.region)
                contexts._attach_rotation_handler(new_ctx.adapter, state, state.db, new_ctx, is_default=True)

            with state.context_lock:
                old_default = getattr(state, "default_context", None)
                state.config = config
                state.default_context = new_ctx
                state.default_credentials = default_key
                if (
                    old_default is not None
                    and old_default is not new_ctx
                    and old_default not in state.contexts.values()
                ):
                    old_default.retired = True
                    retired = getattr(state, "retired_contexts", None)
                    if retired is not None:
                        retired.append(old_default)
            resp_cache = getattr(state, "response_cache", None)
            if resp_cache is not None:
                resp_cache.clear()
        await contexts._drain_retired_contexts(state)
        return uid, config.region
    finally:
        if adapter is not None and not adopted:
            with anyio.CancelScope(shield=True), suppress(Exception):
                await adapter.close()


async def _issue_verified_key(
    state: Any,
    user_id: str,
    pass_token: str,
    region: str,
    label: str | None,
    *,
    bind_user: bool = False,
    scopes: list[str] | None = None,
    expires_at: str | None = None,
    rate_limit_rpm: int | None = None,
) -> tuple[str, str, str]:
    """Validate `(user_id, pass_token)` against Xiaomi Cloud, issue an API key, and warm a context."""
    adapter, canonical_uid, canonical_token, region = await _verify_xiaomi_adapter(
        state, user_id, pass_token, region, bind_user=bind_user
    )
    kept = False
    try:
        key = await anyio.to_thread.run_sync(
            lambda: _create_key_record(
                state.db,
                canonical_uid,
                canonical_token,
                region,
                label,
                scopes=scopes,
                expires_at=expires_at,
                rate_limit_rpm=rate_limit_rpm,
            )
        )
        key_id = api_key_id(key)

        # Serialize warm-context publication with revocation so a concurrent DELETE never misses it.
        def _publish_warm_context() -> bool:
            cache_key = contexts._context_cache_key(canonical_uid, canonical_token, region)
            with state.db._write_lock:
                row = state.db.api_key_row(key)
                if row is None or row["revoked"]:
                    return False
                with state.context_lock:
                    existing = state.contexts.get(cache_key)
                    if existing is not None:
                        existing.bound_key_ids.add(key_id)
                        return False
                    new_ctx = contexts.UserContext(
                        user_id=canonical_uid,
                        region=region,
                        adapter=adapter,
                        sync_service=SyncService(
                            adapter, state.db, state.config.default_lookback_days, state.config.sync_chunk_days
                        ),
                        query_service=AnalyticsService(state.db, canonical_uid),
                        bound_key_ids={key_id},
                    )
                    contexts._attach_rotation_handler(adapter, state, state.db, new_ctx)
                    state.contexts[cache_key] = new_ctx
                    contexts._evict_excess_contexts_locked(state)
                    return True

        kept = await anyio.to_thread.run_sync(_publish_warm_context)
    finally:
        if not kept:
            with anyio.CancelScope(shield=True), suppress(Exception):
                await adapter.close()
    await contexts._drain_retired_contexts(state)
    return key, canonical_uid, canonical_token


async def _maybe_save_first_default_account(
    state: Any, user_id: str, pass_token: str, region: str, *, source: str
) -> None:
    """Configure the local default account on first interactive login without replacing an existing one."""
    if getattr(state, "config", None) is None or state.config.mode != "not_configured":
        return
    async with state.default_setup_lock:
        if state.config.mode != "not_configured" or state.default_context is not None:
            return

        def configure_default():
            return save_default_account(user_id, pass_token, region, first_setup=True)

        try:
            config, uid, token = await anyio.to_thread.run_sync(configure_default)
        except Exception as exc:
            logger.warning("%s已签发 Key，但未保存默认配置 (%s)", source, type(exc).__name__)
        else:
            state.config = config
            if config.mode == "mi_fitness_cloud" and uid and token:
                default_key = contexts._context_cache_key(uid, token, config.region)
                with state.context_lock:
                    warm = state.contexts.get(default_key)
                    state.default_context = (
                        warm
                        if warm is not None
                        else contexts._build_context(state.db, config, uid, token, config.region)
                    )
                    if state.default_context.adapter is not None:
                        contexts._attach_rotation_handler(
                            state.default_context.adapter, state, state.db, state.default_context, is_default=True
                        )
                    state.default_credentials = default_key


@router.post("/api/auth/token-login")
async def token_login(body: TokenLoginRequest, request: Request) -> dict:
    """用小米 userId 与 passToken 验证并直接进入登录状态（保存为本机默认账号，不额外签发 API Key）。"""
    state = request.app.state
    _require_real_login(state)
    _require_default_access(request)
    adapter, canonical_uid, canonical_token, region = await _verify_xiaomi_adapter(
        state, body.user_id, body.pass_token, body.region, bind_user=True
    )
    active_uid, active_region = await _activate_default_account(
        state, canonical_uid, canonical_token, region, adapter=adapter
    )
    return {
        "status": "ok",
        "logged_in": True,
        "user_id": active_uid,
        "region": active_region,
        "message": "已验证并保存本机默认登录。已运行的 MCP 客户端需重启才能切换账号。",
    }


@router.post("/api/auth/keys")
async def create_key(body: CreateKeyRequest, request: Request) -> dict:
    """用小米凭据换取 API Key（默认只读）。会真实登录一次验证凭据有效性。"""
    state = request.app.state
    _require_real_login(state)
    region = _normalize_region(body.region)
    scopes = contexts.normalize_requested_scopes(body.scopes)
    expires_at = contexts.parse_key_expiry(body.expires_at, body.expires_in_days)
    rate_limit_rpm = contexts.normalize_rate_limit(body.rate_limit_rpm)
    key, canonical_uid, _ = await _issue_verified_key(
        state,
        body.user_id,
        body.pass_token,
        region,
        body.label,
        scopes=scopes,
        expires_at=expires_at,
        rate_limit_rpm=rate_limit_rpm,
    )
    return {
        "api_key": key,
        "user_id": canonical_uid,
        "region": region,
        "label": body.label,
        "scopes": scopes,
        "expires_at": expires_at,
        "rate_limit_rpm": rate_limit_rpm,
        "note": "完整 Key 只显示这一次，请妥善保存",
    }


@router.post("/api/auth/keys/from-session")
async def create_key_from_session(body: CreateSessionKeyRequest, request: Request) -> dict:
    """使用当前已登录的本机默认账号直接签发受限外部 API Key（默认只读，无需重复提交 passToken）。"""
    state = request.app.state
    _require_real_login(state)
    _require_default_access(request)
    scopes = contexts.normalize_requested_scopes(body.scopes)
    expires_at = contexts.parse_key_expiry(body.expires_at, body.expires_in_days)
    rate_limit_rpm = contexts.normalize_rate_limit(body.rate_limit_rpm)

    with state.context_lock:
        default_ctx = getattr(state, "default_context", None)
        default_creds = getattr(state, "default_credentials", None)
    if default_ctx is not None and default_creds is not None:
        uid, pass_token, region = default_creds
    else:
        cfg, uid, pass_token = await anyio.to_thread.run_sync(contexts.load_default_account)
        region = cfg.region
    if not uid or not pass_token:
        raise HTTPException(status_code=409, detail="当前未登录小米账号，请先扫码、密码或 passToken 登录")

    key = await anyio.to_thread.run_sync(
        lambda: _create_key_record(
            state.db,
            uid,
            pass_token,
            region,
            body.label,
            scopes=scopes,
            expires_at=expires_at,
            rate_limit_rpm=rate_limit_rpm,
        )
    )
    key_id = api_key_id(key)

    def _bind_session_key() -> None:
        secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
        with state.db._write_lock:
            row = state.db.api_key_row(key)
            if row is None or row["revoked"] or row["user_id"] != uid:
                return
            with state.context_lock:
                cur_default = getattr(state, "default_context", None)
                cur_creds = getattr(state, "default_credentials", None)
                if cur_default is not None and cur_default is default_ctx and cur_creds is not None:
                    cur_uid, cur_token, _ = cur_creds
                    if cur_uid == uid:
                        if cur_token != pass_token and contexts.store_api_key_secret(key_id, cur_token) and secret_cache is not None:
                            secret_cache.set(key_id, cur_token, contexts.API_KEY_SECRET_TTL_SECONDS)
                        cur_default.bound_key_ids.add(key_id)

    if default_ctx is not None:
        await anyio.to_thread.run_sync(_bind_session_key)
    return {
        "api_key": key,
        "user_id": uid,
        "region": region,
        "label": body.label,
        "scopes": scopes,
        "expires_at": expires_at,
        "rate_limit_rpm": rate_limit_rpm,
        "note": "完整 Key 只显示这一次，请妥善保存",
    }


@router.post("/api/auth/login")
async def password_login(body: PasswordLoginRequest, request: Request) -> dict:
    """用小米账号密码登录换取 passToken 并签发 API Key（密码不落盘、不记录日志）。"""
    state = request.app.state
    _require_real_login(state)
    if not body.issue_key:
        _require_default_access(request)
    region = _normalize_region(body.region)
    # Validate local API key policy before consuming login budget/verification sessions or calling upstream.
    if body.issue_key:
        scopes = contexts.normalize_requested_scopes(body.scopes)
        expires_at = contexts.parse_key_expiry(body.expires_at, body.expires_in_days)
        rate_limit_rpm = contexts.normalize_rate_limit(body.rate_limit_rpm)
    else:
        scopes = expires_at = rate_limit_rpm = None
    # Reserve before awaiting so concurrent failures cannot bypass the budget.
    now = time.monotonic()
    attempts = state.login_attempts
    for key, bucket in list(attempts.items()):
        for token, failed_at in list(bucket.items()):
            if failed_at is not None and now - failed_at >= 900:
                del bucket[token]
        if not bucket:
            del attempts[key]
    identity = hashlib.sha256(body.username.strip().casefold().encode()).digest()
    client_host = request.client.host if request.client else None
    normalized_host = "loopback" if client_host in ("127.0.0.1", "::1") else client_host
    key = (normalized_host, identity)
    sessions = state.login_verifications
    owner = (key, region, hashlib.sha256(request.headers.get("x-api-key", "").encode()).digest())
    bucket = attempts.setdefault(key, {})
    if len(bucket) >= 5:
        oldest = min((t for t in bucket.values() if t is not None), default=now)
        delay = max(1, math.ceil(oldest + 900 - now))
        raise HTTPException(429, "登录失败次数过多，请稍后再试", headers={"Retry-After": str(delay)})
    continuation = None
    if body.verification_id:
        # Consume before awaiting. A stale, foreign or reused handle never starts a new login.
        saved = sessions.get(body.verification_id)
        if saved and now >= saved[0]:
            sessions.pop(body.verification_id, None)
            saved = None
        if not saved or saved[1] != owner:
            raise HTTPException(409, "验证会话已过期或账号、区域已变化，请重新登录。")
        continuation = sessions.pop(body.verification_id)[2]
    token = object()
    bucket[token] = None
    try:
        result = await login_with_password(
            body.username,
            body.password,
            continuation=continuation,
            timeout=state.config.http_timeout_seconds,
        )
    except PasswordLoginError as exc:
        if exc.code in ("invalid_credentials", "login_rejected", "invalid_input"):
            bucket[token] = time.monotonic()
        if exc.code in ("invalid_credentials", "login_rejected"):
            raise HTTPException(400, "登录未通过，请检查账号和密码或改用扫码") from None
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    finally:
        if bucket.get(token) is None:
            bucket.pop(token, None)
        if not bucket:
            attempts.pop(key, None)

    if result.status != "ok":
        response = {
            "status": result.status,
            "message": result.message,
            "verification_url": result.verification_url,
        }
        if result.status == "verification_required" and result.continuation is not None:
            if body.verification_id:
                raise HTTPException(409, "小米仍要求二次验证，请核对账号和网络出口，稍后重试或改用扫码。")
            now_mono = time.monotonic()
            for old_handle, entry in list(sessions.items()):
                if now_mono >= entry[0] or entry[1] == owner:
                    sessions.pop(old_handle, None)
            if len(sessions) >= 20:
                raise HTTPException(429, "待验证会话过多，请稍后重试。")
            handle = secrets.token_urlsafe(32)
            sessions[handle] = (now_mono + 300, owner, result.continuation)
            asyncio.get_running_loop().call_later(300, sessions.pop, handle, None)
            response["verification_id"] = handle
        return response

    for token, timestamp in list(bucket.items()):
        if timestamp is not None:
            del bucket[token]
    if not bucket:
        attempts.pop(key, None)
    if not result.user_id or not result.pass_token:
        raise HTTPException(502, "小米登录未返回完整凭据，请稍后重试或改用扫码")
    if not body.issue_key:
        adapter, canonical_uid, canonical_token, active_region = await _verify_xiaomi_adapter(
            state, result.user_id, result.pass_token, region, bind_user=True
        )
        active_uid, active_region = await _activate_default_account(
            state, canonical_uid, canonical_token, active_region, adapter=adapter
        )
        return {
            "status": "ok",
            "logged_in": True,
            "user_id": active_uid,
            "region": active_region,
            "message": "已登录小米账号。已运行的 MCP 客户端需重启才能切换账号。",
        }
    label = (body.label or "").strip() or "password-login"
    key, canonical_uid, canonical_token = await _issue_verified_key(
        state,
        result.user_id,
        result.pass_token,
        region,
        label,
        bind_user=True,
        scopes=scopes,
        expires_at=expires_at,
        rate_limit_rpm=rate_limit_rpm,
    )
    await _maybe_save_first_default_account(
        state, canonical_uid, canonical_token, region, source="账号密码登录"
    )
    return {
        "status": "ok",
        "api_key": key,
        "user_id": canonical_uid,
        "region": region,
        "label": label,
        "scopes": scopes,
        "expires_at": expires_at,
        "rate_limit_rpm": rate_limit_rpm,
        "note": "完整 Key 只显示这一次，请妥善保存",
    }


@router.get("/api/auth/keys")
def list_keys(request: Request) -> dict:
    with request.app.state.db._get_connection() as conn:
        pending = pending_credential_migrations(conn)
        rows = conn.execute(
            "SELECT key, label, user_id, region, created_at, last_used_at, revoked, scopes, expires_at, rate_limit_rpm "
            "FROM api_keys ORDER BY created_at DESC"
        ).fetchall()
    listing = _listing(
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
                "scopes": sorted(contexts.parse_key_scopes(r["scopes"])),
                "expires_at": r["expires_at"],
                "rate_limit_rpm": r["rate_limit_rpm"],
            }
            for r in rows
        ]
    )
    return {**listing, "pending_credential_migrations": pending}


@router.delete("/api/auth/keys/{key_prefix}")
async def revoke_key(key_prefix: str, request: Request) -> dict:
    """按前缀吊销。前缀至少 12 位，且必须唯一匹配，避免 `mif_` 一次吊销全部 Key。"""
    cleaned_prefix = key_prefix.strip().rstrip("…").rstrip(".")
    if len(cleaned_prefix) < 12:
        raise HTTPException(status_code=400, detail="前缀至少 12 位（mif_sk_ 之后再取几位）")
    key_prefix = cleaned_prefix
    state = request.app.state
    db = state.db

    def _revoke_sync() -> tuple[str, list[contexts.UserContext]]:
        # Serialize revocation with cross-process rotation (auth.lock -> db._write_lock -> context_lock).
        with contexts.file_lock(db.db_path.with_name(f"{db.db_path.name}.auth.lock")), db._write_lock:
            with db._get_connection() as conn:
                begin_write(conn)
                try:
                    active_rows = conn.execute(
                        "SELECT key, user_id, pass_token, region FROM api_keys WHERE revoked = 0"
                    ).fetchall()
                    identifier = api_key_id(key_prefix)
                    matches = [
                        r for r in active_rows
                        if r["key"][:16].startswith(key_prefix) or r["key"] == identifier
                    ]
                    if not matches:
                        conn.rollback()
                        raise HTTPException(status_code=404, detail="没有匹配的 Key")
                    if len(matches) > 1:
                        conn.rollback()
                        raise HTTPException(status_code=409, detail="前缀匹配了多个 Key，请提供更长的前缀")
                    target = matches[0]
                    target_key = target["key"]
                    if target["pass_token"]:
                        mark_secret_cleanup(conn)
                    conn.execute(
                        "UPDATE api_keys SET revoked = 1, pass_token = '' WHERE key = ?",
                        (target_key,),
                    )
                    conn.commit()
                    if target["pass_token"]:
                        try:
                            finish_secret_cleanup(conn)
                        except RuntimeError:
                            logger.warning("已吊销旧 Key，WAL 清理待重试。请关闭其他连接并重启。")
                except BaseException:
                    with suppress(Exception):
                        if conn.in_transaction:
                            conn.rollback()
                    raise
            remaining_rows = [
                r
                for r in active_rows
                if r["key"] != target_key
                and r["user_id"] == target["user_id"]
                and r["region"] == target["region"]
            ]

            secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
            revoked_token: str | None = None
            if secret_cache is not None:
                hit, cached = secret_cache.get(target_key)
                if hit:
                    revoked_token = cached
            if not revoked_token:
                revoked_token = contexts.load_api_key_secret(target_key) or target["pass_token"] or None

            contexts.delete_api_key_secret(target_key)
            if secret_cache is not None:
                secret_cache.delete(target_key)

            # Read sibling secrets under db._write_lock (never under state.context_lock)
            # so manually seeded contexts with empty bound_key_ids still evict safely without races.
            other_tokens: set[str] = set()
            if revoked_token:
                for other in remaining_rows:
                    hit, token = secret_cache.get(other["key"]) if secret_cache is not None else (False, None)
                    other_tokens.add(
                        token if hit else contexts.load_api_key_secret(other["key"]) or other["pass_token"]
                    )

            evicted: list[contexts.UserContext] = []
            cached_contexts = getattr(state, "contexts", None)
            lock = getattr(state, "context_lock", None)
            if lock is not None:
                with lock:
                    touched = getattr(state, "key_last_touched", None)
                    if touched is not None:
                        touched.pop(target_key, None)
                    rate_buckets = getattr(state, "key_rate_buckets", None)
                    if rate_buckets is not None:
                        rate_buckets.pop(target_key, None)
                    default_ctx = getattr(state, "default_context", None)
                    if default_ctx is not None:
                        default_ctx.bound_key_ids.discard(target_key)
                    if cached_contexts is not None:
                        for ck, ctx_val in list(cached_contexts.items()):
                            if target_key in ctx_val.bound_key_ids:
                                ctx_val.bound_key_ids.discard(target_key)
                                if not ctx_val.bound_key_ids and ctx_val is not default_ctx:
                                    cached_contexts.pop(ck, None)
                                    ctx_val.retired = True
                                    evicted.append(ctx_val)
                        if revoked_token and revoked_token not in other_tokens:
                            ck_legacy = contexts._context_cache_key(
                                target["user_id"], revoked_token, target["region"]
                            )
                            legacy_ctx = cached_contexts.get(ck_legacy)
                            if (
                                legacy_ctx is not None
                                and not legacy_ctx.bound_key_ids
                                and legacy_ctx is not default_ctx
                            ):
                                cached_contexts.pop(ck_legacy, None)
                                legacy_ctx.retired = True
                                evicted.append(legacy_ctx)
            return target_key, evicted

    try:
        revoked_key, evicted_contexts = await anyio.to_thread.run_sync(_revoke_sync)
    except FileLockBusyError:
        raise HTTPException(status_code=503, detail="凭据锁忙，请稍后重试") from None
    await contexts._close_contexts(state, evicted_contexts)
    await contexts._drain_retired_contexts(state)
    return {"status": "ok", "revoked": [_mask(revoked_key)]}


# ---------------------------------------------------------------- 扫码登录


def _parse_login_payload(text: str) -> dict:
    if text.startswith(LOGIN_PREFIX):
        text = text[len(LOGIN_PREFIX) :]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("小米登录响应须为 JSON 对象")
    return parsed


def _qr_session_expired(sess: dict, *, now_wall: float | None = None, now_mono: float | None = None) -> bool:
    exp_mono = sess.get("expires_at_mono")
    if exp_mono is not None:
        return (time.monotonic() if now_mono is None else now_mono) > exp_mono
    return (time.time() if now_wall is None else now_wall) - sess["created_at"] > sess["expires_in"] + 10


async def _prune_qr_sessions(sessions: dict[str, dict]) -> None:
    now_wall = time.time()
    now_mono = time.monotonic()
    for token, sess in list(sessions.items()):
        if sess.get("polling") or sess["status"] == "issuing":
            continue
        if _qr_session_expired(sess, now_wall=now_wall, now_mono=now_mono):
            sessions.pop(token, None)
            await _close_qr(sess)
    # Reclaim already-terminal sessions before rejecting new QR starts with 429.
    if len(sessions) >= QR_MAX_SESSIONS:
        for token, sess in list(sessions.items()):
            if len(sessions) < QR_MAX_SESSIONS:
                break
            if sess.get("status") in ("confirmed", "expired") and not sess.get("polling"):
                sessions.pop(token, None)
                await _close_qr(sess)
    if len(sessions) >= QR_MAX_SESSIONS:
        raise HTTPException(429, "扫码会话过多，请稍后再试")


def _check_ticket_region(
    data: dict, urls: tuple[str, ...], region: str, *, allow_unconfirmed_region: bool = False
) -> bool:
    # ak identifies a route, not a country. Never translate it into the requested region.
    aliases = {"sgp": "sg", "in": "i2", "ak": "ak"}
    raw_dc = data.get("dc")
    if raw_dc is not None and not isinstance(raw_dc, str):
        raise ValueError("invalid ticket dc")
    codes = [raw_dc] if isinstance(raw_dc, str) and raw_dc.strip() else []
    for url in urls:
        parts = urlsplit(url)
        for name, values in parse_qs(parts.query, keep_blank_values=True).items():
            if name.lower() == "dc":
                codes.extend(v for v in values if v.strip())
        labels = (parts.hostname or "").split(".")[:-2]
        codes.extend(label for label in labels if label in aliases or label in KNOWN_REGIONS)
    normalized = {aliases.get(c.strip().lower(), c.strip().lower()) for c in codes if c.strip()}
    if region in KNOWN_REGIONS and normalized == {region}:
        return True
    if region in KNOWN_REGIONS and len(normalized) <= 1 and normalized.isdisjoint(KNOWN_REGIONS):
        if allow_unconfirmed_region:
            return False
        raise HTTPException(409, "无法确认票据区域，请检查代理 / VPN 出口，或选择「代理兼容扫码」或密码登录。")
    if len(normalized) > 1:
        reason = "小米扫码票据中的区域信息冲突"
    elif region in KNOWN_REGIONS and normalized and normalized.issubset(KNOWN_REGIONS):
        reason = f"小米扫码票据为 {next(iter(normalized))}，与所选区域 {region} 不符"
    else:
        reason = "无法确认小米扫码票据的区域"
    raise HTTPException(409, f"{reason}。请核对账号区域，并检查服务端的代理 / VPN 出口，或改用密码登录。")


def _check_qr_storage() -> None:
    """Reject known unusable stores before requesting a ticket; never prompt or write a probe secret."""
    if secret_vault_configured():
        try:
            load_secret("qr_storage_probe", strict=True)
        except Exception:
            raise HTTPException(503, "加密凭据库不可读。请核对原主密钥、MI_FITNESS_SECRET_KEY_FILE 和文件权限，不要覆盖已有密钥。") from None
        return

    if problem := web_keyring_problem():
        raise HTTPException(503, problem)


@router.post("/api/auth/qr/preflight")
async def qr_preflight(request: Request) -> dict:
    """Exercise the same Origin, key and admin checks as start without requesting a ticket."""
    _require_real_login(request.app.state)
    await anyio.to_thread.run_sync(_check_qr_storage)
    transport = "trusted_proxy" if contexts._trusted_tls_proxy(request) else request.url.scheme
    return {"ready": True, "transport": transport}


@router.post("/api/auth/qr/start")
async def qr_start(
    request: Request,
    region: str = "cn",
    allow_unconfirmed_region: bool = False,
    issue_key: bool = True,
    grant_sync: bool = False,
) -> dict:
    """生成小米扫码登录二维码（sid=xiaomiio，与米家/小米账号 App 扫码兼容）。"""
    state = request.app.state
    _require_real_login(state)
    if not issue_key:
        _require_default_access(request)
    region = _normalize_region(region)
    await anyio.to_thread.run_sync(_check_qr_storage)
    await _prune_qr_sessions(state.qr_sessions)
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
    session: dict[str, Any] = {}
    try:
        session["device_id"] = await anyio.to_thread.run_sync(_login_device_id)
        client = _get_qr_http_client(session)
        resp = await client.get(LOGIN_URL_ENDPOINT, params=params)
        if resp.status_code != 200:
            raise HTTPException(502, "小米登录服务未返回扫码票据，请检查网络和代理设置")
        data = _parse_login_payload(resp.text)
        if "qr" not in data or "lp" not in data:
            raise HTTPException(status_code=502, detail="小米未返回完整二维码")
        timeout = data.get("timeout", 300)
        if type(timeout) not in (int, str):
            raise ValueError("invalid expiry")
        expires_in = int(timeout)
        issued_at = time.monotonic()
        poll_url = xiaomi_https_url(data["lp"])
        login_url = data.get("loginUrl", "") or ""
        if login_url:
            login_url = xiaomi_https_url(login_url)
        qr_url = xiaomi_https_url(data["qr"])
        region_verified = _check_ticket_region(
            data, (login_url, poll_url, qr_url), region, allow_unconfirmed_region=allow_unconfirmed_region
        )
        if not 0 < expires_in <= 3600:
            raise ValueError("invalid expiry")
        try:
            qr_resp = await client.get(qr_url)
            qr_resp.raise_for_status()
        except httpx.HTTPError:
            raise HTTPException(502, "已取票，但从小米下载二维码图片失败，请检查网络后重新生成") from None
        if not qr_resp.content or len(qr_resp.content) > 2 * 1024 * 1024:
            raise HTTPException(502, "已取票，但二维码图片为空或过大，请重新生成")
        expires_in -= int(time.monotonic() - issued_at)
        if expires_in <= 0:
            raise HTTPException(502, "已取票，但下载图片时二维码已过期，请重新生成")
        await _prune_qr_sessions(state.qr_sessions)
        session.update(
            lp=poll_url,
            region=region,
            region_verified=region_verified,
            issue_key=issue_key,
            grant_sync=bool(grant_sync) if issue_key else False,
            created_at=time.time(),
            expires_at_mono=time.monotonic() + expires_in + 10,
            expires_in=expires_in,
            status="waiting",
            png=qr_resp.content,
        )
    except ProxyConfigurationError as exc:
        raise HTTPException(503, str(exc)) from None
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="请求小米登录服务失败") from exc
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise HTTPException(status_code=502, detail="小米返回了意外的登录响应") from exc
    finally:
        if "status" not in session:
            with anyio.CancelScope(shield=True):
                await _close_qr(session)

    token = uuid.uuid4().hex
    state.qr_sessions[token] = session
    return {
        "qr_token": token,
        "region_verified": region_verified,
        "qr_image": f"/api/auth/qr/{token}.png",
        "login_url": login_url,
        "expires_in": expires_in,
        "instruction": "手机打开「设置 / 小米账号」扫一扫，在手机上确认。",
    }


@router.get("/api/auth/qr/{token}.png")
async def qr_png(token: str, request: Request) -> Response:
    sess = request.app.state.qr_sessions.get(token)
    if sess is None or sess.get("status") == "expired" or _qr_session_expired(sess):
        raise HTTPException(status_code=404, detail="二维码不存在或已过期")
    png = sess.get("png")
    if png is None:
        raise HTTPException(status_code=404, detail="二维码不存在或已过期")
    return Response(content=png, media_type="image/png")


@router.post("/api/auth/qr/cancel")
async def qr_cancel(request: Request, token: str = Body(embed=True, min_length=1, max_length=64)) -> dict:
    """撤销尚未确认的票据；已进入提交阶段的登录不再撤销。"""
    state = request.app.state
    _require_real_login(state)
    sess = state.qr_sessions.get(token)
    if sess is None:
        return {"status": "expired"}
    if not sess.get("issue_key", True):
        _require_default_access(request)
    if sess["status"] in ("issuing", "confirmed"):
        return {"status": sess["status"]}
    sess["status"] = "expired"
    state.qr_sessions.pop(token)
    await _close_qr(sess)
    return {"status": "expired"}


@router.get("/api/auth/qr/poll")
async def qr_poll(token: str, request: Request) -> dict:
    state = request.app.state
    _require_real_login(state)
    sess = state.qr_sessions.get(token)
    if sess is None:
        raise HTTPException(status_code=404, detail="Unknown qr_token")
    if not sess.get("issue_key", True):
        _require_default_access(request)
    if sess["status"] == "expired":
        return {"status": "expired"}
    if sess["status"] == "confirmed":
        # Key 只在确认那一次返回，之后再轮询不会重复泄露
        return {"status": "confirmed", "user_id": sess.get("user_id"), "api_key": None}
    if sess.get("polling") or sess["status"] == "issuing":
        return {"status": "waiting"}
    if _qr_session_expired(sess):
        sess["status"] = "expired"
        await _close_qr(sess)
        return {"status": "expired"}

    sess["polling"] = True
    try:
        client = _get_qr_http_client(sess)
        resp = await client.get(sess["lp"], timeout=15)
        # During a long poll the browser may cancel the ticket, or its grace period may end.
        if sess["status"] == "expired" or _qr_session_expired(sess):
            sess["status"] = "expired"
            await _close_qr(sess)
            return {"status": "expired"}
        if resp.status_code in (204, 408):
            return {"status": "waiting"}
        if resp.status_code != 200:
            raise HTTPException(502, "小米扫码轮询异常，请检查网络和代理设置")
        body = _parse_login_payload(resp.text)
    except httpx.ReadTimeout:
        return {"status": sess["status"]}
    except ProxyConfigurationError as exc:
        raise HTTPException(503, str(exc)) from None
    except httpx.HTTPError:
        if sess["status"] == "expired":
            return {"status": "expired"}
        raise HTTPException(502, "无法连接小米扫码服务，请检查网络和代理设置") from None
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="小米返回了意外的登录响应") from exc
    finally:
        sess.pop("polling", None)
    code = body.get("code")
    if type(code) is int and code != 0:
        return {"status": "waiting"}
    user_id = _normalize_xiaomi_user_id(body.get("userId"))
    raw_pass_token = body.get("passToken")
    pass_token = raw_pass_token.strip() if isinstance(raw_pass_token, str) else ""
    if type(code) is not int or not user_id or not pass_token:
        sess["status"] = "expired"
        await _close_qr(sess)
        raise HTTPException(502, "扫码未获得完整登录结果，未保存登录")
    verify_session = sess.get("region_verified") is False
    sess["status"] = "issuing"
    issue_key = sess.get("issue_key", True)
    try:
        with anyio.CancelScope(shield=True):
            if not issue_key:
                verified_adapter = None
                if verify_session:
                    verified_adapter, user_id, pass_token, active_region = await _verify_xiaomi_adapter(
                        state, user_id, pass_token, sess["region"], bind_user=True
                    )
                else:
                    active_region = sess["region"]
                user_id, active_region = await _activate_default_account(
                    state, user_id, pass_token, active_region, adapter=verified_adapter
                )
                sess.update(status="confirmed", user_id=user_id)
                await _close_qr(sess)
                return {
                    "status": "confirmed",
                    "logged_in": True,
                    "api_key": None,
                    "user_id": user_id,
                    "region": active_region,
                }
            issued_scopes = ["read", "sync"] if sess.get("grant_sync") else ["read"]
            if verify_session:
                if sess.get("grant_sync"):
                    key, user_id, pass_token = await _issue_verified_key(
                        state, user_id, pass_token, sess["region"], "qr-login",
                        bind_user=True, scopes=issued_scopes,
                    )
                else:
                    key, user_id, pass_token = await _issue_verified_key(
                        state, user_id, pass_token, sess["region"], "qr-login", bind_user=True
                    )
            else:
                if sess.get("grant_sync"):
                    key = await anyio.to_thread.run_sync(
                        lambda: _create_key_record(
                            state.db, user_id, pass_token, sess["region"], "qr-login",
                            scopes=issued_scopes,
                        )
                    )
                else:
                    key = await anyio.to_thread.run_sync(
                        lambda: _create_key_record(state.db, user_id, pass_token, sess["region"], "qr-login")
                    )
            sess.update(status="confirmed", user_id=user_id)
            await _close_qr(sess)
            await _maybe_save_first_default_account(state, user_id, pass_token, sess["region"], source="扫码")
    except Exception:
        sess["status"] = "expired"
        with anyio.CancelScope(shield=True):
            await _close_qr(sess)
        raise
    return {"status": "confirmed", "api_key": key, "user_id": user_id, "scopes": issued_scopes, "region": sess["region"]}
