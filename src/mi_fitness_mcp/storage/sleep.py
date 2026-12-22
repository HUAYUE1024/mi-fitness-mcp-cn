"""Select the best version of a sleep record within an account."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from .queries import _next_day
from .schema import TABLES

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable

    from mi_fitness_mcp.models import SleepSession

_SLEEP_COLUMNS = "id, start_at, end_at, duration_minutes, time_asleep_minutes, sleep_score, collected_at, stages"
_MINUTE = timedelta(minutes=1)
_EPOCH = timedelta(days=date(1970, 1, 1).toordinal())
_TimeKey = tuple[bool, timedelta]


def _time_key(value: datetime | str | None) -> _TimeKey | None:
    if value is not None:
        with suppress(TypeError, ValueError, OverflowError):
            stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
            offset = stamp.utcoffset()
            # An exact offset-adjusted point, even at date.min/max or in a repeated DST hour.
            wall = timedelta(days=stamp.toordinal(), hours=stamp.hour, minutes=stamp.minute,
                             seconds=stamp.second, microseconds=stamp.microsecond)
            return offset is not None, wall - (offset or timedelta())
    return None


def _bedtime_and_span(
    start: datetime | str, end: datetime | str, duration: int | None = None,
) -> tuple[_TimeKey | None, int]:
    bed, wake = _time_key(start), _time_key(end)
    if bed is not None and wake is not None and bed[0] == wake[0] and bed[1] < wake[1]:
        span, remainder = divmod(wake[1] - bed[1], _MINUTE)
        # A corroborated device total can round a fractional minute up.
        return bed, span + 1 if remainder and duration == span + 1 else span
    return None, 0


def _stage_detail(stages: list[tuple[str, int]], span: int) -> int:
    total = sum(minutes for _, minutes in stages)
    # Per-segment floor rounding can lose up to len(stages)-1 minutes. Totals
    # close to the span are evidence of coverage, not proof of contiguous stages.
    if total == 0 or not 0 <= span - total < len(stages):
        return 0
    names = {name for name, _ in stages}
    return 3 if "rem" in names else 2 if "deep" in names else 1


def _stored_stages(raw: str | list | None) -> list[tuple[str, int]]:
    with suppress(ValueError, TypeError, RecursionError):
        stages = raw if isinstance(raw, list) else json.loads(raw or "[]")
        if isinstance(stages, list):
            pairs = []
            for stage in stages:
                if not isinstance(stage, dict) or stage.get("stage") not in ("deep", "light", "rem", "awake"):
                    return []
                minutes = stage.get("minutes")
                if type(minutes) is not int or minutes < 0:
                    return []
                if minutes:
                    pairs.append((stage["stage"], minutes))
            return pairs
    return []


def usable_sleep_stages(raw: str, duration: int) -> list[dict] | None:
    """Treat invalid or truncated historical stage data as unknown, not a partial distribution."""
    with suppress(ValueError, TypeError, RecursionError):
        stages = json.loads(raw)
        if isinstance(stages, list):
            if not _stage_detail(_stored_stages(stages), duration):
                return []
            return [s for s in stages if s["minutes"]]
    return None


def select_main_sleep(sessions: list[dict]) -> list[dict]:
    """Resolve competing views of a night for analytics, never delete detail rows."""
    if len(sessions) < 2:
        return sessions

    candidates = []
    for i, row in enumerate(sessions):
        bed, span = _bedtime_and_span(row["start_at"], row["end_at"], row["duration_minutes"])
        if bed is None:
            continue
        wake = _time_key(row["end_at"])
        if wake is None:
            continue
        candidates.append((bed, wake, span, i))

    # Split by actual time overlap, not wake date. A night crossing midnight stays together.
    groups: list[list] = []
    until = None
    for candidate in sorted(candidates):
        bed, wake, _, _ = candidate
        if until is None or bed >= until:  # Naive and aware time keys sort separately.
            groups.append([])
            until = wake
        else:
            until = max(until, wake)
        groups[-1].append(candidate)

    def priority(candidate):
        _, _, span, i = candidate
        row = sessions[i]
        detail = _stage_detail(_stored_stages(row.get("stages")), span)
        return detail, row["time_asleep_minutes"], row.get("sleep_score") is not None, row.get("sleep_id") or "", candidate

    excluded = set()
    for group in groups:
        if len(group) == 1:
            continue
        # ponytail: quadratic only inside a connected overlap cluster; use an interval tree for dense sources.
        kept = []
        for (_, start), (_, end), _, i in sorted(group, key=priority, reverse=True):
            for a, b in kept:
                overlap = min(end, b) - max(start, a)
                if 2 * overlap > max(end - start, b - a) or 5 * overlap >= 4 * min(end - start, b - a):
                    excluded.add(i)
                    break
            else:
                kept.append((start, end))
    return [s for i, s in enumerate(sessions) if i not in excluded] if excluded else sessions


@dataclass(frozen=True, slots=True)
class _Candidate:
    id: str
    bed: _TimeKey | None
    detail: int
    asleep: int
    collected: _TimeKey | None
    has_score: bool
    incoming: SleepSession | None = None

    @property
    def priority(self) -> tuple[bool, int, int, timedelta, bool, str]:
        return (
            self.bed is not None, self.detail, self.asleep, self.collected[1] if self.collected else _EPOCH,
            self.has_score, self.id,
        )


def _stored_candidates(
    conn: sqlite3.Connection, user_id: str, records: list[SleepSession], incoming: list[_Candidate],
) -> dict[str, _Candidate]:
    ids = {candidate.id for candidate in incoming}
    beds = {candidate.bed for candidate in incoming if candidate.bed is not None}
    select = f"SELECT {_SLEEP_COLUMNS} FROM sleep_sessions WHERE user_id = ?"
    rows = {}
    if beds:
        # Offsets are strictly less than 24 hours, so equal instants can
        # appear on local dates up to two days apart. Wake dates are irrelevant.
        days = [record.start_at.toordinal() for record in records]
        first = date.fromordinal(max(1, min(days) - 2)).isoformat()
        last = date.fromordinal(min(date.max.toordinal(), max(days) + 2)).isoformat()
        # ponytail: one account-prefix scan without an extra index/migration.
        # Add a (user_id, start_at) index if long sleep histories make writes slow.
        rows = {row["id"]: row for row in conn.execute(
            select + " AND start_at >= ? AND start_at < ?", (user_id, first, _next_day(last)),
        )}

    # An exact ID may point to a different bedtime or an unparseable legacy row.
    for record_id in ids - rows.keys():
        row = conn.execute(select + " AND id = ?", (user_id, record_id)).fetchone()
        if row is not None:
            rows[record_id] = row

    # Only a re-read of the exact same record and interval can invalidate
    # historical estimates. Do not weaken dedup for other sources or shorter replays.
    revisions = {
        (rec.id, candidate.bed, _time_key(rec.end_at)): rec
        for rec, candidate in zip(records, incoming, strict=True) if candidate.bed is not None
    }
    matched = {}
    for record_id, row in rows.items():
        bed, span = _bedtime_and_span(row["start_at"], row["end_at"], row["duration_minutes"])
        if record_id not in ids and bed not in beds:
            continue
        asleep = row["time_asleep_minutes"]
        detail = _stage_detail(_stored_stages(row["stages"]), span)
        revision = revisions.get((record_id, bed, _time_key(row["end_at"])))
        if revision and (
            row["duration_minutes"] != span
            or (revision.unclassified_stages and detail <= 1)
        ):
            # Old decoders called unknown stages "light". Their apparent
            # detail must not beat the corrected, explicitly unclassified version.
            detail = -1
        matched[record_id] = _Candidate(
            record_id, bed, detail,
            min(span, max(0, asleep)) if type(asleep) is int else 0,
            _time_key(row["collected_at"]), row["sleep_score"] is not None,
        )
    return matched


def write_sleep_sessions(
    conn: sqlite3.Connection, records: Iterable[SleepSession],
) -> dict[str, int]:
    """Reconcile incoming and stored candidates under the caller's writer transaction."""
    by_user: dict[str, list[SleepSession]] = defaultdict(list)
    for record in records:
        by_user[record.user_id].append(record)

    table = TABLES["sleep"]
    stats = {"added": 0, "updated": 0, "skipped": 0}
    for user_id, batch in by_user.items():
        incoming = []
        for record in batch:
            bed, span = _bedtime_and_span(record.start_at, record.end_at, record.duration_minutes)
            incoming.append(_Candidate(
                record.id, bed,
                _stage_detail([(stage.stage, stage.minutes) for stage in record.stages if stage.minutes > 0], span),
                min(span, record.time_asleep_minutes), _time_key(record.collected_at),
                record.sleep_score is not None, record,
            ))
        stored = _stored_candidates(conn, user_id, batch, incoming)
        # Prefer the last incoming revision on an exact tie, as with an ordinary UPSERT.
        candidates = sorted([*reversed(incoming), *stored.values()], key=lambda c: c.priority, reverse=True)
        winners = {}
        winning_beds = set()
        for candidate in candidates:
            if candidate.id in winners or candidate.bed in winning_beds:
                continue
            winners[candidate.id] = candidate
            if candidate.bed is not None:
                winning_beds.add(candidate.bed)

        obsolete = stored.keys() - winners.keys()
        obsolete_beds = {stored[record_id].bed for record_id in obsolete} - {None}
        conn.executemany(
            "DELETE FROM sleep_sessions WHERE user_id = ? AND id = ?",
            ((user_id, record_id) for record_id in obsolete),
        )
        stats["skipped"] += len(incoming)
        for winner in winners.values():
            if winner.incoming is None:
                continue
            changed = conn.execute(table.upsert_sql, table.encode(winner.incoming)).rowcount
            if changed:
                replaces_existing = winner.id in stored or winner.bed in obsolete_beds
                stats["updated" if replaces_existing else "added"] += changed
                stats["skipped"] -= changed
    return stats
