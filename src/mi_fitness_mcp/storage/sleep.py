"""Select the best version of a sleep record within an account."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from .queries import _next_day
from .schema import TABLES

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable

    from mi_fitness_mcp.models import SleepSession

_SLEEP_COLUMNS = "id, start_at, end_at, time_asleep_minutes, sleep_score, collected_at, stages"


def _stage_detail(stages: set[str]) -> int:
    if "rem" in stages:
        return 2
    return int("deep" in stages)


def _stored_stage_detail(raw: str | None) -> int:
    with suppress(json.JSONDecodeError, TypeError):
        stages = json.loads(raw or "[]")
        if isinstance(stages, list):
            return _stage_detail({
                stage["stage"] for stage in stages
                if isinstance(stage, dict)
                and stage.get("stage") in ("deep", "rem")
                and isinstance(stage.get("minutes"), int)
                and stage["minutes"] > 0
            })
    return 0


def _collected_timestamp(value: datetime | str | None) -> float:
    if value is not None:
        with suppress(OSError, OverflowError, TypeError, ValueError):
            collected = value if isinstance(value, datetime) else datetime.fromisoformat(value)
            if collected.utcoffset() is None:
                collected = collected.replace(tzinfo=UTC)
            return collected.timestamp()
    return 0.0


@dataclass(frozen=True, slots=True)
class _Candidate:
    id: str
    start: datetime
    end: datetime
    detail: int
    asleep: int
    collected_ts: float
    has_score: int
    incoming: SleepSession | None = None

    @property
    def priority(self) -> tuple[int, int, float, int, str]:
        return self.detail, self.asleep, self.collected_ts, self.has_score, self.id

    def matches(self, other: _Candidate) -> bool:
        if self.id == other.id:
            return True
        if self.start != other.start:
            return False
        # With equal starts, one interval contains the other if both intervals are valid.
        try:
            return self.start < self.end and other.start < other.end
        except TypeError:
            return False  # A legacy row with mixed offset-aware and naive times is ambiguous.


def _stored_candidates(
    conn: sqlite3.Connection, user_id: str, incoming: list[_Candidate],
) -> dict[str, _Candidate]:
    rows = {}
    dates = {time.date() for record in incoming for time in (record.start, record.end)}
    # A replay of the short version can end a day before the stored overnight version.
    dates.update(
        record.start.date() + timedelta(days=1)
        for record in incoming
        if record.start.date() == record.end.date() < date.max
    )
    for day in (day.isoformat() for day in dates):
        day_rows = conn.execute(
            f"SELECT {_SLEEP_COLUMNS} FROM sleep_sessions "
            "WHERE user_id = ? AND end_at >= ? AND end_at < ?",
            (user_id, day, _next_day(day)),
        )
        rows.update((row["id"], row) for row in day_rows)

    # A timezone correction can move a record with the same provider ID to another day.
    for record_id in {candidate.id for candidate in incoming} - rows.keys():
        row = conn.execute(
            f"SELECT {_SLEEP_COLUMNS} FROM sleep_sessions WHERE user_id = ? AND id = ?",
            (user_id, record_id),
        ).fetchone()
        if row is not None:
            rows[record_id] = row

    matched = {}
    for row in rows.values():
        candidate = _Candidate(
            row["id"], datetime.fromisoformat(row["start_at"]), datetime.fromisoformat(row["end_at"]),
            _stored_stage_detail(row["stages"]), row["time_asleep_minutes"],
            _collected_timestamp(row["collected_at"]), int(row["sleep_score"] is not None),
        )
        if any(candidate.matches(record) for record in incoming):
            matched[candidate.id] = candidate
    return matched


def write_sleep_sessions(
    conn: sqlite3.Connection, records: Iterable[SleepSession],
) -> dict[str, int]:
    """Reconcile incoming and stored candidates under the caller's writer transaction."""
    by_user: dict[str, list[_Candidate]] = defaultdict(list)
    for record in records:
        by_user[record.user_id].append(_Candidate(
            record.id, record.start_at, record.end_at,
            _stage_detail({stage.stage for stage in record.stages if stage.minutes > 0}),
            record.time_asleep_minutes, _collected_timestamp(record.collected_at),
            int(record.sleep_score is not None), record,
        ))

    table = TABLES["sleep"]
    stats = {"added": 0, "updated": 0, "skipped": 0}
    for user_id, incoming in by_user.items():
        stored = _stored_candidates(conn, user_id, incoming)
        # Prefer the last incoming revision on an exact tie, as with an ordinary UPSERT.
        candidates = [*reversed(incoming), *stored.values()]
        candidates.sort(key=lambda candidate: candidate.priority, reverse=True)
        winners: list[_Candidate] = []
        for candidate in candidates:
            if not any(candidate.matches(winner) for winner in winners):
                winners.append(candidate)

        obsolete = stored.keys() - {candidate.id for candidate in winners}
        conn.executemany(
            "DELETE FROM sleep_sessions WHERE user_id = ? AND id = ?",
            ((user_id, record_id) for record_id in obsolete),
        )
        stats["skipped"] += len(incoming)
        for winner in winners:
            if winner.incoming is None:
                continue
            changed = conn.execute(table.upsert_sql, table.encode(winner.incoming)).rowcount
            if changed:
                replaces_existing = winner.id in stored or any(
                    winner.matches(stored[record_id]) for record_id in obsolete
                )
                stats["updated" if replaces_existing else "added"] += changed
                stats["skipped"] -= changed
    return stats
