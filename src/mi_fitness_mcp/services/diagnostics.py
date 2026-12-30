"""Privacy-safe local and cloud sync diagnostics (never outputs secrets, IDs, or raw payloads)."""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp import __version__, build_commit
from mi_fitness_mcp.adapters.base import IncompletePageError, InvalidRecordError
from mi_fitness_mcp.adapters.cloud_records import SyncDiagnostics, collect_sync_diagnostics
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.reporting import local_today_str, timezone_name
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sleep_metrics import _extract_wake_date, classify_sleep_session
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database, DatabaseNotReadyError, validate_date
from mi_fitness_mcp.storage.migrations import (
    missing_api_key_columns,
    missing_required_tables,
    missing_table_columns,
)
from mi_fitness_mcp.storage.schema import TABLES

if TYPE_CHECKING:
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

_VALID_REGIONS = frozenset(("cn", "de", "i2", "ru", "sg", "us"))


def _validate_region(region: str) -> str:
    if not isinstance(region, str):
        raise ValueError("region must be a string")
    normalized = region.strip().lower()
    if normalized not in _VALID_REGIONS:
        raise ValueError(f"Unsupported region; choose from: {', '.join(sorted(_VALID_REGIONS))}")
    return normalized


def _discover_offline_user_id(db: Database) -> tuple[str | None, bool]:
    """Find a unique local user_id from a read-only SQLite DB without touching credentials.

    Returns (user_id, ambiguous_multi_account). Never exposed in output.
    """
    users: set[str] = set()
    with db._get_connection() as conn:
        for table_name in (*(t.name for t in TABLES.values()), "sync_cursor", "sync_days", "sync_failures", "api_keys"):
            with contextlib.suppress(sqlite3.Error):
                for (uid,) in conn.execute(f"SELECT DISTINCT user_id FROM {table_name} LIMIT 2"):
                    if uid:
                        users.add(str(uid))
                        if len(users) > 1:
                            return None, True
    if len(users) == 1:
        return next(iter(users)), False
    return None, False


def _resolve_diagnostic_window(
    start_date: str | None, end_date: str | None, days: int
) -> tuple[str, str]:
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 90:
        raise ValueError("days must be an integer between 1 and 90")
    end = validate_date(end_date, "end_date") if end_date is not None else local_today_str()
    if start_date is not None:
        start = validate_date(start_date, "start_date")
    else:
        end_dt = date.fromisoformat(end)
        start = (end_dt - timedelta(days=min(days - 1, (end_dt - date.min).days))).isoformat()
    if start > end:
        raise ValueError("start_date must not be after end_date")
    return start, end


