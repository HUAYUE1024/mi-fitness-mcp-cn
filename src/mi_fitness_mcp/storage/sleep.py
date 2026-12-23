"""Select the best version of a sleep record within an account."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .queries import _next_day
from .schema import TABLES

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable

    from mi_fitness_mcp.models import SleepSession

_SLEEP_COLUMNS = "id, start_at, end_at, duration_minutes, time_asleep_minutes, sleep_score, collected_at, stages"
_MINUTE = timedelta(minutes=1)
_EPOCH = timedelta(days=date(1970, 1, 1).toordinal())
MAX_SLEEP_SESSION_MINUTES = 24 * 60
_TimeKey = tuple[bool, timedelta]


def _safe_nonneg_int(value: Any) -> int | None:
    """Coerce a finite non-negative numeric value to int without crashing on corrupt legacy rows."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 else None
    return None


def _wall_key(value: datetime | str | None) -> timedelta | None:
    """Display wall-clock instant ignoring tz offset (used only for conservative naive/aware matching)."""
    if value is not None:
        with suppress(TypeError, ValueError, OverflowError):
            stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
            return timedelta(
                days=stamp.toordinal(),
                hours=stamp.hour,
                minutes=stamp.minute,
                seconds=stamp.second,
                microseconds=stamp.microsecond,
            )
    return None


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
    start: datetime | str | None, end: datetime | str | None, duration: int | None = None,
) -> tuple[_TimeKey | None, int]:
    bed, wake = _time_key(start), _time_key(end)
    if bed is not None and wake is not None and bed[0] == wake[0] and bed[1] < wake[1]:
        span, remainder = divmod(wake[1] - bed[1], _MINUTE)
        dur = _safe_nonneg_int(duration)
        # A corroborated device total can round a fractional minute up.
        return bed, span + 1 if remainder and dur == span + 1 else span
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


def usable_sleep_stages(raw: str | None, duration: int | None) -> list[dict] | None:
    """Treat invalid or truncated historical stage data as unknown, not a partial distribution."""
    dur = _safe_nonneg_int(duration)
    if not raw or dur is None or dur <= 0:
        return None
    with suppress(ValueError, TypeError, RecursionError):
        stages = json.loads(raw)
        if isinstance(stages, list):
            if not _stage_detail(_stored_stages(stages), dur):
                return []
            return [s for s in stages if isinstance(s, dict) and type(s.get("minutes")) is int and s["minutes"] > 0]
    return None


def _intervals_match_mixed(
    a_start: timedelta, a_end: timedelta, a_wall_start: timedelta, a_wall_end: timedelta, a_id: str,
    b_start: timedelta, b_end: timedelta, b_wall_start: timedelta, b_wall_end: timedelta, b_id: str,
) -> tuple[bool, bool]:
    """Compare one naive and one aware sleep interval without guessing legacy timezone.

    Returns (matches, match_by_wall_clock). Exact UTC equality always takes priority so
    legacy UTC naive rows are never shifted away from their real instant. Different-ID
    wall-clock matches require substantial overlap so short naps or partial shifts do not
    swallow unrelated nights.
    """
    # Exact UTC match catches legacy naive UTC exports regardless of |offset| < duration.
    if a_start == b_start and a_end == b_end:
        return True, False
    wall_ov = min(a_wall_end, b_wall_end) - max(a_wall_start, b_wall_start)
    if a_id and a_id == b_id:
        if wall_ov > timedelta(0):
            return True, True
        # Bound same-ID reconciliation to plausible TZ offset span (<=14h) so recycled IDs
        # like "0" on consecutive nights never collapse unrelated records across dates.
        a_dur = a_wall_end - a_wall_start
        b_dur = b_wall_end - b_wall_start
        if abs(a_wall_start - b_wall_start) <= timedelta(hours=14) and abs(a_dur - b_dur) <= timedelta(hours=2):
            return True, False
        return False, False
    if wall_ov > timedelta(0):
        max_dur = max(a_wall_end - a_wall_start, b_wall_end - b_wall_start)
        if max_dur > timedelta(0) and 2 * wall_ov >= max_dur:
            return True, True
    return False, False


def _same_overlap_pair(a: dict[str, Any], b: dict[str, Any]) -> tuple[bool, bool]:
    """Check whether two parsed entries overlap (returns (overlaps, mixed_tz))."""
    if a["bed"][0] == b["bed"][0]:
        return max(a["bed"][1], b["bed"][1]) < min(a["wake"][1], b["wake"][1]), False
    matched, _ = _intervals_match_mixed(
        a["bed"][1], a["wake"][1], a["wall_start"], a["wall_end"], a["sleep_id"],
        b["bed"][1], b["wake"][1], b["wall_start"], b["wall_end"], b["sleep_id"],
    )
    return matched, matched


