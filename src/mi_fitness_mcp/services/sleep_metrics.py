"""Unified daily sleep classification, overlap deduplication, and all-day aggregation.

Single source of truth reused by AnalyticsService, QueryService, REST, MCP, CLI,
Web, and diagnostics. Never guesses naps solely from short duration or missing stages.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Any, Literal

from mi_fitness_mcp.constants import REPORT_CHARTS
from mi_fitness_mcp.storage.sleep import (
    _align_mixed_group,
    _safe_nonneg_int,
    _select_overlap_components,
    _suspected_mixed_tz_overlap,
    _validate_sleep_row,
    select_main_sleep,
)

SleepType = Literal["main", "nap", "unknown"]

SLEEP_WAKE_DATE_BASIS = "device_local_wake_date"
SLEEP_SCOPE_NOTE = (
    "全天总睡眠按设备本地醒来日汇总所有有效睡眠片段（主睡眠、小睡及分类未知）的去重净睡眠；"
    "主睡眠口径保持不变。未经真机载荷核验，不宣称与小米运动健康 App 完全一致。"
)

_CLASS_RANK = {"main": 2, "nap": 1, "unknown": 0}
_MINUTE = timedelta(minutes=1)
_ZERO = timedelta(0)


def normalize_is_nap(value: Any) -> bool | None:
    """Normalize stored tri-state is_nap (bool/int/legacy text) to True, False, or None."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return False if value == 0 else True if value == 1 else None
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("false", "0", "no"):
            return False
        if norm in ("true", "1", "yes"):
            return True
        return None
    return None


def classify_sleep_session(session: dict[str, Any]) -> SleepType:
    """Derive explicit classification from stored tri-state is_nap (True/False/None)."""
    normalized = normalize_is_nap(session.get("is_nap"))
    if normalized is None:
        return "unknown"
    return "nap" if normalized else "main"


def _extract_wake_date(row: dict[str, Any]) -> str:
    end_at = str(row.get("end_at") or "")
    if len(end_at) >= 10:
        candidate_day = end_at[:10]
        try:
            date.fromisoformat(candidate_day)
            return candidate_day
        except ValueError:
            return ""
    return ""


_UNCERTAIN_NOTE = (
    "分期冲突时净睡按设备报告的睡眠并集统计，冲突分钟不归入任何分期；"
    "分期不完整时，剩余净睡最多计入未重叠跨度，这是估计值，不是保证成立的下界。"
)
_CONFLICT_UNSTAGED_NOTE = (
    "未分期记录与已分期记录重叠且报告的睡眠时长不一致，已避免重复累计并标记不确定。"
)
_MIXED_TZ_NOTE = (
    "检测到旧版无时区记录与带时区记录重叠；未猜测旧记录时区，已按保守规则合并去重并标记不确定，建议按需补同步。"
)
_CONSERVATION_NOTE = (
    "总时长、实际跨度或净睡加清醒不一致，已按三者最小值封顶并优先保留清醒时长，结果不确定。"
)
_CONFLICT_WAKE_DATE_NOTE = (
    "重叠记录的设备本地醒来日不一致，已保守去重并标记不确定，不依赖记录 ID 判断归属。"
)
_SUSPECTED_MIXED_TZ_NOTE = (
    "发现跨时区疑似重复记录但证据不足以安全合并，已保留两者并标记不确定，建议按需核对或补同步。"
)


def _append_note(existing: str | None, addition: str) -> str:
    if not existing:
        return addition
    return existing if addition in existing else f"{existing} {addition}"


