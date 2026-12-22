"""Unified daily sleep classification, overlap deduplication, and all-day aggregation.

Single source of truth reused by AnalyticsService, QueryService, REST, MCP, CLI,
Web, and diagnostics. Never guesses naps solely from short duration or missing stages.
"""

from __future__ import annotations

import statistics
from datetime import timedelta
from typing import Any, Literal

from mi_fitness_mcp.constants import REPORT_CHARTS
from mi_fitness_mcp.storage.sleep import (
    _bedtime_and_span,
    _stage_detail,
    _stored_stages,
    _time_key,
    select_main_sleep,
)

SleepType = Literal["main", "nap", "unknown"]

SLEEP_WAKE_DATE_BASIS = "device_local_wake_date"
SLEEP_SCOPE_NOTE = (
    "全天总睡眠按设备本地醒来日汇总所有有效睡眠片段（主睡眠、小睡及分类未知）的去重净睡眠；"
    "主睡眠口径保持不变。未经真机载荷核验，不宣称与小米运动健康 App 完全一致。"
)

_CLASS_RANK = {"main": 2, "nap": 1, "unknown": 0}
_ZERO = timedelta(0)
_MINUTE = timedelta(minutes=1)


def classify_sleep_session(session: dict[str, Any]) -> SleepType:
    """Derive explicit classification from stored tri-state is_nap (True/False/None)."""
    raw = session.get("is_nap")
    if raw is None:
        return "unknown"
    return "nap" if bool(raw) else "main"


def _subtract_intervals(
    target: list[tuple[timedelta, timedelta]],
    covered: list[tuple[timedelta, timedelta]],
) -> list[tuple[timedelta, timedelta]]:
    """Return portions of target intervals not covered by any interval in covered."""
    if not target or not covered:
        return list(target)
    merged = _merge_intervals(covered)
    remaining: list[tuple[timedelta, timedelta]] = []
    for a, b in target:
        cur = a
        for ca, cb in merged:
            if cb <= cur:
                continue
            if ca >= b:
                break
            if ca > cur:
                remaining.append((cur, min(ca, b)))
            cur = max(cur, cb)
            if cur >= b:
                break
        if cur < b:
            remaining.append((cur, b))
    return remaining


def _merge_intervals(intervals: list[tuple[timedelta, timedelta]]) -> list[tuple[timedelta, timedelta]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def _total_minutes(intervals: list[tuple[timedelta, timedelta]]) -> int:
    if not intervals:
        return 0
    total = sum((end - start for start, end in intervals), _ZERO)
    return max(0, round(total / _MINUTE))


def _verifiable_asleep_intervals(
    start_td: timedelta, span_minutes: int, stages: list[tuple[str, int]]
) -> list[tuple[timedelta, timedelta]] | None:
    """Reconstruct exact asleep intervals from a contiguous, span-matched stage sequence."""
    if not _stage_detail(stages, span_minutes):
        return None
    cursor = start_td
    asleep: list[tuple[timedelta, timedelta]] = []
    for name, mins in stages:
        if mins <= 0:
            continue
        nxt = cursor + timedelta(minutes=mins)
        if name != "awake":
            asleep.append((cursor, nxt))
        cursor = nxt
    return _merge_intervals(asleep)


def _round_stage_minutes(stages: list[dict[str, Any]] | None) -> dict[str, int]:
    totals: dict[str, int] = {}
    for seg in stages or []:
        if not isinstance(seg, dict):
            continue
        st = seg.get("stage")
        mins = seg.get("minutes")
        if st in ("deep", "light", "rem", "awake") and type(mins) is int and mins > 0:
            totals[st] = totals.get(st, 0) + mins
    return totals


def _is_duplicate_overlap(a: timedelta, b: timedelta, start: timedelta, end: timedelta) -> bool:
    overlap = min(end, b) - max(start, a)
    if overlap <= _ZERO:
        return False
    return 2 * overlap > max(end - start, b - a) or 5 * overlap >= 4 * min(end - start, b - a)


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
        "dedup_method": "none",
        "classification_status": "none",
        "stage_session_count": 0,
        "stage_coverage_ratio": None,
        "stage_minutes": {},
        "sessions": [],
    }


