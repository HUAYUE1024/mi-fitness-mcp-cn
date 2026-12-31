"""Shared HTTP account, authentication and database lifecycle."""

import asyncio
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
from fastapi import FastAPI, Header, HTTPException, Request

from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.auth import load_default_account, persist_default_token_rotation
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.constants import DATA_TYPES, HEALTH_CONTEXT_METRICS
from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.security import (
    LOOPBACK_HOSTS,
    FileLockBusyError,
    api_key_id,
    delete_api_key_secret,
    file_lock,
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
    retry_pending_secret_cleanup,
)

logger = logging.getLogger(__name__)
_DEFAULT_DELETE_API_KEY_SECRET = delete_api_key_secret
MAX_USER_CONTEXTS = 64
API_KEY_SECRET_TTL_SECONDS = 300.0
LAST_USED_TOUCH_INTERVAL_SECONDS = 60.0
WAL_CLEANUP_RETRY_INTERVAL_SECONDS = 300.0
DEFAULT_API_KEY_SCOPES: tuple[str, ...] = ("read",)
ALLOWED_KEY_SCOPES: frozenset[str] = frozenset(
    {"read", "sync", *(f"read:{dt}" for dt in DATA_TYPES)}
)
MAX_API_KEY_EXPIRY_DAYS = 3650
MAX_API_KEY_RPM = 6000
_API_CACHE_MAX_BYTES = 16 * 1024 * 1024
_API_CACHE_MAX_ENTRY_BYTES = 512 * 1024
_DASHBOARD_SESSION_COOKIE = "mif_dash_session"
_DASHBOARD_MAX_SESSIONS = 16
_DASHBOARD_SESSION_TTL_SECONDS = 86400.0
_DASHBOARD_UNLOCK_WINDOW_SECONDS = 300.0
_DASHBOARD_UNLOCK_MAX_FAILS = 10
_LOCAL_DASHBOARD_TOKEN: str | None = None


def enable_local_dashboard_session() -> str:
    """Enable a per-launch unlock secret, not blanket trust of local HTML clients."""
    global _LOCAL_DASHBOARD_TOKEN
    _LOCAL_DASHBOARD_TOKEN = "mif_ses_" + secrets.token_urlsafe(24)
    return _LOCAL_DASHBOARD_TOKEN


def clear_local_dashboard_session() -> None:
    global _LOCAL_DASHBOARD_TOKEN
    _LOCAL_DASHBOARD_TOKEN = None


def local_dashboard_token() -> str | None:
    return _LOCAL_DASHBOARD_TOKEN


def _has_valid_dashboard_session(request: Request) -> bool:
    if not _LOCAL_DASHBOARD_TOKEN or not _direct_local(request):
        return False
    cookie = request.cookies.get(_DASHBOARD_SESSION_COOKIE)
    if not cookie:
        return False
    state = request.app.state
    with state.context_lock:
        return state.dashboard_sessions.get(cookie, 0) > time.monotonic()


def _issue_dashboard_session(state: Any) -> str:
    now = time.monotonic()
    sid = secrets.token_urlsafe(32)
    with state.context_lock:
        sessions = state.dashboard_sessions
        for old_sid, exp in list(sessions.items()):
            if exp <= now:
                sessions.pop(old_sid)
        while len(sessions) >= _DASHBOARD_MAX_SESSIONS:
            sessions.pop(min(sessions, key=sessions.get))
        sessions[sid] = now + _DASHBOARD_SESSION_TTL_SECONDS
    return sid


def _revoke_dashboard_session(request: Request) -> None:
    state = request.app.state
    with state.context_lock:
        state.dashboard_sessions.pop(request.cookies.get(_DASHBOARD_SESSION_COOKIE), None)


def _verify_dashboard_unlock_token(request: Request, candidate: str) -> None:
    expected = _LOCAL_DASHBOARD_TOKEN
    if not expected or not _direct_local(request):
        raise HTTPException(status_code=403, detail="当前服务未启用本机仪表盘解锁会话")
    state = request.app.state
    now = time.monotonic()
    with state.context_lock:
        attempts = state.dashboard_unlock_attempts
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


@dataclass(slots=True, frozen=True)
class _CachedPayload:
    raw: bytes | None
    gz: bytes | None
    etag: str
    weight: int


@dataclass(slots=True, frozen=True)
class _WeightedCacheValue:
    value: Any
    weight: int


