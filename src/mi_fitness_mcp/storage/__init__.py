"""Thread-local SQLite connections and atomic writes."""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import threading
import time
import weakref
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from mi_fitness_mcp.constants import SYNC_LOOKBACK_DAYS
from mi_fitness_mcp.reporting import local_now
from mi_fitness_mcp.security import file_lock
from mi_fitness_mcp.storage.schema import COMMON_COLUMNS, TABLES

from .migrations import LEGACY_TABLE_SUFFIX as LEGACY_TABLE_SUFFIX
from .migrations import SCHEMA_VERSION as SCHEMA_VERSION
from .migrations import SYNC_FAILURES_DDL, StorageMigrations, begin_write
from .queries import StorageQueries
from .queries import validate_date as validate_date
from .sleep import write_sleep_sessions

if TYPE_CHECKING:
    from pydantic import BaseModel

    from mi_fitness_mcp.models import SleepSession

__all__ = ["COMMON_COLUMNS", "TABLES", "Database", "validate_date"]


UPSERT_CHUNK = 2000
_MULTI_USER_PROBE_CHUNK = 400  # 2 bound params per row stays far below SQLite limits
_SQLITE_MMAP_BYTES = 134_217_728  # 128 MiB memory-mapped I/O for fast covering index scans


def _activity_placement_rank(
    ts_val: datetime | str | None,
    tz_name: str,
    collected_at: datetime | str | None,
    sid: str,
    day_str: str,
) -> tuple[Any, ...]:
    """Deterministic cross-day placement rank matching cloud_activity.py (non-UTC > UTC > upload > non-phone)."""
    off_sec = 0
    if isinstance(ts_val, datetime):
        off = ts_val.utcoffset()
        if off is not None:
            off_sec = int(off.total_seconds())
    elif isinstance(ts_val, str) and ts_val:
        try:
            dt = datetime.fromisoformat(ts_val)
            off = dt.utcoffset()
            if off is not None:
                off_sec = int(off.total_seconds())
        except ValueError:
            pass
    col_epoch = float("-inf")
    if isinstance(collected_at, datetime):
        cdt = collected_at if collected_at.tzinfo is not None else collected_at.replace(tzinfo=UTC)
        col_epoch = cdt.timestamp()
    elif isinstance(collected_at, str) and collected_at:
        try:
            cdt = datetime.fromisoformat(collected_at)
            if cdt.tzinfo is None:
                cdt = cdt.replace(tzinfo=UTC)
            col_epoch = cdt.timestamp()
        except ValueError:
            pass
    tz_clean = str(tz_name or "UTC")
    sid_clean = str(sid or "")
    return (
        int(off_sec != 0 or tz_clean != "UTC"),
        col_epoch,
        0 if sid_clean.startswith("hlth.gen_") else 1,
        off_sec,
        day_str,
        tz_clean,
    )


def _max_collected_at(a: datetime | str | None, b: datetime | str | None) -> datetime | None:
    """Return the chronologically later collected_at as a datetime (or None)."""
    best_dt: datetime | None = None
    best_ep = float("-inf")
    for val in (a, b):
        if val is None:
            continue
        dt: datetime | None = None
        if isinstance(val, datetime):
            dt = val
        elif isinstance(val, str) and val:
            try:
                dt = datetime.fromisoformat(val)
            except ValueError:
                continue
        if dt is None:
            continue
        ep = (dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)).timestamp()
        if best_dt is None or ep > best_ep:
            best_dt = dt
            best_ep = ep
    return best_dt


def _close_tracked_connections(
    connections: set[sqlite3.Connection], lock: threading.Lock
) -> None:
    with lock:
        conns = list(connections)
        connections.clear()
    for conn in conns:
        with contextlib.suppress(Exception):
            conn.close()


def _release_thread_connection(
    conn: sqlite3.Connection, connections: set[sqlite3.Connection], lock: threading.RLock
) -> None:
    with lock:
        if conn in connections:
            connections.remove(conn)
            with contextlib.suppress(sqlite3.Error):
                conn.close()


class _ThreadConnection:
    """The owner, unlike the tracked SQLite handle, dies with the thread-local slot."""

    def __init__(
        self, conn: sqlite3.Connection, connections: set[sqlite3.Connection], lock: threading.RLock
    ):
        self.conn = conn
        weakref.finalize(self, _release_thread_connection, conn, connections, lock)


class DatabaseNotReadyError(RuntimeError):
    """The local read-only agent needs a database prepared by the matching release."""


