"""SQLite storage layer. Table shapes live in `schema.py`; this module does the I/O."""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import threading
import time
import weakref
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp.security import file_lock
from mi_fitness_mcp.storage.schema import COMMON_COLUMNS, STEP_OBSERVED, TABLES, Table

if TYPE_CHECKING:
    from pydantic import BaseModel

UPSERT_CHUNK = 2000
_MULTI_USER_PROBE_CHUNK = 400  # 2 bound params per row stays far below SQLite limits
_SQLITE_MMAP_BYTES = 134_217_728  # 128 MiB memory-mapped I/O for fast covering index scans
_DENSE_SKIP_TABLES = frozenset({"heart_rate", "stress", "spo2"})
LEGACY_TABLE_SUFFIX = "_legacy_v2"
SCHEMA_VERSION = 7  # Preserve step-count provenance without rewriting old values.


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


def validate_date(value: str, name: str = "date") -> str:
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f"{name} 必须为 YYYY-MM-DD 格式，收到 {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} 必须为 YYYY-MM-DD 格式，收到 {value!r}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{name} 必须为 YYYY-MM-DD 格式，收到 {value!r}")
    return value


def _after_day_prefix(day: str) -> str:
    # A canonical ISO day ends in an ASCII digit. Its lexical successor is
    # outside that prefix, independent of end-of-month/year or UTC conversion.
    return day[:-1] + chr(ord(day[-1]) + 1)


def _next_day(value: str) -> str:
    day = datetime.strptime(value, "%Y-%m-%d").date()
    return _after_day_prefix(day.isoformat()) if day == date.max else (day + timedelta(days=1)).isoformat()


