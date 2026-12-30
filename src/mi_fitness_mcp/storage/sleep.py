"""Select the best version of a sleep record within an account."""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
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

_SLEEP_COLUMNS = (
    "id, start_at, end_at, duration_minutes, time_asleep_minutes, "
    "time_awake_minutes, sleep_score, collected_at, stages"
)
_MINUTE = timedelta(minutes=1)
_MAX_MIXED_SHIFT = timedelta(hours=14)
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


def _parse_time_keys(value: datetime | str | None) -> tuple[_TimeKey | None, timedelta | None]:
    """Parse ISO/datetime once to yield both (aware, utc_timedelta) and display wall-clock timedelta."""
    if value is not None:
        with suppress(TypeError, ValueError, OverflowError):
            stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
            offset = stamp.utcoffset()
            # An exact offset-adjusted point, even at date.min/max or in a repeated DST hour.
            wall = timedelta(
                days=stamp.toordinal(),
                hours=stamp.hour,
                minutes=stamp.minute,
                seconds=stamp.second,
                microseconds=stamp.microsecond,
            )
            return (offset is not None, wall - (offset or timedelta())), wall
    return None, None


def _wall_key(value: datetime | str | None) -> timedelta | None:
    """Display wall-clock instant ignoring tz offset (used only for conservative naive/aware matching)."""
    return _parse_time_keys(value)[1]


def _time_key(value: datetime | str | None) -> _TimeKey | None:
    return _parse_time_keys(value)[0]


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


def _parse_usable_stages(
    raw: str | None, duration: int | None
) -> tuple[list[dict] | None, list[tuple[str, int]]]:
    """Parse stage JSON once, returning (usable_stage_dicts_or_None, canonical_pairs)."""
    dur = _safe_nonneg_int(duration)
    if not raw or dur is None or dur <= 0:
        return None, []
    with suppress(ValueError, TypeError, RecursionError):
        stages = json.loads(raw)
        if isinstance(stages, list):
            pairs = _stored_stages(stages)
            if not _stage_detail(pairs, dur):
                return [], pairs
            usable = [
                s for s in stages if isinstance(s, dict) and type(s.get("minutes")) is int and s["minutes"] > 0
            ]
            return usable, pairs
    return None, []


def usable_sleep_stages(raw: str | None, duration: int | None) -> list[dict] | None:
    """Treat invalid or truncated historical stage data as unknown, not a partial distribution."""
    return _parse_usable_stages(raw, duration)[0]