def _resolve_overlap(
    ordered: list[dict[str, Any]],
    intervals: dict[int, tuple[timedelta, timedelta]],
    *,
    mixed_tz: bool = False,
) -> None:
    """Assign each interval once using exact timedeltas (no sub-minute boundary inflation)."""
    events: dict[timedelta, dict[int, str | None]] = defaultdict(dict)
    for rank, item in enumerate(ordered):
        start, end = intervals[rank]
        # Alignment across a DST transition can change the span after validation.
        item["dst_invalidated"] = False
        if item["has_stages"] and abs(item["duration"] * _MINUTE - (end - start)) >= _MINUTE:
            item["has_stages"] = False
            item["stage_mismatch"] = item["overlap_uncertain"] = True
            item["dst_invalidated"] = True
        item["stage_totals_td"] = defaultdict(timedelta)
        item["contributed_duration_td"] = _ZERO
        item["contributed_asleep_td"] = _ZERO
        item["owned_unknown_td"] = _ZERO
        item["stage_conflict_td"] = _ZERO
        item["covered_asleep_td"] = _ZERO
        item["covered_duration_td"] = _ZERO
        item["overlapped_staged"] = False
        item["overlapped_ranks"] = set()
        if mixed_tz:
            item["mixed_timezone_detected"] = True
            item["overlap_uncertain"] = True
        if item["has_stages"]:
            cursor = start
            for name, minutes in item["raw_stages"]:
                if cursor >= end:
                    break
                events[cursor][rank] = name
                cursor += minutes * _MINUTE
            # Switch explicitly to unknown after the final stage so per-segment rounding
            # gaps never stretch the last stage (e.g. awake/deep) to record end.
            if cursor < end:
                events[cursor][rank] = ""
        else:
            events[start][rank] = ""  # Unstaged, not a sleep or awake vote.
        events[end][rank] = None

    active: dict[int, str] = {}
    previous: timedelta | None = None
    for instant in sorted(events):
        if previous is not None and active:
            dt = instant - previous
            known = {i: name for i, name in active.items() if name}
            asleep = [i for i, name in known.items() if name != "awake"]
            if asleep or known:
                owner_rank = min(asleep or known)
            else:
                # Never let a DST-stretched naive row swallow an exact-span partner and invent awake minutes.
                non_dst = [i for i in active if not ordered[i].get("dst_invalidated")]
                owner_rank = min(non_dst) if non_dst else min(active)
            owner = ordered[owner_rank]
            owner["contributed_duration_td"] += dt
            if asleep:
                owner["contributed_asleep_td"] += dt
            elif not known and owner["has_stages"]:
                owner["owned_unknown_td"] += dt
            if len(set(known.values())) > 1:
                owner["stage_conflict_td"] += dt
                owner["overlap_uncertain"] = True
            elif known:
                owner["stage_totals_td"][next(iter(known.values()))] += dt

            if len(active) > 1:
                active_ranks = tuple(active)
                has_known_here = bool(known)
                has_asleep_here = bool(asleep)
                active_wake_dates = {ordered[r]["wake_date"] for r in active_ranks if ordered[r]["wake_date"]}
                wake_conflict_here = len(active_wake_dates) > 1
                for r in active_ranks:
                    ri = ordered[r]
                    ri["covered_duration_td"] += dt
                    if has_asleep_here:
                        ri["covered_asleep_td"] += dt
                    if has_known_here and not ri["has_stages"]:
                        ri["overlapped_staged"] = True
                    if wake_conflict_here:
                        ri["wake_date_conflict"] = True
                        ri["overlap_uncertain"] = True
                    ri["overlapped_ranks"].update(other for other in active_ranks if other != r)
        for rank, name in events[instant].items():
            if name is None:
                active.pop(rank)
            else:
                active[rank] = name
        previous = instant

    for item in ordered:
        duration_td = item["contributed_duration_td"]
        duration = int(duration_td // _MINUTE)
        span_exact = item["wake"][1] - item["bed"][1]
        conflict_min = int(item["stage_conflict_td"] // _MINUTE)
        untrimmed_exact = (
            not item["conservation_mismatch"]
            and duration_td == span_exact
            and item["stage_conflict_td"] == _ZERO
        )
        if untrimmed_exact:
            # When a session kept 100% of its exact span with zero overlap trimmed and zero
            # stage conflict, preserve its validated duration/asleep/awake totals verbatim so
            # sub-minute remainders never drop total_sleep_minutes below main_sleep_minutes.
            duration = item["duration"]
        elif item["conservation_mismatch"]:
            duration = min(duration, item["duration"])
        asleep_exact = int(item["contributed_asleep_td"] // _MINUTE)
        item["contributed_duration_minutes"] = duration
        item["stage_conflict_minutes"] = conflict_min
        item["stage_totals"] = Counter()
        for st_name, st_td in item["stage_totals_td"].items():
            mins = int(st_td // _MINUTE)
            if mins:
                item["stage_totals"][st_name] = mins

        if not duration:
            item["excluded_as_duplicate"] = True
            item["dedup_method"] = "duplicate_removed"
            # Flag false certainty when a fully-covered unstaged or conflicting record disagrees
            # with the covered asleep minutes reported by its overlapping kept partner(s).
            covered_asleep = int(item["covered_asleep_td"] // _MINUTE)
            disagrees_staged = item["overlapped_staged"] and item["asleep"] != covered_asleep
            disagrees_unstaged = (
                not item["overlapped_staged"]
                and any(
                    not ordered[p]["has_stages"]
                    and ordered[p]["contributed_duration_td"] > _ZERO
                    and ordered[p]["asleep"] != item["asleep"]
                    for p in item["overlapped_ranks"]
                )
            )
            if disagrees_staged or disagrees_unstaged:
                item["overlap_uncertain"] = True
                for partner_rank in item["overlapped_ranks"]:
                    partner = ordered[partner_rank]
                    if partner["contributed_duration_td"] > _ZERO:
                        partner["overlap_uncertain"] = True
                        partner["unstaged_conflict"] = True
        elif duration != item["duration"] or duration < item["span"] or conflict_min:
            item["overlap_adjusted"] = True
            if item["has_stages"]:
                item["dedup_method"] = "stage_interval_union"
            else:
                item["dedup_method"] = "conservative_non_overlapping_span"
                item["overlap_uncertain"] = True

        if untrimmed_exact:
            item["contributed_asleep_minutes"] = item["asleep"]
        elif not item["has_stages"]:
            item["contributed_asleep_minutes"] = min(item["asleep"], duration)
        else:
            owned_unknown_min = int(item["owned_unknown_td"] // _MINUTE)
            staged_asleep_orig = sum(m for name, m in item["raw_stages"] if name != "awake")
            residual_asleep = max(0, item["asleep"] - staged_asleep_orig)
            residual_credit = 0 if conflict_min else min(residual_asleep, owned_unknown_min)
            item["contributed_asleep_minutes"] = min(asleep_exact + residual_credit, duration)
        item["contributed_awake_minutes"] = max(0, duration - item["contributed_asleep_minutes"])
        if mixed_tz and duration:
            item["overlap_adjusted"] = True
            if item["dedup_method"] == "none":
                item["dedup_method"] = "mixed_timezone_conservative"


def empty_sleep_day(day: str) -> dict[str, Any]:
    """Structured empty-day payload when no sleep records wake on this date."""
    return {
        "date": day,
        "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
        "has_sleep": False,
        "total_sleep_minutes": None,
        "total_duration_minutes": None,
        "total_awake_minutes": None,
        "main_sleep_minutes": None,
        "main_sleep_mean_minutes": None,
        "main_sleep_total_minutes": None,
        "main_sleep_present": False,
        "main_sleep_count": 0,
        "main_sleep_score": None,
        "main_overlap_excluded": 0,
        "nap_sleep_minutes": None,
        "nap_count": 0,
        "unknown_sleep_minutes": None,
        "unknown_count": 0,
        "session_count": 0,
        "kept_session_count": 0,
        "overlap_excluded": 0,
        "overlap_adjusted_count": 0,
        "overlap_uncertain": False,
        "mixed_timezone_detected": False,
        "invalid_session_count": 0,
        "invalid_reason_counts": {},
        "conservation_warning_count": 0,
        "dedup_method": "none",
        "classification_status": "none",
        "stage_session_count": 0,
        "stage_coverage_ratio": None,
        "stage_minutes": {},
        "stage_conflict_minutes": 0,
        "overlap_note": None,
        "sessions": [],
    }


def _resolve_all_sessions(
    sessions: list[dict[str, Any]],
    *,
    include_stages: bool = False,
    validated_out: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Globally resolve duplicates and partial overlaps across all sessions (order-independent)."""
    parsed: list[dict[str, Any]] = []
    invalid_entries: list[dict[str, Any]] = []

    for idx, row in enumerate(sessions):
        check = _validate_sleep_row(row)
        if validated_out is not None:
            validated_out[id(row)] = check
        sleep_type = classify_sleep_session(row)
        raw_stages = check["raw_stages"]
        detail = check["detail"]
        raw_score = _safe_nonneg_int(row.get("sleep_score"))
        valid_score = raw_score if raw_score is not None and raw_score <= 100 else None

        totals: Counter[str] = Counter()
        for name, minutes in raw_stages:
            totals[name] += minutes

        is_invalid = check["invalid_reason"] is not None
        wall_end = check["wall_end"]
        wake_date = (
            date.fromordinal(wall_end.days).isoformat()
            if wall_end is not None and 1 <= wall_end.days <= date.max.toordinal()
            else _extract_wake_date(row)
        )
        entry: dict[str, Any] = {
            "row": row,
            "idx": idx,
            "sleep_type": sleep_type,
            "bed": check["bed"],
            "wake": check["wake"],
            "wall_start": check["wall_start"],
            "wall_end": wall_end,
            "span": check["span"],
            "raw_stages": raw_stages,
            "has_stages": bool(raw_stages),
            "detail": detail,
            "asleep": 0 if is_invalid else check["asleep"],
            "awake": 0 if is_invalid else check["awake"],
            "duration": 0 if is_invalid else check["duration"],
            "sleep_score": valid_score,
            "has_score": valid_score is not None,
            "sleep_id": str(row.get("sleep_id") or ""),
            "wake_date": wake_date,
            "wake_date_conflict": False,
            "stage_totals": totals,
            "stage_conflict_minutes": 0,
            "excluded_as_duplicate": False,
            "excluded_as_invalid": is_invalid,
            "invalid_record": is_invalid,
            "invalid_reason": check["invalid_reason"],
            "conservation_mismatch": check["conservation_mismatch"],
            "mixed_timezone_detected": False,
            "suspected_mixed_tz_duplicate": False,
            "unstaged_conflict": False,
            "overlap_adjusted": False,
            "contributed_asleep_minutes": 0 if is_invalid else check["asleep"],
            "contributed_duration_minutes": 0 if is_invalid else check["duration"],
            "contributed_awake_minutes": 0 if is_invalid else check["awake"],
            "dedup_method": "invalid_excluded" if is_invalid else "none",
            "stage_mismatch": bool(check["stage_mismatch"] or row.get("stage_mismatch")),
            "overlap_uncertain": bool(
                check["conservation_mismatch"] or check["stage_mismatch"] or row.get("stage_mismatch")
            ),
        }
        if is_invalid:
            invalid_entries.append(entry)
        else:
            parsed.append(entry)

    def _priority(e: dict[str, Any]):
        from mi_fitness_mcp.storage.sleep import _canonical_stages_tiebreak

        row = e["row"]
        return (
            e["detail"],
            e["asleep"],
            e["bed"][0],  # Prefer timezone-aware records over legacy naive duplicates.
            _CLASS_RANK[e["sleep_type"]],
            e["has_score"],
            e["sleep_score"] if e["sleep_score"] is not None else -1,
            e["wake_date"],
            e["sleep_id"],
            e["bed"],
            e["wake"],
            e["wall_start"],
            e["wall_end"],
            e["duration"],
            e["awake"],
            str(row.get("start_at") or ""),
            str(row.get("end_at") or ""),
            _canonical_stages_tiebreak(row.get("stages")),
        )

    for comp_id, group in enumerate(_select_overlap_components(parsed)):
        for item in group:
            item["comp_id"] = comp_id
        if len(group) > 1:
            mixed_tz = len({item["bed"][0] for item in group}) > 1
            order_indices = sorted(range(len(group)), key=lambda i: _priority(group[i]), reverse=True)
            ordered = [group[i] for i in order_indices]
            aligned_raw = _align_mixed_group(group)
            aligned_ordered = {rank: aligned_raw[orig_i] for rank, orig_i in enumerate(order_indices)}
            _resolve_overlap(ordered, aligned_ordered, mixed_tz=mixed_tz)

    # Flag naive/aware pairs that overlap >= 50% yet did not meet safe merge rules
    # (eliminates the silent 60m -> 61m threshold cliff without blindly deleting independent sleeps).
    # Collect suspected pairs in a read-only pass before mutating flags so results are strictly order-invariant.
    naive_entries = sorted(
        (e for e in parsed if not e["bed"][0]),
        key=lambda e: (e["wall_start"], e["wall_end"], e["sleep_id"]),
    )
    aware_entries = [e for e in parsed if e["bed"][0]]
    if naive_entries and aware_entries:
        from bisect import bisect_left, bisect_right

        starts = [e["wall_start"] for e in naive_entries]
        longest = max(e["wall_end"] - e["wall_start"] for e in naive_entries)
        suspected_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for aw in aware_entries:
            lo = bisect_left(starts, min(aw["bed"][1], aw["wall_start"]) - longest)
            hi = bisect_right(starts, max(aw["wake"][1], aw["wall_end"]))
            for nv in naive_entries[lo:hi]:
                if nv["comp_id"] == aw["comp_id"]:
                    # Already merged in the same overlap component.
                    continue
                if _suspected_mixed_tz_overlap(nv, aw):
                    suspected_pairs.append((nv, aw))
        for nv, aw in suspected_pairs:
            nv["mixed_timezone_detected"] = aw["mixed_timezone_detected"] = True
            nv["overlap_uncertain"] = aw["overlap_uncertain"] = True
            nv["suspected_mixed_tz_duplicate"] = aw["suspected_mixed_tz_duplicate"] = True

    resolved: list[dict[str, Any]] = []
    for item in (*parsed, *invalid_entries):
        row = item["row"]
        wake_date = item["wake_date"]
        timeline_item: dict[str, Any] = {
            "sleep_id": row.get("sleep_id"),
            "start_at": row.get("start_at"),
            "end_at": row.get("end_at"),
            "wake_date": wake_date,
            "duration_minutes": item["duration"],
            "time_asleep_minutes": item["asleep"],
            "time_awake_minutes": item["awake"],
            "sleep_score": item["sleep_score"],
            "is_nap": normalize_is_nap(row.get("is_nap")),
            "sleep_type": item["sleep_type"],
            "has_stages": item["has_stages"],
            "contributed_asleep_minutes": item["contributed_asleep_minutes"],
            "contributed_duration_minutes": item["contributed_duration_minutes"],
            "contributed_awake_minutes": item["contributed_awake_minutes"],
            "excluded_asleep_minutes": max(0, item["asleep"] - item["contributed_asleep_minutes"]),
            "excluded_as_duplicate": item["excluded_as_duplicate"],
            "excluded_as_invalid": item["excluded_as_invalid"],
            "invalid_record": item["invalid_record"],
            "invalid_reason": item["invalid_reason"],
            "conservation_mismatch": item["conservation_mismatch"],
            "stage_mismatch": item["stage_mismatch"],
            "mixed_timezone_detected": item["mixed_timezone_detected"],
            "suspected_mixed_tz_duplicate": item["suspected_mixed_tz_duplicate"],
            "wake_date_conflict": item["wake_date_conflict"],
            "unstaged_conflict": item["unstaged_conflict"],
            "overlap_adjusted": item["overlap_adjusted"],
            "dedup_method": item["dedup_method"],
            "overlap_uncertain": item["overlap_uncertain"],
            "stage_conflict_minutes": item["stage_conflict_minutes"],
            "_stage_totals": item["stage_totals"],
        }
        if include_stages and row.get("stages"):
            timeline_item["stages"] = row["stages"]
        resolved.append(timeline_item)
    resolved.sort(key=lambda s: (str(s.get("start_at") or ""), str(s.get("sleep_id") or "")))
    return resolved


def _aggregate_sleep_days_bundle(
    sessions: list[dict[str, Any]],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_stages: bool = False,
    include_timeline: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter[str]]:
    """Aggregate sleep days once, returning (days, selected_all_mains, unbucketed_invalid_reasons)."""
    if not sessions:
        return [], [], Counter()
    validated_by_id: dict[int, dict[str, Any]] = {}
    resolved = _resolve_all_sessions(
        sessions, include_stages=include_stages, validated_out=validated_by_id
    )
    by_day: dict[str, list[dict[str, Any]]] = {}
    unbucketed_invalid_reasons: Counter[str] = Counter()
    for item in resolved:
        day = item["wake_date"]
        if not day:
            if item["excluded_as_invalid"] and item["invalid_reason"]:
                unbucketed_invalid_reasons[item["invalid_reason"]] += 1
            continue
        if start_date is not None and day < start_date:
            continue
        if end_date is not None and day > end_date:
            continue
        by_day.setdefault(day, []).append(item)

    # Deduplicate valid main sessions across the entire loaded window first so splitting
    # vs combining query windows yields identical main-sleep selection per wake date.
    selected_all_mains = select_main_sleep(
        [row for row in sessions if classify_sleep_session(row) == "main"],
        _prevalidated=validated_by_id,
    )
    selected_main_by_day: dict[str, list[dict[str, Any]]] = {}
    for row in selected_all_mains:
        end_at = str(row.get("end_at") or "")
        day = end_at[:10] if len(end_at) >= 10 else ""
        if day and (start_date is None or day >= start_date) and (end_date is None or day <= end_date):
            selected_main_by_day.setdefault(day, []).append(row)

    days_out: list[dict[str, Any]] = []
    for day in sorted(by_day):
        items = by_day[day]
        kept = [it for it in items if not it["excluded_as_duplicate"] and not it["excluded_as_invalid"]]
        invalid_items = [it for it in items if it["excluded_as_invalid"]]
        invalid_reason_counts = dict(Counter(it["invalid_reason"] for it in invalid_items if it["invalid_reason"]))
        main_kept = [it for it in kept if it["sleep_type"] == "main"]
        selected_mains = sorted(
            selected_main_by_day.get(day, []),
            key=lambda s: (
                str(s.get("end_at") or ""),
                str(s.get("start_at") or ""),
                _safe_nonneg_int(s.get("time_asleep_minutes")) or 0,
                _safe_nonneg_int(s.get("sleep_score")) or -1,
                str(s.get("sleep_id") or ""),
            ),
        )
        scored_mains = [
            (s, sc)
            for s in selected_mains
            if (sc := _safe_nonneg_int(s.get("sleep_score"))) is not None and sc <= 100
        ]
        primary_score = (
            max(
                scored_mains,
                key=lambda pair: (
                    _safe_nonneg_int(pair[0].get("time_asleep_minutes")) or 0,
                    str(pair[0].get("end_at") or ""),
                    pair[1],
                    str(pair[0].get("sleep_id") or ""),
                ),
            )[1]
            if scored_mains
            else None
        )
        main_overlap_excluded = sum(
            it["sleep_type"] == "main" and not it["excluded_as_invalid"] for it in items
        ) - len(selected_mains)

        nap_kept = [it for it in kept if it["sleep_type"] == "nap"]
        unk_kept = [it for it in kept if it["sleep_type"] == "unknown"]

        main_stages: Counter[str] = Counter()
        stage_minutes: dict[str, int] = {}
        stage_session_count = 0
        for it in kept:
            totals = it.get("_stage_totals") or {}
            if not totals:
                continue
            stage_session_count += 1
            if it["sleep_type"] == "main":
                main_stages.update(totals)
            for st_name, st_mins in totals.items():
                stage_minutes[st_name] = stage_minutes.get(st_name, 0) + st_mins
        public_items = (
            [{k: v for k, v in it.items() if k != "_stage_totals"} for it in items]
            if include_timeline
            else []
        )

        overlap_excluded = sum(1 for it in items if it["excluded_as_duplicate"])
        overlap_adjusted_count = sum(1 for it in kept if it["overlap_adjusted"])
        mixed_tz = any(it["mixed_timezone_detected"] for it in items)
        merged_mixed_tz = any(
            it["mixed_timezone_detected"] and not it.get("suspected_mixed_tz_duplicate")
            for it in items
        )
        main_nap_conflict = bool(selected_mains) != bool(main_kept)
        overlap_uncertain = any(it["overlap_uncertain"] for it in items) or mixed_tz or main_nap_conflict
        conservation_warnings = sum(1 for it in items if it["conservation_mismatch"])
        unstaged_conflicts = any(it["unstaged_conflict"] for it in kept)
        methods = {it["dedup_method"] for it in items if it["dedup_method"] not in ("none", "invalid_excluded")}
        if "mixed_timezone_conservative" in methods:
            dedup_method = "mixed_timezone_conservative"
        elif "conservative_non_overlapping_span" in methods:
            dedup_method = "conservative_non_overlapping_span"
        elif "stage_interval_union" in methods:
            dedup_method = "stage_interval_union"
        elif "duplicate_removed" in methods:
            dedup_method = "duplicate_removed"
        else:
            dedup_method = "none"

        has_unk = any(it["sleep_type"] == "unknown" for it in kept)
        has_known = any(it["sleep_type"] in ("main", "nap") for it in kept)
        if not kept:
            cls_status = "none"
        elif has_unk and not has_known:
            cls_status = "unknown_only"
        elif has_unk:
            cls_status = "contains_unknown"
        else:
            cls_status = "explicit_or_verified"

        main_asleep_vals = [
            v for s in selected_mains
            if (v := _safe_nonneg_int(s.get("time_asleep_minutes"))) is not None
        ]
        # Keep legacy main_sleep_minutes (per-night mean) while exposing unambiguous mean & total fields.
        main_minutes = round(statistics.fmean(main_asleep_vals)) if main_asleep_vals else None
        main_total_minutes = (
            sum(it["contributed_asleep_minutes"] for it in main_kept) if main_kept else None
        )

        overlap_notes: list[str] = []
        if overlap_uncertain:
            candidates: list[str] = []
            if any(it["dedup_method"] in ("conservative_non_overlapping_span", "stage_interval_union") or it["stage_conflict_minutes"] for it in kept):
                candidates.append(_UNCERTAIN_NOTE)
            if unstaged_conflicts:
                candidates.append(_CONFLICT_UNSTAGED_NOTE)
            if merged_mixed_tz:
                candidates.append(_MIXED_TZ_NOTE)
            if any(it.get("suspected_mixed_tz_duplicate") for it in items):
                candidates.append(_SUSPECTED_MIXED_TZ_NOTE)
            if any(it.get("wake_date_conflict") for it in items):
                candidates.append(_CONFLICT_WAKE_DATE_NOTE)
            if any(it["stage_mismatch"] for it in items):
                candidates.append("分期与净睡、清醒或实际跨度不符，已排除该记录的分期。")
            if main_nap_conflict:
                candidates.append("主睡眠与小睡重叠导致分类冲突，主睡眠合计与展示状态不一致，结果不确定。")
            if conservation_warnings:
                candidates.append(_CONSERVATION_NOTE)
            if not candidates:
                candidates.append(_UNCERTAIN_NOTE)
            overlap_notes = list(dict.fromkeys(candidates))
        overlap_note: str | None = " ".join(overlap_notes) if overlap_notes else None

        if kept:
            total_asleep: int | None = sum(it["contributed_asleep_minutes"] for it in kept)
            total_dur: int | None = sum(it["contributed_duration_minutes"] for it in kept)
            total_awake: int | None = sum(it["contributed_awake_minutes"] for it in kept)
            nap_minutes: int | None = sum(it["contributed_asleep_minutes"] for it in nap_kept)
            unk_minutes: int | None = sum(it["contributed_asleep_minutes"] for it in unk_kept)
            stage_cov = round(sum(stage_minutes.values()) / total_dur, 3) if total_dur else None
        else:
            # Never emit 0 min for a day whose records were all excluded as duplicates or invalid.
            total_asleep = total_dur = total_awake = nap_minutes = unk_minutes = None
            stage_cov = None
        conflicts = sum(it["stage_conflict_minutes"] for it in kept)

        days_out.append(
            {
                "date": day,
                "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
                "has_sleep": bool(kept),
                "total_sleep_minutes": total_asleep,
                "total_duration_minutes": total_dur,
                "total_awake_minutes": total_awake,
                "main_sleep_minutes": main_minutes,
                "main_sleep_mean_minutes": main_minutes,
                "main_sleep_total_minutes": main_total_minutes,
                "main_sleep_present": bool(selected_mains),
                "main_sleep_conflict": main_nap_conflict,
                "main_sleep_count": len(selected_mains),
                "main_sleep_score": primary_score,
                "main_overlap_excluded": main_overlap_excluded,
                "nap_sleep_minutes": nap_minutes,
                "nap_count": len(nap_kept),
                "unknown_sleep_minutes": unk_minutes,
                "unknown_count": len(unk_kept),
                "session_count": len(items),
                "kept_session_count": len(kept),
                "overlap_excluded": overlap_excluded,
                "overlap_adjusted_count": overlap_adjusted_count,
                "overlap_uncertain": overlap_uncertain,
                "mixed_timezone_detected": mixed_tz,
                "invalid_session_count": len(invalid_items),
                "invalid_reason_counts": invalid_reason_counts,
                "conservation_warning_count": conservation_warnings,
                "dedup_method": dedup_method,
                "classification_status": cls_status,
                "stage_session_count": stage_session_count,
                "stage_coverage_ratio": stage_cov,
                "stage_conflict_minutes": conflicts,
                "overlap_note": overlap_note,
                "_overlap_notes": tuple(overlap_notes),
                "_main_stages": main_stages,
                "stage_minutes": stage_minutes,
                "sessions": public_items,
            }
        )
    return days_out, selected_all_mains, unbucketed_invalid_reasons


def aggregate_sleep_days(
    sessions: list[dict[str, Any]],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_stages: bool = False,
) -> list[dict[str, Any]]:
    """Aggregate all sleep records into unified per-wake-date totals with full dedup provenance."""
    days_out, _, _ = _aggregate_sleep_days_bundle(
        sessions, start_date=start_date, end_date=end_date, include_stages=include_stages, include_timeline=True
    )
    for d in days_out:
        d.pop("_overlap_notes", None)
        d.pop("_main_stages", None)
    return days_out


def summarize_sleep_days(
    all_sessions: list[dict[str, Any]],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_daily: bool = False,
    include_timeline: bool = False,
    main_summary_builder: Any = None,
) -> dict[str, Any]:
    """Build unified sleep summary preserving every legacy main-sleep field."""
    days, selected_all_main, unbucketed_invalid_reasons = _aggregate_sleep_days_bundle(
        all_sessions,
        start_date=start_date,
        end_date=end_date,
        include_timeline=include_timeline,
    )

    # Reuse the deduplicated main sessions from the single global pass above.
    in_range_selected_main = [
        s for s in selected_all_main
        if (start_date is None or str(s.get("end_at") or "")[:10] >= start_date)
        and (end_date is None or str(s.get("end_at") or "")[:10] <= end_date)
    ]
    if main_summary_builder is not None:
        overlap_excluded_main = sum(d["main_overlap_excluded"] for d in days)
        try:
            main_part = main_summary_builder(
                in_range_selected_main, include_daily=include_daily, overlap_excluded=overlap_excluded_main
            )
        except TypeError:
            main_part = main_summary_builder(in_range_selected_main, include_daily=include_daily)
    else:
        main_part = {"nights": 0, **({"daily": []} if include_daily else {})}
    main_data_through = max((d["date"] for d in days if d["main_sleep_present"]), default=None)

    # A record fully covered by a better one on a different wake date is not a zero-minute day.
    observed = [d for d in days if d["has_sleep"]]
    total_days = len(observed)
    total_vals = [d["total_sleep_minutes"] for d in observed if d["total_sleep_minutes"] is not None]
    total_duration = sum(d["total_duration_minutes"] for d in observed if d["total_duration_minutes"] is not None)
    nap_days = [d for d in observed if d["nap_count"] > 0]
    unk_days = [d for d in observed if d["unknown_count"] > 0]
    kept_sessions = sum(d["kept_session_count"] for d in days)
    stage_sessions = sum(d["stage_session_count"] for d in days)
    invalid_reason_totals: Counter[str] = Counter()
    for d in days:
        invalid_reason_totals.update(d.get("invalid_reason_counts") or {})
    unbucketed_invalid = sum(unbucketed_invalid_reasons.values())
    invalid_reason_totals.update(unbucketed_invalid_reasons)
    # Count only minutes assigned by the shared interval resolver, never raw overlaps.
    main_stages: Counter[str] = Counter()
    total_stage_minutes: Counter[str] = Counter()
    for d in days:
        main_stages.update(d["_main_stages"])
        total_stage_minutes.update(d["stage_minutes"])
    main_staged = main_stages.total()
    total_staged = total_stage_minutes.total()
    combined_note: str | None = None
    for d in days:
        parts = d.get("_overlap_notes")
        if parts:
            for sentence in parts:
                combined_note = _append_note(combined_note, sentence)
        elif d.get("overlap_note"):
            combined_note = _append_note(combined_note, d["overlap_note"])

    result: dict[str, Any] = {
        "avg_asleep_minutes": None,
        "avg_duration_minutes": None,
        "avg_score": None,
        "avg_bedtime": None,
        "avg_wake_time": None,
        "bedtime_variability_minutes": None,
        "overlap_excluded": 0,
        "short_nights_under_6h": 0,
        **main_part,
        "stage_nights": sum(bool(d["_main_stages"]) for d in days),
        "stage_share_pct": {k: round(v / main_staged * 100, 1) for k, v in main_stages.items()} if main_staged else {},
        "aggregation": main_part.get("aggregation", REPORT_CHARTS["sleep_minutes"]),
        "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
        "sleep_scope_note": SLEEP_SCOPE_NOTE,
        "main_data_through": main_data_through,
        "total_data_through": observed[-1]["date"] if observed else None,
        "total_sleep_days": total_days,
        "avg_total_sleep_minutes": round(statistics.fmean(total_vals)) if total_vals else None,
        "total_sleep_minutes_sum": sum(total_vals) if total_vals else None,
        "nap_days": len(nap_days),
        "nap_count": sum(d["nap_count"] for d in observed),
        "avg_nap_sleep_minutes": (
            round(statistics.fmean(d["nap_sleep_minutes"] for d in nap_days if d["nap_sleep_minutes"] is not None))
            if nap_days
            else None
        ),
        "total_nap_sleep_minutes": (
            sum(d["nap_sleep_minutes"] for d in observed if d["nap_sleep_minutes"] is not None) if total_days else None
        ),
        "unknown_days": len(unk_days),
        "unknown_count": sum(d["unknown_count"] for d in observed),
        "total_unknown_sleep_minutes": (
            sum(d["unknown_sleep_minutes"] for d in observed if d["unknown_sleep_minutes"] is not None) if total_days else None
        ),
        "total_session_count": sum(d["session_count"] for d in days),
        "kept_session_count": kept_sessions,
        "total_overlap_excluded": sum(d["overlap_excluded"] for d in days),
        "overlap_uncertain_days": sum(1 for d in days if d["overlap_uncertain"]),
        "mixed_timezone_days": sum(1 for d in days if d["mixed_timezone_detected"]),
        "invalid_session_count": sum(d["invalid_session_count"] for d in days) + unbucketed_invalid,
        "invalid_reason_counts": dict(invalid_reason_totals),
        "conservation_warning_count": sum(d["conservation_warning_count"] for d in days),
        "total_stage_days": sum(1 for d in days if d["stage_session_count"] > 0),
        "stage_session_count": stage_sessions,
        "stage_coverage_ratio": round(total_staged / total_duration, 3) if total_duration else None,
        "stage_conflict_minutes": sum(d["stage_conflict_minutes"] for d in days),
        "overlap_note": combined_note,
        "total_stage_share_pct": (
            {k: round(v / total_staged * 100, 1) for k, v in total_stage_minutes.items()}
            if total_staged
            else {}
        ),
    }
    if include_daily:
        result["daily_total"] = [{"date": d["date"], "value": d["total_sleep_minutes"]} for d in observed]
        result["daily_breakdown"] = [
            {
                k: d[k]
                for k in (
                    "date",
                    "has_sleep",
                    "total_sleep_minutes",
                    "total_duration_minutes",
                    "total_awake_minutes",
                    "main_sleep_minutes",
                    "main_sleep_mean_minutes",
                    "main_sleep_total_minutes",
                    "main_sleep_present",
                    "main_sleep_count",
                    "nap_sleep_minutes",
                    "nap_count",
                    "unknown_sleep_minutes",
                    "unknown_count",
                    "session_count",
                    "kept_session_count",
                    "overlap_excluded",
                    "overlap_uncertain",
                    "mixed_timezone_detected",
                    "invalid_session_count",
                    "invalid_reason_counts",
                    "conservation_warning_count",
                    "dedup_method",
                    "classification_status",
                    "stage_session_count",
                    "stage_coverage_ratio",
                    "stage_conflict_minutes",
                    "stage_minutes",
                    "overlap_note",
                )
            }
            | ({"sessions": d["sessions"]} if include_timeline else {})
            for d in days
        ]
    return result