def _inspect_local_sqlite(
    db: Database | None,
    user_id: str | None,
    data_type: str,
    start_date: str,
    end_date: str,
    *,
    db_exists: bool,
    schema_version: int | None,
    local_error_code: str | None = None,
    missing_tables: list[str] | None = None,
    missing_columns: list[str] | None = None,
) -> dict[str, Any]:
    local: dict[str, Any] = {
        "database_exists": db_exists,
        "schema_version": schema_version,
        "readable": False,
        "error_code": local_error_code,
        "missing_tables": list(missing_tables) if missing_tables else [],
        "missing_columns": list(missing_columns) if missing_columns else [],
        "db_mutated": False,
        "cache_used": False,
        "total_records_in_range": 0,
        "last_observed_date": None,
        "sync_cursor": None,
        "synced_days_in_range": 0,
        "failed_sync_days_in_range": 0,
        "stored_but_filtered": False,
        "filtered_reasons": [],
    }
    if db is None:
        return local
    if not user_id:
        local["readable"] = True
        return local

    try:
        total_in_range = db.count(data_type, user_id, start_date, end_date)
        coverage = db.get_data_coverage(user_id, [data_type])
        cov_entry = next((c for c in coverage if c["data_type"] == data_type), None)
        cursor_state = db.get_sync_state(user_id, data_type)
        synced_days = db.synced_days(user_id, data_type, start_date, end_date)
        failed_days = (
            db.failed_sync_days(user_id, data_type, start_date, end_date)
            if hasattr(db, "failed_sync_days")
            else []
        )
    except (DatabaseNotReadyError, sqlite3.Error, ValueError, TypeError) as exc:
        local["error_code"] = (
            "database_corrupted"
            if isinstance(exc, sqlite3.DatabaseError)
            else type(exc).__name__
        )
        return local

    local["readable"] = True
    local["total_records_in_range"] = total_in_range
    raw_last_date = cov_entry["last_date"] if cov_entry else None
    local["last_observed_date"] = raw_last_date if isinstance(raw_last_date, str) else None
    local["synced_days_in_range"] = len(synced_days)
    local["failed_sync_days_in_range"] = len(failed_days)
    if cursor_state:
        raw_sync_at = cursor_state.get("last_sync_at")
        raw_rec_ts = cursor_state.get("last_record_timestamp")
        raw_comp = cursor_state.get("completed_through")
        sync_at_str = raw_sync_at if isinstance(raw_sync_at, str) else None
        rec_date = raw_rec_ts[:10] if isinstance(raw_rec_ts, str) and len(raw_rec_ts) >= 10 else None
        comp_str = raw_comp if isinstance(raw_comp, str) else None
        local["sync_cursor"] = {
            "last_sync_at": sync_at_str,
            "last_record_date": rec_date,
            "completed_through": comp_str,
        }
        if (
            (raw_sync_at is not None and not isinstance(raw_sync_at, str))
            or (raw_rec_ts is not None and not isinstance(raw_rec_ts, str))
            or (raw_comp is not None and not isinstance(raw_comp, str))
        ):
            local["cursor_corrupt"] = True

    if data_type == "sleep":
        svc = AnalyticsService(db, user_id)
        all_sessions = svc.get_sleep_sessions(start_date, end_date, include_naps=True, compact_stages=False)
        main_sessions = [s for s in all_sessions if classify_sleep_session(s) == "main"]
        nap_sessions = [s for s in all_sessions if classify_sleep_session(s) == "nap"]
        unknown_sessions = [s for s in all_sessions if classify_sleep_session(s) == "unknown"]
        summary = svc.get_sleep_summary(start_date, end_date)
        today = local_today_str()
        through = min(end_date, today)
        scanned_ids: set[Any] = set()
        invalid_session_count = int(summary.get("invalid_session_count", 0))
        invalid_reason_counts = dict(summary.get("invalid_reason_counts") or {})
        unparseable_end_count = 0
        with db._get_connection() as conn:
            if start_date <= through:
                pad_start, pad_end = svc._sleep_padded_bounds(start_date, through)
                pad_end_dt = date.fromisoformat(pad_end)
                end_exclusive = (
                    (pad_end_dt + timedelta(days=1)).isoformat() if pad_end_dt < date.max else "9999-12-32"
                )
                for row_id, raw_end in conn.execute(
                    "SELECT id, end_at FROM sleep_sessions WHERE user_id = ? AND end_at >= ? AND end_at < ?",
                    (user_id, pad_start, end_exclusive),
                ).fetchall():
                    # Only mark rows as already accounted for by `summary` when `aggregate_sleep_days`
                    # actually included them (either unbucketed invalid date or inside [start_date, through]).
                    wake_day = _extract_wake_date({"end_at": raw_end})
                    if not wake_day or (start_date <= wake_day <= through):
                        scanned_ids.add(row_id)
            all_end_rows = conn.execute(
                "SELECT id, end_at FROM sleep_sessions WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        for row_id, raw_end in all_end_rows:
            if row_id in scanned_ids:
                continue
            if not isinstance(raw_end, str) or len(raw_end.strip()) < 10:
                unparseable_end_count += 1
                continue
            try:
                datetime.fromisoformat(raw_end.strip())
            except ValueError:
                unparseable_end_count += 1
        if unparseable_end_count:
            invalid_session_count += unparseable_end_count
            invalid_reason_counts["invalid_datetime"] = (
                int(invalid_reason_counts.get("invalid_datetime", 0)) + unparseable_end_count
            )
        overview = svc.get_overview(end_date)
        overview_present = overview.get("sleep_last_night") is not None
        overview_sleep_day = overview.get("sleep_summary") or {}
        overview_total_present = bool(overview_sleep_day.get("has_sleep"))
        overview_total_minutes = overview_sleep_day.get("total_sleep_minutes")

        end_dt = date.fromisoformat(end_date)
        next_day = (end_dt + timedelta(days=1)).isoformat() if end_dt < date.max else None
        shifted_next = db.count("sleep", user_id, next_day, next_day) if next_day else 0

        reasons: list[str] = []
        if end_date > today:
            reasons.append("end_date_after_reporting_today")
        if total_in_range > 0 and not main_sessions and nap_sessions and not unknown_sessions:
            reasons.append("only_naps_in_range")
        elif total_in_range > 0 and not main_sessions and (nap_sessions or unknown_sessions):
            reasons.append("only_short_or_unknown_in_range")
        if shifted_next > 0 and not overview_present:
            reasons.append("next_day_records_present_check_timezone")
        if total_in_range > 0 and not overview_present and overview_total_present and not reasons:
            reasons.append("only_short_or_unknown_on_end_date")
        elif total_in_range > 0 and not overview_present and not reasons:
            reasons.append("no_main_sleep_on_end_date")

        if invalid_session_count:
            sleep_stat_status = "invalid_records"
            reasons.clear()
        elif failed_days:
            sleep_stat_status = "pending_sync_failures"
        elif total_in_range == 0:
            sleep_stat_status = "filtered_by_timezone_or_date" if shifted_next > 0 else "no_records"
        elif summary.get("overlap_uncertain_days", 0) > 0:
            sleep_stat_status = "overlap_uncertain"
        elif overview_total_present and not overview_present:
            sleep_stat_status = "short_or_unknown_only"
        elif not overview_total_present and any(r != "no_main_sleep_on_end_date" for r in reasons):
            sleep_stat_status = "filtered_by_timezone_or_date"
        else:
            sleep_stat_status = "ok"

        local.update(
            {
                "total_sleep_days_in_range": summary.get("total_sleep_days", 0),
                "main_sleep_records_in_range": len(main_sessions),
                "nap_records_in_range": len(nap_sessions),
                "unknown_classification_records_in_range": len(unknown_sessions),
                "after_dedup_main_records": summary.get("nights", 0),
                "after_dedup_total_records": summary.get("kept_session_count", 0),
                "overlap_excluded_records": summary.get("total_overlap_excluded", 0),
                "overlap_uncertain_days": summary.get("overlap_uncertain_days", 0),
                "mixed_timezone_days": summary.get("mixed_timezone_days", 0),
                "invalid_session_count": invalid_session_count,
                "invalid_reason_counts": invalid_reason_counts,
                "conservation_warning_count": summary.get("conservation_warning_count", 0),
                "stage_coverage_ratio": summary.get("stage_coverage_ratio"),
                "shifted_next_day_records": shifted_next,
                "overview_sleep_last_night_present": overview_present,
                "overview_total_sleep_present": overview_total_present,
                "overview_total_sleep_minutes": overview_total_minutes,
                "sleep_stat_status": sleep_stat_status,
                "stored_but_filtered": bool(reasons and (total_in_range > 0 or shifted_next > 0)),
                "filtered_reasons": reasons,
            }
        )
    return local


async def _probe_cloud(
    adapter: MiFitnessCloudAdapter,
    data_type: str,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    cloud: dict[str, Any] = {
        "checked": False,
        "connected": False,
        "cache_used": False,
        "db_mutated": False,
        "auth_side_effects": "in_memory_service_login_no_credential_write",
        "pages_fetched": 0,
        "upstream_records": 0,
        "parsed_records": 0,
        "skipped_records": 0,
        "filtered_records": 0,
        "reason_counts": {},
        "fetch_range": None,
        "request_timezone": None,
        "error_code": None,
    }
    try:
        bypass = getattr(adapter, "bypass_cache", None)
        fresh = bypass(True) if callable(bypass) else contextlib.nullcontext()
        with fresh:
            connected = adapter.is_connected() or await adapter.connect()
            cloud["checked"] = True
            cloud["connected"] = bool(connected)
            if not connected:
                cloud["error_code"] = "connection_failed"
                return cloud

            from mi_fitness_mcp.services.sync_service import ADAPTER_ITERATORS

            iterator = getattr(adapter, ADAPTER_ITERATORS[data_type], None)
            if iterator is None:
                cloud["error_code"] = "unsupported_data_type"
                return cloud

            diag: SyncDiagnostics
            with collect_sync_diagnostics(
                data_type, start_date, end_date, reporting_timezone=timezone_name()
            ) as diag:
                try:
                    if data_type == "heart_rate" and hasattr(adapter, "fetch_heart_rate_batch"):
                        await adapter.fetch_heart_rate_batch(start_date, end_date)
                    else:
                        stream = iterator(start_date, end_date)
                        if hasattr(stream, "__aiter__"):
                            async for _ in stream:
                                pass
                        else:
                            for _ in stream:
                                pass
                except IncompletePageError:
                    cloud["error_code"] = "pagination_incomplete"
                    if not diag.reason_counts.get("pagination_incomplete"):
                        diag.record_skip("pagination_incomplete", fatal=True)
                except InvalidRecordError as exc:
                    cloud["error_code"] = "invalid_record"
                    reason = "invalid_json" if str(exc) == "invalid_json" else "invalid_field"
                    diag.record_skip(reason, fatal=True)
                except Exception as exc:
                    cloud["error_code"] = type(exc).__name__

        if cloud["error_code"] is None and diag.upstream_records == 0 and diag.skipped_records == 0:
            diag.record_skip("upstream_empty", fatal=False)

        snap = diag.to_dict()
        cloud.update(
            {
                "pages_fetched": snap["pages_fetched"],
                "upstream_records": snap["upstream_records"],
                "parsed_records": snap["parsed_records"],
                "skipped_records": snap["skipped_records"],
                "filtered_records": snap["filtered_records"],
                "reason_counts": snap["reason_counts"],
                "fetch_range": snap["fetch_range"],
                "request_timezone": snap["request_timezone"],
            }
        )
        return cloud
    finally:
        with contextlib.suppress(Exception):
            await adapter.close()


def _classify_diagnosis(
    data_type: str, local: dict[str, Any], cloud: dict[str, Any] | None, *, multi_account_ambiguous: bool = False
) -> tuple[str, list[str]]:
    hints: list[str] = []
    if data_type == "sleep" and local.get("invalid_session_count", 0):
        hints.append("本地睡眠记录校验失败，异常记录已排除。请先备份数据库，再检查 invalid_reason_counts。")
        return "invalid_records", hints
    if cloud and cloud.get("checked"):
        if not cloud.get("connected"):
            hints.append("云端未连通：请检查网络、代理出口或重新登录（mi-fitness-mcp login）。")
            return "cloud_connection_failed", hints
        if cloud.get("error_code") == "pagination_incomplete" or cloud.get("reason_counts", {}).get("pagination_incomplete"):
            hints.append("小米云端分页未正常结束或出现游标循环，请稍后重试同步。")
            return "pagination_incomplete", hints
        if cloud.get("skipped_records", 0) > 0 or cloud.get("error_code") == "invalid_record":
            hints.append(
                "云端返回了记录，但解析器因字段/时间戳不兼容跳过（未推进游标）。"
                "可将本次 JSON 诊断结果附到 Issue，无需提供任何账号或原始数据。"
            )
            return "parse_skipped", hints
        if cloud.get("parsed_records", 0) > 0 and local.get("total_records_in_range", 0) == 0:
            hints.append(f"云端可解析到记录但本地库为空，请执行同步补拉：mi-fitness-mcp sync --type {data_type} --start-date <起始日期>")
            return "cloud_has_data_not_synced", hints
        if cloud.get("error_code"):
            hints.append(
                f"云端探测发生异常（{cloud['error_code']}），无法确认云端是否存在记录；请稍后重试或检查网络/代理。"
            )
            return "cloud_error", hints
        if cloud.get("upstream_records", 0) == 0:
            hints.append("小米云端在扩展查询窗口内返回 0 条记录；请确认 App 已完成云同步且区域配置（cn/sg/us 等）与账号一致。")
            return "upstream_empty", hints

    if local.get("error_code") == "database_corrupted":
        hints.append("本地 SQLite 数据库无法正常读取或已损坏；请勿覆盖原文件，先备份后从健康备份恢复。")
        return "database_corrupted", hints
    if local.get("error_code") == "schema_incompatible":
        ver = local.get("schema_version")
        if isinstance(ver, int) and ver > SCHEMA_VERSION:
            hints.append(f"本地数据库版本为 v{ver}，高于当前程序支持的 v{SCHEMA_VERSION}；请升级程序或使用匹配备份。")
        else:
            hints.append(f"本地数据库版本为 v{ver}，需要升级至 v{SCHEMA_VERSION}；请先备份数据库再运行同步或升级命令。")
        return "schema_incompatible", hints
    if local.get("error_code") == "missing_tables":
        missing = ", ".join(local.get("missing_tables") or [])
        hints.append(f"本地数据库缺少必要表（{missing}）；请勿静默重建，先备份并从完整备份恢复。")
        return "missing_tables", hints
    if local.get("error_code") == "missing_columns":
        missing_cols = ", ".join(local.get("missing_columns") or [])
        hints.append(f"本地数据库缺少必要列（{missing_cols}）；请勿静默重建，先备份并从完整备份恢复。")
        return "missing_columns", hints
    if local.get("error_code"):
        hints.append(f"本地数据库读取失败（{local['error_code']}）；请检查文件权限、磁盘空间及数据库状态。")
        return "local_read_error", hints

    if multi_account_ambiguous:
        hints.append("本地库包含多个账号，离线模式不读取凭据库无法区分当前账号；请去掉 --offline 执行诊断。")
        return "multi_account_offline_ambiguous", hints

    if local.get("failed_sync_days_in_range", 0) > 0:
        hints.append(f"该区间存在 {local['failed_sync_days_in_range']} 天未完成的失败同步记录，建议执行补缺或重新同步。")
        return "pending_sync_failures", hints

    if local.get("stored_but_filtered"):
        reasons = local.get("filtered_reasons") or []
        if "next_day_records_present_check_timezone" in reasons:
            hints.append(
                "检测到次日醒来记录但当前报表时区下被过滤或归入次日；CN 用户请设置 MI_FITNESS_TIMEZONE=Asia/Shanghai。"
            )
        if "only_naps_in_range" in reasons:
            hints.append("本地库中仅存在小睡记录（is_nap=1），总览 sleep_last_night 仅显示主睡眠；全天总睡眠已单独统计。")
        if "only_short_or_unknown_in_range" in reasons or "only_short_or_unknown_on_end_date" in reasons:
            hints.append("本地库存在短睡眠或分类未知记录（is_nap 为空），全天总睡眠已正常计入，主睡眠 sleep_last_night 允许为空。")
        if "end_date_after_reporting_today" in reasons:
            hints.append("查询截止日期晚于当前报表时区的今日日期，总览已自动屏蔽未来日。")
        if "no_main_sleep_on_end_date" in reasons:
            hints.append("本地库在所选区间内存在睡眠记录，但截止日当天无主睡眠记录，因此总览 sleep_last_night 为空。")
        return "stored_but_filtered", hints

    if not local.get("database_exists"):
        hints.append("本地数据库尚未创建，请先执行一次同步。")
        return "database_missing", hints

    if local.get("total_records_in_range", 0) == 0:
        hints.append("本地库在该日期范围内无记录；可去掉 --offline 执行只读云端探测以区分云端空响应或解析跳过。")
        return "local_empty", hints

    return "ok", hints


async def diagnose_data_type(
    *,
    data_type: str,
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 14,
    db_path: Path | None = None,
    db: Database | None = None,
    user_id: str | None = None,
    region: str = "cn",
    adapter: MiFitnessCloudAdapter | None = None,
    demo: bool = False,
) -> dict[str, Any]:
    """Run a read-only, privacy-safe diagnostic for a single health data type."""
    if data_type not in DATA_TYPES:
        raise ValueError(f"Unsupported data type: {data_type}")
    region = _validate_region(region)
    resolved_start, resolved_end = _resolve_diagnostic_window(start_date, end_date, days)

    owned_db = False
    db_exists = db is not None
    actual_version: int | None = SCHEMA_VERSION if db is not None else None
    local_error_code: str | None = None
    missing_tables: list[str] = []
    missing_cols: list[str] = []
    if db is None and db_path is not None:
        resolved_path = db_path.expanduser()
        db_exists = resolved_path.exists()
        if db_exists:
            uri = resolved_path.resolve().as_uri() + "?mode=ro"
            try:
                with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                    conn.execute("PRAGMA trusted_schema=OFF")
                    actual_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    if actual_version == SCHEMA_VERSION:
                        missing_tables = missing_required_tables(conn)
                        if not missing_tables:
                            missing_map = missing_table_columns(conn)
                            for col in missing_api_key_columns(conn):
                                missing_map.setdefault("api_keys", [])
                                if col not in missing_map["api_keys"]:
                                    missing_map["api_keys"].append(col)
                            missing_cols = [
                                f"{tbl}.{col}"
                                for tbl, cols in sorted(missing_map.items())
                                for col in cols
                            ]
            except sqlite3.Error:
                local_error_code = "database_corrupted"
            else:
                if actual_version != SCHEMA_VERSION:
                    local_error_code = "schema_incompatible"
                elif missing_tables:
                    local_error_code = "missing_tables"
                elif missing_cols:
                    local_error_code = "missing_columns"
                else:
                    try:
                        db = Database(resolved_path, read_only=True)
                        owned_db = True
                    except DatabaseNotReadyError:
                        local_error_code = "database_corrupted"
                    except sqlite3.Error:
                        local_error_code = "database_corrupted"

    multi_account_ambiguous = False
    try:
        effective_uid = user_id
        if effective_uid is None and db is not None:
            effective_uid, multi_account_ambiguous = _discover_offline_user_id(db)
        local = _inspect_local_sqlite(
            db,
            effective_uid,
            data_type,
            resolved_start,
            resolved_end,
            db_exists=db_exists,
            schema_version=actual_version,
            local_error_code=local_error_code,
            missing_tables=missing_tables,
            missing_columns=missing_cols,
        )
    finally:
        if owned_db and db is not None:
            db.close()

    cloud = (
        await _probe_cloud(adapter, data_type, resolved_start, resolved_end)
        if adapter is not None
        else {
            "checked": False,
            "cache_used": False,
            "db_mutated": False,
            "auth_side_effects": "none",
        }
    )
    diagnosis, hints = _classify_diagnosis(
        data_type, local, cloud, multi_account_ambiguous=multi_account_ambiguous
    )
    return {
        "schema": "mi-fitness.diagnostic.v1",
        "version": __version__,
        "build_commit": build_commit(),
        "target_schema_version": SCHEMA_VERSION,
        "mode": "demo" if demo else "local",
        "region": region,
        "reporting_timezone": timezone_name(),
        "local_today": local_today_str(),
        "data_type": data_type,
        "requested_range": {"start_date": resolved_start, "end_date": resolved_end},
        "diagnosis": diagnosis,
        "local": local,
        "cloud": cloud,
        "hints": hints,
    }
