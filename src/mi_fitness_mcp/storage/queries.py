"""Column-projected SQLite reads, coverage, analytics and streaming snapshots."""

from __future__ import annotations

import contextlib
import math
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from mi_fitness_mcp.constants import DATA_TYPES, MAX_SQLITE_LIMIT
from mi_fitness_mcp.security import api_key_id

from .schema import STEP_OBSERVED, TABLES, Table

_DENSE_SKIP_TABLES = frozenset({"heart_rate", "stress", "spo2", "activity_samples"})
_EPOCH_SENTINEL = -9223372036854775808


def csv_cell(value: Any) -> Any:
    """Escape spreadsheet formulas only in text; leave true numeric values numeric."""
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n"))
        or value.lstrip(" \t\r\n\v\f\ufeff\u00a0").startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value


def _csv_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    text = str(csv_cell(value))
    if '"' in text or "," in text or "\n" in text or "\r" in text:
        return '"' + text.replace('"', '""') + '"'
    return text


def _csv_col_sql(col: str, *, is_numeric: bool) -> str:
    """Pure-SQLite C fast path for safe ASCII text & numbers; falls back to csv_text() on any edge case."""
    if is_numeric:
        return f"CASE WHEN typeof({col}) IN ('text','blob') THEN csv_text({col}) ELSE coalesce({col},'') END"
    return (
        f"CASE WHEN typeof({col})='text' "
        f"AND substr({col},1,1) GLOB '[0-9A-Za-z_]' "
        f"AND instr({col},',')=0 AND instr({col},'\"')=0 "
        f"AND instr({col},char(10))=0 AND instr({col},char(13))=0 "
        f"THEN {col} ELSE csv_text({col}) END"
    )


def _round_half_up_2(value: float) -> float:
    """Match SQLite ROUND(x, 2) half-away-from-zero semantics for hourly folding."""
    if not math.isfinite(value) or value.is_integer():
        return float(value)
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _normalize_hour_bucket(bucket_start: str) -> str:
    """Normalize a 30m bucket_start to its hourly bucket, preserving timezone offset (DST-safe)."""
    if len(bucket_start) >= 19 and bucket_start[10] == "T":
        tail = bucket_start[19:]
        if not tail or tail == "Z" or tail[0] == "+" or (tail[0] == "-" and "+" not in tail):
            return bucket_start[:13] + ":00:00" + tail
    prefix = bucket_start[:13].replace(" ", "T")
    tail = bucket_start[19:]
    for sep in ("+", "-"):
        pos = tail.find(sep)
        if pos >= 0:
            return prefix + ":00:00" + tail[pos:]
    if "Z" in tail:
        return prefix + ":00:00Z"
    return prefix + ":00:00"


def _iso_epoch_key(iso: str) -> int:
    """Match SQLite COALESCE(CAST(strftime('%s', iso) AS INTEGER), _EPOCH_SENTINEL)."""
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return _EPOCH_SENTINEL
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() // 1)


def timestamp_key(iso: str) -> tuple[bool, datetime, str]:
    """Compare instants exactly; keep legacy naive/unparseable values in lexical order."""
    try:
        stamp = datetime.fromisoformat(iso)
        if stamp.tzinfo is not None:
            return True, stamp, iso
    except (TypeError, ValueError):
        pass
    return False, datetime.min, str(iso or "")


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
    day = date.fromisoformat(value)
    return _after_day_prefix(day.isoformat()) if day == date.max else (day + timedelta(days=1)).isoformat()


# A failed refresh leaves the last good data intact, not proof of current absence.
_EFFECTIVE_SYNC = """FROM sync_days AS d
    WHERE d.user_id=? AND d.data_type=? AND d.day BETWEEN ? AND ?
    AND NOT EXISTS (SELECT 1 FROM sync_failures AS f
                    WHERE f.user_id=d.user_id AND f.data_type=d.data_type AND f.day=d.day)"""