def _validate_sleep_row(
    row: dict[str, Any], *, _preparsed_stages: list[tuple[str, int]] | None = None
) -> dict[str, Any]:
    """Validate datetime endpoints, numeric fields, duration bounds, and time conservation."""
    raw_start = row.get("start_at")
    raw_end = row.get("end_at")
    bed, wall_start = _parse_time_keys(raw_start)
    wake, wall_end = _parse_time_keys(raw_end)

    raw_asleep = row.get("time_asleep_minutes")
    raw_awake = row.get("time_awake_minutes")
    raw_dur = row.get("duration_minutes")

    asleep_coerced = _safe_nonneg_int(raw_asleep)
    awake_coerced = 0 if raw_awake is None else _safe_nonneg_int(raw_awake)
    dur_coerced = None if raw_dur is None else _safe_nonneg_int(raw_dur)

    numeric_invalid = (
        asleep_coerced is None
        or (raw_awake is not None and awake_coerced is None)
        or (raw_dur is not None and dur_coerced is None)
    )
    asleep = asleep_coerced if asleep_coerced is not None else 0
    awake = awake_coerced if awake_coerced is not None else 0
    duration = dur_coerced if dur_coerced is not None else asleep + awake

    invalid_reason: str | None = None
    bed_span: tuple[bool, timedelta] | None = None
    span = 0
    if bed is None or wake is None or wall_start is None or wall_end is None:
        invalid_reason = "invalid_datetime"
    elif bed[0] != wake[0]:
        invalid_reason = "mixed_timezone_endpoints"
    elif wake[1] <= bed[1]:
        invalid_reason = "end_before_or_equal_start"
    elif numeric_invalid:
        invalid_reason = "invalid_numeric_field"
    else:
        raw_span, remainder = divmod(wake[1] - bed[1], _MINUTE)
        dur = _safe_nonneg_int(duration)
        bed_span = bed
        span = raw_span + 1 if remainder and dur == raw_span + 1 else raw_span
        if span <= 0:
            invalid_reason = "end_before_or_equal_start"
        elif span > MAX_SLEEP_SESSION_MINUTES or duration > MAX_SLEEP_SESSION_MINUTES:
            invalid_reason = "excessive_duration"
        elif asleep > span + 1:
            invalid_reason = "asleep_exceeds_span"
        elif awake > span + 1 or (raw_awake is not None and asleep + awake > span + 1):
            invalid_reason = "conservation_violation"

    # Keep only minutes supported by both the clock and the reported totals.
    # Reserve reported awake time first; do not assign unexplained gaps to either state.
    if invalid_reason is not None:
        stages: list[tuple[str, int]] = []
    elif _preparsed_stages is not None:
        stages = _preparsed_stages
    else:
        stages = _stored_stages(row.get("stages"))
    staged_sleep = sum(m for name, m in stages if name != "awake")
    staged_awake = sum(m for name, m in stages if name == "awake")
    staged_total = staged_sleep + staged_awake
    max_gap = max(0, len(stages) - 1) if stages else 0

    # When upstream omits time_awake_minutes (None) but stages corroborate duration and asleep,
    # treat the reported awake stage minutes as consistent for stage validation without mutating raw rows.
    awake_from_stages = (
        invalid_reason is None
        and raw_awake is None
        and dur_coerced is not None
        and stages
        and 0 <= asleep - staged_sleep <= max_gap
        and 0 <= (dur_coerced - asleep) - staged_awake <= max_gap
        and 0 <= dur_coerced - staged_total <= max_gap
        and abs(dur_coerced - span) <= 1
    )
    if awake_from_stages:
        awake = dur_coerced - asleep

    mismatch = False
    if invalid_reason is None:
        accounted = min(duration, span, asleep + awake)
        # A positive interval with no accounted minutes is not evidence of zero sleep.
        if not accounted:
            invalid_reason = "conservation_violation"
        elif duration != asleep + awake or accounted < duration or abs(duration - span) > 1:
            mismatch = True
            duration = accounted
            awake = min(awake, duration)
            asleep = duration - awake

    # Accept sub-minute seconds remainders and per-segment floor rounding (< len(stages)),
    # while still rejecting any excess or real contradiction (e.g. staged_sleep > asleep).
    span_exact = (wake[1] - bed[1]) if (bed is not None and wake is not None) else timedelta(0)
    span_ok = abs(duration * _MINUTE - span_exact) < _MINUTE
    stage_mismatch = bool(stages) and (
        not (0 <= asleep - staged_sleep <= max_gap)
        or not (0 <= awake - staged_awake <= max_gap)
        or not (0 <= duration - staged_total <= max_gap)
        or not span_ok
    )
    detail = _stage_detail(stages, span) if not stage_mismatch else 0
    return {
        "bed": bed_span if invalid_reason is None else None,
        "wake": wake if invalid_reason is None else None,
        "wall_start": wall_start,
        "wall_end": wall_end,
        "span": span,
        "asleep": asleep,
        "awake": awake,
        "duration": duration,
        "invalid_reason": invalid_reason,
        "conservation_mismatch": mismatch,
        "stage_mismatch": stage_mismatch,
        "raw_stages": [] if stage_mismatch else stages,
        "detail": detail,
    }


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
    utc_ov = min(a_end, b_end) - max(a_start, b_start)
    max_utc_dur = max(a_end - a_start, b_end - b_start)
    if utc_ov > timedelta(0) and max_utc_dur > timedelta(0):
        # Never collapse unrelated sleeps solely on 50% UTC overlap:
        # - identical sleep_id may match at >= 50% UTC overlap (same upstream identity),
        # - different IDs require either an aligned bedtime/wake endpoint (<= 2 min) with
        #   >= 50% overlap (rounding or truncated export), or >= 85% overlap with both
        #   endpoints within 60 min (near-identical window).
        if a_id and a_id == b_id and 2 * utc_ov >= max_utc_dur:
            return True, False
        u_start_diff = abs(a_start - b_start)
        u_end_diff = abs(a_end - b_end)
        u_endpoint_aligned = u_start_diff <= timedelta(minutes=2) or u_end_diff <= timedelta(minutes=2)
        u_near_identical = (
            20 * utc_ov >= 17 * max_utc_dur
            and u_start_diff <= timedelta(hours=1)
            and u_end_diff <= timedelta(hours=1)
        )
        if (u_endpoint_aligned and 2 * utc_ov >= max_utc_dur) or u_near_identical:
            return True, False
    wall_ov = min(a_wall_end, b_wall_end) - max(a_wall_start, b_wall_start)
    if a_id and a_id == b_id:
        if wall_ov > timedelta(0):
            return True, True
        return False, False
    if wall_ov > timedelta(0):
        max_dur = max(a_wall_end - a_wall_start, b_wall_end - b_wall_start)
        if max_dur > timedelta(0):
            w_start_diff = abs(a_wall_start - b_wall_start)
            w_end_diff = abs(a_wall_end - b_wall_end)
            w_endpoint_aligned = w_start_diff <= timedelta(minutes=2) or w_end_diff <= timedelta(minutes=2)
            w_near_identical = (
                20 * wall_ov >= 17 * max_dur
                and w_start_diff <= timedelta(hours=1)
                and w_end_diff <= timedelta(hours=1)
            )
            if (w_endpoint_aligned and 2 * wall_ov >= max_dur) or w_near_identical:
                return True, True
    return False, False