def _api_entry_weight(payload: Any) -> int:
    if isinstance(payload, (_CachedPayload, _WeightedCacheValue)):
        size = payload.weight
    elif isinstance(payload, (bytes, bytearray)):
        size = len(payload)
    else:
        size = len(str(payload).encode("utf-8"))
    if size > _API_CACHE_MAX_ENTRY_BYTES:
        return _API_CACHE_MAX_BYTES + 1
    return max(1, size)


def _new_response_cache() -> TTLCache:
    return TTLCache("api_json", copy_on_read=False, budget=(_API_CACHE_MAX_BYTES, _api_entry_weight))


def _context_cache_key(user_id: str, pass_token: str, region: str) -> tuple[str, str, str]:
    return (user_id, pass_token, region)


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept.lower()


def parse_key_scopes(raw: Any) -> frozenset[str]:
    """Parse stored JSON scopes fail-closed (invalid data grants zero scopes)."""
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(s for s in raw if isinstance(s, str) and s in ALLOWED_KEY_SCOPES)
    if not isinstance(raw, str) or not raw.strip():
        return frozenset()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(parsed, list):
        return frozenset()
    return frozenset(s for s in parsed if isinstance(s, str) and s in ALLOWED_KEY_SCOPES)


def normalize_requested_scopes(scopes: list[str] | None) -> list[str]:
    """Validate requested API key scopes; defaults strictly to read-only ['read']."""
    if scopes is None:
        return list(DEFAULT_API_KEY_SCOPES)
    if not scopes:
        raise HTTPException(status_code=400, detail="scopes 不能为空；默认只读请省略或传 ['read']")
    cleaned: list[str] = []
    unknown: list[str] = []
    for item in scopes:
        if not isinstance(item, str):
            raise HTTPException(status_code=400, detail="scopes 项必须为字符串")
        s = item.strip()
        if s not in ALLOWED_KEY_SCOPES:
            unknown.append(s)
        elif s not in cleaned:
            cleaned.append(s)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的 scope: {', '.join(unknown)}；可选 {', '.join(sorted(ALLOWED_KEY_SCOPES))}",
        )
    return cleaned


def _expiry_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_key_expiry(expires_at: str | None, expires_in_days: int | None) -> str | None:
    """Resolve optional API key expiration to a UTC ISO-8601 timestamp."""
    if expires_at is not None and expires_in_days is not None:
        raise HTTPException(status_code=400, detail="expires_at 与 expires_in_days 不能同时传入")
    if expires_in_days is not None:
        if type(expires_in_days) is not int or not 1 <= expires_in_days <= MAX_API_KEY_EXPIRY_DAYS:
            raise HTTPException(
                status_code=400,
                detail=f"expires_in_days 必须是 1 至 {MAX_API_KEY_EXPIRY_DAYS} 之间的整数",
            )
        return (datetime.now(UTC) + timedelta(days=expires_in_days)).isoformat()
    if expires_at is None:
        return None
    raw = expires_at.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="expires_at 不能为空；不设过期请省略或传 null")
    try:
        dt = _expiry_utc(raw)
    except (ValueError, OverflowError):
        raise HTTPException(status_code=400, detail="expires_at 必须是有效的 ISO-8601 时间") from None
    if dt <= datetime.now(UTC):
        raise HTTPException(status_code=400, detail="expires_at 必须晚于当前时间")
    return dt.isoformat()


def normalize_rate_limit(rate_limit_rpm: int | None) -> int | None:
    if rate_limit_rpm is None:
        return None
    if type(rate_limit_rpm) is not int or not 1 <= rate_limit_rpm <= MAX_API_KEY_RPM:
        raise HTTPException(
            status_code=400,
            detail=f"rate_limit_rpm 必须是 1 至 {MAX_API_KEY_RPM} 之间的整数",
        )
    return rate_limit_rpm


def _is_key_expired(row: dict[str, Any]) -> bool:
    raw = row.get("expires_at")
    if raw is None:
        return False
    try:
        return not isinstance(raw, str) or datetime.now(UTC) >= _expiry_utc(raw)
    except (ValueError, OverflowError):
        return True  # Only SQL NULL means no expiration.