class Database:
    """SQLite database manager (WAL mode, thread-local persistent connections)."""

    def __init__(self, db_path: Path | str):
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
        try:
            self._init_db()
        except BaseException:
            self.close()
            raise

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("Database is closed")

    def _open_thread_connection(self) -> sqlite3.Connection:
        with self._conn_lock:
            self._check_open()
            owner = getattr(self._local, "owner", None)
            if owner is not None:
                return owner.conn
            # check_same_thread=False allows shutdown after all active leases have finished.
            conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA temp_store=MEMORY")
                conn.execute("PRAGMA cache_size=-16000")
                conn.execute(f"PRAGMA mmap_size={_SQLITE_MMAP_BYTES}")
                conn.execute("PRAGMA busy_timeout=30000")
            except BaseException:
                conn.close()
                raise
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
        with self._conn_lock:
            conn = self._open_thread_connection()
            self._active_leases += 1
            self._local.leases = getattr(self._local, "leases", 0) + 1
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
            raise
        finally:
            self._local.leases -= 1
            self._release_lease()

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

    def sync_lock(self, user_id: str) -> AbstractContextManager[None]:
        """Reserve a user's cloud sync across services sharing this database."""
        path = self.db_path.resolve()
        account = hashlib.sha256(user_id.encode()).hexdigest()[:24]
        return file_lock(path.with_name(f"{path.name}.sync-{account}.lock"), wait=False)

    def cache_token(self) -> tuple[int, int]:
        """Only compare PRAGMA data_version readings from the same observer connection."""
        with self._observer_lock:
            self._check_open()
            if self._observer is None:
                conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
                with self._conn_lock:
                    if self._closed:
                        conn.close()
                        raise RuntimeError("Database is closed")
                    self._observer = conn
                    self._connections.add(conn)
            version = int(self._observer.execute("PRAGMA data_version").fetchone()[0])
            if self._last_data_version is not None and version != self._last_data_version:
                # This includes commits by our own thread connections as well as other processes.
                self._external_version += 1
            self._last_data_version = version
            return self._write_seq, self._external_version

    # ------------------------------------------------------------------ schema

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.db_path.exists()
        if fresh:
            # Pre-create with 0600 before SQLite opens so -wal/-shm inherit restricted mode on POSIX.
            with contextlib.suppress(FileExistsError, OSError):
                os.close(os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        with self._get_connection() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
                return
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                self._enable_wal(conn)
            # DDL, row copy, cursor migration and schema version are one commit.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
                conn.rollback()  # Another process migrated while we waited for the writer.
                return
            for table in TABLES.values():
                self._migrate_legacy_table(conn, table)
                for index_name, ddl in table.index_specs():
                    self._ensure_index(conn, index_name, ddl)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_cursor (
                    user_id TEXT NOT NULL,
                    data_type TEXT NOT NULL,
                    last_sync_at TIMESTAMP,
                    last_record_timestamp TIMESTAMP,
                    PRIMARY KEY (user_id, data_type)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    key TEXT PRIMARY KEY,
                    label TEXT,
                    user_id TEXT NOT NULL,
                    pass_token TEXT NOT NULL,
                    region TEXT NOT NULL DEFAULT 'cn',
                    created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    revoked INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            self._migrate_legacy_cursor(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        if fresh:
            # 健康数据属于敏感文件：主库与 WAL/SHM 均限制为仅当前用户可读写（Windows 上忽略即可）
            for path in (
                self.db_path,
                Path(f"{self.db_path}-wal"),
                Path(f"{self.db_path}-shm"),
            ):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o600)

    @staticmethod
    def _ensure_index(conn: sqlite3.Connection, index_name: str, ddl: str) -> None:
        """Create an index or atomically rebuild it if its column definition changed."""
        existing = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index_name,)
        ).fetchone()
        expected = ddl.replace("CREATE INDEX IF NOT EXISTS ", "CREATE INDEX ", 1)
        if existing is not None and existing[0] != expected:
            conn.execute(f"DROP INDEX {index_name}")
        conn.execute(ddl)

    @staticmethod
    def _enable_wal(conn: sqlite3.Connection) -> None:
        # A rollback-journal to WAL transition can return SQLITE_BUSY without
        # honoring busy_timeout when another opener is reading the old schema.
        deadline = time.monotonic() + 30
        while True:
            try:
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                return
            except sqlite3.OperationalError as exc:
                if (
                    getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.01)

    @staticmethod
    def _migrate_legacy_table(conn: sqlite3.Connection, table: Table) -> None:
        """Migrate the old primary key or recover a table stranded by an earlier upgrade."""
        info = conn.execute(f"PRAGMA table_info({table.name})").fetchall()
        pk_cols = [r["name"] for r in sorted(info, key=lambda r: r["pk"]) if r["pk"]]
        legacy = table.name + LEGACY_TABLE_SUFFIX
        recovery = conn.execute(f"PRAGMA table_info({legacy})").fetchone() is not None
        if info and pk_cols != ["user_id", "id"]:
            if recovery:
                # Two old-format copies: do not guess which backup to overwrite.
                raise sqlite3.DatabaseError(f"Conflicting legacy tables: {table.name} and {legacy}")
            conn.execute(f"ALTER TABLE {table.name} RENAME TO {legacy}")
            recovery = True
        conn.execute(table.ddl())
        if (
            pk_cols == ["user_id", "id"] and table.data_type == "daily_activity"
            and not any(r["name"] == "steps_recorded" for r in info)
        ):
            conn.execute("ALTER TABLE daily_activity ADD COLUMN steps_recorded BOOLEAN")
        if recovery:
            columns = (*table.insert_columns, "created_at", "updated_at")
            cols = ", ".join(columns)
            select = cols
            if table.data_type == "daily_activity":
                legacy_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({legacy})")}
                if "steps_recorded" not in legacy_cols:
                    select = ", ".join("NULL" if name == "steps_recorded" else name for name in columns)
            # A v4 app might have synced into the new table after an interrupted migration.
            # Keep those newer rows on PK conflicts; other constraint errors roll back.
            conn.execute(
                f"INSERT INTO {table.name} ({cols}) SELECT {select} FROM {legacy} "
                "WHERE 1 ON CONFLICT(user_id, id) DO NOTHING"
            )
            conn.execute(f"DROP TABLE {legacy}")

    @staticmethod
    def _migrate_legacy_cursor(conn: sqlite3.Connection) -> None:
        """旧 sync_state 不区分账号：库里只有一个账号的数据时，把游标归给该账号，否则丢弃。"""
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_state'"
        ).fetchone():
            return
        for row in conn.execute("SELECT * FROM sync_state").fetchall():
            table = TABLES.get(row["data_type"])
            if table is None:
                continue
            users = conn.execute(f"SELECT DISTINCT user_id FROM {table.name} LIMIT 2").fetchall()
            if len(users) == 1:
                conn.execute(
                    "INSERT OR IGNORE INTO sync_cursor VALUES (?, ?, ?, ?)",
                    (
                        users[0]["user_id"],
                        row["data_type"],
                        row["last_sync_at"],
                        row["last_record_timestamp"],
                    ),
                )
        conn.execute("DROP TABLE sync_state")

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
    ) -> dict[str, int]:
        """Commit a synchronized chunk and its cursor in one transaction."""
        cursor = (user_id, last_record_ts) if last_record_ts is not None else None
        return self._upsert(data_type, records, cursor)

    def _upsert(
        self,
        data_type: str,
        records: Iterable[BaseModel],
        sync_cursor: tuple[str, datetime | str] | None = None,
    ) -> dict[str, int]:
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
        if not unique and sync_cursor is None:
            return stats

        sql = table.upsert_sql
        encode = table._encode_fn
        batch = list(unique.items())
        with self._write_lock, self._get_connection() as conn:
            # The existence probe must share the writer reservation with the UPSERT.
            conn.execute("BEGIN IMMEDIATE")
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
                else:
                    conn.executemany(sql, encoded)
                changed = conn.total_changes - before
                added = len(chunk) - existing
                updated = max(0, changed - added)
                stats["added"] += added
                stats["updated"] += updated
                stats["skipped"] += existing - updated
            if sync_cursor is not None:
                user_id, last_record_ts = sync_cursor
                self._write_sync_cursor(conn, user_id, data_type, last_record_ts)
            conn.commit()
            if stats["added"] or stats["updated"] or sync_cursor is not None:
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

    @staticmethod
    def _upsert_sql(table: Table) -> str:
        return table.upsert_sql

    def update_sync_state(
        self, user_id: str, data_type: str, last_record_ts: datetime | str | None = None
    ) -> None:
        """记录同步时间；游标只前进不后退（补拉历史区间不会把增量起点拉回去）。"""
        with self._write_lock, self._get_connection() as conn:
            self._write_sync_cursor(conn, user_id, data_type, last_record_ts)
            conn.commit()
            self._write_seq += 1

    @staticmethod
    def _write_sync_cursor(
        conn: sqlite3.Connection, user_id: str, data_type: str, last_record_ts: datetime | str | None
    ) -> None:
        ts = (
            last_record_ts.isoformat() if isinstance(last_record_ts, datetime) else last_record_ts
        )
        conn.execute(
            """
            INSERT INTO sync_cursor (user_id, data_type, last_sync_at, last_record_timestamp)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(user_id, data_type) DO UPDATE SET
                last_sync_at = CURRENT_TIMESTAMP,
                last_record_timestamp = MAX(
                    COALESCE(last_record_timestamp, ''), COALESCE(excluded.last_record_timestamp, '')
                )
            """,
            (user_id, data_type, ts),
        )

    # ------------------------------------------------------------------- reads

    def get_sync_state(self, user_id: str, data_type: str) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sync_cursor WHERE user_id = ? AND data_type = ?",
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
            rows = conn.execute(
                "SELECT * FROM sync_cursor WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        states: dict[str, dict[str, Any]] = {}
        for row in rows:
            state = dict(row)
            state["last_record_timestamp"] = state["last_record_timestamp"] or None
            states[state["data_type"]] = state
        return states

    @staticmethod
    def _select_clause(table: Table, columns: Sequence[str] | None) -> str:
        if not columns:
            return "*"
        valid = table.all_columns
        for col in columns:
            if col not in valid:
                raise ValueError(f"{table.data_type} 没有字段 {col!r}")
        return ", ".join(columns)

    @staticmethod
    def _range_filter(
        table: Table,
        user_id: str,
        start_date: str,
        end_date: str,
        where: dict[str, Any] | None,
    ) -> tuple[str, list[Any]]:
        """日期闭区间 + 等值过滤的 WHERE 子句。列名只接受表内已知字段，值一律参数化。"""
        validate_date(start_date, "start_date")
        validate_date(end_date, "end_date")
        clauses = ["user_id = ?", f"{table.time_col} >= ?", f"{table.time_col} < ?"]
        params: list[Any] = [user_id, start_date, _next_day(end_date)]
        for key, value in (where or {}).items():
            if key not in table.field_names:
                raise ValueError(f"{table.data_type} 没有可过滤的字段 {key!r}")
            clauses.append(f"{key} = ?")
            params.append(value)
        return " AND ".join(clauses), params

    def query(
        self,
        data_type: str,
        user_id: str,
        start_date: str,
        end_date: str,
        *,
        where: dict[str, Any] | None = None,
        limit: int | None = None,
        descending: bool = False,
        columns: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按日期闭区间读取。时间列保存本地时区 ISO 串，字符串区间比较即可走 (user_id, 时间) 索引。"""
        table = TABLES[data_type]
        select_cols = self._select_clause(table, columns)
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, where)
        order = "DESC" if descending else "ASC"
        tail = f"WHERE {where_sql} ORDER BY {table.time_col} {order}, rowid {order}"
        if limit is not None:
            tail += " LIMIT ?"
            params.append(max(0, int(limit)))
        with self._get_connection() as conn:
            if where and len(where) == 1 and (index := table.filtered_range_index(next(iter(where)))):
                try:
                    cursor = conn.execute(
                        f"SELECT {select_cols} FROM {table.name} INDEXED BY {index} {tail}", params
                    )
                except sqlite3.OperationalError as exc:
                    # A copied/partially migrated database can lack an optional index.
                    if str(exc) != f"no such index: {index}":
                        raise
                else:
                    return [dict(row) for row in cursor]
            return [dict(row) for row in conn.execute(f"SELECT {select_cols} FROM {table.name} {tail}", params)]

    def export_rows(
        self,
        data_type: str,
        user_id: str,
        start_date: str,
        end_date: str,
        columns: Sequence[str],
        *,
        include_count: bool = False,
        as_json: bool = False,
        as_csv: bool = False,
    ) -> AbstractContextManager[tuple[int | None, sqlite3.Cursor]]:
        """Validate before response headers, then open a dedicated, read-only snapshot."""
        if as_json and as_csv:
            raise ValueError("as_json and as_csv are mutually exclusive")
        if not columns:
            raise ValueError("columns must not be empty")
        table = TABLES[data_type]
        select = self._select_clause(table, columns)
        if as_json:
            # Columns are already allowlisted against table.all_columns above.
            json_args = ", ".join(f"'{col}', {col}" for col in columns)
            select = f"json_object({json_args})"
        elif as_csv:
            numeric = table._numeric_columns
            parts = [
                f"coalesce({col},'')"
                if col in numeric
                else (
                    f"CASE WHEN {col} IS NULL THEN '' "
                    f"WHEN instr({col},',') OR instr({col},'\"') "
                    f"OR instr({col},char(10)) OR instr({col},char(13)) "
                    f"THEN '\"'||replace({col},'\"','\"\"')||'\"' ELSE {col} END"
                )
                for col in columns
            ]
            if len(parts) == 1 and columns[0] in numeric:
                select = f"CAST({parts[0]} AS TEXT)"
            else:
                select = "||','||".join(parts)
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
        if start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        source = f"FROM {table.name} WHERE {where_sql}"

        @contextmanager
        def snapshot() -> Iterator[tuple[int | None, sqlite3.Cursor]]:
            # StreamingResponse can resume the generator on a different worker.
            # This connection belongs to the stream, not to any one thread.
            owner_tid = threading.get_ident()
            with self._conn_lock:
                self._check_open()
                conn = sqlite3.connect(
                    self.db_path.resolve().as_uri() + "?mode=ro", uri=True,
                    timeout=30, check_same_thread=False,
                )
                self._active_leases += 1
                self._export_leases_by_tid[owner_tid] = self._export_leases_by_tid.get(owner_tid, 0) + 1
            try:
                conn.execute("BEGIN")
                count = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0] if include_count else None
                sql = f"SELECT {select} {source} ORDER BY {table.time_col} ASC, rowid ASC"
                with contextlib.closing(conn.execute(sql, params)) as cursor:
                    yield count, cursor
            finally:
                try:
                    conn.close()
                finally:
                    with self._leases:
                        rem = self._export_leases_by_tid.get(owner_tid, 1) - 1
                        if rem <= 0:
                            self._export_leases_by_tid.pop(owner_tid, None)
                        else:
                            self._export_leases_by_tid[owner_tid] = rem
                        self._active_leases -= 1
                        if self._active_leases == 0:
                            self._leases.notify_all()

        return snapshot()

    def aggregate(
        self,
        data_type: str,
        user_id: str,
        start_date: str,
        end_date: str,
        column: str,
        where: dict[str, Any] | None = None,
        group: str | None = None,
    ) -> list[dict[str, Any]]:
        """数值列的 count/sum/min/avg/max，在 SQL 里完成，避免把逐分钟样本读进内存。

        group 取 None（整段一行）、"day" 或 "hour"。
        """
        table = TABLES[data_type]
        if column not in table.field_names:
            raise ValueError(f"{data_type} 没有字段 {column!r}")
        if group not in (None, "day", "hour"):
            raise ValueError("group 必须是 None、'day' 或 'hour'")
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, where)
        stats = (
            f"COUNT({column}) AS count, SUM({column}) AS sum, MIN({column}) AS min, "
            f"ROUND(AVG({column}), 1) AS avg, MAX({column}) AS max"
        )
        if group is None:
            sql = f"SELECT {stats} FROM {table.name} WHERE {where_sql}"
        else:
            span = 10 if group == "day" else 13
            sql = (
                f"SELECT substr({table.time_col}, 1, {span}) AS bucket, {stats} "
                f"FROM {table.name} WHERE {where_sql} GROUP BY bucket ORDER BY bucket"
            )
        if group == "day" and data_type in _DENSE_SKIP_TABLES and not where:
            return [dict(row) for row in self._daily_rows(table, params, stats, [], sql)]
        with self._get_connection() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    @staticmethod
    def _indexed_days(
        conn: sqlite3.Connection,
        table: Table,
        user_id: str,
        lower: str | None = None,
        upper: str | None = None,
        *,
        record_count: int | None = None,
    ) -> list[str] | None:
        """Use ordered seeks only with the time index and a sufficiently dense range."""
        column, index = table.time_col, table.time_index
        indexed_source = f"FROM {table.name} INDEXED BY {index} WHERE user_id = ?"
        source = indexed_source
        params = [user_id]
        if upper is not None:
            source += f" AND {column} < ?"
            params.append(upper)
        bounded_source, bounded_params = source, params
        if lower is not None:
            bounded_source += f" AND {column} >= ?"
            bounded_params = [*params, lower]
        prefix = f"SELECT substr({column}, 1, 10) {bounded_source}"
        first_sql = prefix + f" ORDER BY {column} LIMIT 1"
        try:
            row = conn.execute(first_sql, bounded_params).fetchone()
        except sqlite3.OperationalError as exc:
            if str(exc) == f"no such index: {index}":
                return None  # Repeated ORDER BY without this index would scan the range per day.
            raise
        if row is None:
            return []
        last = conn.execute(prefix + f" ORDER BY {column} DESC LIMIT 1", bounded_params).fetchone()[0]
        try:
            first_date, last_date = date.fromisoformat(row[0]), date.fromisoformat(last)
        except (TypeError, ValueError):
            return None
        if first_date.isoformat() != row[0] or last_date.isoformat() != last:
            return None
        if row[0] == last:
            return [last]
        # Average density heuristic: exact offset probe up to 1,024 days (~2.8 years),
        # and three O(1) 32-day window probes (head/mid/tail) beyond that so multi-year
        # dense histories keep skip-scans while wide sparse histories fall back cleanly.
        span = (last_date - first_date).days + 1
        needed = 32 * span
        if record_count is not None:
            if record_count < needed:
                return None
        elif span <= 1024:
            if (
                conn.execute(
                    f"SELECT 1 {bounded_source} LIMIT 1 OFFSET ?",
                    [*bounded_params, needed - 1],
                ).fetchone()
                is None
            ):
                return None
        else:
            head_end = _after_day_prefix((first_date + timedelta(days=31)).isoformat())
            mid_date = first_date + timedelta(days=span // 2)
            mid_start = (mid_date - timedelta(days=15)).isoformat()
            mid_end = _after_day_prefix((mid_date + timedelta(days=16)).isoformat())
            tail_start = (last_date - timedelta(days=31)).isoformat()
            tail_end = _after_day_prefix(last_date.isoformat())
            for win_start, win_end in (
                (first_date.isoformat(), head_end), (mid_start, mid_end), (tail_start, tail_end),
            ):
                lo = max(lower, win_start) if lower is not None else win_start
                hi = min(upper, win_end) if upper is not None else win_end
                if conn.execute(
                    f"SELECT 1 {indexed_source} AND {column} >= ? AND {column} < ? LIMIT 1 OFFSET 1023",
                    (user_id, lo, hi),
                ).fetchone() is None:
                    return None

        # Only one lower bound: two predicates can make SQLite traverse from
        # the original range start instead of moving the index cursor each day.
        seek = f"SELECT substr({column}, 1, 10) {source} AND {column} >= ? ORDER BY {column} LIMIT 1"
        days = []
        while row is not None:
            day = row[0]
            try:
                if date.fromisoformat(day).isoformat() != day:
                    return None
            except (TypeError, ValueError):
                return None
            days.append(day)
            row = conn.execute(seek, [*params, _after_day_prefix(day)]).fetchone()
        return days

    def _daily_rows(
        self, table: Table, params: list[Any], stats: str, bounds: list[Any], fallback: str
    ) -> list[sqlite3.Row]:
        """Aggregate populated days without sorting the entire sample range."""
        user_id, lower, upper = params
        with self._read_snapshot() as conn:
            days = self._indexed_days(conn, table, user_id, lower, upper)
            if days is None:
                return conn.execute(fallback, [*bounds, *params]).fetchall()
            col = table.time_col
            sql = (
                f"SELECT ? AS bucket, {stats} FROM {table.name} "
                f"WHERE user_id = ? AND {col} >= ? AND {col} < ?"
            )
            return [
                conn.execute(sql, [day, *bounds, user_id, max(lower, day),
                                   min(upper, _after_day_prefix(day))]).fetchone()
                for day in days
            ]

    def bucket_counts(
        self,
        data_type: str,
        user_id: str,
        start_date: str,
        end_date: str,
        column: str,
        edges: tuple[tuple[str, float, float], ...],
        where: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        """按 [low, high) 区间统计某数值列的样本数，一次扫描完成（edges 为 (名称, 下界, 上界)）。"""
        table = TABLES[data_type]
        if column not in table.field_names:
            raise ValueError(f"{data_type} 没有字段 {column!r}")
        if not edges:
            return {}
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, where)
        cases = ", ".join(
            f"SUM(CASE WHEN {column} >= ? AND {column} < ? THEN 1 ELSE 0 END)" for _ in edges
        )
        bounds = [bound for _, low, high in edges for bound in (low, high)]
        with self._get_connection() as conn:
            row = conn.execute(
                f"SELECT {cases} FROM {table.name} WHERE {where_sql}",
                [*bounds, *params],
            ).fetchone()
        return {name: int(row[i] or 0) for i, (name, _, _) in enumerate(edges)}

    def count(
        self,
        data_type: str,
        user_id: str,
        start_date: str,
        end_date: str,
        *,
        where: dict[str, Any] | None = None,
    ) -> int:
        table = TABLES[data_type]
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, where)
        with self._get_connection() as conn:
            return conn.execute(
                f"SELECT COUNT(*) FROM {table.name} WHERE {where_sql}",
                params,
            ).fetchone()[0]

    def heart_rate_summary_data(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        edges: tuple[tuple[str, float, float], ...],
    ) -> dict[str, Any]:
        """Single-snapshot daily + resting + overall + zone aggregation over heart_rate_samples."""
        table = TABLES["heart_rate"]
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
        uid, lower, upper = params
        bounds = [bound for _, low, high in edges for bound in (low, high)]
        type_index = table.filtered_range_index("sample_type")

        with self._read_snapshot() as conn:
            days_list = self._indexed_days(conn, table, uid, lower, upper)
            if days_list is None:
                zone_exprs = ", ".join(
                    f"SUM(CASE WHEN sample_type = 'passive' AND bpm >= ? AND bpm < ? THEN 1 ELSE 0 END) AS z_{i}"
                    for i in range(len(edges))
                )
                stats = (
                    "COUNT(bpm) AS count, SUM(bpm) AS sum, MIN(bpm) AS min, "
                    "ROUND(AVG(bpm), 1) AS avg, MAX(bpm) AS max, "
                    "MIN(CASE WHEN sample_type = 'resting' THEN bpm END) AS resting_bpm"
                )
                if zone_exprs:
                    stats += ", " + zone_exprs
                raw_rows = conn.execute(
                    f"SELECT substr(timestamp, 1, 10) AS bucket, {stats} "
                    f"FROM {table.name} WHERE {where_sql} GROUP BY bucket ORDER BY bucket",
                    [*bounds, *params],
                ).fetchall()
                return self._format_heart_rate_summary(raw_rows, edges)

            if not days_list:
                return self._format_heart_rate_summary([], edges)

            # Fast path: isolate rare resting/non-passive rows via the covering (user_id, sample_type,
            # timestamp, bpm) index so the dense per-day loop evaluates zero sample_type comparisons.
            if type_index:
                try:
                    resting_by_day = {
                        r[0]: r[1]
                        for r in conn.execute(
                            f"SELECT substr(timestamp, 1, 10) AS bucket, MIN(bpm) "
                            f"FROM {table.name} INDEXED BY {type_index} "
                            f"WHERE user_id = ? AND sample_type = 'resting' "
                            f"AND timestamp >= ? AND timestamp < ? GROUP BY bucket",
                            params,
                        ).fetchall()
                    }
                    non_passive_zones = [0] * len(edges)
                    if edges:
                        all_zone_exprs = ", ".join(
                            f"SUM(CASE WHEN bpm >= ? AND bpm < ? THEN 1 ELSE 0 END) AS z_{i}"
                            for i in range(len(edges))
                        )
                        # Seek to each distinct type, including values from older imports.
                        # An equality on type lets the same index bound timestamp as well.
                        np_row = conn.execute(
                            f"""
                            WITH RECURSIVE types(kind) AS (
                                SELECT MIN(sample_type) FROM {table.name} INDEXED BY {type_index}
                                WHERE user_id = ?
                                UNION ALL
                                SELECT (SELECT MIN(sample_type)
                                        FROM {table.name} INDEXED BY {type_index}
                                        WHERE user_id = ? AND sample_type > kind)
                                FROM types WHERE kind IS NOT NULL
                            )
                            SELECT {all_zone_exprs} FROM {table.name} INDEXED BY {type_index}
                            WHERE user_id = ? AND timestamp >= ? AND timestamp < ?
                            AND sample_type IN (SELECT kind FROM types WHERE kind != 'passive')
                            """,
                            [uid, uid, *bounds, *params],
                        ).fetchone()
                        non_passive_zones = [int(n or 0) for n in np_row]
                        day_stats = (
                            "COUNT(bpm) AS count, SUM(bpm) AS sum, MIN(bpm) AS min, "
                            f"ROUND(AVG(bpm), 1) AS avg, MAX(bpm) AS max, {all_zone_exprs}"
                        )
                    else:
                        day_stats = (
                            "COUNT(bpm) AS count, SUM(bpm) AS sum, MIN(bpm) AS min, "
                            "ROUND(AVG(bpm), 1) AS avg, MAX(bpm) AS max"
                        )
                    day_sql = (
                        f"SELECT ? AS bucket, {day_stats} FROM {table.name} "
                        f"WHERE user_id = ? AND timestamp >= ? AND timestamp < ?"
                    )
                    raw_rows = [
                        conn.execute(
                            day_sql,
                            [day, *bounds, uid, max(lower, day), min(upper, _after_day_prefix(day))],
                        ).fetchone()
                        for day in days_list
                    ]
                    return self._format_heart_rate_summary(
                        raw_rows,
                        edges,
                        resting_by_day=resting_by_day,
                        non_passive_zones=non_passive_zones,
                    )
                except sqlite3.OperationalError as exc:
                    if str(exc) != f"no such index: {type_index}":
                        raise

            zone_exprs = ", ".join(
                f"SUM(CASE WHEN sample_type = 'passive' AND bpm >= ? AND bpm < ? THEN 1 ELSE 0 END) AS z_{i}"
                for i in range(len(edges))
            )
            stats = (
                "COUNT(bpm) AS count, SUM(bpm) AS sum, MIN(bpm) AS min, "
                "ROUND(AVG(bpm), 1) AS avg, MAX(bpm) AS max, "
                "MIN(CASE WHEN sample_type = 'resting' THEN bpm END) AS resting_bpm"
            )
            if zone_exprs:
                stats += ", " + zone_exprs
            day_sql = (
                f"SELECT ? AS bucket, {stats} FROM {table.name} "
                f"WHERE user_id = ? AND timestamp >= ? AND timestamp < ?"
            )
            raw_rows = [
                conn.execute(
                    day_sql,
                    [day, *bounds, uid, max(lower, day), min(upper, _after_day_prefix(day))],
                ).fetchone()
                for day in days_list
            ]
            return self._format_heart_rate_summary(raw_rows, edges)

    @staticmethod
    def _format_heart_rate_summary(
        raw_rows: list[sqlite3.Row],
        edges: tuple[tuple[str, float, float], ...],
        *,
        resting_by_day: dict[str, int | None] | None = None,
        non_passive_zones: list[int] | None = None,
    ) -> dict[str, Any]:
        if not raw_rows:
            return {
                "days": [],
                "overall": {"count": 0, "sum": None, "min": None, "avg": None, "max": None},
                "zone_samples": {name: 0 for name, _, _ in edges},
            }
        days = [
            {
                "date": r["bucket"],
                "resting_bpm": (
                    resting_by_day.get(r["bucket"])
                    if resting_by_day is not None
                    else r["resting_bpm"]
                ),
                "min_bpm": r["min"],
                "avg_bpm": r["avg"],
                "max_bpm": r["max"],
                "samples": r["count"],
            }
            for r in raw_rows
        ]
        total_count = sum(int(r["count"]) for r in raw_rows)
        total_sum = sum(int(r["sum"]) for r in raw_rows)
        overall = {
            "count": total_count,
            "sum": total_sum,
            "min": min(r["min"] for r in raw_rows),
            "avg": round(total_sum / total_count, 1) if total_count else None,
            "max": max(r["max"] for r in raw_rows),
        }
        zone_samples = {
            name: max(
                0,
                sum(int(r[f"z_{i}"] or 0) for r in raw_rows)
                - (non_passive_zones[i] if non_passive_zones is not None else 0),
            )
            for i, (name, _, _) in enumerate(edges)
        }
        return {"days": days, "overall": overall, "zone_samples": zone_samples}

    def period_heart_rate_stats(
        self, user_id: str, start_date: str, end_date: str
    ) -> tuple[float | None, float | None, int, int]:
        """Single-snapshot averages and sample counts, overall and resting."""
        table = TABLES["heart_rate"]
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
        type_index = table.filtered_range_index("sample_type")
        with self._read_snapshot() as conn:
            if type_index:
                try:
                    resting = conn.execute(
                        f"SELECT ROUND(AVG(bpm), 1), COUNT(*) FROM {table.name} INDEXED BY {type_index} "
                        f"WHERE user_id = ? AND sample_type = 'resting' "
                        f"AND timestamp >= ? AND timestamp < ?",
                        params,
                    ).fetchone()
                    overall = conn.execute(
                        f"SELECT ROUND(AVG(bpm), 1), COUNT(*) FROM {table.name} WHERE {where_sql}",
                        params,
                    ).fetchone()
                    return overall[0], resting[0], overall[1], resting[1]
                except sqlite3.OperationalError as exc:
                    if str(exc) != f"no such index: {type_index}":
                        raise
            row = conn.execute(
                f"SELECT ROUND(AVG(bpm), 1), "
                f"ROUND(AVG(CASE WHEN sample_type = 'resting' THEN bpm END), 1), "
                f"COUNT(bpm), COUNT(CASE WHEN sample_type = 'resting' THEN bpm END) "
                f"FROM {table.name} WHERE {where_sql}",
                params,
            ).fetchone()
        return row[0], row[1], row[2], row[3]

    def period_workout_stats(
        self, user_id: str, start_date: str, end_date: str
    ) -> tuple[int, int, float]:
        """Single-scan count, total minutes, and total kcal for workouts in range."""
        table = TABLES["workouts"]
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
        sql = (
            f"SELECT COUNT(*) AS n, COALESCE(SUM(duration_minutes), 0) AS mins, "
            f"COALESCE(SUM(calories_kcal), 0.0) AS kcal "
            f"FROM {table.name} WHERE {where_sql}"
        )
        with self._get_connection() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["n"]), int(row["mins"]), float(row["kcal"])

    def daily_activity_days(self, user_id: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
        """Merge devices by maximum, retaining NULL for days without observed steps."""
        where, params = self._range_filter(TABLES["daily_activity"], user_id, start_date, end_date, None)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"SELECT date, MAX(CASE WHEN {STEP_OBSERVED} THEN steps END) AS steps, "
                "MAX(distance_m) AS distance_m, MAX(active_kcal) AS active_kcal, "
                "MAX(total_kcal) AS total_kcal, MAX(floors) AS floors, MAX(active_minutes) AS active_minutes "
                f"FROM daily_activity WHERE {where} GROUP BY date ORDER BY date",
                params,
            ).fetchall()
        return [{k: v for k, v in dict(row).items() if k == "steps" or v is not None} for row in rows]

    def daily_max_steps(self, user_id: str) -> list[tuple[str, int]]:
        """Fetch deduplicated daily max steps across all history in one indexed scan."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT date, MAX(steps) AS steps FROM daily_activity "
                f"WHERE user_id = ? AND {STEP_OBSERVED} GROUP BY date ORDER BY date",
                (user_id,),
            ).fetchall()
        return [(r["date"], int(r["steps"])) for r in rows]

    def get_data_coverage(
        self, user_id: str, data_types: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        """每类数据的首/末日期、有数据的天数与记录条数。"""
        results = []
        wanted = set(data_types) if data_types else None
        with self._read_snapshot() as conn:
            for data_type, table in TABLES.items():
                if wanted is not None and data_type not in wanted:
                    continue
                if data_type in _DENSE_SKIP_TABLES:
                    count = conn.execute(
                        f"SELECT COUNT(*) FROM {table.name} WHERE user_id = ?", (user_id,)
                    ).fetchone()[0]
                    if not count:
                        continue
                    # Keep the legacy aggregate for small/sparse histories; its temp set is cheap.
                    if count >= 4096 and (days := self._indexed_days(conn, table, user_id, record_count=count)):
                        results.append({
                            "data_type": data_type, "first_date": days[0], "last_date": days[-1],
                            "days_with_data": len(days), "record_count": count,
                        })
                        continue
                expr = f"substr({table.time_col}, 1, 10)"
                row = conn.execute(
                    f"""
                    SELECT MIN({expr}) AS first_date, MAX({expr}) AS last_date,
                           COUNT(DISTINCT {expr}) AS days_with_data, COUNT(*) AS record_count
                    FROM {table.name} WHERE user_id = ?
                    """,
                    (user_id,),
                ).fetchone()
                if row["first_date"]:
                    results.append({"data_type": data_type, **dict(row)})
        return results

    def distinct_dates(
        self, data_type: str, user_id: str, start_date: str, end_date: str
    ) -> list[str]:
        table = TABLES[data_type]
        validate_date(start_date, "start_date")
        validate_date(end_date, "end_date")
        end = _next_day(end_date)
        with self._read_snapshot() as conn:
            if data_type in _DENSE_SKIP_TABLES:
                days = self._indexed_days(conn, table, user_id, start_date, end)
                if days is not None:
                    return days
            rows = conn.execute(
                f"SELECT DISTINCT substr({table.time_col}, 1, 10) AS d FROM {table.name} "
                f"WHERE user_id = ? AND {table.time_col} >= ? AND {table.time_col} < ? ORDER BY d",
                (user_id, start_date, end),
            ).fetchall()
        return [r["d"] for r in rows]

    def top(
        self,
        data_type: str,
        user_id: str,
        column: str,
        *,
        descending: bool = True,
        where: dict[str, Any] | None = None,
        columns: Sequence[str] | None = None,
    ) -> dict[str, Any] | None:
        """某数值列（忽略 NULL 与 0）的极值所在整行，用于个人纪录。"""
        table = TABLES[data_type]
        if column not in table.field_names:
            raise ValueError(f"{data_type} 没有字段 {column!r}")
        select_cols = self._select_clause(table, columns)
        clauses = ["user_id = ?", f"{column} > 0"]
        params: list[Any] = [user_id]
        for key, value in (where or {}).items():
            if key not in table.field_names:
                raise ValueError(f"{data_type} 没有可过滤的字段 {key!r}")
            clauses.append(f"{key} = ?")
            params.append(value)
        order = "DESC" if descending else "ASC"
        with self._get_connection() as conn:
            row = conn.execute(
                f"SELECT {select_cols} FROM {table.name} WHERE {' AND '.join(clauses)} "
                f"ORDER BY {column} {order} LIMIT 1",
                params,
            ).fetchone()
        return dict(row) if row else None

    def table_stats(self) -> dict[str, dict[str, Any]]:
        """每张表的总行数与账号数（status 命令用，不区分账号）。"""
        stats = {}
        with self._get_connection() as conn:
            for data_type, table in TABLES.items():
                row = conn.execute(
                    f"SELECT COUNT(*) AS n, COUNT(DISTINCT user_id) AS users FROM {table.name}"
                ).fetchone()
                stats[data_type] = {"records": row["n"], "users": row["users"]}
        return stats

    # --------------------------------------------------------------- API keys

    def api_key_row(self, key: str) -> sqlite3.Row | None:
        with self._get_connection() as conn:
            return conn.execute("SELECT * FROM api_keys WHERE key = ?", (key,)).fetchone()


__all__ = ["COMMON_COLUMNS", "TABLES", "Database", "validate_date"]