class Database(StorageMigrations, StorageQueries):
    """SQLite database manager (WAL mode, thread-local persistent connections)."""

    def __init__(self, db_path: Path | str, *, read_only: bool = False, defer_wal_cleanup: bool = False):
        self._read_only = read_only
        self._defer_wal_cleanup = defer_wal_cleanup
        self.db_path = Path(db_path).expanduser().absolute()
        self._local = threading.local()
        self._connections: set[sqlite3.Connection] = set()
        self._conn_lock = threading.RLock()
        self._leases = threading.Condition(self._conn_lock)
        self._active_leases = 0
        self._export_leases_by_tid: dict[int, int] = {}
        self._write_lock = threading.Lock()
        self._observer_lock = threading.Lock()
        self._write_seq = 0
        self._observer: sqlite3.Connection | None = None
        self._last_data_version: int | None = None
        self._external_version = 0
        self._closed = False
        self._finalizer = weakref.finalize(
            self, _close_tracked_connections, self._connections, self._conn_lock
        )
        if read_only:
            return  # Tool discovery must not create, migrate or checkpoint a database.
        try:
            self._init_db()
        except BaseException:
            self.close()
            raise

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("Database is closed")

    def _connect(self) -> sqlite3.Connection:
        if not self._read_only:
            conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
            try:
                conn.execute("PRAGMA trusted_schema=OFF")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise ValueError(
                        f"数据库版本 v{version} 高于当前支持的 v{SCHEMA_VERSION}，已拒绝打开。"
                        "请升级程序或使用匹配的备份；可运行 doctor --offline 检查。"
                    )
                return conn
            except BaseException:
                conn.close()
                raise
        # Keep WAL visibility for later local syncs. immutable=1 would hide changes.
        try:
            conn = sqlite3.connect(
                self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30, check_same_thread=False
            )
        except sqlite3.Error:
            raise DatabaseNotReadyError("本地数据库不可用，请运行 doctor --offline 检查并先在本机完成同步。") from None
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA query_only=ON")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                raise DatabaseNotReadyError(
                    f"只读 Agent 需要 v{SCHEMA_VERSION} 数据库，当前为 v{version}。请运行 doctor --offline 检查版本。"
                )
            from .migrations import missing_required_tables, missing_table_columns

            if missing_required_tables(conn) or missing_table_columns(conn):
                raise DatabaseNotReadyError(
                    f"只读数据库 v{SCHEMA_VERSION} 缺少必要表或列，请运行 doctor --offline 检查并从备份恢复。"
                )
            return conn
        except DatabaseNotReadyError:
            conn.close()
            raise
        except sqlite3.Error:
            conn.close()
            raise DatabaseNotReadyError("本地数据库不可用或处于未恢复的 WAL 状态，请运行 doctor --offline 检查。") from None
        except BaseException:
            conn.close()
            raise

    def _open_thread_connection(self) -> sqlite3.Connection:
        with self._conn_lock:
            self._check_open()
            owner = getattr(self._local, "owner", None)
            if owner is not None:
                return owner.conn
        # Open and configure outside _conn_lock so slow/locked opens never stall other threads.
        conn = self._connect()
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA cache_size=-32000")
            conn.execute(f"PRAGMA mmap_size={_SQLITE_MMAP_BYTES}")
            conn.execute("PRAGMA busy_timeout=30000")
            if not self._read_only:
                conn.execute("PRAGMA journal_size_limit=67108864")
        except BaseException:
            conn.close()
            raise
        with self._conn_lock:
            if self._closed:
                conn.close()
                raise RuntimeError("Database is closed")
            owner = getattr(self._local, "owner", None)
            if owner is not None:
                conn.close()
                return owner.conn
            self._connections.add(conn)
            self._local.owner = _ThreadConnection(conn, self._connections, self._conn_lock)
            return conn

    def _release_lease(self) -> None:
        with self._leases:
            self._active_leases -= 1
            if self._active_leases == 0:
                self._leases.notify_all()

    @contextmanager
    def _get_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_thread_connection()
        with self._conn_lock:
            self._check_open()
            self._active_leases += 1
            depth = getattr(self._local, "leases", 0) + 1
            self._local.leases = depth
        outer = depth == 1
        try:
            deadline = getattr(self._local, "query_deadline", None) if outer else None
            cancel_event = getattr(self._local, "query_cancel_event", None) if outer else None
            if deadline is not None or cancel_event is not None:
                def _check_deadline() -> int:
                    if cancel_event is not None and cancel_event.is_set():
                        return 1
                    if deadline is not None and time.monotonic() >= deadline:
                        return 1
                    return 0

                conn.set_progress_handler(_check_deadline, 4096)
            try:
                yield conn
            except sqlite3.OperationalError as exc:
                if (deadline is not None or cancel_event is not None) and "interrupted" in str(exc).lower():
                    raise TimeoutError("SQLite query timed out") from exc
                raise
            finally:
                if deadline is not None or cancel_event is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.set_progress_handler(None, 0)
        except BaseException:
            if outer and conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
            raise
        finally:
            self._local.leases -= 1
            self._release_lease()

    @contextmanager
    def _write_connection(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock, self._get_connection() as conn, conn:
            begin_write(conn)
            yield conn

    @contextmanager
    def query_deadline(
        self,
        timeout_seconds: float | None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[None]:
        """Interrupt SQLite statements on the current thread if they exceed timeout_seconds or cancel_event fires."""
        has_timeout = timeout_seconds is not None and timeout_seconds > 0
        if not has_timeout and cancel_event is None:
            yield
            return
        prev_deadline = getattr(self._local, "query_deadline", None)
        prev_cancel = getattr(self._local, "query_cancel_event", None)
        if has_timeout:
            self._local.query_deadline = time.monotonic() + float(timeout_seconds)
        if cancel_event is not None:
            self._local.query_cancel_event = cancel_event
        try:
            yield
        finally:
            self._local.query_deadline = prev_deadline
            self._local.query_cancel_event = prev_cancel

    @contextmanager
    def _read_snapshot(self) -> Iterator[sqlite3.Connection]:
        with self._get_connection() as conn:
            own_transaction = not conn.in_transaction
            if own_transaction:
                conn.execute("BEGIN")
            try:
                yield conn
            finally:
                if own_transaction:
                    conn.rollback()

    def close(self) -> None:
        """Stop new leases, then close the observer and surviving thread connections."""
        tid = threading.get_ident()
        with self._leases:
            if getattr(self._local, "leases", 0) or self._export_leases_by_tid.get(tid, 0):
                raise RuntimeError("Cannot close Database inside an active connection")
            self._closed = True
            self._leases.wait_for(lambda: self._active_leases == 0)
        # Lock order matches cache_token(): _observer_lock -> _conn_lock.
        with self._observer_lock, self._conn_lock:
            self._finalizer()
            self._observer = None
            self._local = threading.local()

    def sync_lock(self, user_id: str, *, recent: bool = False) -> AbstractContextManager[None]:
        """Reserve a user's cloud sync across services sharing this database."""
        path = self.db_path.resolve()
        account = hashlib.sha256(user_id.encode()).hexdigest()[:24]
        scope = "recent" if recent else "sync"
        return file_lock(path.with_name(f"{path.name}.{scope}-{account}.lock"), wait=False)

    def cache_token(self) -> tuple[int, int]:
        """Only compare PRAGMA data_version readings from the same observer connection."""
        with self._observer_lock:
            self._check_open()
            if self._observer is None:
                conn = self._connect()
                if not self._read_only:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("PRAGMA synchronous=NORMAL")
                with self._conn_lock:
                    if self._closed:
                        conn.close()
                        raise RuntimeError("Database is closed")
                    self._observer = conn
                    self._connections.add(conn)
            version = int(self._observer.execute("PRAGMA data_version").fetchone()[0])
            if self._last_data_version is None or version != self._last_data_version:
                # Re-verify schema version on the first check and whenever another commit lands
                # so older binaries never read newer schemas after an external upgrade.
                schema_ver = int(self._observer.execute("PRAGMA user_version").fetchone()[0])
                if self._read_only and schema_ver != SCHEMA_VERSION:
                    raise DatabaseNotReadyError(
                        f"只读 Agent 需要 v{SCHEMA_VERSION} 数据库，当前已变为 v{schema_ver}。请运行 doctor --offline 检查版本。"
                    )
                if schema_ver > SCHEMA_VERSION:
                    raise ValueError(
                        f"数据库版本 v{schema_ver} 高于当前支持的 v{SCHEMA_VERSION}。"
                        "请升级程序或使用匹配的备份；可运行 doctor --offline 检查。"
                    )
                if self._last_data_version is not None:
                    # This includes commits by our own thread connections as well as other processes.
                    self._external_version += 1
            self._last_data_version = version
            return self._write_seq, self._external_version

    def touch_api_key_last_used(self, key_id: str, timestamp: str) -> None:
        """Best-effort update of api_keys.last_used_at without invalidating health caches or blocking syncs.

        Committing directly on `self._observer` is race-free in SQLite: a connection's own commits
        never increment its `PRAGMA data_version`, while any concurrent or interleaved external commit
        always does — so cache invalidation is neither spuriously triggered nor ever swallowed.
        Uses `busy_timeout=0` so an external writer never stalls `_observer_lock`, `_write_lock`, or
        the API event loop, and always rolls back on any error (including schema version rejection).
        """
        if self._read_only or not self._write_lock.acquire(blocking=False):
            return
        try:
            with self._observer_lock:
                if self._closed:
                    return
                if self._observer is None:
                    conn = self._connect()
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("PRAGMA synchronous=NORMAL")
                    with self._conn_lock:
                        if self._closed:
                            conn.close()
                            return
                        self._observer = conn
                        self._connections.add(conn)
                obs = self._observer
                try:
                    obs.execute("PRAGMA busy_timeout=0")
                    begin_write(obs)
                    obs.execute("UPDATE api_keys SET last_used_at = ? WHERE key = ?", (timestamp, key_id))
                    obs.commit()
                except sqlite3.OperationalError:
                    if obs.in_transaction:
                        with contextlib.suppress(sqlite3.Error):
                            obs.rollback()
                    # Best-effort metadata update: skip silently when DB is busy/readonly.
                    return
                except BaseException:
                    if obs.in_transaction:
                        with contextlib.suppress(sqlite3.Error):
                            obs.rollback()
                    raise
                finally:
                    with contextlib.suppress(sqlite3.Error):
                        obs.execute("PRAGMA busy_timeout=30000")
        finally:
            self._write_lock.release()

    # ------------------------------------------------------------------ writes

    def upsert(self, data_type: str, records: Iterable[BaseModel]) -> dict[str, int]:
        """批量幂等写入，一个事务完成。

        返回 {"added": 新增, "updated": 内容有变化的已有记录, "skipped": 完全相同或批内重复}。
        """
        return self._upsert(data_type, records)

    def upsert_with_cursor(
        self,
        data_type: str,
        records: Iterable[BaseModel],
        user_id: str,
        last_record_ts: datetime | str | None = None,
        *,
        completed: tuple[str, str] | None = None,
        clear_failures: tuple[str, str] | None = None,
    ) -> dict[str, int]:
        """Commit a synchronized chunk and its cursor/failure cleanup in one transaction."""
        def account_records() -> Iterator[BaseModel]:
            for record in records:
                if record.user_id != user_id:
                    raise ValueError("Synchronized rows must belong to the cursor's account")
                yield record

        cursor = (user_id, last_record_ts, completed) if last_record_ts is not None or completed else None
        clear = (user_id, clear_failures[0], clear_failures[1]) if clear_failures is not None else None
        return self._upsert(data_type, account_records(), cursor, clear_failures=clear)

    def upsert_with_failure(
        self,
        data_type: str,
        records: Iterable[BaseModel],
        user_id: str,
        start_date: str,
        end_date: str,
        reason: str,
    ) -> dict[str, int]:
        """Atomically persist valid partial chunk rows and failed-day markers in one transaction."""
        def account_records() -> Iterator[BaseModel]:
            for record in records:
                if record.user_id != user_id:
                    raise ValueError("Synchronized rows must belong to the failure marker's account")
                yield record

        return self._upsert(
            data_type,
            account_records(),
            sync_failure=(user_id, start_date, end_date, reason),
        )

    def _upsert(
        self,
        data_type: str,
        records: Iterable[BaseModel],
        sync_cursor: tuple[str, datetime | str | None, tuple[str, str] | None] | None = None,
        *,
        sync_failure: tuple[str, str, str, str] | None = None,
        clear_failures: tuple[str, str, str] | None = None,
    ) -> dict[str, int]:
        if data_type == "sleep":
            return self._upsert_sleep(
                cast("Iterable[SleepSession]", records),
                sync_cursor,
                sync_failure=sync_failure,
                clear_failures=clear_failures,
            )
        table = TABLES[data_type]
        unique: dict[tuple[str, str], BaseModel] = {}
        total = 0
        first_uid: str | None = None
        single_user = True
        for record in records:
            total += 1
            uid = record.user_id
            if first_uid is None:
                first_uid = uid
            elif uid != first_uid:
                single_user = False
            unique[(uid, record.id)] = record
        stats = {"added": 0, "updated": 0, "skipped": total - len(unique)}
        if not unique and sync_cursor is None and sync_failure is None and clear_failures is None:
            return stats

        sql = table.upsert_sql
        encode = table._encode_fn
        batch = list(unique.items())
        with self._write_connection() as conn:
            variable_limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            probe_batch = max(1, min(UPSERT_CHUNK, variable_limit - 1))
            multi_batch = min(table.multi_insert_batch, variable_limit // len(table.insert_columns))
            for i in range(0, len(batch), probe_batch):
                chunk = batch[i : i + probe_batch]
                existing = self._count_existing(conn, table.name, chunk, variable_limit, single_user)
                encoded = [encode(rec) for _, rec in chunk]
                before = conn.total_changes
                if existing == 0 and multi_batch > 1:
                    # Under BEGIN IMMEDIATE with batch-deduplicated PKs and zero existing
                    # rows, plain multi-row INSERT is conflict-free and avoids per-row VM step overhead.
                    for j in range(0, len(encoded), multi_batch):
                        sub = encoded[j : j + multi_batch]
                        conn.execute(
                            table.multi_insert_sql(len(sub)),
                            [val for row in sub for val in row],
                        )
                elif multi_batch > 1:
                    for j in range(0, len(encoded), multi_batch):
                        sub = encoded[j : j + multi_batch]
                        conn.execute(
                            table.multi_upsert_sql(len(sub)),
                            [val for row in sub for val in row],
                        )
                else:
                    conn.executemany(sql, encoded)
                changed = conn.total_changes - before
                added = len(chunk) - existing
                updated = max(0, changed - added)
                stats["added"] += added
                stats["updated"] += updated
                stats["skipped"] += existing - updated
            if sync_cursor is not None:
                user_id, last_record_ts, completed = sync_cursor
                self._write_sync_cursor(conn, user_id, data_type, last_record_ts, completed)
            cleared = 0
            if clear_failures is not None:
                uid, start_d, end_d = clear_failures
                cleared = self._delete_sync_failures(conn, uid, data_type, start_d, end_d)
            failed_written = 0
            if sync_failure is not None:
                uid, start_d, end_d, reason = sync_failure
                failed_written = self._write_sync_failure(conn, uid, data_type, start_d, end_d, reason)
            conn.commit()
            if stats["added"] or stats["updated"] or sync_cursor is not None or cleared or failed_written:
                self._write_seq += 1
        return stats

    def upsert_activity_bundle(
        self,
        daily_records: Iterable[BaseModel],
        sample_records: Iterable[BaseModel],
        user_id: str,
        day_streams: dict[str, tuple[bool, bool]],
        last_record_ts: datetime | str | None = None,
        *,
        completed: tuple[str, str] | None = None,
        clear_failures: tuple[str, str] | None = None,
        sync_failure: tuple[str, str, str] | None = None,
    ) -> dict[str, int]:
        """Atomically persist daily_activity + deduplicated minute activity_samples + cursor/failures."""
        daily_list = list(daily_records)
        sample_list = list(sample_records)
        for rec in daily_list:
            if rec.user_id != user_id:
                raise ValueError("Synchronized daily_activity rows must belong to the cursor's account")
        for rec in sample_list:
            if rec.user_id != user_id:
                raise ValueError("Synchronized activity_samples rows must belong to the cursor's account")

        daily_table = TABLES["daily_activity"]
        sample_table = TABLES["activity_samples"]
        daily_unique: dict[tuple[str, str], BaseModel] = {(r.user_id, r.id): r for r in daily_list}
        stats = {"added": 0, "updated": 0, "skipped": len(daily_list) - len(daily_unique)}
        if (
            not daily_unique
            and not sample_list
            and last_record_ts is None
            and completed is None
            and clear_failures is None
            and sync_failure is None
        ):
            return stats

        samples_by_day: dict[str, dict[tuple[str, str], BaseModel]] = {}
        for rec in sample_list:
            samples_by_day.setdefault(rec.date, {})[(rec.user_id, rec.id)] = rec  # type: ignore[attr-defined]

        with self._write_connection() as conn:
            variable_limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            del_chunk_size = max(1, min(900, variable_limit - 2))
            total_before = conn.total_changes
            raw_cur = conn.cursor()
            raw_cur.row_factory = None

            def _delete_ids(ids: list[str]) -> None:
                for k in range(0, len(ids), del_chunk_size):
                    part = ids[k : k + del_chunk_size]
                    ph = ",".join("?" * len(part))
                    conn.execute(
                        f"DELETE FROM activity_samples WHERE user_id = ? AND id IN ({ph})",
                        [user_id, *part],
                    )

            def _batch_exec_ids(sql_prefix: str, prefix_params: list[Any], ids: list[str]) -> None:
                step = max(1, min(900, variable_limit - len(prefix_params) - 1))
                for k in range(0, len(ids), step):
                    part = ids[k : k + step]
                    ph = ",".join("?" * len(part))
                    conn.execute(f"{sql_prefix} ({ph})", [*prefix_params, *part])

            # Pre-inspect existing rows per day and any cross-day PK collisions in batched queries:
            # 1) Identify zero-calorie no-op days across BOTH same-day and cross-day colliding rows.
            # 2) For cross-day PK collisions, merge single-stream/partial payloads deterministically
            #    (matching cloud_activity.py offset rank) instead of deleting the un-synced stream.
            # 3) Record legacy pre-v1.1.0 daily_activity guards before reconciling any affected day.
            all_days = sorted(day_streams)
            existing_by_day: dict[str, list[tuple[Any, ...]]] = {d: [] for d in all_days}
            for k in range(0, len(all_days), del_chunk_size):
                part = all_days[k : k + del_chunk_size]
                ph = ",".join("?" * len(part))
                for row in raw_cur.execute(
                    f"SELECT date, id, calories_source, steps, distance_m, active_kcal "
                    f"FROM activity_samples WHERE user_id = ? AND date IN ({ph})",
                    [user_id, *part],
                ):
                    existing_by_day[row[0]].append(row[1:])

            all_incoming_target: dict[str, str] = {}
            for day_str in all_days:
                for r in samples_by_day.get(day_str, {}).values():
                    all_incoming_target[r.id] = day_str
            cross_by_id: dict[str, tuple[Any, ...]] = {}
            same_by_id: dict[str, tuple[Any, ...]] = {}
            if all_incoming_target:
                incoming_ids = list(all_incoming_target)
                for k in range(0, len(incoming_ids), del_chunk_size):
                    part = incoming_ids[k : k + del_chunk_size]
                    ph = ",".join("?" * len(part))
                    for row in raw_cur.execute(
                        f"SELECT id, date, timestamp, bucket_start, timezone, sid, collected_at, "
                        f"steps, distance_m, active_kcal, calories_source "
                        f"FROM activity_samples WHERE user_id = ? AND id IN ({ph})",
                        [user_id, *part],
                    ):
                        if row[1] != all_incoming_target[row[0]]:
                            cross_by_id[row[0]] = row
                        else:
                            same_by_id[row[0]] = row

            noop_cal_days: set[str] = set()
            for day_str, (has_activity, has_calories) in day_streams.items():
                if not has_activity and has_calories:
                    day_rows = list(samples_by_day.get(day_str, {}).values())
                    incoming_cal_total = sum(float(getattr(r, "active_kcal", 0.0) or 0.0) for r in day_rows)
                    existing_pos_cal = any(float(r[4] or 0.0) > 0.0 for r in existing_by_day[day_str])
                    cross_pos_cal = any(
                        float(cross_by_id[r.id][9] or 0.0) > 0.0 for r in day_rows if r.id in cross_by_id
                    )
                    if incoming_cal_total == 0.0 and (existing_pos_cal or cross_pos_cal):
                        noop_cal_days.add(day_str)
                        daily_unique.pop((user_id, f"mi_fitness_activity_{day_str}"), None)

            # Collect every day that might be touched by cross-day merges/moves (including
            # all-zero calorie streams whose placement rank may still move a row across days
            # while value protection preserves the non-zero calories) and capture legacy
            # pre-v1.1.0 daily_activity rows (steps/distance with no backing step samples).
            cross_candidate_days: set[str] = set()
            for day_str in all_days:
                for r in samples_by_day.get(day_str, {}).values():
                    old = cross_by_id.get(r.id)
                    if old is not None:
                        cross_candidate_days.add(old[1])
                        cross_candidate_days.add(day_str)

            legacy_daily_guard: dict[str, tuple[int, int, float, float, bool, bool, float]] = {}
            for cand_day in sorted(cross_candidate_days):
                orig_daily = raw_cur.execute(
                    "SELECT steps, steps_recorded, distance_m, active_kcal "
                    "FROM daily_activity WHERE user_id = ? AND id = ?",
                    (user_id, f"mi_fitness_activity_{cand_day}"),
                ).fetchone()
                if orig_daily is None:
                    continue
                orig_samp = raw_cur.execute(
                    "SELECT COUNT(*), MAX(CASE WHEN steps IS NOT NULL THEN 1 ELSE 0 END), "
                    "COALESCE(SUM(distance_m), 0.0), COALESCE(SUM(active_kcal), 0.0) "
                    "FROM activity_samples WHERE user_id = ? AND date = ?",
                    (user_id, cand_day),
                ).fetchone()
                orig_steps = int(orig_daily[0] or 0)
                orig_rec = int(orig_daily[1]) if orig_daily[1] is not None else int(orig_steps > 0)
                orig_dist = float(orig_daily[2] or 0.0)
                orig_kcal = float(orig_daily[3] or 0.0)
                has_step_samp = bool(orig_samp and orig_samp[1])
                samp_dist = float(orig_samp[2] or 0.0) if orig_samp else 0.0
                samp_kcal = float(orig_samp[3] or 0.0) if orig_samp else 0.0
                legacy_steps = (orig_rec == 1 or orig_steps > 0) and not has_step_samp
                legacy_dist = orig_dist > 0.0 and samp_dist == 0.0
                if legacy_steps or legacy_dist:
                    legacy_daily_guard[cand_day] = (
                        orig_steps,
                        orig_rec,
                        orig_dist,
                        orig_kcal,
                        legacy_steps,
                        legacy_dist,
                        samp_kcal,
                    )

            # Resolve cross-day PK collisions by merging per-row observed fields instead of
            # letting day-level stream flags blindly delete an un-synced stream at a shared minute.
            # Also apply the exact same placement rank to same-day PK collisions with differing
            # timezone offsets and to noop_cal_days (separating value protection from placement).
            reconcile_days: set[str] = set()
            stale_cross_ids: list[str] = []
            in_place_updates: list[tuple[Any, ...]] = []
            noop_placement_updates: list[tuple[Any, ...]] = []
            noop_cross_moved_rows: dict[str, list[BaseModel]] = {}
            protected_ids_by_day: dict[str, set[str]] = {}
            dropped_from_day: set[str] = set()
            cross_preserved_cal_days: set[str] = set()
            same_day_winning_tz: dict[str, str] = {}
            cross_merged_days: set[str] = set()

            # Pre-compute which cross-day candidate dates will have positive standalone calories
            # (from surviving DB rows or incoming rows after placement resolution) so zero-valued
            # standalone calorie samples never wipe positive embedded step calories on days without
            # positive standalone calories, matching cloud_activity.py's per-day dominance rule.
            cross_decisions: dict[tuple[str, str], tuple[bool, str]] = {}
            days_with_pos_cal: set[str] = set()
            if cross_candidate_days:
                cand_list = sorted(cross_candidate_days)
                for k in range(0, len(cand_list), del_chunk_size):
                    part = cand_list[k : k + del_chunk_size]
                    ph = ",".join("?" * len(part))
                    for row in raw_cur.execute(
                        f"SELECT date, id FROM activity_samples "
                        f"WHERE user_id = ? AND date IN ({ph}) "
                        f"AND calories_source = 'calories' AND active_kcal > 0",
                        [user_id, *part],
                    ):
                        if row[1] not in all_incoming_target:
                            days_with_pos_cal.add(row[0])

                for day_str in all_days:
                    has_activity, has_calories = day_streams[day_str]
                    is_noop_cal = day_str in noop_cal_days
                    day_map = samples_by_day.get(day_str)
                    if not day_map:
                        continue
                    for (_uid_k, rid), r in day_map.items():
                        old = cross_by_id.get(rid)
                        new_kcal = float(getattr(r, "active_kcal", 0.0) or 0.0)
                        new_csrc = str(getattr(r, "calories_source", "none") or "none")
                        inc_has_cal = has_calories and not is_noop_cal and new_csrc == "calories"
                        if old is None:
                            if day_str in cross_candidate_days and inc_has_cal and new_kcal > 0.0:
                                days_with_pos_cal.add(day_str)
                            continue
                        old_day = old[1]
                        old_ts = old[2]
                        old_tz = old[4]
                        old_sid_s = str(old[5] or "")
                        old_col = old[6]
                        old_kcal = float(old[9] or 0.0)
                        old_csrc = str(old[10] or "none")
                        inc_rank = _activity_placement_rank(
                            getattr(r, "timestamp", None),
                            str(getattr(r, "timezone", "UTC") or "UTC"),
                            getattr(r, "collected_at", None),
                            str(getattr(r, "sid", "") or ""),
                            day_str,
                        )
                        old_rank = _activity_placement_rank(old_ts, str(old_tz or "UTC"), old_col, old_sid_s, old_day)
                        incoming_wins = inc_rank >= old_rank
                        target_day = day_str if incoming_wins else old_day
                        cross_decisions[(day_str, rid)] = (incoming_wins, target_day)
                        if inc_has_cal:
                            if new_kcal > 0.0:
                                days_with_pos_cal.add(target_day)
                        elif old_csrc == "calories" and old_kcal > 0.0:
                            days_with_pos_cal.add(target_day)

            for day_str in all_days:
                has_activity, has_calories = day_streams[day_str]
                is_noop_cal = day_str in noop_cal_days
                day_map = samples_by_day.get(day_str)
                if not day_map:
                    continue
                has_steps_in_day = any(getattr(r, "steps", None) is not None for r in day_map.values())

                for (uid_k, rid), r in list(day_map.items()):
                    # Same-day PK collision: enforce identical placement rank as one-shot cloud_activity.py.
                    same_old = same_by_id.get(rid)
                    if same_old is not None:
                        old_ts = same_old[2]
                        old_bucket = str(same_old[3] or "")
                        old_tz = str(same_old[4] or "UTC")
                        old_sid_s = str(same_old[5] or "")
                        old_col = same_old[6]
                        r_ts_val = getattr(r, "timestamp", None)
                        r_ts_iso = r_ts_val.isoformat() if isinstance(r_ts_val, datetime) else str(r_ts_val or "")
                        r_bucket = str(getattr(r, "bucket_start", "") or "")
                        r_tz = str(getattr(r, "timezone", "UTC") or "UTC")
                        if (r_ts_iso, r_bucket, r_tz) != (str(old_ts or ""), old_bucket, old_tz):
                            inc_rank = _activity_placement_rank(
                                r_ts_val, r_tz, getattr(r, "collected_at", None), str(getattr(r, "sid", "") or ""), day_str
                            )
                            old_rank = _activity_placement_rank(old_ts, old_tz, old_col, old_sid_s, day_str)
                            if inc_rank < old_rank:
                                if not is_noop_cal:
                                    old_ts_dt = (
                                        datetime.fromisoformat(old_ts)
                                        if isinstance(old_ts, str) and old_ts
                                        else old_ts
                                    )
                                    day_map[(uid_k, rid)] = r.model_copy(
                                        update={"timestamp": old_ts_dt, "bucket_start": old_bucket, "timezone": old_tz}
                                    )
                                    if old_tz != "UTC":
                                        same_day_winning_tz[day_str] = old_tz
                            elif is_noop_cal:
                                merged_col = _max_collected_at(getattr(r, "collected_at", None), old_col)
                                merged_col_iso = (
                                    merged_col.isoformat() if isinstance(merged_col, datetime) else merged_col
                                )
                                noop_placement_updates.append(
                                    (r_ts_iso, r_bucket, r_tz, merged_col_iso, user_id, rid)
                                )
                                if r_tz != "UTC":
                                    same_day_winning_tz[day_str] = r_tz
                            elif r_tz != "UTC":
                                same_day_winning_tz[day_str] = r_tz
                        continue

                    old = cross_by_id.get(rid)
                    if old is None:
                        continue
                    (
                        _old_id,
                        old_day,
                        old_ts,
                        _old_bucket,
                        old_tz,
                        old_sid,
                        old_col,
                        old_steps,
                        old_dist_raw,
                        old_kcal_raw,
                        old_csrc_raw,
                    ) = old
                    old_dist = float(old_dist_raw or 0.0)
                    old_kcal = float(old_kcal_raw or 0.0)
                    old_csrc = str(old_csrc_raw or "none")
                    old_sid_s = str(old_sid or "")

                    incoming_wins, target_day = cross_decisions[(day_str, rid)]

                    new_steps = getattr(r, "steps", None)
                    new_dist = float(getattr(r, "distance_m", 0.0) or 0.0)
                    new_kcal = float(getattr(r, "active_kcal", 0.0) or 0.0)
                    new_csrc = str(getattr(r, "calories_source", "none") or "none")
                    new_sid_s = str(getattr(r, "sid", "") or "")
                    merged_col = _max_collected_at(getattr(r, "collected_at", None), old_col)

                    # Determine per-row which stream(s) actually observed this physical minute
                    # (a day with both streams can still contain minutes observed by only one stream).
                    inc_has_step = has_activity and (
                        new_steps is not None or new_dist > 0.0 or new_csrc in ("steps", "none")
                    )
                    inc_has_cal = has_calories and not is_noop_cal and new_csrc == "calories"

                    if is_noop_cal:
                        # All-zero standalone calorie stream: protect positive calories while still
                        # honoring deterministic placement rank across calendar days.
                        m_steps = old_steps
                        m_dist = old_dist
                        m_sid = (
                            (old_sid_s or new_sid_s)
                            if (old_steps is not None or old_dist > 0.0)
                            else (new_sid_s or old_sid_s)
                        )
                        if old_kcal > 0.0:
                            m_kcal, m_csrc = old_kcal, old_csrc
                        else:
                            m_kcal, m_csrc = new_kcal, new_csrc
                    elif not has_activity and has_calories:
                        m_steps = old_steps
                        m_dist = old_dist
                        m_sid = (
                            (old_sid_s or new_sid_s)
                            if (old_steps is not None or old_dist > 0.0)
                            else (new_sid_s or old_sid_s)
                        )
                        if (
                            new_kcal == 0.0
                            and old_csrc == "steps"
                            and old_kcal > 0.0
                            and target_day not in days_with_pos_cal
                        ):
                            m_kcal, m_csrc = old_kcal, old_csrc
                        else:
                            m_kcal, m_csrc = new_kcal, new_csrc
                    elif has_activity and not has_steps_in_day:
                        m_steps = old_steps
                        m_dist = new_dist if new_dist > 0.0 else old_dist
                        m_sid = (old_sid_s or new_sid_s) if old_steps is not None else (new_sid_s or old_sid_s)
                        if not has_calories:
                            if (
                                (old_csrc == "calories" and (old_kcal > 0.0 or target_day in days_with_pos_cal))
                                or (new_kcal == 0.0 and old_kcal > 0.0)
                            ):
                                m_kcal, m_csrc = old_kcal, old_csrc
                            else:
                                m_kcal, m_csrc = new_kcal, new_csrc
                        elif not inc_has_cal:
                            if old_csrc == "calories" and (old_kcal > 0.0 or target_day in days_with_pos_cal):
                                m_kcal, m_csrc = old_kcal, "calories"
                            elif new_kcal == 0.0 and new_dist == 0.0 and old_kcal > 0.0:
                                m_kcal, m_csrc = old_kcal, old_csrc
                            else:
                                m_kcal, m_csrc = new_kcal, new_csrc
                        elif new_kcal == 0.0 and new_dist == 0.0 and old_kcal > 0.0:
                            m_kcal, m_csrc = old_kcal, old_csrc
                        else:
                            m_kcal, m_csrc = new_kcal, new_csrc
                    else:
                        # has_activity and has_steps_in_day (with or without standalone calories at day level).
                        if inc_has_step:
                            m_steps = new_steps
                            m_dist = new_dist
                            m_sid = new_sid_s or old_sid_s
                        else:
                            m_steps = old_steps
                            m_dist = old_dist
                            m_sid = (
                                (old_sid_s or new_sid_s)
                                if (old_steps is not None or old_dist > 0.0)
                                else (new_sid_s or old_sid_s)
                            )
                        if inc_has_cal:
                            if (
                                new_kcal == 0.0
                                and old_csrc == "steps"
                                and old_kcal > 0.0
                                and target_day not in days_with_pos_cal
                            ):
                                m_kcal, m_csrc = old_kcal, old_csrc
                            else:
                                m_kcal, m_csrc = new_kcal, "calories"
                        elif old_csrc == "calories" and (old_kcal > 0.0 or target_day in days_with_pos_cal):
                            m_kcal, m_csrc = old_kcal, "calories"
                        elif inc_has_step:
                            if target_day in days_with_pos_cal:
                                m_kcal, m_csrc = 0.0, "none"
                            else:
                                m_kcal, m_csrc = new_kcal, new_csrc
                        else:
                            m_kcal, m_csrc = old_kcal, old_csrc

                    reconcile_days.add(old_day)
                    reconcile_days.add(day_str)

                    if incoming_wins:
                        stale_cross_ids.append(rid)
                        merged_rec = r.model_copy(
                            update={
                                "steps": m_steps,
                                "distance_m": m_dist,
                                "active_kcal": m_kcal,
                                "calories_source": m_csrc,
                                "sid": m_sid,
                                "collected_at": merged_col,
                            }
                        )
                        if is_noop_cal:
                            noop_cross_moved_rows.setdefault(day_str, []).append(merged_rec)
                        else:
                            day_map[(uid_k, rid)] = merged_rec
                            cross_merged_days.add(day_str)
                            if has_activity and not has_calories and m_csrc == "calories" and target_day in days_with_pos_cal:
                                cross_preserved_cal_days.add(day_str)
                    else:
                        if not is_noop_cal or (m_steps, m_dist, m_kcal, m_csrc) != (
                            old_steps,
                            old_dist,
                            old_kcal,
                            old_csrc,
                        ):
                            merged_col_iso = (
                                merged_col.isoformat() if isinstance(merged_col, datetime) else merged_col
                            )
                            in_place_updates.append(
                                (m_steps, m_dist, m_kcal, m_csrc, m_sid, merged_col_iso, user_id, rid)
                            )
                        protected_ids_by_day.setdefault(old_day, set()).add(rid)
                        dropped_from_day.add(day_str)
                        del day_map[(uid_k, rid)]
                        if old_day in existing_by_day:
                            existing_by_day[old_day] = [
                                (rid, m_csrc, m_steps, m_dist, m_kcal) if row[0] == rid else row
                                for row in existing_by_day[old_day]
                            ]

            if stale_cross_ids:
                _delete_ids(stale_cross_ids)
                stale_set = set(stale_cross_ids)
                for old_day in reconcile_days:
                    if old_day in existing_by_day:
                        existing_by_day[old_day] = [r for r in existing_by_day[old_day] if r[0] not in stale_set]
            if in_place_updates:
                conn.executemany(
                    "UPDATE activity_samples SET steps = ?, distance_m = ?, active_kcal = ?, "
                    "calories_source = ?, sid = ?, collected_at = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = ? AND id = ?",
                    in_place_updates,
                )
            if noop_placement_updates:
                conn.executemany(
                    "UPDATE activity_samples SET timestamp = ?, bucket_start = ?, timezone = ?, "
                    "collected_at = ?, updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = ? AND id = ?",
                    noop_placement_updates,
                )
            for day_str in dropped_from_day:
                if not samples_by_day.get(day_str):
                    daily_unique.pop((user_id, f"mi_fitness_activity_{day_str}"), None)

            # Pre-compute existing positive standalone calories for step-only days AFTER cross-day
            # cleanup/merge so Step 1 writes the exact reconciled active_kcal in one pass (zero no-op churn).
            step_only_preserved_cal: dict[str, float] = {}
            for day_str, (has_activity, has_calories) in day_streams.items():
                if has_activity and not has_calories:
                    ex_rows = existing_by_day[day_str]
                    ex_has_cal = any(r[1] == "calories" and float(r[4] or 0.0) > 0.0 for r in ex_rows)
                    inc_rows = list(samples_by_day.get(day_str, {}).values())
                    inc_cal_sum = sum(
                        float(getattr(r, "active_kcal", 0.0) or 0.0)
                        for r in inc_rows
                        if getattr(r, "calories_source", None) == "calories"
                    )
                    if ex_has_cal or day_str in cross_preserved_cal_days or inc_cal_sum > 0.0:
                        ex_cal_sum = sum(float(r[4] or 0.0) for r in ex_rows if r[1] == "calories")
                        step_only_preserved_cal[day_str] = round(ex_cal_sum + inc_cal_sum, 2)
            if same_day_winning_tz:
                for key, rec in list(daily_unique.items()):
                    d_str = getattr(rec, "date", None)
                    win_tz = same_day_winning_tz.get(d_str) if d_str else None
                    if win_tz and getattr(rec, "timezone", "UTC") == "UTC":
                        daily_unique[key] = rec.model_copy(update={"timezone": win_tz})
                for d_str, win_tz in same_day_winning_tz.items():
                    if d_str in noop_cal_days:
                        conn.execute(
                            "UPDATE daily_activity SET timezone = ?, updated_at = CURRENT_TIMESTAMP "
                            "WHERE user_id = ? AND id = ? AND timezone = 'UTC'",
                            (win_tz, user_id, f"mi_fitness_activity_{d_str}"),
                        )
            if step_only_preserved_cal:
                for key, rec in list(daily_unique.items()):
                    d_str = getattr(rec, "date", None)
                    if d_str in step_only_preserved_cal:
                        daily_unique[key] = rec.model_copy(update={"active_kcal": step_only_preserved_cal[d_str]})

            # 1. Upsert daily_activity rows with accurate added/updated/skipped counts.
            if daily_unique:
                batch = list(daily_unique.items())
                probe_batch = max(1, min(UPSERT_CHUNK, variable_limit - 1))
                multi_batch = min(daily_table.multi_insert_batch, variable_limit // len(daily_table.insert_columns))
                encode_daily = daily_table._encode_fn
                for i in range(0, len(batch), probe_batch):
                    chunk = batch[i : i + probe_batch]
                    existing = self._count_existing(conn, daily_table.name, chunk, variable_limit, True)
                    encoded = [encode_daily(rec) for _, rec in chunk]
                    before = conn.total_changes
                    if existing == 0 and multi_batch > 1:
                        for j in range(0, len(encoded), multi_batch):
                            sub = encoded[j : j + multi_batch]
                            conn.execute(daily_table.multi_insert_sql(len(sub)), [v for row in sub for v in row])
                    elif multi_batch > 1:
                        for j in range(0, len(encoded), multi_batch):
                            sub = encoded[j : j + multi_batch]
                            conn.execute(daily_table.multi_upsert_sql(len(sub)), [v for row in sub for v in row])
                    else:
                        conn.executemany(daily_table.upsert_sql, encoded)
                    changed = conn.total_changes - before
                    added = len(chunk) - existing
                    updated = max(0, changed - added)
                    stats["added"] += added
                    stats["updated"] += updated
                    stats["skipped"] += existing - updated

            # 2. Reconcile intraday activity_samples per day via multi-row differential upsert.
            sample_multi_batch = min(sample_table.multi_insert_batch, variable_limit // len(sample_table.insert_columns))
            encode_sample = sample_table._encode_fn
            kcal_idx = sample_table.insert_columns.index("active_kcal")
            csrc_idx = sample_table.insert_columns.index("calories_source")
            sample_insert_prefix = sample_table._insert_prefix
            sample_row_ph = sample_table._row_placeholders

            def _exec_multi_conflict(encoded: list[tuple[Any, ...]], conflict_suffix: str) -> None:
                if not encoded:
                    return
                if sample_multi_batch > 1:
                    for j in range(0, len(encoded), sample_multi_batch):
                        sub = encoded[j : j + sample_multi_batch]
                        sql = sample_insert_prefix + ", ".join([sample_row_ph] * len(sub)) + conflict_suffix
                        conn.execute(sql, [v for row in sub for v in row])
                else:
                    conn.executemany(sample_insert_prefix + sample_row_ph + conflict_suffix, encoded)

            def _upsert_samples_full(rows: list[BaseModel], *, fresh_day: bool = False) -> None:
                if not rows:
                    return
                encoded = [encode_sample(r) for r in rows]
                if fresh_day and sample_multi_batch > 1:
                    for j in range(0, len(encoded), sample_multi_batch):
                        sub = encoded[j : j + sample_multi_batch]
                        conn.execute(sample_table.multi_insert_sql(len(sub)), [v for row in sub for v in row])
                elif sample_multi_batch > 1:
                    for j in range(0, len(encoded), sample_multi_batch):
                        sub = encoded[j : j + sample_multi_batch]
                        conn.execute(sample_table.multi_upsert_sql(len(sub)), [v for row in sub for v in row])
                else:
                    conn.executemany(sample_table.upsert_sql, encoded)

            collected_expr = (
                "CASE WHEN collected_at IS NOT NULL AND (excluded.collected_at IS NULL "
                "OR COALESCE(julianday(collected_at), 0) > COALESCE(julianday(excluded.collected_at), 0) "
                "OR (julianday(collected_at) IS NULL AND julianday(excluded.collected_at) IS NULL AND collected_at > excluded.collected_at)) "
                "THEN collected_at ELSE excluded.collected_at END"
            )
            cal_merge_suffix = (
                " ON CONFLICT(user_id, id) DO UPDATE SET "
                "timestamp = excluded.timestamp, bucket_start = excluded.bucket_start, timezone = excluded.timezone, "
                f"active_kcal = excluded.active_kcal, calories_source = excluded.calories_source, "
                f"collected_at = {collected_expr}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE (timestamp, bucket_start, timezone, active_kcal, calories_source, collected_at) IS NOT "
                f"(excluded.timestamp, excluded.bucket_start, excluded.timezone, "
                f"excluded.active_kcal, excluded.calories_source, {collected_expr})"
            )
            step_preserve_cal_suffix = (
                " ON CONFLICT(user_id, id) DO UPDATE SET "
                "date = excluded.date, timestamp = excluded.timestamp, "
                "steps = excluded.steps, distance_m = excluded.distance_m, sid = excluded.sid, "
                "bucket_start = excluded.bucket_start, timezone = excluded.timezone, "
                "active_kcal = CASE WHEN excluded.calories_source = 'calories' AND excluded.active_kcal > 0 "
                "THEN excluded.active_kcal WHEN calories_source = 'calories' THEN active_kcal ELSE 0.0 END, "
                "calories_source = CASE WHEN excluded.calories_source = 'calories' AND excluded.active_kcal > 0 "
                "THEN 'calories' WHEN calories_source = 'calories' THEN 'calories' ELSE 'none' END, "
                f"collected_at = {collected_expr}, updated_at = CURRENT_TIMESTAMP "
                "WHERE (date, timestamp, steps, distance_m, sid, bucket_start, timezone, active_kcal, calories_source, collected_at) IS NOT "
                "(excluded.date, excluded.timestamp, excluded.steps, excluded.distance_m, excluded.sid, "
                "excluded.bucket_start, excluded.timezone, "
                "CASE WHEN excluded.calories_source = 'calories' AND excluded.active_kcal > 0 "
                "THEN excluded.active_kcal WHEN calories_source = 'calories' THEN active_kcal ELSE 0.0 END, "
                "CASE WHEN excluded.calories_source = 'calories' AND excluded.active_kcal > 0 "
                f"THEN 'calories' WHEN calories_source = 'calories' THEN 'calories' ELSE 'none' END, {collected_expr})"
            )
            dist_replace_cal_suffix = (
                " ON CONFLICT(user_id, id) DO UPDATE SET "
                "timestamp = excluded.timestamp, bucket_start = excluded.bucket_start, timezone = excluded.timezone, "
                "distance_m = excluded.distance_m, "
                "active_kcal = excluded.active_kcal, calories_source = excluded.calories_source, "
                f"collected_at = {collected_expr}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE (timestamp, bucket_start, timezone, distance_m, active_kcal, calories_source, collected_at) IS NOT "
                f"(excluded.timestamp, excluded.bucket_start, excluded.timezone, "
                f"excluded.distance_m, excluded.active_kcal, excluded.calories_source, {collected_expr})"
            )
            dist_preserve_cal_suffix = (
                " ON CONFLICT(user_id, id) DO UPDATE SET "
                "timestamp = excluded.timestamp, bucket_start = excluded.bucket_start, timezone = excluded.timezone, "
                "distance_m = excluded.distance_m, "
                f"collected_at = {collected_expr}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE (timestamp, bucket_start, timezone, distance_m, collected_at) IS NOT "
                f"(excluded.timestamp, excluded.bucket_start, excluded.timezone, excluded.distance_m, {collected_expr})"
            )
            nodist_replace_cal_suffix = (
                " ON CONFLICT(user_id, id) DO UPDATE SET "
                "timestamp = excluded.timestamp, bucket_start = excluded.bucket_start, timezone = excluded.timezone, "
                "active_kcal = excluded.active_kcal, calories_source = excluded.calories_source, "
                f"collected_at = {collected_expr}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE (timestamp, bucket_start, timezone, active_kcal, calories_source, collected_at) IS NOT "
                f"(excluded.timestamp, excluded.bucket_start, excluded.timezone, "
                f"excluded.active_kcal, excluded.calories_source, {collected_expr})"
            )
            nodist_preserve_cal_suffix = (
                " ON CONFLICT(user_id, id) DO UPDATE SET "
                "timestamp = excluded.timestamp, bucket_start = excluded.bucket_start, timezone = excluded.timezone, "
                f"collected_at = {collected_expr}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE (timestamp, bucket_start, timezone, collected_at) IS NOT "
                f"(excluded.timestamp, excluded.bucket_start, excluded.timezone, {collected_expr})"
            )

            fully_replaced_days: set[str] = set()

            for day_str in all_days:
                has_activity, has_calories = day_streams[day_str]
                if day_str in noop_cal_days:
                    moved = noop_cross_moved_rows.get(day_str)
                    if moved:
                        _upsert_samples_full(moved, fresh_day=not existing_by_day[day_str])
                    continue
                day_rows = list(samples_by_day.get(day_str, {}).values())
                if not day_rows and day_str in dropped_from_day:
                    continue
                new_id_set = {r.id for r in day_rows} | protected_ids_by_day.get(day_str, set())
                existing_rows = existing_by_day[day_str]
                has_steps_in_day = any(getattr(r, "steps", None) is not None for r in day_rows)
                has_existing_steps = any(row[2] is not None for row in existing_rows)

                if has_activity and not has_steps_in_day and has_existing_steps:
                    # Distance-only or step-calorie-only payload in the steps stream:
                    # preserve prior step rows and match daily_activity distance/calorie conservation rules.
                    has_pos_dist = any(float(getattr(r, "distance_m", 0.0) or 0.0) > 0.0 for r in day_rows)
                    incoming_cal_total = sum(float(getattr(r, "active_kcal", 0.0) or 0.0) for r in day_rows)
                    existing_pos_cal = any(float(row[4] or 0.0) > 0.0 for row in existing_rows)
                    preserve_cal = (
                        ((not has_calories) and (day_str in step_only_preserved_cal))
                        or (not has_pos_dist and incoming_cal_total == 0.0 and existing_pos_cal)
                    )
                    obsolete = [
                        row[0]
                        for row in existing_rows
                        if row[2] is None
                        and (not preserve_cal or row[1] != "calories")
                        and row[0] not in new_id_set
                    ]
                    if obsolete:
                        _delete_ids(obsolete)
                    if preserve_cal:
                        if has_pos_dist:
                            zero_dist_ids = [
                                row[0]
                                for row in existing_rows
                                if row[2] is not None and row[0] not in new_id_set and float(row[3] or 0.0) != 0.0
                            ]
                            if zero_dist_ids:
                                _batch_exec_ids(
                                    "UPDATE activity_samples SET distance_m = 0.0, updated_at = CURRENT_TIMESTAMP "
                                    "WHERE user_id = ? AND id IN",
                                    [user_id],
                                    zero_dist_ids,
                                )
                    else:
                        if has_pos_dist:
                            clear_both_ids = [
                                row[0]
                                for row in existing_rows
                                if row[2] is not None
                                and row[0] not in new_id_set
                                and (float(row[3] or 0.0) != 0.0 or float(row[4] or 0.0) != 0.0 or row[1] != "none")
                            ]
                            if clear_both_ids:
                                _batch_exec_ids(
                                    "UPDATE activity_samples SET distance_m = 0.0, active_kcal = 0.0, "
                                    "calories_source = 'none', updated_at = CURRENT_TIMESTAMP "
                                    "WHERE user_id = ? AND id IN",
                                    [user_id],
                                    clear_both_ids,
                                )
                        else:
                            clear_cal_only_ids = [
                                row[0]
                                for row in existing_rows
                                if row[2] is not None
                                and row[0] not in new_id_set
                                and (float(row[4] or 0.0) != 0.0 or row[1] != "none")
                            ]
                            if clear_cal_only_ids:
                                _batch_exec_ids(
                                    "UPDATE activity_samples SET active_kcal = 0.0, calories_source = 'none', "
                                    "updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND id IN",
                                    [user_id],
                                    clear_cal_only_ids,
                                )
                    if day_rows:
                        if preserve_cal:
                            stripped = []
                            for r in day_rows:
                                vals = list(encode_sample(r))
                                if not (vals[csrc_idx] == "calories" and float(vals[kcal_idx] or 0.0) > 0.0):
                                    vals[kcal_idx] = 0.0
                                    vals[csrc_idx] = "none"
                                stripped.append(tuple(vals))
                            suffix = dist_preserve_cal_suffix if has_pos_dist else nodist_preserve_cal_suffix
                            _exec_multi_conflict(stripped, suffix)
                        else:
                            suffix = dist_replace_cal_suffix if has_pos_dist else nodist_replace_cal_suffix
                            _exec_multi_conflict([encode_sample(r) for r in day_rows], suffix)
                elif has_activity and has_calories:
                    if has_steps_in_day and day_str not in dropped_from_day and day_str not in cross_merged_days:
                        fully_replaced_days.add(day_str)
                    obsolete = [row[0] for row in existing_rows if row[0] not in new_id_set]
                    if obsolete:
                        _delete_ids(obsolete)
                    _upsert_samples_full(day_rows, fresh_day=not existing_rows)
                elif has_activity:
                    has_pos_standalone_cal = day_str in step_only_preserved_cal
                    if not has_pos_standalone_cal:
                        obsolete = [row[0] for row in existing_rows if row[0] not in new_id_set]
                        if obsolete:
                            _delete_ids(obsolete)
                        _upsert_samples_full(day_rows, fresh_day=not existing_rows)
                    else:
                        obsolete_non_cal = [
                            row[0]
                            for row in existing_rows
                            if not (row[1] == "calories" and float(row[4] or 0.0) > 0.0)
                            and row[0] not in new_id_set
                        ]
                        if obsolete_non_cal:
                            _delete_ids(obsolete_non_cal)
                        clear_step_ids = [
                            row[0]
                            for row in existing_rows
                            if row[1] == "calories"
                            and float(row[4] or 0.0) > 0.0
                            and row[0] not in new_id_set
                            and (row[2] is not None or float(row[3] or 0.0) != 0.0)
                        ]
                        if clear_step_ids:
                            _batch_exec_ids(
                                "UPDATE activity_samples SET steps = NULL, distance_m = 0.0, updated_at = CURRENT_TIMESTAMP "
                                "WHERE user_id = ? AND id IN",
                                [user_id],
                                clear_step_ids,
                            )
                        if day_rows:
                            stripped = []
                            for r in day_rows:
                                vals = list(encode_sample(r))
                                if not (vals[csrc_idx] == "calories" and float(vals[kcal_idx] or 0.0) > 0.0):
                                    vals[kcal_idx] = 0.0
                                    vals[csrc_idx] = "none"
                                stripped.append(tuple(vals))
                            _exec_multi_conflict(stripped, step_preserve_cal_suffix)
                        sum_kcal = raw_cur.execute(
                            "SELECT ROUND(COALESCE(SUM(active_kcal), 0.0), 2) FROM activity_samples "
                            "WHERE user_id = ? AND date = ?",
                            (user_id, day_str),
                        ).fetchone()[0]
                        conn.execute(
                            "UPDATE daily_activity SET active_kcal = ?, updated_at = CURRENT_TIMESTAMP "
                            "WHERE user_id = ? AND id = ? AND active_kcal IS NOT ?",
                            (sum_kcal, user_id, f"mi_fitness_activity_{day_str}", sum_kcal),
                        )
                elif has_calories:
                    obsolete_cal_only = [
                        row[0]
                        for row in existing_rows
                        if row[2] is None and float(row[3] or 0.0) == 0.0 and row[0] not in new_id_set
                    ]
                    if obsolete_cal_only:
                        _delete_ids(obsolete_cal_only)
                    clear_cal_ids = [
                        row[0]
                        for row in existing_rows
                        if (row[2] is not None or float(row[3] or 0.0) > 0.0)
                        and row[0] not in new_id_set
                        and (float(row[4] or 0.0) != 0.0 or row[1] != "none")
                    ]
                    if clear_cal_ids:
                        _batch_exec_ids(
                            "UPDATE activity_samples SET active_kcal = 0.0, calories_source = 'none', "
                            "updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND id IN",
                            [user_id],
                            clear_cal_ids,
                        )
                    if day_rows:
                        _exec_multi_conflict([encode_sample(r) for r in day_rows], cal_merge_suffix)

            # Reconcile every day affected by cross-day PK movement/merge (unless both streams
            # fully replaced that day in the current chunk without cross-day protected updates).
            # Enforce the per-day standalone-calorie dominance rule (matching cloud_activity.py)
            # before re-aggregating daily_activity so arrival order never changes totals, while
            # preserving legacy pre-v1.1.0 daily rows and untouched days without standalone calories.
            for affected_day in sorted(reconcile_days - (fully_replaced_days - set(protected_ids_by_day))):
                has_pos_standalone = (
                    raw_cur.execute(
                        "SELECT 1 FROM activity_samples "
                        "WHERE user_id = ? AND date = ? AND calories_source = 'calories' AND active_kcal > 0 "
                        "LIMIT 1",
                        (user_id, affected_day),
                    ).fetchone()
                    is not None
                )
                if has_pos_standalone:
                    conn.execute(
                        "UPDATE activity_samples SET active_kcal = 0.0, calories_source = 'none', "
                        "updated_at = CURRENT_TIMESTAMP "
                        "WHERE user_id = ? AND date = ? AND calories_source = 'steps'",
                        (user_id, affected_day),
                    )
                rem = raw_cur.execute(
                    "SELECT COUNT(*), COALESCE(SUM(steps), 0), "
                    "MAX(CASE WHEN steps IS NOT NULL THEN 1 ELSE 0 END), "
                    "ROUND(COALESCE(SUM(distance_m), 0.0), 2), "
                    "ROUND(COALESCE(SUM(active_kcal), 0.0), 2) "
                    "FROM activity_samples WHERE user_id = ? AND date = ?",
                    (user_id, affected_day),
                ).fetchone()
                guard = legacy_daily_guard.get(affected_day)
                if guard is not None:
                    orig_steps, orig_rec, orig_dist, orig_kcal, legacy_steps, legacy_dist, orig_samp_kcal = guard
                    rem_cnt = int(rem[0] or 0) if rem else 0
                    rem_has_step = bool(rem and rem[2])
                    rem_dist = float(rem[3] or 0.0) if rem else 0.0
                    rem_kcal = float(rem[4] or 0.0) if rem else 0.0
                    final_steps = int(rem[1]) if rem_has_step else (orig_steps if legacy_steps else 0)
                    final_rec = 1 if (rem_has_step or legacy_steps and orig_rec) else 0
                    final_dist = rem_dist if (rem_dist > 0.0 or not legacy_dist) else orig_dist
                    final_kcal = (
                        rem_kcal
                        if rem_cnt > 0
                        else (orig_kcal if orig_kcal > orig_samp_kcal else 0.0)
                    )
                    conn.execute(
                        "UPDATE daily_activity SET steps = ?, steps_recorded = ?, distance_m = ?, active_kcal = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND id = ?",
                        (final_steps, final_rec, final_dist, final_kcal, user_id, f"mi_fitness_activity_{affected_day}"),
                    )
                elif rem and rem[0] > 0:
                    cur = conn.execute(
                        "UPDATE daily_activity SET steps = ?, steps_recorded = ?, distance_m = ?, active_kcal = ?, "
                        "updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND id = ?",
                        (int(rem[1]), int(rem[2] or 0), float(rem[3]), float(rem[4]), user_id, f"mi_fitness_activity_{affected_day}"),
                    )
                    if cur.rowcount == 0:
                        meta_row = raw_cur.execute(
                            "SELECT timezone, MAX(collected_at) FROM activity_samples "
                            "WHERE user_id = ? AND date = ?",
                            (user_id, affected_day),
                        ).fetchone()
                        tz_val = str(meta_row[0] or "UTC") if meta_row else "UTC"
                        col_val = meta_row[1] if meta_row else None
                        conn.execute(
                            "INSERT INTO daily_activity "
                            "(id, provider, source_type, source_record_id, user_id, device_id, timezone, "
                            "collected_at, date, steps, distance_m, active_kcal, total_kcal, floors, "
                            "active_minutes, steps_recorded) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                f"mi_fitness_activity_{affected_day}",
                                "mi_fitness",
                                "cloud_session",
                                None,
                                user_id,
                                None,
                                tz_val,
                                col_val,
                                affected_day,
                                int(rem[1]),
                                float(rem[3]),
                                float(rem[4]),
                                None,
                                None,
                                None,
                                int(rem[2] or 0),
                            ),
                        )
                        stats["added"] += 1
                else:
                    conn.execute(
                        "DELETE FROM daily_activity WHERE user_id = ? AND id = ?",
                        (user_id, f"mi_fitness_activity_{affected_day}"),
                    )

            if last_record_ts is not None or completed is not None:
                self._write_sync_cursor(conn, user_id, "daily_activity", last_record_ts, completed)
            if clear_failures is not None:
                self._delete_sync_failures(conn, user_id, "daily_activity", clear_failures[0], clear_failures[1])
            if sync_failure is not None:
                self._write_sync_failure(conn, user_id, "daily_activity", sync_failure[0], sync_failure[1], sync_failure[2])
            conn.commit()
            if conn.total_changes != total_before or last_record_ts is not None or completed is not None:
                self._write_seq += 1
        return stats

    def _upsert_sleep(
        self,
        records: Iterable[SleepSession],
        sync_cursor: tuple[str, datetime | str | None, tuple[str, str] | None] | None,
        *,
        sync_failure: tuple[str, str, str, str] | None = None,
        clear_failures: tuple[str, str, str] | None = None,
    ) -> dict[str, int]:
        batch = list(records)
        if not batch and sync_cursor is None and sync_failure is None and clear_failures is None:
            return {"added": 0, "updated": 0, "skipped": 0}
        with self._write_connection() as conn:
            before = conn.total_changes
            stats = write_sleep_sessions(conn, batch)
            if sync_cursor is not None:
                user_id, last_record_ts, completed = sync_cursor
                self._write_sync_cursor(conn, user_id, "sleep", last_record_ts, completed)
            if clear_failures is not None:
                uid, start_d, end_d = clear_failures
                self._delete_sync_failures(conn, uid, "sleep", start_d, end_d)
            if sync_failure is not None:
                uid, start_d, end_d, reason = sync_failure
                self._write_sync_failure(conn, uid, "sleep", start_d, end_d, reason)
            conn.commit()
            if conn.total_changes != before:
                self._write_seq += 1
        return stats

    @staticmethod
    def _count_existing(
        conn: sqlite3.Connection,
        table_name: str,
        chunk: list[tuple[tuple[str, str], Any]],
        variable_limit: int,
        single_user: bool | None = None,
    ) -> int:
        first_uid = chunk[0][0][0]
        if single_user is None:
            single_user = all(key[0] == first_uid for key, _ in chunk)
        if single_user:
            placeholders = ",".join("?" * len(chunk))
            return conn.execute(
                f"SELECT COUNT(*) FROM {table_name} WHERE user_id = ? AND id IN ({placeholders})",
                [first_uid, *(key[1] for key, _ in chunk)],
            ).fetchone()[0]
        existing = 0
        probe_batch = max(1, min(_MULTI_USER_PROBE_CHUNK, variable_limit // 2))
        for j in range(0, len(chunk), probe_batch):
            sub = chunk[j : j + probe_batch]
            probe = ",".join(["(?,?)"] * len(sub))
            existing += conn.execute(
                f"SELECT COUNT(*) FROM {table_name} WHERE (user_id, id) IN (VALUES {probe})",
                [part for key, _ in sub for part in key],
            ).fetchone()[0]
        return existing

    def recent_sync_wait(self, user_id: str) -> int:
        """Call under the per-account recent lock. Read-only check without write-lock DDL contention."""
        with self._get_connection() as conn:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise ValueError(
                    f"数据库版本 v{version} 高于当前支持的 v{SCHEMA_VERSION}，已拒绝读取。"
                    "请升级程序或使用匹配的备份；可运行 doctor --offline 检查。"
                )
            present = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('agent_sync_limits', 'agent_sync_failures', 'agent_sync_cooldowns')"
                )
            }
            parts: list[str] = []
            params: list[str] = []
            if "agent_sync_limits" in present:
                parts.append("SELECT attempted_at + 3600 AS deadline FROM agent_sync_limits WHERE user_id=?")
                params.append(user_id)
            if "agent_sync_failures" in present:
                parts.append("SELECT failed_at + 60 AS deadline FROM agent_sync_failures WHERE user_id=?")
                params.append(user_id)
            if "agent_sync_cooldowns" in present:
                parts.append("SELECT retry_until AS deadline FROM agent_sync_cooldowns WHERE user_id=?")
                params.append(user_id)
            if not parts:
                return 0
            deadline = conn.execute(
                f"SELECT MAX(deadline) FROM ({' UNION ALL '.join(parts)})",
                params,
            ).fetchone()[0]
            return max(0, (deadline or 0) - int(time.time()))

    def finish_recent_sync(self, user_id: str, success: bool, *, retry_after_seconds: int = 60) -> None:
        now = int(time.time())
        max_wait_seconds = 30 * 86400
        wait_seconds = max(60, min(int(retry_after_seconds), max_wait_seconds))
        with self._write_connection() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS agent_sync_failures "
                "(user_id TEXT PRIMARY KEY, failed_at INTEGER NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS agent_sync_cooldowns "
                "(user_id TEXT PRIMARY KEY, retry_until INTEGER NOT NULL)"
            )
            if success:
                conn.execute("INSERT OR REPLACE INTO agent_sync_limits VALUES (?, ?)", (user_id, now))
                conn.execute("DELETE FROM agent_sync_failures WHERE user_id=?", (user_id,))
                conn.execute("DELETE FROM agent_sync_cooldowns WHERE user_id=?", (user_id,))
            else:
                conn.execute("INSERT OR REPLACE INTO agent_sync_failures VALUES (?, ?)", (user_id, now))
                conn.execute(
                    "INSERT INTO agent_sync_cooldowns VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET retry_until = MAX(retry_until, excluded.retry_until)",
                    (user_id, now + wait_seconds),
                )

    def update_sync_state(
        self, user_id: str, data_type: str, last_record_ts: datetime | str | None = None
    ) -> None:
        """记录同步时间；游标只前进不后退（补拉历史区间不会把增量起点拉回去）。"""
        with self._write_connection() as conn:
            self._write_sync_cursor(conn, user_id, data_type, last_record_ts)
            conn.commit()
            self._write_seq += 1

    _SYNC_FAILURES_DDL = SYNC_FAILURES_DDL

    @staticmethod
    def _has_sync_failures_table(conn: sqlite3.Connection) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_failures'"
            ).fetchone()
            is not None
        )

    @staticmethod
    def _write_sync_failure(
        conn: sqlite3.Connection,
        user_id: str,
        data_type: str,
        start_date: str,
        end_date: str,
        reason: str,
    ) -> int:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if start > end:
            return 0
        days = [
            (user_id, data_type, (start + timedelta(days=i)).isoformat(), str(reason)[:64])
            for i in range((end - start).days + 1)
        ]
        before = conn.total_changes
        conn.executemany(
            "INSERT INTO sync_failures (user_id, data_type, day, reason, failed_at) "
            "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(user_id, data_type, day) DO UPDATE SET "
            "reason = excluded.reason, failed_at = CURRENT_TIMESTAMP",
            days,
        )
        return conn.total_changes - before

    @staticmethod
    def _delete_sync_failures(
        conn: sqlite3.Connection,
        user_id: str,
        data_type: str,
        start_date: str,
        end_date: str,
    ) -> int:
        if not Database._has_sync_failures_table(conn):
            return 0
        return conn.execute(
            "DELETE FROM sync_failures WHERE user_id = ? AND data_type = ? AND day BETWEEN ? AND ?",
            (user_id, data_type, start_date, end_date),
        ).rowcount

    def record_sync_failure(
        self, user_id: str, data_type: str, start_date: str, end_date: str, reason: str
    ) -> None:
        """Persist failed/incomplete chunk days so cursors never skip them and gap repair retries them."""
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if start > end:
            return
        with self._write_connection() as conn:
            changed = self._write_sync_failure(conn, user_id, data_type, start_date, end_date, reason)
            conn.commit()
            if changed:
                self._write_seq += 1

    def clear_sync_failures(self, user_id: str, data_type: str, start_date: str, end_date: str) -> None:
        """Clear pending failure markers once a chunk or gap-repair range succeeds cleanly."""
        with self._write_connection() as conn:
            changed = self._delete_sync_failures(conn, user_id, data_type, start_date, end_date)
            conn.commit()
            if changed:
                self._write_seq += 1

    def failed_sync_days(self, user_id: str, data_type: str, start_date: str, end_date: str) -> list[str]:
        with self._get_connection() as conn:
            if not self._has_sync_failures_table(conn):
                return []
            return [
                r[0]
                for r in conn.execute(
                    "SELECT day FROM sync_failures WHERE user_id = ? AND data_type = ? "
                    "AND day BETWEEN ? AND ? ORDER BY day",
                    (user_id, data_type, start_date, end_date),
                )
            ]

    def failed_sync_days_batch(
        self, user_id: str, data_types: Sequence[str], start_date: str, end_date: str
    ) -> dict[str, list[str]]:
        """Fetch failed sync days across multiple data types in a single SQL round-trip."""
        out: dict[str, list[str]] = {dt: [] for dt in data_types}
        if not out:
            return out
        with self._get_connection() as conn:
            if not self._has_sync_failures_table(conn):
                return out
            types_list = list(out)
            ph = ",".join("?" * len(types_list))
            for dt, day in conn.execute(
                f"SELECT data_type, day FROM sync_failures WHERE user_id = ? "
                f"AND data_type IN ({ph}) AND day BETWEEN ? AND ? ORDER BY data_type, day",
                [user_id, *types_list, start_date, end_date],
            ):
                out[dt].append(day)
        return out

    def latest_synced_day(self, user_id: str, data_type: str) -> str | None:
        """Return the latest date present in sync_days even if an ancient sync_failures row exists."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT MAX(day) FROM sync_days WHERE user_id = ? AND data_type = ?",
                (user_id, data_type),
            ).fetchone()
            return row[0] if row and row[0] else None

    def earliest_failed_sync_day(
        self, user_id: str, data_type: str, *, since: str | None = None
    ) -> str | None:
        with self._get_connection() as conn:
            if not self._has_sync_failures_table(conn):
                return None
            if since is not None:
                row = conn.execute(
                    "SELECT MIN(day) FROM sync_failures WHERE user_id = ? AND data_type = ? AND day >= ?",
                    (user_id, data_type, since),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT MIN(day) FROM sync_failures WHERE user_id = ? AND data_type = ?",
                    (user_id, data_type),
                ).fetchone()
            return row[0] if row and row[0] else None

    @staticmethod
    def _write_sync_cursor(
        conn: sqlite3.Connection, user_id: str, data_type: str, last_record_ts: datetime | str | None,
        completed: tuple[str, str] | None = None,
    ) -> None:
        has_failures = Database._has_sync_failures_table(conn)
        if completed:
            start, end = map(date.fromisoformat, completed)
            today = local_now().date()
            if start <= today:
                days = (start + timedelta(days=i) for i in range((min(today, end) - start).days + 1))
                conn.executemany(
                    "INSERT INTO sync_days VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET "
                    "closed = MAX(closed, excluded.closed)",
                    ((user_id, data_type, day.isoformat(), (today - day).days >= SYNC_LOOKBACK_DAYS) for day in days),
                )
            if has_failures:
                conn.execute(
                    "DELETE FROM sync_failures WHERE user_id = ? AND data_type = ? AND day BETWEEN ? AND ?",
                    (user_id, data_type, completed[0], completed[1]),
                )
        ts = (
            last_record_ts.isoformat() if isinstance(last_record_ts, datetime) else last_record_ts
        )
        if has_failures and ts is not None:
            row = conn.execute(
                "SELECT MIN(day) FROM sync_failures WHERE user_id = ? AND data_type = ?",
                (user_id, data_type),
            ).fetchone()
            earliest_failed = row[0] if row else None
            if earliest_failed is not None and ts[:10] >= earliest_failed:
                # Never advance the continuous cursor past an earlier unresolved failure gap.
                ts = None
        conn.execute(
            """
            INSERT INTO sync_cursor (user_id, data_type, last_sync_at, last_record_timestamp)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(user_id, data_type) DO UPDATE SET
                last_sync_at = CURRENT_TIMESTAMP,
                last_record_timestamp = NULLIF(MAX(
                    COALESCE(last_record_timestamp, ''), COALESCE(excluded.last_record_timestamp, '')
                ), '')
            """,
            (user_id, data_type, ts),
        )

    # ------------------------------------------------------------------- reads

    def synced_days(self, user_id: str, data_type: str, start: str, end: str) -> list[str]:
        """Absence requires a successful fetch after the upload grace period."""
        end = min(end, (local_now().date() - timedelta(days=SYNC_LOOKBACK_DAYS)).isoformat())
        with self._get_connection() as conn:
            return [r[0] for r in conn.execute(
                "SELECT day FROM sync_days WHERE user_id=? AND data_type=? "
                "AND day BETWEEN ? AND ? AND closed=1 ORDER BY day",
                (user_id, data_type, start, end),
            )]

    _CURSORS = """SELECT c.*, (SELECT MAX(day) FROM sync_days d WHERE
        d.user_id=c.user_id AND d.data_type=c.data_type) AS completed_through FROM sync_cursor c"""
    _CURSORS_WITH_FAILURES = """SELECT c.*, (SELECT MAX(d.day) FROM sync_days d WHERE
        d.user_id=c.user_id AND d.data_type=c.data_type AND d.day < COALESCE(
            (SELECT MIN(f.day) FROM sync_failures f WHERE f.user_id=c.user_id AND f.data_type=c.data_type),
            '9999-12-32'
        )) AS completed_through FROM sync_cursor c"""

    def get_sync_state(self, user_id: str, data_type: str) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            query = self._CURSORS_WITH_FAILURES if self._has_sync_failures_table(conn) else self._CURSORS
            row = conn.execute(
                query + " WHERE user_id = ? AND data_type = ?",
                (user_id, data_type),
            ).fetchone()
        if row is None:
            return None
        state = dict(row)
        state["last_record_timestamp"] = state["last_record_timestamp"] or None
        return state

    def get_all_sync_states(self, user_id: str) -> dict[str, dict[str, Any]]:
        """Batch fetch all sync cursors for one user in a single SQL round-trip."""
        with self._get_connection() as conn:
            query = self._CURSORS_WITH_FAILURES if self._has_sync_failures_table(conn) else self._CURSORS
            rows = conn.execute(
                query + " WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        states: dict[str, dict[str, Any]] = {}
        for row in rows:
            state = dict(row)
            state["last_record_timestamp"] = state["last_record_timestamp"] or None
            states[state["data_type"]] = state
        return states