def _check_key_rate_limit(state: Any, identifier: str, rpm: Any) -> None:
    if rpm is None:
        return
    if type(rpm) is not int or rpm <= 0:
        raise HTTPException(status_code=403, detail="API Key 限流配置异常，已拒绝访问")
    now = time.monotonic()
    with state.context_lock:
        buckets = getattr(state, "key_rate_buckets", None)
        if buckets is None:
            state.key_rate_buckets = buckets = {}
        if len(buckets) > 128:
            for k in [key for key, dq in buckets.items() if not dq or now - dq[-1] >= 60.0]:
                buckets.pop(k, None)
        hits = buckets.get(identifier)
        if hits is None:
            hits = deque()
            buckets[identifier] = hits
        while hits and now - hits[0] >= 60.0:
            hits.popleft()
        if len(hits) >= rpm:
            retry_after = max(1, int(60.0 - (now - hits[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="API Key 请求过于频繁，已触发限流",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now)


def require_key_scopes(
    request: Request,
    *required: str,
    allow_read_all: bool = False,
) -> None:
    """Enforce API key scopes fail-closed for DB-issued X-API-Key requests."""
    row = getattr(request.state, "_api_key_row", None)
    if row is None:
        # Static env key, unlocked local dashboard session, or explicitly trusted loopback.
        return
    scopes = parse_key_scopes(row.get("scopes"))
    if allow_read_all and "read" in scopes:
        return
    missing = [s for s in required if s not in scopes]
    if missing:
        raise HTTPException(
            status_code=403,
            detail=f"API Key 权限不足，缺少 scope: {', '.join(missing)}",
        )


def require_report_scopes(
    request: Request, metrics: list[str] | None, *, chart_metric: str | None = None
) -> None:
    row = getattr(request.state, "_api_key_row", None)
    if row is None:
        return
    scopes = parse_key_scopes(row.get("scopes"))
    if "read" in scopes:
        return
    if metrics is None and chart_metric and chart_metric != "all":
        from mi_fitness_mcp.services.analytics import _CHART_GROUP

        group = _CHART_GROUP.get(chart_metric)
        wanted = [group] if group else []
    else:
        wanted = list(HEALTH_CONTEXT_METRICS) if metrics is None else [m for m in metrics if m in HEALTH_CONTEXT_METRICS]
    needed = [f"read:{HEALTH_CONTEXT_METRICS[m][2]}" for m in wanted]
    if not needed or not all(s in scopes for s in needed):
        raise HTTPException(status_code=403, detail="API Key 权限不足，缺少请求指标对应的只读权限")


_SCOPE_DATA_TYPE_ALIAS: dict[str, str] = {"activity_samples": "daily_activity"}


def scope_for_data_type(data_type: str) -> str:
    return f"read:{_SCOPE_DATA_TYPE_ALIAS.get(data_type, data_type)}"


def require_data_types_scopes(request: Request, data_types: list[str] | None, fallback_types: tuple[str, ...]) -> None:
    row = getattr(request.state, "_api_key_row", None)
    if row is None:
        return
    scopes = parse_key_scopes(row.get("scopes"))
    if "read" in scopes:
        return
    wanted = list(fallback_types) if data_types is None else data_types
    needed = list(dict.fromkeys(scope_for_data_type(dt) for dt in wanted))
    missing = [s for s in needed if s not in scopes]
    if missing:
        raise HTTPException(status_code=403, detail=f"API Key 权限不足，缺少 scope: {', '.join(missing)}")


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
    bound_key_ids: set[str] = field(default_factory=set)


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


def _make_rotation_handler(
    state: Any | None,
    db: Database,
    ctx: UserContext,
    *,
    is_default: bool = False,
):
    # Each destination can be at a different generation during a partial rotation.
    default_predecessor: str | None = None
    predecessors: dict[str, tuple[str, ...]] = {}

    def _on_rotated(
        new_uid: str, new_token: str, *, expected_old_token: str | None = None
    ) -> bool:
        nonlocal default_predecessor
        if new_uid != ctx.user_id or not new_token:
            return False
        if state is None:
            return is_default and persist_default_token_rotation(
                new_uid, new_token, expected_old_token=expected_old_token
            )
        with state.context_lock:
            if ctx.retired:
                return False
            active_default = is_default and getattr(state, "default_context", None) is ctx

        complete = True
        has_target = active_default
        if active_default:
            expected = default_predecessor or expected_old_token
            try:
                complete = persist_default_token_rotation(new_uid, new_token, expected_old_token=expected)
            except Exception as exc:
                logger.warning("Default credential persistence failed (%s)", type(exc).__name__)
                complete = False
            if complete:
                default_predecessor = new_token
                with state.context_lock:
                    cur_creds = getattr(state, "default_credentials", None)
                    if getattr(state, "default_context", None) is ctx and (
                        expected is None or cur_creds is None or cur_creds[1] in (expected, new_token)
                    ):
                        state.default_credentials = _context_cache_key(new_uid, new_token, ctx.region)
        elif expected_old_token is not None:
            # Best-effort CAS update if a non-default key rotated a passToken shared with the default account.
            expected_def = default_predecessor or expected_old_token
            with state.context_lock:
                cur_def_creds = getattr(state, "default_credentials", None)
                matches_default = (
                    cur_def_creds is not None
                    and cur_def_creds[0] == new_uid
                    and cur_def_creds[2] == ctx.region
                    and cur_def_creds[1] in (expected_def, new_token)
                )
            if matches_default:
                try:
                    if persist_default_token_rotation(new_uid, new_token, expected_old_token=expected_def):
                        default_predecessor = new_token
                        with state.context_lock:
                            cur_creds = getattr(state, "default_credentials", None)
                            if (
                                cur_creds is not None
                                and cur_creds[0] == new_uid
                                and cur_creds[2] == ctx.region
                                and cur_creds[1] in (expected_def, new_token)
                            ):
                                state.default_credentials = _context_cache_key(new_uid, new_token, ctx.region)
                                def_ctx = getattr(state, "default_context", None)
                                def_adapter = getattr(def_ctx, "adapter", None)
                                if (
                                    def_ctx is not None
                                    and def_ctx is not ctx
                                    and def_ctx.user_id == new_uid
                                    and def_ctx.region == ctx.region
                                    and def_adapter is not None
                                    and getattr(def_adapter, "pass_token", None) in (expected_def, new_token)
                                ):
                                    def_adapter.pass_token = new_token
                                    def_adapter._persisted_token = new_token
                except Exception as exc:
                    logger.warning("Sibling default credential persistence failed (%s)", type(exc).__name__)

        secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
        def _run_locked() -> bool:
            with file_lock(db.db_path.with_name(f"{db.db_path.name}.auth.lock")), db._write_lock:
                return _persist_under_lock()

        def _persist_under_lock() -> bool:
            nonlocal complete, default_predecessor, has_target
            with state.context_lock:
                if ctx.retired:
                    return False
                bound_ids = set(ctx.bound_key_ids)
                key_ids = list(bound_ids)
            with db._get_connection() as conn:
                if expected_old_token is not None:
                    sibling_rows = conn.execute(
                        "SELECT key, revoked, user_id, expires_at FROM api_keys "
                        "WHERE revoked = 0 AND user_id = ? AND region = ?",
                        (new_uid, ctx.region),
                    ).fetchall()
                    for srow in sibling_rows:
                        if srow["key"] not in bound_ids:
                            key_ids.append(srow["key"])
                for kid in key_ids:
                    is_bound = kid in bound_ids
                    row = conn.execute(
                        "SELECT revoked, user_id, expires_at FROM api_keys WHERE key = ?", (kid,)
                    ).fetchone()
                    if row is None or row["revoked"] or row["user_id"] != new_uid or _is_key_expired(dict(row)):
                        continue
                    try:
                        # Never use a cached secret to authorize overwriting a newer vault value.
                        current = load_api_key_secret(kid)
                        allowed_cold = predecessors.get(kid, (expected_old_token,))
                        if not is_bound and current != new_token and current not in allowed_cold:
                            # Rotate cold siblings only when they share the exact old token (or our own prior partial attempt);
                            # never disturb independent login sessions or newer tokens.
                            continue
                        has_target = True
                        if current != new_token:
                            allowed = predecessors.get(kid, (expected_old_token,))
                            if not current or (expected_old_token is not None and current not in allowed):
                                if secret_cache is not None:
                                    secret_cache.delete(kid)
                                complete = False
                                continue
                            # A failed acknowledgement can leave either value on disk.
                            # Re-read on retry; never accept an unrelated third value.
                            predecessors[kid] = (current, new_token)
                            if not store_api_key_secret(kid, new_token) or load_api_key_secret(kid) != new_token:
                                complete = False
                                continue
                        predecessors[kid] = (new_token,)
                        if secret_cache is not None:
                            secret_cache.set(kid, new_token, API_KEY_SECRET_TTL_SECONDS)
                    except Exception as exc:
                        logger.warning("API key credential persistence failed (%s)", type(exc).__name__)
                        complete = False
            if not complete or not has_target:
                return False
            default_predecessor = None
            predecessors.clear()
            with state.context_lock:
                contexts_map = getattr(state, "contexts", None)
                active_default = getattr(state, "default_context", None) is ctx
                if (
                    contexts_map is not None
                    and not ctx.retired
                    and (ctx.bound_key_ids or active_default)
                ):
                    new_key = _context_cache_key(new_uid, new_token, ctx.region)
                    old_keys = [k for k, v in contexts_map.items() if v is ctx]
                    if old_keys:
                        for k in old_keys:
                            contexts_map.pop(k, None)
                        colliding = contexts_map.get(new_key)
                        if colliding is not None and colliding is not ctx:
                            if colliding.user_id == ctx.user_id and colliding.region == ctx.region:
                                ctx.bound_key_ids.update(colliding.bound_key_ids)
                                colliding.retired = True
                                retired = getattr(state, "retired_contexts", None)
                                if retired is not None:
                                    retired.append(colliding)
                            else:
                                return False
                        contexts_map[new_key] = ctx
            return True

        try:
            return _run_locked()
        except FileLockBusyError:
            logger.warning("轮换凭据时获取跨进程锁超时，已保留待重试状态")
            return False

    return _on_rotated


def _attach_rotation_handler(
    adapter: Any,
    state: Any | None,
    db: Database,
    ctx: UserContext,
    *,
    is_default: bool = False,
) -> None:
    setter = getattr(adapter, "set_token_rotation_handler", None)
    if callable(setter):
        setter(_make_rotation_handler(state, db, ctx, is_default=is_default))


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


async def _wal_cleanup_retry_loop(db: Database, stop_event: asyncio.Event, interval: float) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        with suppress(Exception):
            await asyncio.to_thread(retry_pending_secret_cleanup, db)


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
    if revoked:
        from mi_fitness_mcp.security import delete_api_key_secrets

        if delete_api_key_secret is _DEFAULT_DELETE_API_KEY_SECRET:
            delete_api_key_secrets(revoked)
        else:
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
        db = demo_database() if demo else Database(config.database_path, defer_wal_cleanup=True)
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
        _attach_rotation_handler(default_context.adapter, app.state, db, default_context, is_default=True)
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
    app.state.response_cache = _new_response_cache()
    app.state.key_last_touched = {}
    app.state.key_rate_buckets = {}
    cleanup_stop = asyncio.Event()
    cleanup_task = (
        None
        if demo
        else asyncio.create_task(
            _wal_cleanup_retry_loop(db, cleanup_stop, WAL_CLEANUP_RETRY_INTERVAL_SECONDS)
        )
    )
    try:
        yield
    finally:
        cleanup_stop.set()
        if cleanup_task is not None:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await cleanup_task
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
    from mi_fitness_mcp.security import is_loopback_ip

    return (
        request.client is not None
        and is_loopback_ip(request.client.host)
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
            request.method in ("GET", "HEAD")
            and request.url.path.startswith("/static/v/")
        )
        or (
            request.method == "GET"
            and (
                request.url.path in ("/dashboard", "/healthz", "/api/auth/session")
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
                detail="请在「接入」页输入本次启动的终端口令解锁本机仪表盘",
            )
        raise HTTPException(403, "请配置 MI_FITNESS_API_KEY 或提供已签发的 X-API-Key")
    if _secret_equals(x_api_key, env_key):
        return
    row = await anyio.to_thread.run_sync(request.app.state.db.api_key_row, x_api_key)
    if row is None or row["revoked"]:
        raise HTTPException(status_code=401, detail="Invalid API key")
    row_dict = dict(row)
    if _is_key_expired(row_dict):
        raise HTTPException(status_code=401, detail="API key expired")
    if not request.url.path.startswith("/api/auth/") and not parse_key_scopes(row_dict.get("scopes")):
        raise HTTPException(status_code=403, detail="API key lacks required scope")
    _check_key_rate_limit(request.app.state, row_dict.get("key") or api_key_id(x_api_key), row_dict.get("rate_limit_rpm"))
    request.state._api_key_row = row_dict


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
            if row is not None and _is_key_expired(row):
                raise HTTPException(status_code=401, detail="API key expired")
        if row is None or row["revoked"]:
            raise HTTPException(status_code=401, detail="Invalid API key")
        identifier = row["key"]
        # passToken 优先读内存短 TTL 缓存 → 系统 keyring → DB 降级列（禁止负缓存空凭据）
        secret_cache: TTLCache | None = getattr(state, "secret_cache", None)
        pass_token = ""
        if secret_cache is not None:
            hit, cached = secret_cache.get(identifier)
            if hit and cached:
                pass_token = cached
            else:
                pass_token = load_api_key_secret(identifier) or row["pass_token"]
                if pass_token:
                    secret_cache.set(identifier, pass_token, API_KEY_SECRET_TTL_SECONDS)
        else:
            pass_token = load_api_key_secret(identifier) or row["pass_token"]
        if not pass_token:
            raise HTTPException(status_code=401, detail="API key credentials unavailable")
        cache_key = _context_cache_key(row["user_id"], pass_token, row["region"])
        with state.context_lock:
            ctx = state.contexts.get(cache_key)
            already_bound = ctx is not None and identifier in ctx.bound_key_ids
        if ctx is None or not already_bound:
            # Serialize a cache miss or new key binding against revocation, without
            # reading credentials or SQLite under the context-map lock.
            with state.db._write_lock:
                current = state.db.api_key_row(header)
                if current is None or current["revoked"] or _is_key_expired(dict(current)):
                    if secret_cache is not None:
                        secret_cache.delete(identifier)
                    raise HTTPException(status_code=401, detail="Invalid API key")
                with state.context_lock:
                    ctx = state.contexts.get(cache_key)
                    if ctx is None:
                        default_ctx = getattr(state, "default_context", None)
                        if default_ctx is not None and getattr(state, "default_credentials", None) == cache_key:
                            ctx = default_ctx
                            ctx.bound_key_ids.add(identifier)
                        else:
                            ctx = _build_context(state.db, state.config, row["user_id"], pass_token, row["region"])
                            ctx.bound_key_ids.add(identifier)
                            _attach_rotation_handler(ctx.adapter, state, state.db, ctx)
                        state.contexts[cache_key] = ctx
                        _evict_excess_contexts_locked(state)
                    else:
                        ctx.bound_key_ids.add(identifier)
        with state.context_lock:
            if isinstance(state.contexts, OrderedDict) and state.contexts.get(cache_key) is ctx:
                state.contexts.move_to_end(cache_key)
            now_mono = time.monotonic()
            touched = state.key_last_touched
            if len(touched) > 512:
                cutoff = now_mono - LAST_USED_TOUCH_INTERVAL_SECONDS * 2
                for k in [key for key, ts in touched.items() if ts < cutoff]:
                    touched.pop(k, None)
            last_touched = touched.get(identifier)
            should_touch = last_touched is None or (now_mono - last_touched >= LAST_USED_TOUCH_INTERVAL_SECONDS)
            if should_touch:
                touched[identifier] = now_mono
        if should_touch:
            with suppress(sqlite3.Error, RuntimeError, ValueError):
                state.db.touch_api_key_last_used(identifier, datetime.now(UTC).isoformat())
    if ctx is None or ctx.query_service is None:
        raise HTTPException(status_code=503, detail="Server not configured")
    return ctx


def _trusted_tls_proxy(request: Request) -> bool:
    from mi_fitness_mcp.security import normalize_peer_ip

    if os.getenv("MI_FITNESS_ADMIN_VIA_PROXY") != "1" or request.client is None:
        return False
    peer = normalize_peer_ip(request.client.host)
    if peer is None:
        return False
    # Match the socket peer, never a forwarded client IP. Require a single rewritten scheme.
    raw_peers = os.getenv("MI_FITNESS_ADMIN_PROXY_IPS", "127.0.0.1,::1").split(",")
    allowed_peers = {p for raw in raw_peers if (p := normalize_peer_ip(raw)) is not None}
    return (
        peer in allowed_peers
        and [v.lower() for v in request.headers.getlist("x-forwarded-proto")] == ["https"]
    )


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
    header = request.headers.get("x-api-key")
    if header and not _secret_equals(header, os.environ.get("MI_FITNESS_API_KEY")):
        ctx = await anyio.to_thread.run_sync(_resolve_context, request)
    else:
        ctx = _resolve_context(request)
    await _drain_retired_contexts(request.app.state)
    return ctx