def _resolve_all_sessions(
    sessions: list[dict[str, Any]], *, include_stages: bool = False
) -> list[dict[str, Any]]:
    """Globally resolve duplicates and partial overlaps across all sessions (order-independent)."""
    parsed: list[dict[str, Any]] = []
    unparseable: list[dict[str, Any]] = []

    for idx, row in enumerate(sessions):
        bed, span = _bedtime_and_span(row.get("start_at"), row.get("end_at"), row.get("duration_minutes"))
        wake = _time_key(row.get("end_at"))
        sleep_type = classify_sleep_session(row)
        raw_stages = _stored_stages(row.get("stages"))
        detail = _stage_detail(raw_stages, span) if span else 0
        asleep_val = row.get("time_asleep_minutes")
        asleep = max(0, int(asleep_val)) if isinstance(asleep_val, (int, float)) and not isinstance(asleep_val, bool) else 0
        awake_val = row.get("time_awake_minutes")
        awake = max(0, int(awake_val)) if isinstance(awake_val, (int, float)) and not isinstance(awake_val, bool) else 0
        dur_val = row.get("duration_minutes")
        duration = max(0, int(dur_val)) if isinstance(dur_val, (int, float)) and not isinstance(dur_val, bool) else asleep + awake

        entry: dict[str, Any] = {
            "row": row,
            "idx": idx,
            "sleep_type": sleep_type,
            "bed": bed,
            "wake": wake,
            "span": span,
            "raw_stages": raw_stages,
            "has_stages": bool(detail),
            "detail": detail,
            "asleep": asleep,
            "awake": awake,
            "duration": duration,
            "has_score": row.get("sleep_score") is not None,
            "sleep_id": str(row.get("sleep_id") or ""),
            "asleep_intervals": (
                _verifiable_asleep_intervals(bed[1], span, raw_stages)
                if bed is not None and detail
                else None
            ),
            "excluded_as_duplicate": False,
            "overlap_adjusted": False,
            "contributed_asleep_minutes": asleep,
            "contributed_duration_minutes": duration,
            "contributed_awake_minutes": awake,
            "dedup_method": "none",
            "overlap_uncertain": False,
        }
        if bed is not None and wake is not None and bed[0] == wake[0] and bed[1] < wake[1]:
            parsed.append(entry)
        else:
            unparseable.append(entry)

    # Group connected overlapping intervals using exact offset-adjusted UTC instants.
    groups: list[list[dict[str, Any]]] = []
    until_key: tuple[bool, timedelta] | None = None
    for item in sorted(parsed, key=lambda e: (e["bed"], e["wake"], e["sleep_id"], e["idx"])):
        if until_key is None or item["bed"][0] != until_key[0] or item["bed"][1] >= until_key[1]:
            groups.append([item])
            until_key = item["wake"]
        else:
            groups[-1].append(item)
            if item["wake"][1] > until_key[1]:
                until_key = item["wake"]

    def _priority(e: dict[str, Any]) -> tuple[int, int, int, bool, str, tuple[bool, timedelta], tuple[bool, timedelta]]:
        return (
            e["detail"],
            e["asleep"],
            _CLASS_RANK[e["sleep_type"]],
            e["has_score"],
            e["sleep_id"],
            e["bed"],
            e["wake"],
        )

    for group in groups:
        if len(group) == 1:
            continue
        ordered = sorted(group, key=_priority, reverse=True)
        kept: list[dict[str, Any]] = []
        for cand in ordered:
            c_start, c_end = cand["bed"][1], cand["wake"][1]
            # 1) Check duplicate / >=80% containment against higher-priority kept sessions.
            is_dup = any(
                _is_duplicate_overlap(k["bed"][1], k["wake"][1], c_start, c_end)
                for k in kept
            )
            if is_dup:
                cand["excluded_as_duplicate"] = True
                cand["contributed_asleep_minutes"] = 0
                cand["contributed_duration_minutes"] = 0
                cand["contributed_awake_minutes"] = 0
                cand["dedup_method"] = "duplicate_removed"
                continue

            # 2) Check partial overlap against already-kept sessions in this cluster.
            overlapping = [
                k for k in kept
                if min(c_end, k["wake"][1]) > max(c_start, k["bed"][1])
            ]
            if not overlapping:
                kept.append(cand)
                continue

            cand["overlap_adjusted"] = True
            cand_span_intervals = [(c_start, c_end)]
            kept_spans = [(k["bed"][1], k["wake"][1]) for k in overlapping]
            non_overlap_spans = _subtract_intervals(cand_span_intervals, kept_spans)
            non_overlap_span_min = _total_minutes(non_overlap_spans)

            # Use verifiable asleep-interval union ONLY when cand AND every overlapping kept session have valid contiguous stages.
            if cand["asleep_intervals"] is not None and all(k["asleep_intervals"] is not None for k in overlapping):
                covered_asleep = [
                    iv for k in overlapping for iv in (k["asleep_intervals"] or [])
                ]
                new_asleep_ivs = _subtract_intervals(cand["asleep_intervals"], covered_asleep)
                new_asleep_min = _total_minutes(new_asleep_ivs)
                cand["contributed_asleep_minutes"] = new_asleep_min
                cand["contributed_duration_minutes"] = non_overlap_span_min
                cand["contributed_awake_minutes"] = max(0, non_overlap_span_min - new_asleep_min)
                cand["dedup_method"] = "stage_interval_union"
                cand["overlap_uncertain"] = False
            else:
                # Conservative rule: never double-count the overlapping wall-clock interval
                # and explicitly flag uncertainty because exact awake/asleep split is unknown.
                adj_asleep = min(cand["asleep"], non_overlap_span_min)
                cand["contributed_asleep_minutes"] = adj_asleep
                cand["contributed_duration_minutes"] = non_overlap_span_min
                cand["contributed_awake_minutes"] = max(0, non_overlap_span_min - adj_asleep)
                cand["dedup_method"] = "conservative_non_overlapping_span"
                cand["overlap_uncertain"] = True
            kept.append(cand)

    resolved: list[dict[str, Any]] = []
    for item in (*parsed, *unparseable):
        row = item["row"]
        end_at = row.get("end_at") or ""
        wake_date = str(end_at)[:10] if len(str(end_at)) >= 10 else ""
        timeline_item: dict[str, Any] = {
            "sleep_id": row.get("sleep_id"),
            "start_at": row.get("start_at"),
            "end_at": row.get("end_at"),
            "wake_date": wake_date,
            "duration_minutes": item["duration"],
            "time_asleep_minutes": item["asleep"],
            "time_awake_minutes": item["awake"],
            "sleep_score": row.get("sleep_score"),
            "is_nap": None if row.get("is_nap") is None else bool(row.get("is_nap")),
            "sleep_type": item["sleep_type"],
            "has_stages": item["has_stages"],
            "contributed_asleep_minutes": item["contributed_asleep_minutes"],
            "contributed_duration_minutes": item["contributed_duration_minutes"],
            "contributed_awake_minutes": item["contributed_awake_minutes"],
            "excluded_asleep_minutes": max(0, item["asleep"] - item["contributed_asleep_minutes"]),
            "excluded_as_duplicate": item["excluded_as_duplicate"],
            "overlap_adjusted": item["overlap_adjusted"],
            "dedup_method": item["dedup_method"],
            "overlap_uncertain": item["overlap_uncertain"],
            "_stage_totals": _round_stage_minutes(row.get("stages")) if item["has_stages"] else {},
        }
        if include_stages and row.get("stages"):
            timeline_item["stages"] = row["stages"]
        resolved.append(timeline_item)
    resolved.sort(key=lambda s: (str(s.get("start_at") or ""), str(s.get("sleep_id") or "")))
    return resolved


