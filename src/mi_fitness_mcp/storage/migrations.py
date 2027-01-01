"""Transactional SQLite schema creation and upgrades."""

import contextlib
import logging
import os
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

from mi_fitness_mcp.constants import SYNC_LOOKBACK_DAYS
from mi_fitness_mcp.reporting import local_now
from mi_fitness_mcp.security import api_key_id

from .schema import TABLES, Table

logger = logging.getLogger(__name__)

LEGACY_TABLE_SUFFIX = "_legacy_v2"
SCHEMA_VERSION = 14  # Nullable activity distance/energy and independent calorie source identity.


_CLEANUP_TABLE = "CREATE TABLE IF NOT EXISTS secret_cleanup (id INTEGER PRIMARY KEY, pending BLOB)"
_API_KEY_POLICY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("scopes", 'TEXT NOT NULL DEFAULT \'["read"]\''),
    ("expires_at", "TEXT"),
    ("rate_limit_rpm", "INTEGER"),
)
# Freeze the 8 legacy health data tables so adding v13+ tables never breaks pre-upgrade validation.
_LEGACY_V9_DATA_TABLES: frozenset[str] = frozenset(
    {
        "daily_activity",
        "sleep_sessions",
        "workouts",
        "body_measurements",
        "heart_rate_samples",
        "spo2_samples",
        "stress_samples",
        "abnormal_heart_beat_events",
    }
)
REQUIRED_TABLES: frozenset[str] = frozenset(
    {
        *(t.name for t in TABLES.values()),
        "sync_cursor",
        "api_keys",
        "sync_days",
        "agent_sync_limits",
        "sync_failures",
        "secret_cleanup",
    }
)


_V9_REQUIRED_TABLES: frozenset[str] = _LEGACY_V9_DATA_TABLES | {"sync_cursor", "api_keys", "sync_days"}
_V10_REQUIRED_TABLES: frozenset[str] = _V9_REQUIRED_TABLES | {"agent_sync_limits"}
_V11_REQUIRED_TABLES: frozenset[str] = _V10_REQUIRED_TABLES | {"sync_failures"}
_V12_REQUIRED_TABLES: frozenset[str] = _V11_REQUIRED_TABLES


def _required_tables_for_version(version: int) -> frozenset[str]:
    if version >= 13:
        return REQUIRED_TABLES
    if version == 12:
        return _V12_REQUIRED_TABLES
    if version == 11:
        return _V11_REQUIRED_TABLES
    if version == 10:
        return _V10_REQUIRED_TABLES
    if version == 9:
        return _V9_REQUIRED_TABLES
    return frozenset()


def missing_required_tables(conn: sqlite3.Connection) -> list[str]:
    """Return sorted required table names absent from the opened SQLite database."""
    present = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    return sorted(REQUIRED_TABLES - present)
SYNC_FAILURES_DDL = """CREATE TABLE IF NOT EXISTS sync_failures (
    user_id TEXT NOT NULL,
    data_type TEXT NOT NULL,
    day TEXT NOT NULL,
    reason TEXT NOT NULL,
    failed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, data_type, day)
) WITHOUT ROWID"""


_META_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "sync_cursor": ("user_id", "data_type", "last_sync_at", "last_record_timestamp"),
    "api_keys": (
        "key",
        "label",
        "user_id",
        "pass_token",
        "region",
        "created_at",
        "last_used_at",
        "revoked",
        "scopes",
        "expires_at",
        "rate_limit_rpm",
    ),
    "sync_days": ("user_id", "data_type", "day", "closed"),
    "agent_sync_limits": ("user_id", "attempted_at"),
    "sync_failures": ("user_id", "data_type", "day", "reason", "failed_at"),
    "secret_cleanup": ("id", "pending"),
}


def missing_api_key_columns(conn: sqlite3.Connection) -> list[str]:
    """Return missing v12 api_keys policy columns."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(api_keys)")}
    return [name for name, _ in _API_KEY_POLICY_COLUMNS if name not in present]


def missing_table_columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Return `{table_name: [missing_columns]}` across all required health and metadata tables."""
    missing: dict[str, list[str]] = {}
    for table in TABLES.values():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table.name})")}
        expected = (*table.insert_columns, "created_at", "updated_at")
        absent = [col for col in expected if col not in present]
        if absent:
            missing[table.name] = absent
    for table_name, expected in _META_TABLE_COLUMNS.items():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})")}
        absent = [col for col in expected if col not in present]
        if absent:
            missing[table_name] = absent
    return missing