def _suspected_mixed_tz_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Detect naive/aware pairs with substantial (>=50%) overlap that lack enough evidence
    for safe automatic merging, so callers can flag uncertainty instead of failing silently."""
    if a["bed"][0] == b["bed"][0]:
        return False
    utc_ov = min(a["wake"][1], b["wake"][1]) - max(a["bed"][1], b["bed"][1])
    max_utc = max(a["wake"][1] - a["bed"][1], b["wake"][1] - b["bed"][1])
    if utc_ov > timedelta(0) and max_utc > timedelta(0) and 2 * utc_ov >= max_utc:
        return True
    wall_ov = min(a["wall_end"], b["wall_end"]) - max(a["wall_start"], b["wall_start"])
    max_wall = max(a["wall_end"] - a["wall_start"], b["wall_end"] - b["wall_start"])
    return bool(wall_ov > timedelta(0) and max_wall > timedelta(0) and 2 * wall_ov >= max_wall)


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
        # Naive starts are already sorted and equal their wall times. Include exact UTC
        # matches, possible wall overlaps and the bounded same-ID reconciliation window.
        starts = [items[i]["wall_start"] for i in naive_idxs]
        longest = max(items[i]["wall_end"] - items[i]["wall_start"] for i in naive_idxs)
        lookback = max(longest, _MAX_MIXED_SHIFT)
        for j in aware_idxs:
            aware = items[j]
            wall = aware["wall_start"]
            utc = aware["bed"][1]
            aware_dur = aware["wake"][1] - utc
            lo = bisect_left(starts, min(utc - lookback, wall - lookback))
            hi = bisect_right(starts, max(utc + aware_dur, wall + _MAX_MIXED_SHIFT, aware["wall_end"]))
            for i in naive_idxs[lo:hi]:
                if find(i) != find(j) and _same_overlap_pair(items[i], aware)[0]:
                    union(i, j)

    comps: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, item in enumerate(items):
        comps[find(i)].append(item)
    return list(comps.values())


def _canonical_stages_tiebreak(stages: Any) -> str:
    if not stages:
        return ""
    if isinstance(stages, str):
        return stages
    try:
        return json.dumps(stages, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except TypeError:
        return str(stages)


def _align_mixed_group(group: list[dict[str, Any]]) -> dict[int, tuple[timedelta, timedelta]]:
    """Return comparison intervals (start, end) for each index in a potentially mixed-tz group."""
    # If all share one awareness mode, keep exact intervals untouched.
    if len({item["bed"][0] for item in group}) == 1:
        return {i: (item["bed"][1], item["wake"][1]) for i, item in enumerate(group)}

    def _seed_key(idx: int) -> tuple:
        it = group[idx]
        row = it.get("row") or {}
        score = it.get("score_val")
        if score is None:
            raw_sc = it.get("sleep_score")
            score = raw_sc if isinstance(raw_sc, int) else -1
        return (
            it.get("detail", 0),
            it.get("asleep", 0),
            it.get("has_score", False),
            score,
            it["sleep_id"],
            it["bed"][1],
            it["wake"][1],
            it.get("wall_start", timedelta(0)),
            it.get("wall_end", timedelta(0)),
            it.get("duration", 0),
            it.get("awake", 0),
            str(row.get("start_at") or ""),
            str(row.get("end_at") or ""),
            _canonical_stages_tiebreak(row.get("stages")),
        )

    # Pre-compute deterministic keys once so neighbor traversal avoids repeated json.dumps sorting.
    seed_keys = [_seed_key(i) for i in range(len(group))]
    order_all = sorted(range(len(group)), key=seed_keys.__getitem__, reverse=True)

    # Anchor from aware records in deterministic order so alignment never depends on input order.
    shifts: dict[int, tuple[timedelta, timedelta]] = {}
    queue: list[int] = [i for i in order_all if group[i]["bed"][0]]
    for i in queue:
        shifts[i] = (timedelta(0), timedelta(0))

    pos = 0
    while pos < len(queue) and len(shifts) < len(group):
        cur = queue[pos]
        pos += 1
        ci = group[cur]
        cur_bed_shift, cur_wake_shift = shifts[cur]
        c_start = ci["bed"][1] + cur_bed_shift
        c_end = ci["wake"][1] + cur_wake_shift
        # Deterministic neighbor traversal using pre-sorted order.
        for j in order_all:
            if j in shifts:
                continue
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


def select_main_sleep(
    sessions: list[dict], *, _prevalidated: dict[int, dict[str, Any]] | None = None
) -> list[dict]:
    """Resolve competing views of a night for analytics, never delete detail rows."""
    if not sessions:
        return sessions

    candidates = []
    for row in sessions:
        cached_check = _prevalidated.get(id(row)) if _prevalidated is not None else None
        item = dict(cached_check) if cached_check is not None else _validate_sleep_row(row)
        if item["invalid_reason"]:
            continue
        # Return corrected statistical inputs, never mutate the stored/raw session.
        if item["conservation_mismatch"]:
            row = {
                **row, "duration_minutes": item["duration"],
                "time_asleep_minutes": item["asleep"], "time_awake_minutes": item["awake"],
            }
        if item["stage_mismatch"]:
            row = {**row, "stages": []}
        score = _safe_nonneg_int(row.get("sleep_score"))
        valid_score = score if score is not None and score <= 100 else None
        item.update(
            row=row,
            sleep_id=str(row.get("sleep_id") or ""),
            has_score=valid_score is not None,
            score_val=valid_score if valid_score is not None else -1,
        )
        candidates.append(item)

    if len(candidates) < 2:
        return [c["row"] for c in candidates]

    def priority(c: dict[str, Any]):
        row = c["row"]
        return (
            c["detail"],
            c["asleep"],
            c["bed"][0],  # Prefer timezone-aware records over legacy naive duplicates on ties.
            c["has_score"],
            c["score_val"],
            str(row.get("end_at") or "")[:10],
            c["sleep_id"],
            c["bed"],
            c["wake"],
            c["wall_start"],
            c["wall_end"],
            c["duration"],
            c["awake"],
            str(row.get("start_at") or ""),
            str(row.get("end_at") or ""),
            _canonical_stages_tiebreak(row.get("stages")),
        )

    for group in _select_overlap_components(candidates):
        if len(group) == 1:
            continue
        aligned = _align_mixed_group(group)
        ordered = sorted(range(len(group)), key=lambda idx: priority(group[idx]), reverse=True)
        # ponytail: quadratic only inside a connected overlap cluster; use an interval tree for dense sources.
        kept: list[tuple[timedelta, timedelta]] = []
        for idx in ordered:
            start, end = aligned[idx]
            for a, b in kept:
                overlap = min(end, b) - max(start, a)
                if 2 * overlap > max(end - start, b - a) or 5 * overlap >= 4 * min(end - start, b - a):
                    group[idx]["excluded"] = True
                    break
            else:
                kept.append((start, end))
    return [c["row"] for c in candidates if not c.get("excluded")]


@dataclass(frozen=True, slots=True)
class _Candidate:
    id: str
    bed: _TimeKey | None
    detail: int
    asleep: int
    collected: _TimeKey | None
    has_score: bool
    incoming: SleepSession | None = None
    valid: bool = True

    @property
    def priority(self) -> tuple[bool, bool, int, int, timedelta, bool, str]:
        return (
            self.valid, self.bed is not None, self.detail, self.asleep, self.collected[1] if self.collected else _EPOCH,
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
    missing_ids = sorted(ids - rows.keys())
    if missing_ids:
        chunk_sz = 900
        for i in range(0, len(missing_ids), chunk_sz):
            part = missing_ids[i : i + chunk_sz]
            ph = ",".join("?" * len(part))
            for row in conn.execute(select + f" AND id IN ({ph})", [user_id, *part]):
                rows[row["id"]] = row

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
        check = _validate_sleep_row(dict(row))
        # Preserve long-span bedtime replay dedup (excessive_duration), while letting valid
        # resyncs repair genuinely corrupt rows (e.g. asleep_exceeds_span / bad timestamps / stage_mismatch).
        is_valid = check["invalid_reason"] in (None, "excessive_duration")
        asleep = row["time_asleep_minutes"]
        detail = (
            _stage_detail(_stored_stages(row["stages"]), span)
            if (is_valid and not check["stage_mismatch"])
            else (-2 if not is_valid else 0)
        )
        revision = revisions.get((record_id, bed, _time_key(row["end_at"])))
        if revision and is_valid and (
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
            valid=is_valid,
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
            stage_dicts = [{"stage": stage.stage, "minutes": stage.minutes} for stage in record.stages if stage.minutes > 0]
            check = _validate_sleep_row({
                "start_at": record.start_at,
                "end_at": record.end_at,
                "duration_minutes": record.duration_minutes,
                "time_asleep_minutes": record.time_asleep_minutes,
                "time_awake_minutes": record.time_awake_minutes,
                "stages": stage_dicts,
            })
            is_valid = check["invalid_reason"] is None
            incoming.append(_Candidate(
                record.id, bed,
                _stage_detail([(s["stage"], s["minutes"]) for s in stage_dicts], span)
                if (is_valid and not check["stage_mismatch"]) else (-2 if not is_valid else 0),
                min(span, record.time_asleep_minutes) if is_valid else 0,
                _time_key(record.collected_at),
                record.sleep_score is not None and 0 <= record.sleep_score <= 100, record,
                valid=is_valid,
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
        if obsolete:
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