class StorageQueries:
    def has_time_index(self, data_type: str) -> bool:
        """Don't turn a missing index into a full table scan per month."""
        with self._get_connection() as conn:
            return conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (TABLES[data_type].time_index,),
            ).fetchone() is not None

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
        after: tuple[str, int] | None = None,
        include_rowid: bool = False,
    ) -> list[dict[str, Any]]:
        """按日期闭区间读取。时间列保存本地时区 ISO 串，字符串区间比较即可走 (user_id, 时间) 索引。"""
        table = TABLES[data_type]
        select_cols = self._select_clause(table, columns)
        if include_rowid:
            select_cols = f"rowid AS _cursor_rowid, {select_cols}"
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, where)
        if after is not None:
            cursor_ts, cursor_rowid = after
            next_day = _next_day(end_date)
            if descending:
                if cursor_ts < next_day:
                    # Tighten the single upper bound so SQLite seeks directly from cursor_ts.
                    where_sql = where_sql.replace(f"{table.time_col} < ?", f"{table.time_col} <= ?", 1)
                    params[2] = cursor_ts
                where_sql += f" AND ({table.time_col}, rowid) < (?, ?)"
            else:
                # Tighten the single lower bound so SQLite seeks directly from cursor_ts.
                if cursor_ts > start_date:
                    params[1] = cursor_ts
                where_sql += f" AND ({table.time_col}, rowid) > (?, ?)"
            params.extend((cursor_ts, int(cursor_rowid)))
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

    def query_latest(
        self,
        data_type: str,
        user_id: str,
        start_date: str,
        end_date: str,
        *,
        columns: Sequence[str],
        where: dict[str, Any] | None = None,
        daily_metric: str | None = None,
    ) -> list[dict[str, Any]]:
        """Latest row in range, or latest per day (non-null readings, but actual last workout)."""
        table = TABLES[data_type]
        col = table.time_col
        select = self._select_clause(table, columns)
        if col not in columns:
            raise ValueError(f"latest query must include {col}")
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, where)
        if daily_metric is not None:
            if daily_metric not in table.field_names:
                raise ValueError(f"{data_type} 没有字段 {daily_metric!r}")
            if data_type != "workouts":
                where_sql += f" AND {daily_metric} IS NOT NULL"
        sql = f"SELECT rowid, {select} FROM {table.name} WHERE {where_sql}"

        def candidates(conn: sqlite3.Connection) -> Iterator[sqlite3.Row]:
            if daily_metric is None:
                ranges = [(start_date, params[2])]
            else:
                days = (
                    self._indexed_days(conn, table, *params, dense_only=True)
                    if data_type in _DENSE_SKIP_TABLES and not where else None
                )
                if days is None:
                    # Sparse, filtered, malformed legacy dates or missing index.
                    yield from conn.execute(sql, params)
                    return
                ranges = [(d, _after_day_prefix(d)) for d in days]

            for lower, upper in ranges:
                bounds = [user_id, lower, upper, *params[3:]]
                head = conn.execute(f"{sql} ORDER BY {col} DESC, rowid DESC LIMIT 1", bounds).fetchone()
                if not head:
                    continue
                stamp = head[col]
                aware, dt, _ = timestamp_key(stamp)
                if not aware or dt.isoformat() != stamp:
                    yield from conn.execute(sql, bounds)
                    continue
                yield head
                # Same ISO shape, fractional seconds and offset: lexical order
                # is instant order. Only exceptions need exact Python comparison.
                # Offsets are <24h, so no contender can be >2 local days earlier.
                bounds[1] = max(lower, date.fromordinal(max(1, dt.toordinal() - 2)).isoformat())
                pattern = "????-??-??T??:??:??" + stamp[19:]
                yield from conn.execute(f"{sql} AND {col} NOT GLOB ?", [*bounds, pattern])

        winners: dict[str, tuple[tuple, sqlite3.Row]] = {}
        with self._read_snapshot() as conn:
            for row in candidates(conn):
                stamp = row[col]
                day = stamp[:10] if daily_metric is not None else ""
                rank = (timestamp_key(stamp), row[0])
                if day not in winners or rank > winners[day][0]:
                    winners[day] = (rank, row)
        return [{c: winners[d][1][c] for c in columns} for d in sorted(winners)]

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
            parts = [_csv_col_sql(col, is_numeric=col in numeric) for col in columns]
            if len(parts) == 1 and columns[0] in numeric:
                select = f"CAST({parts[0]} AS TEXT)"
            else:
                select = "||','||".join(parts)
        if data_type == "activity_samples":
            validate_date(start_date, "start_date")
            validate_date(end_date, "end_date")
            where_sql = "user_id = ? AND date >= ? AND date <= ?"
            params: list[Any] = [user_id, start_date, end_date]
            order_sql = "date ASC, COALESCE(CAST(strftime('%s', timestamp) AS INTEGER), -9223372036854775808) ASC, id ASC"
        else:
            where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
            order_sql = f"{table.time_col} ASC, rowid ASC"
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
            try:
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA temp_store=MEMORY")
                conn.execute("PRAGMA cache_size=-16000")
                conn.execute("PRAGMA mmap_size=134217728")
                conn.execute("PRAGMA busy_timeout=30000")
            except BaseException:
                conn.close()
                raise
            with self._conn_lock:
                if self._closed:
                    conn.close()
                    raise RuntimeError("Database is closed")
                self._active_leases += 1
                self._export_leases_by_tid[owner_tid] = self._export_leases_by_tid.get(owner_tid, 0) + 1
            try:
                if as_csv:
                    conn.create_function("csv_text", 1, _csv_text, deterministic=True)
                from . import SCHEMA_VERSION, DatabaseNotReadyError

                conn.execute("BEGIN")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if self._read_only and version != SCHEMA_VERSION:
                    raise DatabaseNotReadyError(
                        f"只读导出需要 v{SCHEMA_VERSION} 数据库，当前为 v{version}。请运行 doctor --offline 检查版本。"
                    )
                if version > SCHEMA_VERSION:
                    raise ValueError(
                        f"数据库版本 v{version} 高于当前支持的 v{SCHEMA_VERSION}，已拒绝读取。"
                        "请升级程序或使用匹配的备份；可运行 doctor --offline 检查。"
                    )
                count = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0] if include_count else None
                eff_source, eff_params, eff_order = source, params, order_sql
                if data_type == "activity_samples":
                    # Fast covering-index probe: when all rows in range share one canonical fixed offset,
                    # have unique timestamps, and date == substr(timestamp, 1, 10), lexical timestamp order
                    # equals (date, epoch, id) order — streaming straight off idx_activity_samples_user_timestamp
                    # with zero strftime() and zero TEMP B-TREE.
                    next_d = _next_day(end_date)
                    head = conn.execute(
                        "SELECT timestamp FROM activity_samples "
                        "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? LIMIT 1",
                        (user_id, start_date, next_d),
                    ).fetchone()
                    head_ts = str(head[0]) if head and head[0] is not None else ""
                    off = head_ts[19:] if len(head_ts) >= 20 and head_ts[10] == "T" else ""
                    valid_off = off == "Z" or (len(off) == 6 and off[0] in "+-" and off[3] == ":")
                    if valid_off:
                        pat = "????-??-??T??:??:??" + off
                        has_nonuniform = (
                            conn.execute(
                                "SELECT 1 FROM activity_samples "
                                "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
                                "AND timestamp NOT GLOB ? LIMIT 1",
                                (user_id, start_date, next_d, pat),
                            ).fetchone()
                            is not None
                        )
                        if not has_nonuniform:
                            ts_cnt = int(
                                conn.execute(
                                    "SELECT COUNT(*) FROM activity_samples "
                                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ?",
                                    (user_id, start_date, next_d),
                                ).fetchone()[0]
                                or 0
                            )
                            date_cnt = (
                                count
                                if count is not None
                                else int(conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0] or 0)
                            )
                            if ts_cnt == date_cnt and ts_cnt > 0:
                                has_dup_ts = (
                                    conn.execute(
                                        "SELECT 1 FROM activity_samples "
                                        "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
                                        "GROUP BY timestamp HAVING COUNT(*) > 1 LIMIT 1",
                                        (user_id, start_date, next_d),
                                    ).fetchone()
                                    is not None
                                )
                                if not has_dup_ts:
                                    eff_source = (
                                        "FROM activity_samples WHERE user_id = ? AND timestamp >= ? AND timestamp < ?"
                                    )
                                    eff_params = [user_id, start_date, next_d]
                                    eff_order = "timestamp ASC"
                sql = f"SELECT {select} {eff_source} ORDER BY {eff_order}"
                with contextlib.closing(conn.execute(sql, eff_params)) as cursor:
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

    @staticmethod
    def _stats_sql(column: str) -> str:
        # Reuse the same SUM/COUNT accumulators instead of a third AVG step
        # for every sample. COUNT(column) also excludes NULL on optional fields.
        return (
            f"COUNT({column}) AS count, SUM({column}) AS sum, MIN({column}) AS min, "
            f"ROUND(1.0 * SUM({column}) / COUNT({column}), 1) AS avg, MAX({column}) AS max"
        )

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
        stats = self._stats_sql(column)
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
        dense_only: bool = False,
        sample_floor: int = 0,
    ) -> list[str] | None:
        """Walk populated day prefixes using the (user_id, timestamp) index."""
        column, index = table.time_col, table.time_index
        source = f"FROM {table.name} INDEXED BY {index} WHERE user_id = :uid"
        if upper is not None:
            source += f" AND {column} < :upper"
        bounded = source + (f" AND {column} >= :lower" if lower is not None else "")
        params = {"uid": user_id, "lower": lower, "upper": upper}
        first_day = f"SELECT substr(MIN({column}), 1, 10)"
        probe = f"SELECT 1 {bounded} LIMIT 1 OFFSET :offset"
        # SQL equivalent of _after_day_prefix. The shape guard stops recursion
        # at a legacy malformed prefix, which triggers the ordinary scan below.
        try:
            if sample_floor and conn.execute(
                probe, {**params, "offset": sample_floor - 1},
            ).fetchone() is None:
                return None
            days = [row[0] for row in conn.execute(
                f"""
                WITH RECURSIVE days(day) AS (
                    {first_day} {bounded}
                    UNION ALL
                    SELECT ({first_day} {source}
                            AND {column} >= substr(day, 1, 9) || char(unicode(substr(day, 10, 1)) + 1))
                    FROM days WHERE day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                )
                SELECT day FROM days WHERE day IS NOT NULL
                """,
                params,
            )]
        except sqlite3.OperationalError as exc:
            if str(exc) == f"no such index: {index}":
                return None
            raise
        try:
            if any(date.fromisoformat(day).isoformat() != day for day in days):
                return None
        except (TypeError, ValueError):
            return None
        # Grouped statistics still need every sample; avoid a query per day on sparse data.
        # Cap probe offset at 4095 so multi-year dense scans don't walk tens of thousands of entries.
        if dense_only and len(days) > 1 and conn.execute(
            probe, {**params, "offset": min(4095, 32 * len(days) - 1)},
        ).fetchone() is None:
            return None
        return days

    def _daily_rows(
        self, table: Table, params: list[Any], stats: str, bounds: list[Any], fallback: str
    ) -> list[sqlite3.Row]:
        """Aggregate populated days without sorting the entire sample range."""
        user_id, lower, upper = params
        with self._read_snapshot() as conn:
            days = self._indexed_days(conn, table, user_id, lower, upper, dense_only=True)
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
        stats = self._stats_sql("bpm")
        with_resting = stats + ", AVG(CASE WHEN sample_type = 'resting' THEN bpm END) AS resting_bpm"
        for i in range(len(edges)):
            with_resting += (
                f", SUM(CASE WHEN sample_type = 'passive' AND bpm >= ? AND bpm < ? THEN 1 ELSE 0 END) AS z_{i}"
            )

        with self._read_snapshot() as conn:
            days_list = self._indexed_days(conn, table, uid, lower, upper, dense_only=True)
            if days_list is None:
                raw_rows = conn.execute(
                    f"SELECT substr(timestamp, 1, 10) AS bucket, {with_resting} "
                    f"FROM {table.name} WHERE {where_sql} GROUP BY bucket ORDER BY bucket",
                    [*bounds, *params],
                ).fetchall()
                return self._format_heart_rate_summary(raw_rows, edges)

            if not days_list:
                return self._format_heart_rate_summary([], edges)

            # Fast path: isolate rare resting/non-passive rows via the covering (user_id, sample_type,
            # timestamp, bpm) index so the dense per-day loop evaluates zero sample_type comparisons.
            day_stats = with_resting
            resting_by_day = non_passive_zones = None
            if type_index:
                try:
                    resting_by_day = {
                        r[0]: r[1]
                        for r in conn.execute(
                            f"SELECT substr(timestamp, 1, 10) AS bucket, AVG(bpm) "
                            f"FROM {table.name} INDEXED BY {type_index} "
                            f"WHERE user_id = ? AND sample_type = 'resting' "
                            f"AND timestamp >= ? AND timestamp < ? GROUP BY bucket",
                            params,
                        ).fetchall()
                    }
                    all_zone_exprs = ""
                    if edges:
                        zone_count = (
                            "COUNT(*) FILTER (WHERE bpm >= ? AND bpm < ?)"
                            if sqlite3.sqlite_version_info >= (3, 30, 0)
                            else "SUM(CASE WHEN bpm >= ? AND bpm < ? THEN 1 ELSE 0 END)"
                        )
                        all_zone_exprs = ", ".join(f"{zone_count} AS z_{i}" for i in range(len(edges)))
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
                    day_stats = stats + (", " + all_zone_exprs if edges else "")
                except sqlite3.OperationalError as exc:
                    if str(exc) != f"no such index: {type_index}":
                        raise
                    resting_by_day = None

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
                raw_rows, edges, resting_by_day=resting_by_day, non_passive_zones=non_passive_zones,
            )

    @classmethod
    def _format_heart_rate_summary(
        cls,
        raw_rows: list[sqlite3.Row],
        edges: tuple[tuple[str, float, float], ...],
        *,
        resting_by_day: dict[str, float | None] | None = None,
        non_passive_zones: list[int] | None = None,
    ) -> dict[str, Any]:
        def resting_average(row):
            value = resting_by_day.get(row["bucket"]) if resting_by_day is not None else row["resting_bpm"]
            return round(value, 2) if value is not None else None

        days = [
            {
                "date": r["bucket"],
                "resting_bpm": resting_average(r),
                "min_bpm": r["min"],
                "avg_bpm": r["avg"],
                "max_bpm": r["max"],
                "samples": r["count"],
            }
            for r in raw_rows
        ]
        zone_samples = {
            name: max(
                0,
                sum(int(r[f"z_{i}"] or 0) for r in raw_rows)
                - (non_passive_zones[i] if non_passive_zones is not None else 0),
            )
            for i, (name, _, _) in enumerate(edges)
        }
        return {"days": days, "overall": cls.heart_rate_overall(raw_rows), "zone_samples": zone_samples}

    @staticmethod
    def heart_rate_overall(rows: Sequence[sqlite3.Row | dict[str, Any]]) -> dict[str, Any]:
        """Combine days or months using sample counts, ignoring empty blocks."""
        populated = [r for r in rows if r["count"]]
        count = sum(r["count"] for r in populated)
        total = sum(r["sum"] for r in populated)
        return {
            "count": count, "sum": total if count else None,
            "min": min((r["min"] for r in populated), default=None),
            "avg": round(total / count, 1) if count else None,
            "max": max((r["max"] for r in populated), default=None),
        }

    @staticmethod
    def sample_mean(total: float | None, count: int) -> float | None:
        """Match SQLite ROUND(AVG(column), 1) half-away-from-zero in pure Python."""
        if not count or total is None:
            return None
        val = float(total) / float(count)
        return float(Decimal(str(val)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

    def period_heart_rate_stats(
        self, user_id: str, start_date: str, end_date: str
    ) -> tuple[float | None, float | None, int, int]:
        """Single-snapshot averages and sample counts, overall and resting."""
        total, resting, n, nr = self.period_heart_rate_totals(user_id, start_date, end_date)
        return self.sample_mean(total, n), self.sample_mean(resting, nr), n, nr

    def period_heart_rate_totals(
        self, user_id: str, start_date: str, end_date: str
    ) -> tuple[float, float, int, int]:
        """Keep exact sums for combining disjoint periods before rounding."""
        table = TABLES["heart_rate"]
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
        type_index = table.filtered_range_index("sample_type")
        with self._read_snapshot() as conn:
            if type_index:
                try:
                    resting = conn.execute(
                        f"SELECT TOTAL(bpm), COUNT(*) FROM {table.name} INDEXED BY {type_index} "
                        f"WHERE user_id = ? AND sample_type = 'resting' "
                        f"AND timestamp >= ? AND timestamp < ?",
                        params,
                    ).fetchone()
                    overall = conn.execute(
                        f"SELECT TOTAL(bpm), COUNT(*) FROM {table.name} WHERE {where_sql}",
                        params,
                    ).fetchone()
                    return overall[0], resting[0], overall[1], resting[1]
                except sqlite3.OperationalError as exc:
                    if str(exc) != f"no such index: {type_index}":
                        raise
            row = conn.execute(
                f"SELECT TOTAL(bpm), TOTAL(CASE WHEN sample_type = 'resting' THEN bpm END), "
                f"COUNT(bpm), COUNT(CASE WHEN sample_type = 'resting' THEN bpm END) "
                f"FROM {table.name} WHERE {where_sql}",
                params,
            ).fetchone()
        return row[0], row[1], row[2], row[3]

    def period_workout_stats(
        self, user_id: str, start_date: str, end_date: str
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Read session and field counts together with sync proof from the same snapshot."""
        table = TABLES["workouts"]
        where_sql, params = self._range_filter(table, user_id, start_date, end_date, None)
        sql = (
            "SELECT substr(start_at, 1, 10) AS day, COUNT(*) AS sessions, "
            "SUM(duration_minutes) AS duration_minutes, COUNT(calories_kcal) AS kcal_count, "
            "SUM(calories_kcal) AS calories_kcal "
            f"FROM {table.name} WHERE {where_sql} GROUP BY day ORDER BY day"
        )
        with self._read_snapshot() as conn:
            rows = {row["day"]: dict(row) for row in conn.execute(sql, params)}
            return rows, set(self.synced_days(user_id, "workouts", start_date, end_date))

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
        return [{k: v for k, v in dict(row).items() if k in ("steps", "distance_m", "active_kcal") or v is not None} for row in rows]

    def daily_max_steps(self, user_id: str, *, end_date: str | None = None) -> list[tuple[str, int]]:
        """Fetch deduplicated daily max steps across history (optionally capped at end_date) in one indexed scan."""
        clauses = ["user_id = ?", STEP_OBSERVED]
        params: list[Any] = [user_id]
        if end_date is not None:
            validate_date(end_date, "end_date")
            clauses.append("date <= ?")
            params.append(end_date)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"SELECT date, MAX(steps) AS steps FROM daily_activity "
                f"WHERE {' AND '.join(clauses)} GROUP BY date ORDER BY date",
                params,
            ).fetchall()
        return [(r["date"], int(r["steps"])) for r in rows]

    def latest_dates(
        self,
        user_id: str,
        data_types: Sequence[str] | None = None,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, str]:
        """O(log N) per-table latest local date lookup using covering time indexes (no full table scans)."""
        if start_date is not None:
            validate_date(start_date, "start_date")
        if end_date is not None:
            validate_date(end_date, "end_date")
        end_upper = _next_day(end_date) if end_date is not None else None
        wanted = tuple(data_types) if data_types else DATA_TYPES
        out: dict[str, str] = {}
        with self._read_snapshot() as conn:
            for data_type in wanted:
                table = TABLES.get(data_type)
                if table is None:
                    continue
                clauses = ["user_id = ?"]
                params: list[Any] = [user_id]
                if start_date is not None:
                    clauses.append(f"{table.time_col} >= ?")
                    params.append(start_date)
                if end_upper is not None:
                    clauses.append(f"{table.time_col} < ?")
                    params.append(end_upper)
                row = conn.execute(
                    f"SELECT substr(MAX({table.time_col}), 1, 10) FROM {table.name} WHERE {' AND '.join(clauses)}",
                    params,
                ).fetchone()
                if row and row[0]:
                    out[data_type] = row[0]
        return out

    def activity_samples_page(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        *,
        granularity: str = "30m",
        limit: int | None = None,
        after: tuple[str, int, str] | None = None,
        include_total: bool = False,
        cached_total: int | None = None,
        expected_cache_token: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Bounded, DST-chronological, rowid-independent intraday activity query.

        Walks populated dates one day at a time via `(user_id, date, bucket_start)` when `limit` is set,
        so a multi-year `limit=10` query reads only the minimum days required instead of materializing
        tens of thousands of rows in Python. Hourly buckets preserve the timezone offset so DST fall-back
        hours are never merged.
        """
        validate_date(start_date, "start_date")
        validate_date(end_date, "end_date")
        if start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        if granularity not in ("30m", "hour", "minute"):
            raise ValueError("granularity must be '30m', 'hour', or 'minute'")

        # Normalize space-vs-'T' separator and strip any fractional seconds before timezone offset.
        tz_tail = "substr(bucket_start, 20)"
        hour_expr = (
            "replace(substr(bucket_start, 1, 13), ' ', 'T') || ':00:00' || "
            f"CASE WHEN instr({tz_tail}, '+') > 0 THEN substr({tz_tail}, instr({tz_tail}, '+')) "
            f"WHEN instr({tz_tail}, '-') > 0 THEN substr({tz_tail}, instr({tz_tail}, '-')) "
            f"WHEN instr({tz_tail}, 'Z') > 0 THEN 'Z' ELSE '' END"
        )
        epoch_sentinel = _EPOCH_SENTINEL

        def _count_total(conn: sqlite3.Connection) -> int:
            if granularity == "minute":
                return int(
                    conn.execute(
                        "SELECT COUNT(*) FROM activity_samples WHERE user_id = ? AND date >= ? AND date <= ?",
                        (user_id, start_date, end_date),
                    ).fetchone()[0]
                )
            if granularity == "30m":
                return int(
                    conn.execute(
                        "SELECT COUNT(*) FROM ("
                        "SELECT 1 FROM activity_samples WHERE user_id = ? AND date >= ? AND date <= ? "
                        "GROUP BY date, bucket_start)",
                        (user_id, start_date, end_date),
                    ).fetchone()[0]
                )
            # Pre-collapse to distinct (date, bucket_start) via covering index inside SQLite C engine.
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM ("
                    f"SELECT 1 FROM ("
                    "SELECT date, bucket_start FROM activity_samples "
                    "WHERE user_id = ? AND date >= ? AND date <= ? "
                    "GROUP BY date, bucket_start"
                    f") GROUP BY date, {hour_expr})",
                    (user_id, start_date, end_date),
                ).fetchone()[0]
            )

        def _fold_hour_rows(
            day_str: str,
            raw_30m: list[tuple[Any, ...]],
            after_key: tuple[int, str] | None,
            need: int | None,
        ) -> list[tuple[dict[str, Any], tuple[str, int, str]]]:
            # Fold covering 30m tuples (bucket_start, steps, dist, kcal, sample_minutes) into DST-safe hours.
            # Preserve SQL NULL as None for distance_m and active_kcal (matching 30m and minute granularities).
            buckets: dict[str, list[Any]] = {}
            for bs, steps, dist, kcal, cnt in raw_30m:
                hb = _normalize_hour_bucket(bs)
                acc = buckets.get(hb)
                if acc is None:
                    buckets[hb] = [
                        steps,
                        float(dist) if dist is not None else None,
                        float(kcal) if kcal is not None else None,
                        int(cnt),
                    ]
                else:
                    if steps is not None:
                        acc[0] = steps if acc[0] is None else acc[0] + steps
                    if dist is not None:
                        acc[1] = float(dist) if acc[1] is None else acc[1] + float(dist)
                    if kcal is not None:
                        acc[2] = float(kcal) if acc[2] is None else acc[2] + float(kcal)
                    acc[3] += int(cnt)
            keyed: list[tuple[int, str, list[Any]]] = [
                (_iso_epoch_key(hb), hb, acc) for hb, acc in buckets.items()
            ]
            keyed.sort(key=lambda entry: (entry[0], entry[1]))
            out_list: list[tuple[dict[str, Any], tuple[str, int, str]]] = []
            for ep, hb, acc in keyed:
                if after_key is not None and (ep, hb) <= after_key:
                    continue
                item = {
                    "bucket_start": hb,
                    "date": day_str,
                    "steps": acc[0],
                    "distance_m": _round_half_up_2(acc[1]) if acc[1] is not None else None,
                    "active_kcal": _round_half_up_2(acc[2]) if acc[2] is not None else None,
                    "sample_minutes": acc[3],
                }
                out_list.append((item, (day_str, ep, hb)))
                if need is not None and len(out_list) >= need:
                    break
            return out_list

        def _query_day(
            conn: sqlite3.Connection,
            day_str: str,
            after_key: tuple[int, str] | None,
            need: int | None,
        ) -> list[tuple[dict[str, Any], tuple[str, int, str]]]:
            cur = conn.cursor()
            cur.row_factory = None
            if granularity == "minute":
                ep = f"COALESCE(CAST(strftime('%s', timestamp) AS INTEGER), {epoch_sentinel})"
                sql = (
                    f"SELECT id, date, timestamp, bucket_start, sid, steps, distance_m, active_kcal, {ep} AS _epoch "
                    "FROM activity_samples WHERE user_id = ? AND date = ?"
                )
                params: list[Any] = [user_id, day_str]
                if after_key is not None:
                    sql += f" AND ({ep} > ? OR ({ep} = ? AND id > ?))"
                    params.extend((after_key[0], after_key[0], after_key[1]))
                sql += " ORDER BY _epoch ASC, id ASC"
                if need is not None:
                    sql += " LIMIT ?"
                    params.append(need)
                return [
                    (
                        {
                            "date": r_date,
                            "timestamp": r_ts,
                            "bucket_start": r_bs,
                            "sid": r_sid,
                            "steps": r_steps,
                            "distance_m": r_dist,
                            "active_kcal": r_kcal,
                        },
                        (str(r_date), int(r_ep), str(r_id)),
                    )
                    for r_id, r_date, r_ts, r_bs, r_sid, r_steps, r_dist, r_kcal, r_ep in cur.execute(sql, params)
                ]
            if granularity == "30m":
                # 100% covering index scan on (user_id, date, bucket_start, steps, distance_m, active_kcal, sid).
                raw = cur.execute(
                    "SELECT bucket_start, CASE WHEN COUNT(steps) > 0 THEN SUM(steps) END, "
                    "ROUND(SUM(distance_m), 2), ROUND(SUM(active_kcal), 2), COUNT(*), MAX(sid) "
                    "FROM activity_samples WHERE user_id = ? AND date = ? GROUP BY date, bucket_start",
                    (user_id, day_str),
                ).fetchall()
                keyed = [(_iso_epoch_key(r[0]), r[0], r) for r in raw]
                keyed.sort(key=lambda entry: (entry[0], entry[1]))
                out_30m: list[tuple[dict[str, Any], tuple[str, int, str]]] = []
                for r_ep, r_bs, r in keyed:
                    if after_key is not None and (r_ep, r_bs) <= after_key:
                        continue
                    out_30m.append(
                        (
                            {
                                "bucket_start": r_bs,
                                "date": day_str,
                                "steps": r[1],
                                "distance_m": r[2],
                                "active_kcal": r[3],
                                "sample_minutes": r[4],
                                "sid": r[5],
                            },
                            (day_str, r_ep, str(r_bs)),
                        )
                    )
                    if need is not None and len(out_30m) >= need:
                        break
                return out_30m
            raw_30m = cur.execute(
                "SELECT bucket_start, CASE WHEN COUNT(steps) > 0 THEN SUM(steps) END, "
                "SUM(distance_m), SUM(active_kcal), COUNT(*) "
                "FROM activity_samples WHERE user_id = ? AND date = ? GROUP BY date, bucket_start",
                (user_id, day_str),
            ).fetchall()
            return _fold_hour_rows(day_str, raw_30m, after_key, need)

        with self._read_snapshot() as conn:
            if limit is None and after is None:
                cur = conn.cursor()
                cur.row_factory = None
                if granularity == "minute":
                    ep = f"COALESCE(CAST(strftime('%s', timestamp) AS INTEGER), {epoch_sentinel})"
                    sql = (
                        f"SELECT date, timestamp, bucket_start, sid, steps, distance_m, active_kcal "
                        "FROM activity_samples WHERE user_id = ? AND date >= ? AND date <= ? "
                        f"ORDER BY date ASC, {ep} ASC, id ASC"
                    )
                    items = [
                        {
                            "date": r_date,
                            "timestamp": r_ts,
                            "bucket_start": r_bs,
                            "sid": r_sid,
                            "steps": r_steps,
                            "distance_m": r_dist,
                            "active_kcal": r_kcal,
                        }
                        for r_date, r_ts, r_bs, r_sid, r_steps, r_dist, r_kcal in cur.execute(
                            sql, (user_id, start_date, end_date)
                        )
                    ]
                elif granularity == "30m":
                    # Stream covering index per day with zero multi-year TEMP B-TREE.
                    cur.execute(
                        "SELECT date, bucket_start, CASE WHEN COUNT(steps) > 0 THEN SUM(steps) END, "
                        "ROUND(SUM(distance_m), 2), ROUND(SUM(active_kcal), 2), COUNT(*), MAX(sid) "
                        "FROM activity_samples WHERE user_id = ? AND date >= ? AND date <= ? "
                        "GROUP BY date, bucket_start ORDER BY date ASC, bucket_start ASC",
                        (user_id, start_date, end_date),
                    )
                    items = []
                    cur_d: str | None = None
                    day_buf: list[tuple[int, str, tuple[Any, ...]]] = []

                    def _flush_30m(d_str: str, buf: list[tuple[int, str, tuple[Any, ...]]]) -> None:
                        buf.sort(key=lambda e: (e[0], e[1]))
                        for _, r_bs, r in buf:
                            items.append(
                                {
                                    "bucket_start": r_bs,
                                    "date": d_str,
                                    "steps": r[2],
                                    "distance_m": r[3],
                                    "active_kcal": r[4],
                                    "sample_minutes": r[5],
                                    "sid": r[6],
                                }
                            )

                    for row in cur:
                        row_d = row[0]
                        if cur_d is not None and row_d != cur_d:
                            _flush_30m(cur_d, day_buf)
                            day_buf.clear()
                        cur_d = row_d
                        day_buf.append((_iso_epoch_key(row[1]), row[1], row))
                    if cur_d is not None and day_buf:
                        _flush_30m(cur_d, day_buf)
                else:
                    # Stream covering 30m groups in date order and fold to hours per day.
                    cur.execute(
                        "SELECT date, bucket_start, CASE WHEN COUNT(steps) > 0 THEN SUM(steps) END, "
                        "SUM(distance_m), SUM(active_kcal), COUNT(*) "
                        "FROM activity_samples WHERE user_id = ? AND date >= ? AND date <= ? "
                        "GROUP BY date, bucket_start ORDER BY date ASC, bucket_start ASC",
                        (user_id, start_date, end_date),
                    )
                    items = []
                    cur_d = None
                    raw_buf: list[tuple[Any, ...]] = []
                    for row in cur:
                        row_d = row[0]
                        if cur_d is not None and row_d != cur_d:
                            items.extend(it for it, _ in _fold_hour_rows(cur_d, raw_buf, None, None))
                            raw_buf.clear()
                        cur_d = row_d
                        raw_buf.append(row[1:])
                    if cur_d is not None and raw_buf:
                        items.extend(it for it, _ in _fold_hour_rows(cur_d, raw_buf, None, None))
                out: dict[str, Any] = {"items": items, "has_more": False, "next_key": None}
                if include_total:
                    out["total_available"] = len(items)
                return out

            items = []
            last_key: tuple[str, int, str] | None = None
            has_more = False
            cur_day = max(start_date, after[0]) if after is not None else start_date
            target = None if limit is None else max(0, int(limit))

            while cur_day <= end_date:
                row_day = conn.execute(
                    "SELECT MIN(date) FROM activity_samples WHERE user_id = ? AND date >= ? AND date <= ?",
                    (user_id, cur_day, end_date),
                ).fetchone()
                day_str = row_day[0] if row_day else None
                if day_str is None:
                    break
                after_key = (after[1], after[2]) if (after is not None and day_str == after[0]) else None
                if target is None or target >= MAX_SQLITE_LIMIT:
                    need = None
                else:
                    need = target + 1 - len(items)
                day_rows = _query_day(conn, day_str, after_key, need)
                for item, key in day_rows:
                    if target is not None and len(items) >= target:
                        has_more = True
                        break
                    items.append(item)
                    last_key = key
                if has_more:
                    break
                cur_day = _next_day(day_str)

            out = {
                "items": items,
                "has_more": has_more,
                "next_key": last_key if (has_more and items) else None,
            }
            if include_total:
                if after is None and not has_more and target != 0:
                    out["total_available"] = len(items)
                elif (
                    cached_total is not None
                    and expected_cache_token is not None
                    and hasattr(self, "cache_token")
                    and self.cache_token() == expected_cache_token
                ):
                    out["total_available"] = cached_total
                else:
                    out["total_available"] = _count_total(conn)
            return out

    def intraday_activity_buckets(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        *,
        granularity: str = "30m",
    ) -> list[dict[str, Any]]:
        """Roll up minute-level activity_samples into 30-minute buckets or hourly totals via covering index."""
        if granularity not in ("30m", "hour"):
            raise ValueError("granularity must be '30m' or 'hour'")
        return self.activity_samples_page(
            user_id, start_date, end_date, granularity=granularity, limit=None
        )["items"]

    def get_data_coverage(
        self, user_id: str, data_types: Sequence[str] | None = None, *, include_fields: bool = False,
        window: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """All-time keeps its sparse shape. Explicit windows include empty types and sync evidence."""
        results = []
        wanted = set(data_types) if data_types else set(DATA_TYPES)
        with self._read_snapshot() as conn:
            for data_type, table in TABLES.items():
                if data_type not in wanted:
                    continue
                where, params = ("user_id = ?", [user_id])
                if window:
                    where, params = self._range_filter(table, user_id, *window, None)
                source = f"FROM {table.name} WHERE {where}"
                days = None
                count: int | None = None
                precomputed: dict[str, int] = {}
                if data_type in _DENSE_SKIP_TABLES:
                    if include_fields and data_type == "activity_samples":
                        # All nullable activity fields in one covering index pass.
                        row_cnt = conn.execute(
                            f"SELECT COUNT(*), COUNT(steps), COUNT(distance_m), COUNT(active_kcal) {source}", params
                        ).fetchone()
                        count = row_cnt[0]
                        precomputed = dict(zip(("steps", "distance_m", "active_kcal"), row_cnt[1:], strict=True))
                    else:
                        count = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
                    if not count:
                        if not window:
                            continue
                        item = {"data_type": data_type, "first_date": None, "last_date": None,
                                "days_with_data": 0, "record_count": 0}
                    elif count >= 4096:
                        days = self._indexed_days(conn, table, user_id, *params[1:])
                if count == 0 and window:
                    pass
                elif days:
                    item = {"data_type": data_type, "first_date": days[0], "last_date": days[-1],
                            "days_with_data": len(days), "record_count": count}
                else:
                    expr = f"substr({table.time_col}, 1, 10)"
                    row = conn.execute(
                        f"SELECT MIN({expr}) AS first_date, MAX({expr}) AS last_date, "
                        f"COUNT(DISTINCT {expr}) AS days_with_data, COUNT(*) AS record_count {source}", params,
                    ).fetchone()
                    if not row["first_date"] and not window:
                        continue
                    item = {"data_type": data_type, **dict(row)}
                if window:
                    # activity_samples is persisted atomically with daily_activity, so sync_days lives under daily_activity.
                    sync_type = "daily_activity" if data_type == "activity_samples" else data_type
                    # The latest cursor alone cannot establish continuous sync coverage.
                    sync_source = _EFFECTIVE_SYNC
                    if data_type == "activity_samples":
                        # Pre-v13 daily proofs predate minute storage. A daily row without
                        # any samples is not proof of an empty day; keep truly empty days.
                        sync_source += """
                            AND (NOT EXISTS (SELECT 1 FROM daily_activity a
                                              WHERE a.user_id=d.user_id AND a.date=d.day)
                                 OR EXISTS (SELECT 1 FROM activity_samples m
                                            WHERE m.user_id=d.user_id AND m.date=d.day))"""
                    item["sync"] = dict(conn.execute(
                        "SELECT COUNT(*) AS synced_days, COALESCE(SUM(closed), 0) AS closed_days, "
                        f"MAX(day) AS last_synced_date {sync_source}", (user_id, sync_type, *window),
                    ).fetchone())
                    failed = conn.execute(
                        "SELECT COUNT(*) FROM sync_failures WHERE user_id=? AND data_type=? AND day BETWEEN ? AND ?",
                        (user_id, sync_type, *window),
                    ).fetchone()[0]
                    if failed:
                        item["sync"]["failed_days"] = failed
                results.append(item)
                if include_fields:
                    counts = {}
                    optional = []
                    for field, spec in table.fields:
                        if not spec.startswith(("INTEGER", "REAL")):
                            continue
                        if field == "steps" and data_type == "daily_activity":
                            optional.append(f"COUNT(CASE WHEN {STEP_OBSERVED} THEN steps END) AS steps")
                        elif field in precomputed:
                            counts[field] = precomputed[field]
                        elif "NOT NULL" in spec:
                            # All dense sample metrics are required; don't scan those tables again.
                            counts[field] = item["record_count"]
                        else:
                            optional.append(f"COUNT({field}) AS {field}")
                    if optional:
                        counts.update(conn.execute(
                            f"SELECT {', '.join(optional)} {source}", params,
                        ).fetchone())
                    item["field_counts"] = counts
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
                # ponytail: a bounded probe keeps genuinely small/sparse ranges on
                # SELECT DISTINCT. Revisit with day summaries if wide sparse reads dominate.
                span = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
                days = self._indexed_days(
                    conn, table, user_id, start_date, end,
                    sample_floor=min(4096, span + 2) if span > 0 else 0,
                )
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
        end_date: str | None = None,
    ) -> dict[str, Any] | None:
        """某数值列（忽略 NULL 与 0）的极值所在整行，用于个人纪录。"""
        table = TABLES[data_type]
        if column not in table.field_names:
            raise ValueError(f"{data_type} 没有字段 {column!r}")
        select_cols = self._select_clause(table, columns)
        clauses = ["user_id = ?", f"typeof({column}) IN ('integer', 'real')", f"{column} > 0"]
        params: list[Any] = [user_id]
        if end_date is not None:
            validate_date(end_date, "end_date")
            clauses.append(f"{table.time_col} < ?")
            params.append(_next_day(end_date))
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
        with self._read_snapshot() as conn:
            for data_type, table in TABLES.items():
                try:
                    n = conn.execute(f"SELECT COUNT(*) FROM {table.name}").fetchone()[0]
                    if n == 0:
                        users = 0
                    else:
                        # Skip-scan distinct user_ids via leading index column (O(users * log N) vs full scan).
                        users = conn.execute(
                            f"""
                            WITH RECURSIVE uids(u) AS (
                                SELECT MIN(user_id) FROM {table.name} INDEXED BY {table.time_index}
                                UNION ALL
                                SELECT (SELECT MIN(user_id) FROM {table.name} INDEXED BY {table.time_index}
                                        WHERE user_id > u)
                                FROM uids WHERE u IS NOT NULL
                            )
                            SELECT COUNT(u) FROM uids WHERE u IS NOT NULL
                            """
                        ).fetchone()[0]
                except sqlite3.OperationalError as exc:
                    if str(exc) != f"no such index: {table.time_index}":
                        raise
                    row = conn.execute(
                        f"SELECT COUNT(*) AS n, COUNT(DISTINCT user_id) AS users FROM {table.name}"
                    ).fetchone()
                    n, users = row["n"], row["users"]
                stats[data_type] = {"records": n, "users": users}
        return stats

    # --------------------------------------------------------------- API keys

    def api_key_row(self, key: str) -> sqlite3.Row | None:
        with self._get_connection() as conn:
            return conn.execute("SELECT * FROM api_keys WHERE key = ?", (api_key_id(key),)).fetchone()