def _select_overlap_components(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Build connected overlap components including conservative naive/aware matches."""
    n = len(items)
    if n <= 1:
        return [items] if items else []
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    # Fast sweep per awareness mode first.
    by_mode: dict[bool, list[int]] = {False: [], True: []}
    for i, item in enumerate(items):
        by_mode[item["bed"][0]].append(i)
    for idxs in by_mode.values():
        idxs.sort(key=lambda i: (items[i]["bed"][1], items[i]["wake"][1], items[i]["sleep_id"], i))
        until: timedelta | None = None
        prev_idx = -1
        for idx in idxs:
            s, e = items[idx]["bed"][1], items[idx]["wake"][1]
            if until is not None and s < until:
                union(prev_idx, idx)
                if e > until:
                    until = e
                    prev_idx = idx
            else:
                until = e
                prev_idx = idx

    # Cross-mode matching (naive vs aware) without guessing legacy timezone.
    naive_idxs = by_mode[False]
    aware_idxs = by_mode[True]
    if naive_idxs and aware_idxs:
        aware_by_id: dict[str, list[int]] = defaultdict(list)
        for j in aware_idxs:
            if items[j]["sleep_id"]:
                aware_by_id[items[j]["sleep_id"]].append(j)
        for i in naive_idxs:
            ni = items[i]
            matched_ids = aware_by_id.get(ni["sleep_id"], ()) if ni["sleep_id"] else ()
            for j in matched_ids:
                if find(i) == find(j):
                    continue
                matched, _ = _intervals_match_mixed(
                    ni["bed"][1], ni["wake"][1], ni["wall_start"], ni["wall_end"], ni["sleep_id"],
                    items[j]["bed"][1], items[j]["wake"][1], items[j]["wall_start"], items[j]["wall_end"], items[j]["sleep_id"],
                )
                if matched:
                    union(i, j)
            for j in aware_idxs:
                if find(i) == find(j):
                    continue
                matched, _ = _intervals_match_mixed(
                    ni["bed"][1], ni["wake"][1], ni["wall_start"], ni["wall_end"], ni["sleep_id"],
                    items[j]["bed"][1], items[j]["wake"][1], items[j]["wall_start"], items[j]["wall_end"], items[j]["sleep_id"],
                )
                if matched:
                    union(i, j)

    comps: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, item in enumerate(items):
        comps[find(i)].append(item)
    return list(comps.values())


def _align_mixed_group(group: list[dict[str, Any]]) -> dict[int, tuple[timedelta, timedelta]]:
    """Return comparison intervals (start, end) for each index in a potentially mixed-tz group."""
    # If all share one awareness mode, keep exact intervals untouched.
    if len({item["bed"][0] for item in group}) == 1:
        return {i: (item["bed"][1], item["wake"][1]) for i, item in enumerate(group)}

    def _seed_key(idx: int) -> tuple:
        it = group[idx]
        return (
            it.get("detail", 0),
            it.get("asleep", 0),
            it.get("has_score", False),
            it["sleep_id"],
            it["bed"][1],
            it["wake"][1],
        )

    # Anchor from aware records in deterministic order so alignment never depends on input order.
    shifts: dict[int, tuple[timedelta, timedelta]] = {}
    queue: list[int] = sorted((i for i, item in enumerate(group) if item["bed"][0]), key=_seed_key, reverse=True)
    for i in queue:
        shifts[i] = (timedelta(0), timedelta(0))

    pos = 0
    while pos < len(queue):
        cur = queue[pos]
        pos += 1
        ci = group[cur]
        cur_bed_shift, cur_wake_shift = shifts[cur]
        c_start = ci["bed"][1] + cur_bed_shift
        c_end = ci["wake"][1] + cur_wake_shift
        # Deterministic neighbor traversal.
        candidates = sorted((j for j in range(len(group)) if j not in shifts), key=_seed_key, reverse=True)
        for j in candidates:
            nj = group[j]
            if ci["bed"][0] == nj["bed"][0]:
                # Propagate an already-aligned naive node's shift to overlapping naive siblings
                # so clusters stay cohesive instead of tearing apart or creating false collisions.
                if not ci["bed"][0] and max(ci["wall_start"], nj["wall_start"]) < min(ci["wall_end"], nj["wall_end"]):
                    aligned_start = nj["bed"][1] + cur_bed_shift
                    aligned_end = nj["wake"][1] + cur_wake_shift
                    if aligned_end <= aligned_start:
                        aligned_end = nj["wake"][1] + cur_bed_shift
                    shifts[j] = (aligned_start - nj["bed"][1], aligned_end - nj["wake"][1])
                    queue.append(j)
                continue
            matched, by_wall = _intervals_match_mixed(
                c_start, c_end, ci["wall_start"], ci["wall_end"], ci["sleep_id"],
                nj["bed"][1], nj["wake"][1], nj["wall_start"], nj["wall_end"], nj["sleep_id"],
            )
            if not matched:
                continue
            if by_wall:
                # Use partner's separate bedtime/wake offsets so DST transitions do not add phantom tails.
                bed_shift = c_start - ci["wall_start"]
                wake_shift = c_end - ci["wall_end"]
                aligned_start = nj["bed"][1] + bed_shift
                aligned_end = nj["wake"][1] + wake_shift
                if aligned_end <= aligned_start:
                    wake_shift = bed_shift
                shifts[j] = (bed_shift, wake_shift)
            else:
                shifts[j] = (timedelta(0), timedelta(0))
            queue.append(j)
    return {
        i: (
            item["bed"][1] + shifts.get(i, (timedelta(0), timedelta(0)))[0],
            item["wake"][1] + shifts.get(i, (timedelta(0), timedelta(0)))[1],
        )
        for i, item in enumerate(group)
    }


def select_main_sleep(sessions: list[dict]) -> list[dict]:
    """Resolve competing views of a night for analytics, never delete detail rows."""
    if not sessions:
        return sessions

    candidates = []
    for i, row in enumerate(sessions):
        bed, span = _bedtime_and_span(row.get("start_at"), row.get("end_at"), row.get("duration_minutes"))
        wake = _time_key(row.get("end_at"))
        wall_start = _wall_key(row.get("start_at"))
        wall_end = _wall_key(row.get("end_at"))
        asleep = _safe_nonneg_int(row.get("time_asleep_minutes"))
        raw_awake = row.get("time_awake_minutes")
        awake = 0 if raw_awake is None else _safe_nonneg_int(raw_awake)
        raw_dur = row.get("duration_minutes")
        dur = None if raw_dur is None else _safe_nonneg_int(raw_dur)
        raw_score = _safe_nonneg_int(row.get("sleep_score"))
        valid_score = raw_score is not None and raw_score <= 100
        if (
            bed is None
            or wake is None
            or wall_start is None
            or wall_end is None
            or span <= 0
            or span > MAX_SLEEP_SESSION_MINUTES
            or (raw_dur is not None and (dur is None or dur > MAX_SLEEP_SESSION_MINUTES))
            or asleep is None
            or awake is None
            or asleep > span + 1
            or (raw_awake is not None and (awake > span + 1 or asleep + awake > span + 1))
        ):
            continue
        detail = _stage_detail(_stored_stages(row.get("stages")), span)
        candidates.append(
            {
                "i": i,
                "bed": bed,
                "wake": wake,
                "wall_start": wall_start,
                "wall_end": wall_end,
                "span": span,
                "detail": detail,
                "asleep": asleep,
                "has_score": valid_score,
                "sleep_id": str(row.get("sleep_id") or ""),
            }
        )

    if len(candidates) < 2:
        return [sessions[c["i"]] for c in candidates]

    def priority(c: dict[str, Any]):
        return (
            c["detail"],
            c["asleep"],
            c["bed"][0],  # Prefer timezone-aware records over legacy naive duplicates on ties.
            c["has_score"],
            c["sleep_id"],
            c["bed"],
            c["wake"],
        )

    excluded: set[int] = set()
    for group in _select_overlap_components(candidates):
        if len(group) == 1:
            continue
        aligned = _align_mixed_group(group)
        ordered = sorted(range(len(group)), key=lambda idx: priority(group[idx]), reverse=True)
        # ponytail: quadratic only inside a connected overlap cluster; use an interval tree for dense sources.
        kept: list[tuple[timedelta, timedelta]] = []
        for idx in ordered:
            start, end = aligned[idx]
            orig_i = group[idx]["i"]
            for a, b in kept:
                overlap = min(end, b) - max(start, a)
                if 2 * overlap > max(end - start, b - a) or 5 * overlap >= 4 * min(end - start, b - a):
                    excluded.add(orig_i)
                    break
            else:
                kept.append((start, end))
    valid_indices = {c["i"] for c in candidates}
    return [s for i, s in enumerate(sessions) if i in valid_indices and i not in excluded]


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