def _verify_current_schema_integrity(conn: sqlite3.Connection) -> None:
    missing = missing_required_tables(conn)
    if missing:
        raise sqlite3.DatabaseError(
            f"数据库版本标记为 v{SCHEMA_VERSION}，但缺少必要表：{', '.join(missing)}。"
            "为保护历史数据，程序不会静默重建；请从备份恢复或运行 doctor --offline --diagnose sleep 检查。"
        )
    missing_cols = missing_api_key_columns(conn)
    if missing_cols:
        raise sqlite3.DatabaseError(
            f"数据库版本标记为 v{SCHEMA_VERSION}，但 api_keys 缺少必要列：{', '.join(missing_cols)}。"
            "为保护历史数据，程序不会静默重建；请从备份恢复或运行 doctor --offline 检查。"
        )
    missing_health_cols = missing_table_columns(conn)
    if missing_health_cols:
        details = "; ".join(f"{tbl}({', '.join(cols)})" for tbl, cols in sorted(missing_health_cols.items()))
        raise sqlite3.DatabaseError(
            f"数据库版本标记为 v{SCHEMA_VERSION}，但数据表缺少必要列：{details}。"
            "为保护历史数据，程序不会静默重建；请从备份恢复或运行 doctor --offline 检查。"
        )


def _checked_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 0:
        raise sqlite3.DatabaseError(
            f"数据库版本标记异常（v{version}），已拒绝打开或升级以保留原库。"
        )
    if version > SCHEMA_VERSION:
        raise ValueError(
            f"数据库版本 v{version} 高于当前支持的 v{SCHEMA_VERSION}，已拒绝写入。"
            "请升级程序或使用匹配的备份；可运行 doctor --offline 检查。"
        )
    return version


def begin_write(conn: sqlite3.Connection) -> int:
    # A newer app may have upgraded the file while this process waited for the writer.
    conn.execute("BEGIN IMMEDIATE")
    return _checked_version(conn)


def pending_credential_migrations(conn: sqlite3.Connection) -> int:
    """Local diagnostics: return only the count, never a credential or account."""
    return conn.execute("SELECT COUNT(*) FROM api_keys WHERE pass_token != ''").fetchone()[0]


def mark_secret_cleanup(conn: sqlite3.Connection) -> None:
    """Persist the purge request in the same transaction as the sensitive update."""
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("INSERT OR REPLACE INTO secret_cleanup VALUES (1, randomblob(16))")


def finish_secret_cleanup(conn: sqlite3.Connection) -> None:
    # A v10 created before this marker could have committed while a WAL reader was busy.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='secret_cleanup'").fetchone():
        begin_write(conn)
        conn.execute(_CLEANUP_TABLE)
        mark_secret_cleanup(conn)
        conn.commit()
    row = conn.execute("SELECT pending FROM secret_cleanup WHERE id=1").fetchone()
    if not row:
        return
    # PRAGMA wal_checkpoint(TRUNCATE) does not honor SQLite busy_timeout; retry
    # briefly (bounded by busy_timeout, max 2s) so concurrent openers serialize cleanly.
    timeout_row = conn.execute("PRAGMA busy_timeout").fetchone()
    timeout_ms = int(timeout_row[0]) if timeout_row and timeout_row[0] is not None else 0
    deadline = time.monotonic() + min(max(timeout_ms, 0) / 1000.0, 2.0)
    while True:
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        if not busy:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("数据库已提交，WAL 清理被占用；请关闭其他连接后重启，程序将自动重试")
        time.sleep(0.01)
    # A newer purge request may have been committed since the checkpoint.
    begin_write(conn)
    conn.execute("DELETE FROM secret_cleanup WHERE pending=?", (row[0],))
    conn.commit()


def migrate_key_ids(conn: sqlite3.Connection) -> None:
    legacy = conn.execute("SELECT key FROM api_keys WHERE instr(key, ':sha256:') = 0").fetchall()
    if legacy:
        mark_secret_cleanup(conn)
        conn.executemany("UPDATE api_keys SET key=? WHERE key=?", ((api_key_id(k), k) for k, in legacy))


def reopen_recent_days(conn: sqlite3.Connection) -> None:
    cutoff = local_now().date() - timedelta(days=SYNC_LOOKBACK_DAYS)
    conn.execute("UPDATE sync_days SET closed=0 WHERE day > ?", (cutoff.isoformat(),))


def retry_pending_secret_cleanup(db) -> bool:
    """Retry deferred WAL secret truncation if a pending marker still exists.

    Returns True when a pending cleanup completed cleanly, False when idle or still busy.
    """
    with db._get_connection() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='secret_cleanup'"
        ).fetchone():
            return False
        if not conn.execute("SELECT 1 FROM secret_cleanup WHERE id=1").fetchone():
            return False
        try:
            finish_secret_cleanup(conn)
            return True
        except RuntimeError as exc:
            logger.warning("%s（将在后台定期重试）", exc)
            return False


def activity_projection(columns, available: set[str]) -> str:
    """Project legacy rows for both migration and offline backup. Never infer a measured zero."""
    nullable = {"steps_recorded", "calories_sid"} - available
    return ", ".join(
        "NULL" if c in nullable else f"NULLIF({c}, 0)" if c in ("distance_m", "active_kcal") else c
        for c in columns
    )


