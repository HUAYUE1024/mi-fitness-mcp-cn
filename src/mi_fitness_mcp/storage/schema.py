"""Declarative table specs: one spec drives DDL, upsert, filtering and coverage queries."""

from __future__ import annotations

import json
import operator
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel

COMMON_COLUMNS = (
    "id",
    "provider",
    "source_type",
    "source_record_id",
    "user_id",
    "device_id",
    "timezone",
    "collected_at",
)
# NULL denotes a legacy row: a positive count is evidence, a legacy zero is not.
STEP_OBSERVED = "COALESCE(steps_recorded, steps > 0)"
_META_DDL = (
    "id TEXT NOT NULL, provider TEXT NOT NULL, source_type TEXT NOT NULL, "
    "source_record_id TEXT, user_id TEXT NOT NULL, device_id TEXT, "
    "timezone TEXT DEFAULT 'UTC', collected_at TIMESTAMP, "
    "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
    "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
)


def _encode(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return json.dumps(
            [v.model_dump() if hasattr(v, "model_dump") else v for v in value]
        )
    return value


def _build_encoder(
    insert_columns: tuple[str, ...],
    dt_indices: tuple[int, ...],
    list_indices: tuple[int, ...],
) -> Callable[[BaseModel], tuple[Any, ...]]:
    # Direct single-tuple encoders for the 3 high-frequency sample tables avoid
    # intermediate slice tuples and attrgetter overhead on 500k+ row syncs.
    if insert_columns == (*COMMON_COLUMNS, "timestamp", "bpm", "sample_type"):
        def _encode_hr(r: BaseModel) -> tuple[Any, ...]:
            c7 = r.collected_at  # type: ignore[attr-defined]
            c8 = r.timestamp  # type: ignore[attr-defined]
            s7 = c7.isoformat() if type(c7) is datetime else c7
            s8 = s7 if c8 is c7 else (c8.isoformat() if type(c8) is datetime else c8)
            return (
                r.id, r.provider, r.source_type, r.source_record_id,  # type: ignore[attr-defined]
                r.user_id, r.device_id, r.timezone, s7, s8, r.bpm, r.sample_type,  # type: ignore[attr-defined]
            )

        return _encode_hr

    if insert_columns == (*COMMON_COLUMNS, "timestamp", "spo2_pct"):
        def _encode_spo2(r: BaseModel) -> tuple[Any, ...]:
            c7 = r.collected_at  # type: ignore[attr-defined]
            c8 = r.timestamp  # type: ignore[attr-defined]
            s7 = c7.isoformat() if type(c7) is datetime else c7
            s8 = s7 if c8 is c7 else (c8.isoformat() if type(c8) is datetime else c8)
            return (
                r.id, r.provider, r.source_type, r.source_record_id,  # type: ignore[attr-defined]
                r.user_id, r.device_id, r.timezone, s7, s8, r.spo2_pct,  # type: ignore[attr-defined]
            )

        return _encode_spo2

    if insert_columns == (*COMMON_COLUMNS, "timestamp", "stress_score", "level"):
        def _encode_stress(r: BaseModel) -> tuple[Any, ...]:
            c7 = r.collected_at  # type: ignore[attr-defined]
            c8 = r.timestamp  # type: ignore[attr-defined]
            s7 = c7.isoformat() if type(c7) is datetime else c7
            s8 = s7 if c8 is c7 else (c8.isoformat() if type(c8) is datetime else c8)
            return (
                r.id, r.provider, r.source_type, r.source_record_id,  # type: ignore[attr-defined]
                r.user_id, r.device_id, r.timezone, s7, s8, r.stress_score, r.level,  # type: ignore[attr-defined]
            )

        return _encode_stress

    if insert_columns == (
        *COMMON_COLUMNS, "date", "timestamp", "bucket_start", "sid", "steps", "distance_m", "active_kcal", "calories_source", "calories_sid"
    ):
        def _encode_activity_sample(r: BaseModel) -> tuple[Any, ...]:
            c7 = r.collected_at  # type: ignore[attr-defined]
            c9 = r.timestamp  # type: ignore[attr-defined]
            s7 = c7.isoformat() if type(c7) is datetime else c7
            s9 = s7 if c9 is c7 else (c9.isoformat() if type(c9) is datetime else c9)
            return (
                r.id, r.provider, r.source_type, r.source_record_id,  # type: ignore[attr-defined]
                r.user_id, r.device_id, r.timezone, s7,  # type: ignore[attr-defined]
                r.date, s9, r.bucket_start, r.sid, r.steps, r.distance_m, r.active_kcal, r.calories_source, r.calories_sid,  # type: ignore[attr-defined]
            )

        return _encode_activity_sample

    getter = operator.attrgetter(*insert_columns)
    if not list_indices and dt_indices == (7, 8):
        def _encode_sample(record: BaseModel) -> tuple[Any, ...]:
            vals = getter(record)
            c7, c8 = vals[7], vals[8]
            s7 = c7.isoformat() if isinstance(c7, datetime) else c7
            s8 = s7 if c8 is c7 else (c8.isoformat() if isinstance(c8, datetime) else c8)
            return (*vals[:7], s7, s8, *vals[9:])

        return _encode_sample

    def _encode_generic(record: BaseModel) -> tuple[Any, ...]:
        out = list(getter(record))
        for idx in dt_indices:
            val = out[idx]
            if isinstance(val, datetime):
                out[idx] = val.isoformat()
        for idx in list_indices:
            val = out[idx]
            if isinstance(val, list):
                out[idx] = json.dumps(
                    [v.model_dump() if hasattr(v, "model_dump") else v for v in val]
                )
        return tuple(out)

    return _encode_generic


@dataclass(frozen=True)
class Table:
    data_type: str
    name: str
    fields: tuple[tuple[str, str], ...]
    time_col: str  # column the date-range filter and coverage use
    cursor_attr: str  # model attribute holding the record's own time (sync cursor)
    extra_indexes: tuple[tuple[str, str], ...] = ()
    time_index_extra_cols: tuple[str, ...] = ()

    _field_names: tuple[str, ...] = field(init=False, repr=False, compare=False)
    _numeric_columns: frozenset[str] = field(init=False, repr=False, compare=False)
    _all_columns: frozenset[str] = field(init=False, repr=False, compare=False)
    _insert_columns: tuple[str, ...] = field(init=False, repr=False, compare=False)
    _upsert_sql: str = field(init=False, repr=False, compare=False)
    _upsert_suffix: str = field(init=False, repr=False, compare=False)
    _insert_prefix: str = field(init=False, repr=False, compare=False)
    _row_placeholders: str = field(init=False, repr=False, compare=False)
    _multi_insert_batch: int = field(init=False, repr=False, compare=False)
    _full_multi_insert_sql: str = field(init=False, repr=False, compare=False)
    _full_multi_upsert_sql: str = field(init=False, repr=False, compare=False)
    _encode_fn: Callable[[BaseModel], tuple[Any, ...]] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        field_names = tuple(name for name, _ in self.fields)
        insert_cols = COMMON_COLUMNS + field_names
        all_cols = frozenset(insert_cols + ("created_at", "updated_at"))
        mutable = [c for c in insert_cols if c not in ("id", "user_id")]
        updates = {c: f"excluded.{c}" for c in mutable}
        if self.data_type == "daily_activity":
            # A partial/calorie-only fetch must not erase previously observed steps, distance, positive calories,
            # timezone, or a chronologically newer collected_at.
            for c in ("steps", "steps_recorded"):
                updates[c] = f"CASE WHEN excluded.steps_recorded = 0 AND {STEP_OBSERVED} THEN {c} ELSE excluded.{c} END"
            for c in ("distance_m", "timezone"):
                # Keep existing observations, but a partial page may supply a first measured zero.
                updates[c] = (
                    f"CASE WHEN excluded.steps_recorded = 0 AND COALESCE(excluded.distance_m, 0) = 0 "
                    f"AND ({STEP_OBSERVED} OR distance_m IS NOT NULL) THEN COALESCE({c}, excluded.{c}) ELSE excluded.{c} END"
                )
            updates["active_kcal"] = (
                "CASE WHEN excluded.steps_recorded = 0 AND COALESCE(excluded.distance_m, 0) = 0 "
                "AND COALESCE(excluded.active_kcal, 0) = 0 AND active_kcal IS NOT NULL "
                "THEN active_kcal ELSE excluded.active_kcal END"
            )
            updates["collected_at"] = (
                "CASE WHEN collected_at IS NOT NULL AND (excluded.collected_at IS NULL "
                "OR COALESCE(julianday(collected_at), 0) > COALESCE(julianday(excluded.collected_at), 0) "
                "OR (julianday(collected_at) IS NULL AND julianday(excluded.collected_at) IS NULL AND collected_at > excluded.collected_at)) "
                "THEN collected_at ELSE excluded.collected_at END"
            )
        row_ph = "(" + ", ".join("?" * len(insert_cols)) + ")"
        insert_prefix = f"INSERT INTO {self.name} ({', '.join(insert_cols)}) VALUES "
        upsert_suffix = (
            " ON CONFLICT(user_id, id) DO UPDATE SET "
            f"{', '.join(f'{c} = {value}' for c, value in updates.items())}, updated_at = CURRENT_TIMESTAMP "
            f"WHERE ({', '.join(mutable)}) IS NOT ({', '.join(updates.values())})"
        )
        upsert_sql = f"{insert_prefix}{row_ph}{upsert_suffix}"
        # Keep multi-row INSERT parameter counts safely below SQLite's 32766 bound-variable limit.
        multi_batch = min(500, 30_000 // len(insert_cols))
        full_multi_sql = insert_prefix + ", ".join([row_ph] * multi_batch)
        full_multi_upsert_sql = full_multi_sql + upsert_suffix

        field_types = dict(self.fields)
        dt_indices = tuple(
            i
            for i, col in enumerate(insert_cols)
            if col == "collected_at" or field_types.get(col, "").upper().startswith("TIMESTAMP")
        )
        list_indices = tuple(i for i, col in enumerate(insert_cols) if col == "stages")

        object.__setattr__(self, "_field_names", field_names)
        object.__setattr__(
            self,
            "_numeric_columns",
            frozenset(
                name
                for name, col_type in self.fields
                if col_type.upper().startswith(("INTEGER", "REAL", "BOOLEAN"))
            ),
        )
        object.__setattr__(self, "_all_columns", all_cols)
        object.__setattr__(self, "_insert_columns", insert_cols)
        object.__setattr__(self, "_upsert_sql", upsert_sql)
        object.__setattr__(self, "_upsert_suffix", upsert_suffix)
        object.__setattr__(self, "_insert_prefix", insert_prefix)
        object.__setattr__(self, "_row_placeholders", row_ph)
        object.__setattr__(self, "_multi_insert_batch", multi_batch)
        object.__setattr__(self, "_full_multi_insert_sql", full_multi_sql)
        object.__setattr__(self, "_full_multi_upsert_sql", full_multi_upsert_sql)
        object.__setattr__(
            self, "_encode_fn", _build_encoder(insert_cols, dt_indices, list_indices)
        )

    @property
    def field_names(self) -> tuple[str, ...]:
        return self._field_names

    @property
    def all_columns(self) -> frozenset[str]:
        return self._all_columns

    @property
    def insert_columns(self) -> tuple[str, ...]:
        return self._insert_columns

    @property
    def upsert_sql(self) -> str:
        return self._upsert_sql

    @property
    def multi_insert_batch(self) -> int:
        return self._multi_insert_batch

    def multi_insert_sql(self, row_count: int) -> str:
        if row_count == self._multi_insert_batch:
            return self._full_multi_insert_sql
        return self._insert_prefix + ", ".join([self._row_placeholders] * row_count)

    def multi_upsert_sql(self, row_count: int) -> str:
        if row_count == self._multi_insert_batch:
            return self._full_multi_upsert_sql
        return self._insert_prefix + ", ".join([self._row_placeholders] * row_count) + self._upsert_suffix

    def ddl(self, name: str | None = None) -> str:
        cols = ", ".join(f"{n} {t}" for n, t in self.fields)
        return (
            f"CREATE TABLE IF NOT EXISTS {name or self.name} "
            f"({_META_DDL}, {cols}, PRIMARY KEY (user_id, id))"
        )

    @property
    def time_index(self) -> str:
        return f"idx_{self.name}_user_{self.time_col}"

    def index_ddl(self) -> str:
        cols = ", ".join(("user_id", self.time_col, *self.time_index_extra_cols))
        return f"CREATE INDEX IF NOT EXISTS {self.time_index} ON {self.name}({cols})"

    def extra_index_ddls(self) -> tuple[str, ...]:
        return tuple(
            f"CREATE INDEX IF NOT EXISTS idx_{self.name}_{suffix} ON {self.name}({cols})"
            for suffix, cols in self.extra_indexes
        )

    def index_specs(self) -> tuple[tuple[str, str], ...]:
        return (
            (self.time_index, self.index_ddl()),
            *(
                (
                    f"idx_{self.name}_{suffix}",
                    f"CREATE INDEX IF NOT EXISTS idx_{self.name}_{suffix} ON {self.name}({cols})",
                )
                for suffix, cols in self.extra_indexes
            ),
        )

    def filtered_range_index(self, column: str) -> str | None:
        keys = f"user_id, {column}, {self.time_col}"
        return next(
            (
                f"idx_{self.name}_{suffix}"
                for suffix, cols in self.extra_indexes
                if cols == keys or cols.startswith(keys + ",")
            ),
            None,
        )

    def encode(self, record: BaseModel) -> tuple[Any, ...]:
        return self._encode_fn(record)


def _table(
    data_type: str,
    name: str,
    fields: str,
    time_col: str,
    cursor_attr: str,
    extra_indexes: tuple[tuple[str, str], ...] = (),
    time_index_extra_cols: tuple[str, ...] = (),
) -> Table:
    pairs = tuple(tuple(f.split(" ", 1)) for f in fields.split(", "))
    return Table(
        data_type, name, pairs, time_col, cursor_attr, extra_indexes, time_index_extra_cols  # type: ignore[arg-type]
    )


_TABLES = (
    _table(
        "daily_activity",
        "daily_activity",
        "date TEXT NOT NULL, steps INTEGER NOT NULL DEFAULT 0, "
        "distance_m REAL, active_kcal REAL, "
        "total_kcal REAL, floors INTEGER, active_minutes INTEGER, steps_recorded BOOLEAN",
        "date",
        "date",
        extra_indexes=(("user_steps", "user_id, steps"),),
    ),
    _table(
        "sleep",
        "sleep_sessions",
        "sleep_id TEXT NOT NULL, start_at TIMESTAMP NOT NULL, end_at TIMESTAMP NOT NULL, "
        "duration_minutes INTEGER NOT NULL, time_asleep_minutes INTEGER NOT NULL, "
        "time_awake_minutes INTEGER NOT NULL, sleep_score INTEGER, "
        "is_nap BOOLEAN DEFAULT FALSE, stages TEXT",
        "end_at",  # 睡眠归属起床当天：0:08 入睡和 23:21 入睡的两晚不会挤进同一天、也不会漏掉另一天
        "start_at",
        extra_indexes=(
            ("user_nap_end", "user_id, is_nap, end_at"),
            ("user_start_at", "user_id, start_at"),
        ),
    ),
    _table(
        "workouts",
        "workouts",
        "workout_id TEXT NOT NULL, activity_type TEXT NOT NULL, "
        "start_at TIMESTAMP NOT NULL, end_at TIMESTAMP NOT NULL, "
        "duration_minutes INTEGER NOT NULL, distance_m REAL, calories_kcal REAL, "
        "avg_heart_rate_bpm INTEGER, max_heart_rate_bpm INTEGER, "
        "avg_pace_sec_per_km REAL, max_pace_sec_per_km REAL, total_steps INTEGER",
        "start_at",
        "start_at",
    ),
    _table(
        "body_measurements",
        "body_measurements",
        "timestamp TIMESTAMP NOT NULL, weight_kg REAL NOT NULL, bmi REAL, body_fat_pct REAL, "
        "muscle_mass_kg REAL, water_pct REAL, bone_mass_kg REAL, visceral_fat_score INTEGER, "
        "basal_metabolism_kcal INTEGER, metabolic_age INTEGER",
        "timestamp",
        "timestamp",
        extra_indexes=(("user_weight", "user_id, weight_kg"),),
    ),
    _table(
        "heart_rate",
        "heart_rate_samples",
        "timestamp TIMESTAMP NOT NULL, bpm INTEGER NOT NULL, sample_type TEXT NOT NULL",
        "timestamp",
        "timestamp",
        extra_indexes=(
            ("user_type_ts", "user_id, sample_type, timestamp, bpm"),
            ("user_type_bpm", "user_id, sample_type, bpm"),
        ),
        time_index_extra_cols=("sample_type", "bpm"),
    ),
    _table(
        "spo2",
        "spo2_samples",
        "timestamp TIMESTAMP NOT NULL, spo2_pct INTEGER NOT NULL",
        "timestamp",
        "timestamp",
        time_index_extra_cols=("spo2_pct",),
    ),
    _table(
        "stress",
        "stress_samples",
        "timestamp TIMESTAMP NOT NULL, stress_score INTEGER NOT NULL, level TEXT NOT NULL",
        "timestamp",
        "timestamp",
        extra_indexes=(("user_level_ts", "user_id, level, timestamp, stress_score"),),
        time_index_extra_cols=("stress_score", "level"),
    ),
    _table(
        "abnormal_heart_beat",
        "abnormal_heart_beat_events",
        "event_id TEXT NOT NULL, start_at TIMESTAMP NOT NULL, end_at TIMESTAMP NOT NULL, "
        "duration_seconds INTEGER NOT NULL",
        "start_at",
        "start_at",
    ),
    _table(
        "activity_samples",
        "activity_samples",
        "date TEXT NOT NULL, timestamp TIMESTAMP NOT NULL, bucket_start TEXT NOT NULL, "
        "sid TEXT NOT NULL DEFAULT '', steps INTEGER, "
        "distance_m REAL, active_kcal REAL, "
        "calories_source TEXT NOT NULL DEFAULT 'steps', calories_sid TEXT",
        "timestamp",
        "timestamp",
        extra_indexes=(("user_date_bucket", "user_id, date, bucket_start, steps, distance_m, active_kcal, sid"),),
        time_index_extra_cols=("steps", "distance_m", "active_kcal"),
    ),
)
TABLES: dict[str, Table] = {t.data_type: t for t in _TABLES}
