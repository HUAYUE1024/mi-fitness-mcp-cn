"""Offline health-only copies. Never attach a user-supplied database for writing."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import SCHEMA_VERSION, Database
from .migrations import activity_projection, reopen_recent_days
from .schema import TABLES

_COLUMNS = {t.name: sorted(t.all_columns) for t in TABLES.values()}
_COLUMNS["sync_cursor"] = ["data_type", "last_record_timestamp", "last_sync_at", "user_id"]

_COLUMNS["sync_days"] = ["closed", "data_type", "day", "user_id"]
_COLUMNS["sync_failures"] = ["data_type", "day", "failed_at", "reason", "user_id"]


def _inspect(conn: sqlite3.Connection, schema: str) -> dict:
    version = conn.execute(f"PRAGMA {schema}.user_version").fetchone()[0]
    if not 7 <= version <= SCHEMA_VERSION:
        raise ValueError("仅支持当前版本的数据库，请先确认版本")
    if conn.execute(f"PRAGMA {schema}.integrity_check").fetchone() != ("ok",):
        raise ValueError("SQLite 完整性检查失败")
    counts, duplicates = {}, {}
    for table, expected in _COLUMNS.items():
        if version == 7 and table == "sync_days":
            counts[table] = 0
            continue
        kind = conn.execute(
            f"SELECT type FROM {schema}.sqlite_schema WHERE name = ?", (table,)
        ).fetchone()
        if version < 11 and table == "sync_failures" and kind is None:
            counts[table] = 0
            continue
        if version < 13 and table == "activity_samples" and kind is None:
            counts[table] = 0
            continue
        columns = sorted(row[1] for row in conn.execute(f"PRAGMA {schema}.table_xinfo({table})"))
        if version < 14 and table == "activity_samples" and "calories_sid" not in columns:
            expected = [c for c in expected if c != "calories_sid"]
        if kind != ("table",) or columns != expected:
            raise ValueError("数据表结构不匹配")
        counts[table] = conn.execute(f"SELECT count(*) FROM {schema}.{table}").fetchone()[0]
    # Report candidates only. Different devices may legitimately overlap.
    for table in ("sleep_sessions", "workouts"):
        duplicates[table] = conn.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM {schema}.{table} "
            "GROUP BY user_id, start_at, end_at HAVING count(*) > 1)"
        ).fetchone()[0]
    return {"integrity": "ok", "rows": counts, "possible_duplicate_groups": duplicates}


def maintain(source: Path, output: Path | None = None) -> dict:
    """Read one SQLite snapshot, excluding api_keys, legacy tables and free pages."""
    uri = source.expanduser().resolve(strict=True).as_uri() + "?mode=ro"
    if output is None:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN")
            return _inspect(conn, "main")

    output = output.expanduser().absolute()
    if any(Path(str(output) + suffix).exists() for suffix in ("", "-wal", "-shm", "-journal")):
        raise ValueError("目标库或其附属文件已存在，请使用新路径")
    with TemporaryDirectory(dir=output.parent) as temp:
        target = Path(temp) / "copy.db"
        Database(target).close()
        with closing(sqlite3.connect(target.as_uri(), uri=True)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("ATTACH DATABASE ? AS src", (uri,))
            with conn:
                conn.execute("BEGIN")
                original = _inspect(conn, "src")
                version = conn.execute("PRAGMA src.user_version").fetchone()[0]
                for table, columns in _COLUMNS.items():
                    if not original["rows"][table]:
                        continue
                    names = ", ".join(columns)
                    select = names
                    if version < 14 and table in ("daily_activity", "activity_samples"):
                        present = {r[1] for r in conn.execute(f"PRAGMA src.table_info({table})")}
                        select = activity_projection(columns, present)
                    conn.execute(f"INSERT INTO main.{table} ({names}) SELECT {select} FROM src.{table}")
                reopen_recent_days(conn)
            if conn.execute("PRAGMA main.wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ValueError("备份写入未完成")
        if maintain(target) != original:
            raise ValueError("目标库校验失败")
        # Publish the verified single file atomically, never clobber an existing path.
        if os.name == "nt":
            target.rename(output)  # Windows rename is exclusive, even on volumes without hard links.
        else:
            os.link(target, output)
    return original
