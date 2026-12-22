"""Unified daily sleep classification, overlap deduplication, and all-day aggregation.

Single source of truth reused by AnalyticsService, QueryService, REST, MCP, CLI,
Web, and diagnostics. Never guesses naps solely from short duration or missing stages.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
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
_MINUTE = timedelta(minutes=1)


def classify_sleep_session(session: dict[str, Any]) -> SleepType:
    """Derive explicit classification from stored tri-state is_nap (True/False/None)."""
    raw = session.get("is_nap")
    if raw is None:
        return "unknown"
    return "nap" if bool(raw) else "main"


_UNCERTAIN_NOTE = (
    "分期冲突时净睡按设备报告的睡眠并集统计，冲突分钟不归入任何分期；"
    "分期不完整时，剩余净睡最多计入未重叠跨度，这是估计值，不是保证成立的下界。"
)


def _resolve_overlap(ordered: list[dict[str, Any]]) -> None:
    """Assign each interval once, in source-priority order within the same reporting state."""
    # A missing/rounded stage sequence cannot locate the awake part of a clipped session.
    events: dict[timedelta, dict[int, str | None]] = defaultdict(dict)
    for rank, item in enumerate(ordered):
        start, end = item["bed"][1], item["wake"][1]
        totals = item["stage_totals"]
        exact = (
            totals.total() * _MINUTE == end - start
            and totals["awake"] == item["awake"]
            and totals.total() - totals["awake"] == item["asleep"]
        )
        item["has_stages"] = exact
        totals.clear()
        item["contributed_asleep_minutes"] = item["contributed_duration_minutes"] = 0
        if exact:
            cursor = start
            for name, minutes in item["raw_stages"]:
                events[cursor][rank] = name
                cursor += minutes * _MINUTE
        else:
            events[start][rank] = ""  # Unstaged, not a sleep or awake vote.
        events[end][rank] = None

    # Round successive boundaries from one origin, not each duration separately.
    active: dict[int, str] = {}
    origin = min(events)
    previous = 0
    for instant in sorted(events):
        boundary = (instant - origin + _MINUTE / 2) // _MINUTE
        minutes = boundary - previous
        if minutes and active:
            known = {i: name for i, name in active.items() if name}
            asleep = [i for i, name in known.items() if name != "awake"]
            # Net time is the union of reported sleep. Stage attribution requires agreement.
            owner = ordered[min(asleep or known or active)]
            owner["contributed_duration_minutes"] += minutes
            if asleep:
                owner["contributed_asleep_minutes"] += minutes
            if len(set(known.values())) > 1:
                owner["stage_conflict_minutes"] += minutes
                owner["overlap_uncertain"] = True
            elif known:
                owner["stage_totals"][next(iter(known.values()))] += minutes
        for rank, name in events[instant].items():
            if name is None:
                active.pop(rank)
            else:
                active[rank] = name
        previous = boundary

    for item in ordered:
        duration = item["contributed_duration_minutes"]
        if not duration:
            item["excluded_as_duplicate"] = True
            item["dedup_method"] = "duplicate_removed"
        elif duration != item["duration"] or duration < item["span"] or item["stage_conflict_minutes"]:
            item["overlap_adjusted"] = True
            if item["has_stages"]:
                item["dedup_method"] = "stage_interval_union"
            else:
                item["dedup_method"] = "conservative_non_overlapping_span"
                item["overlap_uncertain"] = True
        if not item["has_stages"]:
            # A cap, not a lower bound: some of the recorded sleep may be in the overlap.
            item["contributed_asleep_minutes"] = min(item["asleep"], duration)
        item["contributed_awake_minutes"] = duration - item["contributed_asleep_minutes"]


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
        "stage_conflict_minutes": 0,
        "overlap_note": None,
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

        totals: Counter[str] = Counter()
        if detail:
            for name, minutes in raw_stages:
                totals[name] += minutes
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
            "stage_totals": totals,
            "stage_conflict_minutes": 0,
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
        if len(group) > 1:
            _resolve_overlap(sorted(group, key=_priority, reverse=True))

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
            "stage_conflict_minutes": item["stage_conflict_minutes"],
            "_stage_totals": item["stage_totals"],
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
                "stage_coverage_ratio": round(sum(stage_minutes.values()) / total_dur, 3) if total_dur else None,
                "stage_conflict_minutes": conflicts,
                "overlap_note": _UNCERTAIN_NOTE if overlap_uncertain else None,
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

    # A record fully covered by a better one on a different wake date is not a zero-minute day.
    observed = [d for d in days if d["has_sleep"]]
    total_days = len(observed)
    total_vals = [d["total_sleep_minutes"] for d in observed]
    total_duration = sum(d["total_duration_minutes"] for d in observed)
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
        "stage_coverage_ratio": round(total_staged / total_duration, 3) if total_duration else None,
        "stage_conflict_minutes": sum(d["stage_conflict_minutes"] for d in days),
        "overlap_note": _UNCERTAIN_NOTE if any(d["overlap_uncertain"] for d in days) else None,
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
                    "stage_conflict_minutes",
                    "stage_minutes",
                    "overlap_note",
                )
            }
            | ({"sessions": d["sessions"]} if include_timeline else {})
            for d in days
        ]
    return result
