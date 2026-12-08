"""Column-projected SQLite reads, coverage, analytics and streaming snapshots."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import date, datetime, timedelta
from typing import Any

from .schema import STEP_OBSERVED, TABLES, Table

_DENSE_SKIP_TABLES = frozenset({"heart_rate", "stress", "spo2"})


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


class StorageQueries:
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