def aggregate_sleep_days(
    sessions: list[dict[str, Any]],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_stages: bool = False,
) -> list[dict[str, Any]]:
    """Aggregate all sleep records into unified per-wake-date totals with full dedup provenance."""
    if not sessions:
        return []
    resolved = _resolve_all_sessions(sessions, include_stages=include_stages)
    by_day: dict[str, list[dict[str, Any]]] = {}
    for item in resolved:
        day = item["wake_date"]
        if not day:
            continue
        if start_date is not None and day < start_date:
            continue
        if end_date is not None and day > end_date:
            continue
        by_day.setdefault(day, []).append(item)

    # Also build raw main-only rows per day so main_sleep_minutes matches select_main_sleep 100%.
    raw_main_by_day: dict[str, list[dict[str, Any]]] = {}
    for row in sessions:
        if classify_sleep_session(row) != "main":
            continue
        end_at = str(row.get("end_at") or "")
        day = end_at[:10] if len(end_at) >= 10 else ""
        if not day:
            continue
        if start_date is not None and day < start_date:
            continue
        if end_date is not None and day > end_date:
            continue
        raw_main_by_day.setdefault(day, []).append(row)

    days_out: list[dict[str, Any]] = []
    for day in sorted(by_day):
        items = by_day[day]
        kept = [it for it in items if not it["excluded_as_duplicate"]]
        raw_mains = raw_main_by_day.get(day, [])
        selected_mains = select_main_sleep(raw_mains) if raw_mains else []
        main_overlap_excluded = len(raw_mains) - len(selected_mains)

        nap_kept = [it for it in kept if it["sleep_type"] == "nap"]
        unk_kept = [it for it in kept if it["sleep_type"] == "unknown"]

        stage_minutes: dict[str, int] = {}
        stage_session_count = 0
        for it in kept:
            totals = it.get("_stage_totals") or {}
            if not totals:
                continue
            stage_session_count += 1
            for st_name, st_mins in totals.items():
                stage_minutes[st_name] = stage_minutes.get(st_name, 0) + st_mins
        public_items = [{k: v for k, v in it.items() if k != "_stage_totals"} for it in items]

        overlap_excluded = sum(1 for it in items if it["excluded_as_duplicate"])
        overlap_adjusted_count = sum(1 for it in kept if it["overlap_adjusted"])
        overlap_uncertain = any(it["overlap_uncertain"] for it in kept)
        methods = {it["dedup_method"] for it in items if it["dedup_method"] != "none"}
        if "conservative_non_overlapping_span" in methods:
            dedup_method = "conservative_non_overlapping_span"
        elif "stage_interval_union" in methods:
            dedup_method = "stage_interval_union"
        elif "duplicate_removed" in methods:
            dedup_method = "duplicate_removed"
        else:
            dedup_method = "none"

        has_unk = any(it["sleep_type"] == "unknown" for it in kept)
        has_known = any(it["sleep_type"] in ("main", "nap") for it in kept)
        if has_unk and not has_known:
            cls_status = "unknown_only"
        elif has_unk:
            cls_status = "contains_unknown"
        else:
            cls_status = "explicit_or_verified"

        main_scores = [s["sleep_score"] for s in selected_mains if s.get("sleep_score") is not None]
        main_minutes = (
            round(statistics.fmean(s["time_asleep_minutes"] for s in selected_mains))
            if selected_mains
            else None
        )
        total_asleep = sum(it["contributed_asleep_minutes"] for it in kept)
        total_dur = sum(it["contributed_duration_minutes"] for it in kept)
        total_awake = sum(it["contributed_awake_minutes"] for it in kept)

        days_out.append(
            {
                "date": day,
                "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
                "has_sleep": bool(kept),
                "total_sleep_minutes": total_asleep,
                "total_duration_minutes": total_dur,
                "total_awake_minutes": total_awake,
                "main_sleep_minutes": main_minutes,
                "main_sleep_present": bool(selected_mains),
                "main_sleep_count": len(selected_mains),
                "main_sleep_score": main_scores[-1] if main_scores else None,
                "main_overlap_excluded": main_overlap_excluded,
                "nap_sleep_minutes": sum(it["contributed_asleep_minutes"] for it in nap_kept),
                "nap_count": len(nap_kept),
                "unknown_sleep_minutes": sum(it["contributed_asleep_minutes"] for it in unk_kept),
                "unknown_count": len(unk_kept),
                "session_count": len(items),
                "kept_session_count": len(kept),
                "overlap_excluded": overlap_excluded,
                "overlap_adjusted_count": overlap_adjusted_count,
                "overlap_uncertain": overlap_uncertain,
                "dedup_method": dedup_method,
                "classification_status": cls_status,
                "stage_session_count": stage_session_count,
                "stage_coverage_ratio": round(stage_session_count / len(kept), 3) if kept else None,
                "stage_minutes": stage_minutes,
                "sessions": public_items,
            }
        )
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
    days = aggregate_sleep_days(all_sessions, start_date=start_date, end_date=end_date)

    # Filter main sessions to [start_date, end_date] for legacy main-sleep stats.
    in_range_main = [
        s for s in all_sessions
        if classify_sleep_session(s) == "main"
        and (start_date is None or str(s.get("end_at") or "")[:10] >= start_date)
        and (end_date is None or str(s.get("end_at") or "")[:10] <= end_date)
    ]
    main_part = (
        main_summary_builder(in_range_main, include_daily=include_daily)
        if main_summary_builder is not None
        else {"nights": 0, **({"daily": []} if include_daily else {})}
    )

    total_days = len(days)
    total_vals = [d["total_sleep_minutes"] for d in days]
    nap_days = [d for d in days if d["nap_count"] > 0]
    unk_days = [d for d in days if d["unknown_count"] > 0]
    kept_sessions = sum(d["kept_session_count"] for d in days)
    stage_sessions = sum(d["stage_session_count"] for d in days)
    total_stage_minutes: dict[str, int] = {}
    for d in days:
        for st_name, st_mins in d["stage_minutes"].items():
            total_stage_minutes[st_name] = total_stage_minutes.get(st_name, 0) + st_mins
    total_staged = sum(total_stage_minutes.values())

    result: dict[str, Any] = {
        "avg_asleep_minutes": None,
        "avg_duration_minutes": None,
        "avg_score": None,
        "avg_bedtime": None,
        "avg_wake_time": None,
        "bedtime_variability_minutes": None,
        "stage_nights": 0,
        "overlap_excluded": 0,
        "stage_share_pct": {},
        "short_nights_under_6h": 0,
        **main_part,
        "aggregation": main_part.get("aggregation", REPORT_CHARTS["sleep_minutes"]),
        "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
        "sleep_scope_note": SLEEP_SCOPE_NOTE,
        "total_sleep_days": total_days,
        "avg_total_sleep_minutes": round(statistics.fmean(total_vals)) if total_vals else None,
        "total_sleep_minutes_sum": sum(total_vals) if total_vals else None,
        "nap_days": len(nap_days),
        "nap_count": sum(d["nap_count"] for d in days),
        "avg_nap_sleep_minutes": (
            round(statistics.fmean(d["nap_sleep_minutes"] for d in nap_days))
            if nap_days
            else None
        ),
        "total_nap_sleep_minutes": (
            sum(d["nap_sleep_minutes"] for d in days) if total_days else None
        ),
        "unknown_days": len(unk_days),
        "unknown_count": sum(d["unknown_count"] for d in days),
        "total_unknown_sleep_minutes": (
            sum(d["unknown_sleep_minutes"] for d in days) if total_days else None
        ),
        "total_session_count": sum(d["session_count"] for d in days),
        "kept_session_count": kept_sessions,
        "total_overlap_excluded": sum(d["overlap_excluded"] for d in days),
        "overlap_uncertain_days": sum(1 for d in days if d["overlap_uncertain"]),
        "total_stage_days": sum(1 for d in days if d["stage_session_count"] > 0),
        "stage_session_count": stage_sessions,
        "stage_coverage_ratio": round(stage_sessions / kept_sessions, 3) if kept_sessions else None,
        "total_stage_share_pct": (
            {k: round(v / total_staged * 100, 1) for k, v in total_stage_minutes.items()}
            if total_staged
            else {}
        ),
    }
    if include_daily:
        result["daily_total"] = [{"date": d["date"], "value": d["total_sleep_minutes"]} for d in days]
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
                    "dedup_method",
                    "classification_status",
                    "stage_session_count",
                    "stage_coverage_ratio",
                )
            }
            | ({"sessions": d["sessions"]} if include_timeline else {})
            for d in days
        ]
    return result