class StorageMigrations:
    def _finish_cleanup_if_allowed(self, conn: sqlite3.Connection) -> None:
        try:
            finish_secret_cleanup(conn)
        except RuntimeError as exc:
            if getattr(self, "_defer_wal_cleanup", False) and "WAL" in str(exc):
                logger.warning("%s（已延迟至后续启动重试）", exc)
                return
            raise

    def _harden_db_permissions(self) -> None:
        # 健康数据属于敏感文件：主库与 WAL/SHM 均限制为仅当前用户可读写（Windows 上忽略即可）
        for path in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            with contextlib.suppress(OSError):
                if path.exists():
                    os.chmod(path, 0o600)

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.db_path.exists()
        if fresh:
            # Pre-create with 0600 before SQLite opens so -wal/-shm inherit restricted mode on POSIX.
            with contextlib.suppress(FileExistsError, OSError):
                os.close(os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        with self._get_connection() as conn:
            if _checked_version(conn) == SCHEMA_VERSION:
                _verify_current_schema_integrity(conn)
                self._finish_cleanup_if_allowed(conn)
                self._harden_db_permissions()
                return
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                self._enable_wal(conn)
            # DDL, row copy, cursor migration and schema version are one commit.
            current_version = begin_write(conn)
            if current_version == SCHEMA_VERSION:
                conn.rollback()  # Another process migrated while we waited for the writer.
                _verify_current_schema_integrity(conn)
                self._finish_cleanup_if_allowed(conn)
                self._harden_db_permissions()
                return
            if 0 < current_version < SCHEMA_VERSION:
                existing_tables = {
                    row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                if not existing_tables:
                    conn.rollback()
                    raise sqlite3.DatabaseError(
                        f"数据库版本标记为 v{current_version}，但未包含任何数据表；已拒绝静默升级以保留原库。"
                    )
                expected_tables = _required_tables_for_version(current_version)
                missing_legacy = sorted(expected_tables - existing_tables)
                if missing_legacy:
                    conn.rollback()
                    raise sqlite3.DatabaseError(
                        f"数据库版本标记为 v{current_version}，但缺少必需表：{', '.join(missing_legacy)}；"
                        "已拒绝静默升级以保留原库证据。请使用备份恢复或离线检查。"
                    )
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
                    revoked INTEGER NOT NULL DEFAULT 0,
                    scopes TEXT NOT NULL DEFAULT '["read"]',
                    expires_at TEXT,
                    rate_limit_rpm INTEGER
                )
                """
            )
            existing_key_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(api_keys)")
            }
            for col_name, col_def in _API_KEY_POLICY_COLUMNS:
                if col_name not in existing_key_cols:
                    conn.execute(f"ALTER TABLE api_keys ADD COLUMN {col_name} {col_def}")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_days (
                    user_id TEXT NOT NULL, data_type TEXT NOT NULL, day TEXT NOT NULL,
                    closed INTEGER NOT NULL, PRIMARY KEY(user_id, data_type, day)
                ) WITHOUT ROWID
            """)
            reopen_recent_days(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS agent_sync_limits (
                user_id TEXT PRIMARY KEY, attempted_at INTEGER NOT NULL
            ) WITHOUT ROWID""")
            conn.execute(SYNC_FAILURES_DDL)
            conn.execute(_CLEANUP_TABLE)
            if not fresh and current_version < 10 and conn.execute("SELECT 1 FROM api_keys LIMIT 1").fetchone():
                mark_secret_cleanup(conn)
            migrate_key_ids(conn)
            self._migrate_legacy_cursor(conn)
            _verify_current_schema_integrity(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
            self._finish_cleanup_if_allowed(conn)
        self._harden_db_permissions()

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
        activity = table.data_type in ("daily_activity", "activity_samples")
        # SQLite cannot remove NOT NULL in place. Reuse the transactional legacy copy.
        legacy_activity = activity and (
            any(r["notnull"] and r["name"] in ("distance_m", "active_kcal") for r in info)
            or (table.data_type == "activity_samples" and not any(r["name"] == "calories_sid" for r in info))
        )
        if info and (pk_cols != ["user_id", "id"] or legacy_activity):
            if recovery:
                # Two old-format copies: do not guess which backup to overwrite.
                raise sqlite3.DatabaseError(f"Conflicting legacy tables: {table.name} and {legacy}")
            conn.execute(f"ALTER TABLE {table.name} RENAME TO {legacy}")
            recovery = True
        conn.execute(table.ddl())
        if (
            not legacy_activity and pk_cols == ["user_id", "id"] and table.data_type == "daily_activity"
            and not any(r["name"] == "steps_recorded" for r in info)
        ):
            conn.execute("ALTER TABLE daily_activity ADD COLUMN steps_recorded BOOLEAN")
        if recovery:
            columns = (*table.insert_columns, "created_at", "updated_at")
            cols = ", ".join(columns)
            select = cols
            if activity:
                legacy_cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({legacy})")}
                if legacy_cols - set(columns):
                    raise sqlite3.DatabaseError(f"Unexpected columns in {legacy}; refusing lossy migration")
                select = activity_projection(columns, legacy_cols)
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
