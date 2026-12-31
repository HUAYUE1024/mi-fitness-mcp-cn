"""Real-data annual health extraction built strictly on AnalyticsService & SQLite.

Performance & correctness guarantees:
- Single-pass covering-index SQLite aggregations for heart rate, SpO2, stress, and abnormal events.
- Never fabricates fields or substitutes missing days with zeros.
- Cross-midnight sleep uses the repository's wake-date attribution (device local wake day)
  and circadian night-anchor ordering (18:00..06:59) so 02:15 is recognized as later than 23:40.
- Resting heart rate uses measured resting samples only (equal-day weighted).
- Handles partial years, leap years, future years, single-day, and empty databases cleanly.
"""

from __future__ import annotations

import calendar
import math
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp.cache import local_today_str
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.services.analytics import _circular_mean_minutes, _clock
from mi_fitness_mcp.services.query_service import _combine, metric_evidence
from mi_fitness_mcp.services.sleep_metrics import SLEEP_WAKE_DATE_BASIS
from mi_fitness_mcp.storage.queries import _after_day_prefix, timestamp_key
from mi_fitness_mcp.storage.schema import TABLES

from .models import DataRichness, sport_label_zh

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

_MIN_YEAR = 1970
_MAX_YEAR = 2100
MAX_STEP_GOAL = 1_000_000

_SEASONS = (
    ("spring", "春", "春风拂径", (3, 4, 5)),
    ("summer", "夏", "盛夏微澜", (6, 7, 8)),
    ("autumn", "秋", "秋山朗阔", (9, 10, 11)),
    ("winter", "冬", "冬夜静候", (12, 1, 2)),
)

_WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_BEDTIME_BUCKETS = (
    ("before_22", "22:00 前", 18 * 60, 22 * 60),
    ("22_23", "22:00–23:00", 22 * 60, 23 * 60),
    ("23_00", "23:00–00:00", 23 * 60, 24 * 60),
    ("00_01", "00:00–01:00", 24 * 60, 25 * 60),
    ("01_02", "01:00–02:00", 25 * 60, 26 * 60),
    ("after_02", "02:00 后", 26 * 60, 31 * 60),
)

_TIME_OF_DAY_ZH = {
    "morning": "清晨",
    "afternoon": "午后",
    "evening": "傍晚",
    "night": "夜色里",
}


def validate_year(year: int | None) -> int | None:
    if year is None:
        return None
    if isinstance(year, bool) or not isinstance(year, int) or not (_MIN_YEAR <= year <= _MAX_YEAR):
        raise ValueError(f"year must be an integer between {_MIN_YEAR} and {_MAX_YEAR}")
    return year


def validate_step_goal(step_goal: int) -> int:
    if isinstance(step_goal, bool) or not isinstance(step_goal, int) or not (1 <= step_goal <= MAX_STEP_GOAL):
        raise ValueError(f"step_goal must be an integer between 1 and {MAX_STEP_GOAL}")
    return step_goal


def resolve_target_year(
    service: AnalyticsService, year: int | None, *, force_refresh: bool = False
) -> tuple[int, str]:
    """Resolve the reporting year.

    - Explicit year is always respected verbatim (never silently substituted).
    - Omitted year defaults to current local year; if current year has no local records at all
      while an earlier year does, falls back to the latest year with data <= today.
    """
    explicit = validate_year(year)
    today_date = date.fromisoformat(local_today_str())
    current_year = today_date.year
    if explicit is not None:
        return explicit, "explicit"

    latest_years: list[int] = []
    has_current_year = False
    latest_fn = getattr(getattr(service, "db", None), "latest_dates", None)
    if callable(latest_fn):
        # O(log N) per-table index seek avoids full multi-year coverage scans.
        # Exclude abnormal_heart_beat because it alone does not populate companion_days.
        latest_map = latest_fn(
            service.user_id,
            start_date=f"{_MIN_YEAR}-01-01",
            end_date=today_date.isoformat(),
        )
        for dtype, raw in latest_map.items():
            if dtype == "abnormal_heart_beat":
                continue
            if isinstance(raw, str) and len(raw) >= 4 and raw[:4].isdigit():
                y = int(raw[:4])
                if _MIN_YEAR <= y <= current_year:
                    if y == current_year:
                        has_current_year = True
                    latest_years.append(y)
    else:
        coverage = service.get_data_coverage(
            start_date=f"{_MIN_YEAR}-01-01",
            end_date=today_date.isoformat(),
            force_refresh=force_refresh,
        )
        for item in coverage:
            for bound_key in ("first_date", "last_date"):
                raw = item.get(bound_key)
                if isinstance(raw, str) and len(raw) >= 4 and raw[:4].isdigit():
                    y = int(raw[:4])
                    if _MIN_YEAR <= y <= current_year:
                        if y == current_year:
                            has_current_year = True
                        latest_years.append(y)
    if has_current_year:
        return current_year, "current_year"
    if latest_years:
        return max(latest_years), "latest_available"
    return current_year, "current_year"


def _safe_clock(iso: str | None) -> tuple[int, str] | None:
    """Parse device wall-clock minutes-of-day and HH:MM string from ISO timestamp."""
    if not isinstance(iso, str) or not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    mins = dt.hour * 60 + dt.minute
    return mins, f"{dt.hour:02d}:{dt.minute:02d}"


def _night_anchor_minutes(mins_of_day: int) -> int | None:
    """Map nocturnal bedtimes (18:00..06:59) onto a continuous evening-to-dawn scale [1080, 1859]."""
    if mins_of_day >= 18 * 60:
        return mins_of_day
    if mins_of_day < 7 * 60:
        return mins_of_day + 24 * 60
    return None


def _time_of_day_slot(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def _month_skeleton(year: int) -> list[dict[str, Any]]:
    return [{"month": m, "label": f"{m}月", "key": f"{year}-{m:02d}"} for m in range(1, 13)]


def _valid_iso_day(value: Any, start_date: str, end_date: str) -> str | None:
    if not isinstance(value, str) or len(value) != 10 or not (start_date <= value <= end_date):
        return None
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        return None
    return None


def _extract_activity(
    service: AnalyticsService,
    year: int,
    start_date: str,
    end_date: str,
    step_goal: int,
    *,
    is_future: bool,
    force_refresh: bool,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    raw_rows = [] if is_future else service.get_daily_summaries(start_date, end_date, force_refresh=force_refresh)
    rows = [r for r in raw_rows if _valid_iso_day(r.get("date"), start_date, end_date) is not None]
    step_rows = [r for r in rows if r.get("steps") is not None]
    activity_days = {r["date"] for r in rows}
    step_by_day = {r["date"]: int(r["steps"]) for r in step_rows}

    total_steps = sum(step_by_day.values()) if step_rows else None
    avg_steps = round(statistics.fmean(step_by_day.values())) if step_rows else None
    dist_values = [float(r["distance_m"]) for r in rows if r.get("distance_m") is not None]
    total_distance_km = round(sum(dist_values) / 1000.0, 2) if dist_values else None
    kcal_values = [float(r["active_kcal"]) for r in rows if r.get("active_kcal") is not None]
    total_active_kcal = round(sum(kcal_values)) if kcal_values else None

    peak_day = None
    quietest_day = None
    if step_rows:
        best_row = max(step_rows, key=lambda r: (int(r["steps"]), r["date"]))
        peak_day = {
            "date": best_row["date"],
            "steps": int(best_row["steps"]),
            "distance_km": round(float(best_row.get("distance_m") or 0.0) / 1000.0, 2)
            if best_row.get("distance_m") is not None
            else None,
        }
        low_row = min(step_rows, key=lambda r: (int(r["steps"]), r["date"]))
        quietest_day = {"date": low_row["date"], "steps": int(low_row["steps"])}

    # Goal streaks strictly within the target year.
    goal_days = 0
    ten_k_days = 0
    longest_streak = 0
    longest_range: dict[str, str] | None = None
    run = 0
    run_start: str | None = None
    prev_day: date | None = None
    by_month: dict[int, list[int]] = defaultdict(list)
    by_weekday: dict[int, list[int]] = defaultdict(list)
    weekday_vals: list[int] = []
    weekend_vals: list[int] = []

    for day_str in sorted(step_by_day):
        val = step_by_day[day_str]
        cur_d = date.fromisoformat(day_str)
        wd = cur_d.weekday()
        by_month[cur_d.month].append(val)
        by_weekday[wd].append(val)
        if wd >= 5:
            weekend_vals.append(val)
        else:
            weekday_vals.append(val)

        if val >= 10_000:
            ten_k_days += 1
        if val >= step_goal:
            goal_days += 1
            if prev_day is not None and cur_d == prev_day + timedelta(days=1):
                run += 1
            else:
                run = 1
                run_start = day_str
            prev_day = cur_d
            if run > longest_streak:
                longest_streak = run
                longest_range = {"start_date": run_start or day_str, "end_date": day_str}
        else:
            run = 0
            run_start = None
            prev_day = None

    monthly = []
    for m_info in _month_skeleton(year):
        m_vals = by_month.get(m_info["month"], [])
        monthly.append(
            {
                **m_info,
                "observed_days": len(m_vals),
                "total_steps": sum(m_vals) if m_vals else None,
                "avg_steps": round(statistics.fmean(m_vals)) if m_vals else None,
            }
        )

    peak_month = None
    observed_months = [m for m in monthly if m["total_steps"] is not None]
    if observed_months:
        pm = max(observed_months, key=lambda m: (m["total_steps"] or 0, m["avg_steps"] or 0))
        peak_month = {
            "month": pm["month"],
            "label": pm["label"],
            "total_steps": pm["total_steps"],
            "avg_steps": pm["avg_steps"],
            "observed_days": pm["observed_days"],
        }

    weekday_profile = [
        {
            "weekday": wd,
            "label": _WEEKDAY_LABELS[wd],
            "observed_days": len(by_weekday.get(wd, [])),
            "avg_steps": round(statistics.fmean(by_weekday[wd])) if by_weekday.get(wd) else None,
        }
        for wd in range(7)
    ]
    observed_wds = [w for w in weekday_profile if w["avg_steps"] is not None]
    most_active_weekday = (
        max(observed_wds, key=lambda w: (w["avg_steps"], -w["weekday"])) if len(observed_wds) >= 3 else None
    )

    seasons = []
    for sid, label, poetic, months in _SEASONS:
        s_vals = [v for m in months for v in by_month.get(m, [])]
        seasons.append(
            {
                "id": sid,
                "label": label,
                "poetic": poetic,
                "observed_days": len(s_vals),
                "total_steps": sum(s_vals) if s_vals else None,
                "avg_steps": round(statistics.fmean(s_vals)) if s_vals else None,
            }
        )

    # Full-year calendar heatmap (level 0..4, None = unrecorded / future).
    year_start = date(year, 1, 1)
    total_year_days = 366 if calendar.isleap(year) else 365
    heatmap: list[dict[str, Any]] = []
    max_step_ref = max(step_goal * 1.6, peak_day["steps"] if peak_day else step_goal)
    for offset in range(total_year_days):
        cur = year_start + timedelta(days=offset)
        cur_iso = cur.isoformat()
        val = step_by_day.get(cur_iso)
        if val is None:
            level = None
        elif val == 0:
            level = 0
        elif val < step_goal * 0.5:
            level = 1
        elif val < step_goal:
            level = 2
        elif val < max(step_goal * 1.4, max_step_ref * 0.7):
            level = 3
        else:
            level = 4
        heatmap.append({"date": cur_iso, "weekday": cur.weekday(), "steps": val, "level": level})

    through = max(step_by_day) if step_by_day else None
    ev = metric_evidence(start_date, end_date, "steps", len(step_by_day), through)
    data = {
        "has_data": bool(step_rows),
        "recorded_days": len(step_rows),
        "activity_days": len(activity_days),
        "step_goal": step_goal,
        "total_steps": total_steps,
        "avg_daily_steps": avg_steps,
        "total_distance_km": total_distance_km,
        "total_active_kcal": total_active_kcal,
        "goal_days": goal_days,
        "goal_ratio": round(goal_days / len(step_rows), 3) if step_rows else None,
        "ten_k_days": ten_k_days,
        "longest_streak_days": longest_streak,
        "longest_streak_range": longest_range,
        "peak_day": peak_day,
        "quietest_day": quietest_day,
        "peak_month": peak_month,
        "weekday_avg_steps": round(statistics.fmean(weekday_vals)) if weekday_vals else None,
        "weekend_avg_steps": round(statistics.fmean(weekend_vals)) if weekend_vals else None,
        "weekday_profile": weekday_profile,
        "most_active_weekday": most_active_weekday,
        "seasons": seasons,
        "monthly": monthly,
        "heatmap": heatmap,
    }
    return data, set(step_by_day), ev


def _extract_sleep(
    service: AnalyticsService,
    year: int,
    start_date: str,
    end_date: str,
    *,
    is_future: bool,
    force_refresh: bool,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    summary = {} if is_future else service.get_sleep_summary(
        start_date,
        end_date,
        include_daily=True,
        include_timeline=True,
        force_refresh=force_refresh,
    )
    days = summary.get("daily_breakdown") or []

    sleep_days_set = {d["date"] for d in days if d["has_sleep"]}
    total_sleep_minutes = summary.get("total_sleep_minutes_sum")
    total_sleep_hours = round(total_sleep_minutes / 60.0, 1) if total_sleep_minutes is not None else None

    # A wake date counts once, even if the device split its main sleep into several records.
    main_minutes: dict[str, int] = {}
    representatives: list[dict[str, Any]] = []
    weekday_sleep: list[int] = []
    weekend_sleep: list[int] = []
    good_sleep_streak = 0
    cur_good_run = 0
    prev_good_date: date | None = None

    for day_bucket in days:
        if not day_bucket["has_sleep"]:
            continue
        day = day_bucket["date"]
        d_obj = date.fromisoformat(day)
        bucket = weekend_sleep if d_obj.weekday() >= 5 else weekday_sleep
        bucket.append(day_bucket["total_sleep_minutes"])

        main = day_bucket["main_sleep_total_minutes"]
        if main is None:
            continue
        main_minutes[day] = main
        if main >= 420:
            consecutive = prev_good_date is not None and d_obj == prev_good_date + timedelta(days=1)
            cur_good_run = cur_good_run + 1 if consecutive else 1
            prev_good_date = d_obj
            good_sleep_streak = max(good_sleep_streak, cur_good_run)

        mains = (
            s for s in day_bucket["sessions"]
            if s["sleep_type"] == "main" and not s["excluded_as_duplicate"] and not s["excluded_as_invalid"]
        )
        representatives.append(min(mains, key=lambda s: (-s["contributed_asleep_minutes"], s["start_at"])))

    bed_mins: list[int] = []
    wake_mins: list[int] = []
    after_midnight_nights = 0
    night_anchored_candidates: list[tuple[int, str, dict[str, Any], str]] = []
    early_wake_candidates: list[tuple[int, str, dict[str, Any], str]] = []
    bucket_counts: Counter[str] = Counter()
    day_scores: dict[str, int] = {}

    for sess in representatives:
        wake_date = sess["wake_date"]
        sc = sess["sleep_score"]
        if isinstance(sc, (int, float)) and not isinstance(sc, bool) and 0 < sc <= 100:
            day_scores[wake_date] = int(sc)
        b_parsed = _safe_clock(sess.get("start_at"))
        w_parsed = _safe_clock(sess.get("end_at"))
        if b_parsed is not None:
            b_min, b_clock = b_parsed
            bed_mins.append(b_min)
            anchored = _night_anchor_minutes(b_min)
            if anchored is not None:
                if b_min < 7 * 60:
                    after_midnight_nights += 1
                night_anchored_candidates.append((anchored, wake_date, sess, b_clock))
                for bid, _, low, high in _BEDTIME_BUCKETS:
                    if low <= anchored < high:
                        bucket_counts[bid] += 1
                        break
        if w_parsed is not None:
            w_min, w_clock = w_parsed
            wake_mins.append(w_min)
            if 4 * 60 <= w_min < 12 * 60:
                early_wake_candidates.append((w_min, wake_date, sess, w_clock))

    avg_bed = _circular_mean_minutes(bed_mins) if bed_mins else None
    avg_wake = _circular_mean_minutes(wake_mins) if wake_mins else None
    bed_var = None
    if avg_bed is not None and bed_mins:
        offsets = [((m - avg_bed + 720.0) % 1440.0) - 720.0 for m in bed_mins]
        bed_var = round(statistics.pstdev(offsets))

    latest_bedtime_night = None
    if night_anchored_candidates:
        _, wake_d, sess, b_clock = max(night_anchored_candidates, key=lambda item: (item[0], item[1]))
        start_iso = str(sess.get("start_at") or "")
        latest_bedtime_night = {
            "wake_date": wake_d,
            "bed_date": start_iso[:10] if len(start_iso) >= 10 else wake_d,
            "bed_clock": b_clock,
            "start_at": start_iso,
            "asleep_minutes": main_minutes[wake_d],
        }

    earliest_wake_day = None
    if early_wake_candidates:
        _, wake_d, sess, w_clock = min(early_wake_candidates, key=lambda item: (item[0], item[1]))
        earliest_wake_day = {
            "wake_date": wake_d,
            "wake_clock": w_clock,
            "end_at": str(sess.get("end_at") or ""),
            "asleep_minutes": main_minutes[wake_d],
        }

    longest_sleep_night = None
    if main_minutes:
        longest = max(main_minutes, key=lambda d: (main_minutes[d], d))
        longest_sleep_night = {
            "wake_date": longest,
            "asleep_minutes": main_minutes[longest],
            "main_sleep_minutes": main_minutes[longest],
            "sleep_score": day_scores.get(longest),
        }

    best_sleep_night = None
    if day_scores:
        best = max(day_scores, key=lambda d: (day_scores[d], main_minutes[d], d))
        best_sleep_night = {
            "wake_date": best,
            "sleep_score": day_scores[best],
            "asleep_minutes": main_minutes[best],
        }

    by_month_total: dict[int, list[int]] = defaultdict(list)
    by_month_main: dict[int, list[int]] = defaultdict(list)
    for d in days:
        if not d["has_sleep"]:
            continue
        m = int(d["date"][5:7])
        if d["total_sleep_minutes"] is not None:
            by_month_total[m].append(int(d["total_sleep_minutes"]))
        if d["date"] in main_minutes:
            by_month_main[m].append(main_minutes[d["date"]])

    monthly = []
    for m_info in _month_skeleton(year):
        t_vals = by_month_total.get(m_info["month"], [])
        m_vals = by_month_main.get(m_info["month"], [])
        monthly.append(
            {
                **m_info,
                "observed_days": len(t_vals),
                "total_sleep_minutes": sum(t_vals) if t_vals else None,
                "avg_sleep_minutes": round(statistics.fmean(t_vals)) if t_vals else None,
                "avg_main_sleep_minutes": round(statistics.fmean(m_vals)) if m_vals else None,
            }
        )

    total_bucketed = sum(bucket_counts.values())
    bedtime_distribution = [
        {
            "id": bid,
            "label": label,
            "nights": bucket_counts.get(bid, 0),
            "pct": round(bucket_counts.get(bid, 0) / total_bucketed * 100.0, 1) if total_bucketed else 0.0,
        }
        for bid, label, _, _ in _BEDTIME_BUCKETS
    ]

    wd_avg_slp = round(statistics.fmean(weekday_sleep)) if weekday_sleep else None
    we_avg_slp = round(statistics.fmean(weekend_sleep)) if weekend_sleep else None
    catchup = (we_avg_slp - wd_avg_slp) if (wd_avg_slp is not None and we_avg_slp is not None) else None

    through = max(sleep_days_set) if sleep_days_set else None
    ev = metric_evidence(start_date, end_date, "min", len(sleep_days_set), through)
    ev["wake_date_basis"] = SLEEP_WAKE_DATE_BASIS

    ev["main_sleep_basis"] = "按醒来日合计去重主睡眠，不含小睡；作息和评分取当日净睡贡献最多的主睡片段。"
    data = {
        "has_data": bool(sleep_days_set),
        "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
        "total_sleep_days": len(sleep_days_set),
        "main_sleep_nights": len(main_minutes),
        "total_sleep_minutes": total_sleep_minutes,
        "total_sleep_hours": total_sleep_hours,
        "avg_total_sleep_minutes": summary.get("avg_total_sleep_minutes"),
        "avg_main_sleep_minutes": round(statistics.fmean(main_minutes.values())) if main_minutes else None,
        "avg_sleep_score": round(statistics.fmean(day_scores.values()), 1) if day_scores else None,
        "avg_bedtime": _clock(avg_bed) if avg_bed is not None else None,
        "avg_wake_time": _clock(avg_wake) if avg_wake is not None else None,
        "bedtime_variability_minutes": bed_var,
        "weekday_avg_sleep_minutes": wd_avg_slp,
        "weekend_avg_sleep_minutes": we_avg_slp,
        "weekend_catchup_minutes": catchup,
        "longest_good_sleep_streak_days": good_sleep_streak,
        "after_midnight_nights": after_midnight_nights,
        "after_midnight_ratio": round(after_midnight_nights / total_bucketed, 3) if total_bucketed else None,
        "short_nights_under_6h": sum(m < 360 for m in main_minutes.values()),
        "nap_count": int(summary.get("nap_count") or 0),
        "nap_total_minutes": summary.get("total_nap_sleep_minutes") or 0,
        "unknown_count": int(summary.get("unknown_count") or 0),
        "stage_nights": int(summary.get("stage_nights") or 0),
        "total_stage_days": int(summary.get("total_stage_days") or 0),
        "stage_share_pct": dict(summary.get("total_stage_share_pct") or {}),
        "stage_coverage_ratio": summary.get("stage_coverage_ratio"),
        "latest_bedtime_night": latest_bedtime_night,
        "earliest_wake_day": earliest_wake_day,
        "longest_sleep_night": longest_sleep_night,
        "best_sleep_night": best_sleep_night,
        "overlap_uncertain_days": int(summary.get("overlap_uncertain_days") or 0),
        "mixed_timezone_detected_days": int(summary.get("mixed_timezone_days") or 0),
        "bedtime_distribution": bedtime_distribution,
        "monthly": monthly,
    }
    return data, sleep_days_set, ev


def _extract_workouts(
    service: AnalyticsService,
    year: int,
    start_date: str,
    end_date: str,
    *,
    is_future: bool,
    force_refresh: bool,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    raw_rows = [] if is_future else service.get_workouts(start_date, end_date, force_refresh=force_refresh)
    rows = [
        r for r in raw_rows
        if _valid_iso_day(str(r.get("start_at") or "")[:10], start_date, end_date) is not None
    ]
    workout_days = {str(r["start_at"])[:10] for r in rows}
    summary = service.summarize_workouts(start_date, end_date, rows, filtered=False, count_only=False)
    fields = summary["evidence"]
    ev = fields["count"]
    ev["fields"] = {
        key: {k: fields[key][k] for k in ("source", "unit", "field_coverage", "note") if k in fields[key]}
        for key in ("total_distance_km", "total_calories_kcal")
    }
    total_sessions = len(rows) if rows or ev["source"] == "synced_empty" else None
    total_minutes = summary["total_duration_minutes"]
    total_hours = round(total_minutes / 60.0, 1) if total_minutes is not None else None
    dist_rows = [r for r in rows if r["distance_m"] is not None]

    type_buckets: dict[str, dict[str, Any]] = {}
    tod_counter: Counter[str] = Counter()
    by_month_sessions: Counter[int] = Counter()
    by_month_minutes: Counter[int] = Counter()

    for r in rows:
        act = str(r.get("activity_type") or "workout")
        dur = int(r.get("duration_minutes") or 0)
        entry = type_buckets.setdefault(
            act,
            {
                "activity_type": act,
                "label": sport_label_zh(act),
                "sessions": 0,
                "minutes": 0,
                "distance_km": 0.0,
                "has_distance": False,
            },
        )
        entry["sessions"] += 1
        entry["minutes"] += dur
        if r["distance_m"] is not None:
            entry["distance_km"] += float(r["distance_m"]) / 1000.0
            entry["has_distance"] = True

        s_at = str(r.get("start_at") or "")
        if len(s_at) >= 7 and s_at[5:7].isdigit():
            m = int(s_at[5:7])
            by_month_sessions[m] += 1
            by_month_minutes[m] += dur
        parsed = _safe_clock(s_at)
        if parsed is not None:
            tod_counter[_time_of_day_slot(parsed[0] // 60)] += 1

    by_type = sorted(
        (
            {
                "activity_type": b["activity_type"],
                "label": b["label"],
                "sessions": b["sessions"],
                "minutes": b["minutes"],
                "distance_km": round(b["distance_km"], 3) if b["has_distance"] else None,
                "share_pct": round(b["sessions"] / total_sessions * 100.0, 1) if total_sessions else 0.0,
            }
            for b in type_buckets.values()
        ),
        key=lambda item: (-item["sessions"], -item["minutes"], item["activity_type"]),
    )

    favorite_sport = by_type[0] if by_type else None
    longest_workout = None
    farthest_workout = None
    highest_hr_workout = None
    if rows:
        lw = max(rows, key=lambda r: (int(r.get("duration_minutes") or 0), str(r.get("start_at") or "")))
        longest_workout = {
            "date": str(lw["start_at"])[:10],
            "activity_type": lw["activity_type"],
            "label": sport_label_zh(lw["activity_type"]),
            "duration_minutes": int(lw.get("duration_minutes") or 0),
            "distance_km": round(float(lw["distance_m"]) / 1000.0, 3) if lw["distance_m"] is not None else None,
        }
        if dist_rows:
            fw = max(dist_rows, key=lambda r: (float(r["distance_m"]), str(r.get("start_at") or "")))
            farthest_workout = {
                "date": str(fw["start_at"])[:10],
                "activity_type": fw["activity_type"],
                "label": sport_label_zh(fw["activity_type"]),
                "distance_km": round(float(fw["distance_m"]) / 1000.0, 3),
                "duration_minutes": int(fw.get("duration_minutes") or 0),
            }
        hr_rows = [r for r in rows if r.get("max_heart_rate_bpm")]
        if hr_rows:
            hw = max(hr_rows, key=lambda r: (int(r["max_heart_rate_bpm"]), str(r.get("start_at") or "")))
            highest_hr_workout = {
                "date": str(hw["start_at"])[:10],
                "activity_type": hw["activity_type"],
                "label": sport_label_zh(hw["activity_type"]),
                "max_bpm": int(hw["max_heart_rate_bpm"]),
            }

    preferred_slot = tod_counter.most_common(1)[0][0] if tod_counter else None
    # Only a fully closed, synced month proves absence. Future and unobserved months stay null.
    synced_by_month: Counter[int] = Counter()
    if ev["coverage"].get("synced_days"):
        _, synced_dates = service._workout_days(start_date, end_date, force_refresh=force_refresh)
        synced_by_month.update(int(d[5:7]) for d in synced_dates)
    monthly = []
    for info in _month_skeleton(year):
        m = info["month"]
        known = by_month_sessions[m] > 0 or synced_by_month[m] == calendar.monthrange(year, m)[1]
        monthly.append({
            **info,
            "sessions": by_month_sessions[m] if known else None,
            "minutes": by_month_minutes[m] if known else None,
        })
    best_month = None
    active_months = [m for m in monthly if m["sessions"]]
    if active_months:
        bm = max(active_months, key=lambda m: (m["sessions"], m["minutes"]))
        best_month = {"month": bm["month"], "label": bm["label"], "sessions": bm["sessions"], "minutes": bm["minutes"]}

    data = {
        "has_data": bool(rows),
        "total_sessions": total_sessions,
        "active_days": len(workout_days),
        "total_minutes": total_minutes,
        "total_hours": total_hours,
        "total_distance_km": summary["total_distance_km"],
        "total_calories_kcal": summary["total_calories_kcal"],
        "kcal_recorded_sessions": fields["total_calories_kcal"]["field_coverage"]["observed_records"],
        "favorite_sport": favorite_sport,
        "by_type": by_type[:6],
        "preferred_time_of_day": preferred_slot,
        "preferred_time_label": _TIME_OF_DAY_ZH.get(preferred_slot) if preferred_slot else None,
        "time_of_day_counts": {k: tod_counter.get(k, 0) for k in ("morning", "afternoon", "evening", "night")},
        "best_month": best_month,
        "longest_workout": longest_workout,
        "farthest_workout": farthest_workout,
        "highest_hr_workout": highest_hr_workout,
        "monthly": monthly,
    }
    return data, workout_days, ev


def _extract_vitals(
    service: AnalyticsService,
    year: int,
    start_date: str,
    end_date: str,
    *,
    is_future: bool,
    force_refresh: bool,
) -> tuple[dict[str, Any], set[str], dict[str, dict[str, Any]]]:
    """Consolidated single-pass SQLite extraction for HR, SpO2, stress, body, and abnormal events."""
    if is_future:
        empty_ev = {
            "heart_rate": metric_evidence(start_date, end_date, "bpm", 0, None),
            "resting_heart_rate": metric_evidence(start_date, end_date, "bpm", 0, None),
            "stress": metric_evidence(start_date, end_date, "score (0-100)", 0, None),
            "spo2": metric_evidence(start_date, end_date, "%", 0, None),
            "body": metric_evidence(start_date, end_date, "kg", 0, None),
        }
        return (
            {
                "has_data": False,
                "heart_rate": {"has_data": False},
                "stress": {"has_data": False},
                "spo2": {"has_data": False},
                "body": {"has_data": False},
                "abnormal_heart_beat_count": 0,
                "monthly_resting_hr": [{**m, "observed_days": 0, "avg_bpm": None} for m in _month_skeleton(year)],
            },
            set(),
            empty_ev,
        )

    uid = service.user_id
    next_day = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    observed_days: set[str] = set()

    # Keep the daily series and the peak timestamp on the same SQLite snapshot.
    use_filter = sqlite3.sqlite_version_info >= (3, 30, 0)
    with service.db._read_snapshot() as conn:
        # 1a) Resting HR per day via covering index (user_id, sample_type, timestamp, bpm)
        rhr_rows = conn.execute(
            "SELECT substr(timestamp, 1, 10) AS day, AVG(bpm) AS avg_bpm "
            "FROM heart_rate_samples "
            "WHERE user_id = ? AND sample_type = 'resting' AND timestamp >= ? AND timestamp < ? "
            "GROUP BY day ORDER BY day",
            (uid, start_date, next_day),
        ).fetchall()

        # 1b) Covering-index per-day seek over heart_rate_samples (eliminates TEMP B-TREE on dense DBs)
        hr_zone_expr = (
            "COUNT(*) FILTER (WHERE bpm >= 1 AND bpm < 60) AS z_rest, "
            "COUNT(*) FILTER (WHERE bpm >= 60 AND bpm < 100) AS z_light, "
            "COUNT(*) FILTER (WHERE bpm >= 100 AND bpm < 140) AS z_mod, "
            "COUNT(*) FILTER (WHERE bpm >= 140 AND bpm < 1000) AS z_vig "
            if use_filter
            else "SUM(CASE WHEN bpm >= 1 AND bpm < 60 THEN 1 ELSE 0 END) AS z_rest, "
            "SUM(CASE WHEN bpm >= 60 AND bpm < 100 THEN 1 ELSE 0 END) AS z_light, "
            "SUM(CASE WHEN bpm >= 100 AND bpm < 140 THEN 1 ELSE 0 END) AS z_mod, "
            "SUM(CASE WHEN bpm >= 140 AND bpm < 1000 THEN 1 ELSE 0 END) AS z_vig "
        )
        hr_days_indexed = service.db._indexed_days(
            conn, TABLES["heart_rate"], uid, start_date, next_day, dense_only=True
        )
        hr_days: set[str] = set()
        total_hr_samples = 0
        total_hr_sum = 0.0
        hr_min: int | None = None
        hr_max: int | None = None
        z_rest = z_light = z_mod = z_vig = 0
        highest_bpm_moment = None

        if hr_days_indexed is not None:
            valid_hr_days = [d for d in hr_days_indexed if _valid_iso_day(d, start_date, end_date)]
            hr_days.update(valid_hr_days)
            if valid_hr_days and len(valid_hr_days) == len(hr_days_indexed):
                # Single covering-index scan over (user_id, timestamp, sample_type, bpm) replaces up to 366 per-day seeks.
                tot = conn.execute(
                    "SELECT COUNT(bpm) AS cnt, SUM(bpm) AS s_bpm, MIN(bpm) AS min_bpm, MAX(bpm) AS max_bpm, "
                    f"{hr_zone_expr}"
                    "FROM heart_rate_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ?",
                    (uid, start_date, next_day),
                ).fetchone()
                if tot and tot["cnt"]:
                    total_hr_samples = int(tot["cnt"])
                    total_hr_sum = float(tot["s_bpm"] or 0.0)
                    hr_min = int(tot["min_bpm"])
                    hr_max = int(tot["max_bpm"])
                    z_rest = int(tot["z_rest"] or 0)
                    z_light = int(tot["z_light"] or 0)
                    z_mod = int(tot["z_mod"] or 0)
                    z_vig = int(tot["z_vig"] or 0)
                    top_row = conn.execute(
                        "SELECT timestamp, bpm, sample_type FROM heart_rate_samples "
                        "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? AND bpm = ? "
                        "ORDER BY timestamp DESC LIMIT 1",
                        (uid, start_date, next_day, hr_max),
                    ).fetchone()
                    if top_row is not None:
                        ts_str = str(top_row["timestamp"])
                        highest_bpm_moment = {
                            "date": ts_str[:10],
                            "timestamp": ts_str,
                            "bpm": int(top_row["bpm"]),
                            "sample_type": str(top_row["sample_type"]),
                        }
            elif valid_hr_days:
                # Some malformed dates existed in range; isolate valid days precisely.
                hr_day_sql = (
                    "SELECT ? AS day, "
                    "COUNT(bpm) AS cnt, SUM(bpm) AS s_bpm, MIN(bpm) AS min_bpm, MAX(bpm) AS max_bpm, "
                    f"{hr_zone_expr}"
                    "FROM heart_rate_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ?"
                )
                peak_day: str | None = None
                for d in valid_hr_days:
                    row = conn.execute(
                        hr_day_sql, (d, uid, max(start_date, d), min(next_day, _after_day_prefix(d)))
                    ).fetchone()
                    cnt = int(row["cnt"] or 0) if row else 0
                    if cnt:
                        total_hr_samples += cnt
                        total_hr_sum += float(row["s_bpm"] or 0.0)
                        r_min, r_max = int(row["min_bpm"]), int(row["max_bpm"])
                        hr_min = r_min if hr_min is None or r_min < hr_min else hr_min
                        if hr_max is None or r_max > hr_max or (r_max == hr_max and d > (peak_day or "")):
                            hr_max = r_max
                            peak_day = d
                        z_rest += int(row["z_rest"] or 0)
                        z_light += int(row["z_light"] or 0)
                        z_mod += int(row["z_mod"] or 0)
                        z_vig += int(row["z_vig"] or 0)
                if peak_day is not None and hr_max is not None:
                    p_next = (date.fromisoformat(peak_day) + timedelta(days=1)).isoformat()
                    top_row = conn.execute(
                        "SELECT timestamp, bpm, sample_type FROM heart_rate_samples "
                        "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? AND bpm = ? "
                        "ORDER BY timestamp DESC LIMIT 1",
                        (uid, peak_day, p_next, hr_max),
                    ).fetchone()
                    if top_row is not None:
                        highest_bpm_moment = {
                            "date": peak_day,
                            "timestamp": str(top_row["timestamp"]),
                            "bpm": int(top_row["bpm"]),
                            "sample_type": str(top_row["sample_type"]),
                        }
        else:
            hr_daily = [
                r
                for r in conn.execute(
                    "SELECT substr(timestamp, 1, 10) AS day, "
                    "COUNT(bpm) AS cnt, SUM(bpm) AS s_bpm, MIN(bpm) AS min_bpm, MAX(bpm) AS max_bpm, "
                    f"{hr_zone_expr}"
                    "FROM heart_rate_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
                    "GROUP BY day ORDER BY day",
                    (uid, start_date, next_day),
                ).fetchall()
                if _valid_iso_day(r["day"], start_date, end_date)
            ]
            peak_day = None
            for row in hr_daily:
                hr_days.add(row["day"])
                cnt = int(row["cnt"] or 0)
                if cnt:
                    total_hr_samples += cnt
                    total_hr_sum += float(row["s_bpm"] or 0.0)
                    r_min, r_max = int(row["min_bpm"]), int(row["max_bpm"])
                    hr_min = r_min if hr_min is None or r_min < hr_min else hr_min
                    if hr_max is None or r_max > hr_max or (r_max == hr_max and row["day"] > (peak_day or "")):
                        hr_max = r_max
                        peak_day = str(row["day"])
                    z_rest += int(row["z_rest"] or 0)
                    z_light += int(row["z_light"] or 0)
                    z_mod += int(row["z_mod"] or 0)
                    z_vig += int(row["z_vig"] or 0)
            if peak_day is not None and hr_max is not None:
                p_next = (date.fromisoformat(peak_day) + timedelta(days=1)).isoformat()
                top_row = conn.execute(
                    "SELECT timestamp, bpm, sample_type FROM heart_rate_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? AND bpm = ? "
                    "ORDER BY timestamp DESC LIMIT 1",
                    (uid, peak_day, p_next, hr_max),
                ).fetchone()
                if top_row is not None:
                    highest_bpm_moment = {
                        "date": peak_day,
                        "timestamp": str(top_row["timestamp"]),
                        "bpm": int(top_row["bpm"]),
                        "sample_type": str(top_row["sample_type"]),
                    }

        # 2) Daily Stress aggregation (indexed per-day seek when dense, avoiding TEMP B-TREE)
        stress_level_expr = (
            "COUNT(*) FILTER (WHERE level = 'low') AS c_low, "
            "COUNT(*) FILTER (WHERE level = 'medium') AS c_med, "
            "COUNT(*) FILTER (WHERE level = 'high') AS c_high "
            if use_filter
            else "SUM(CASE WHEN level = 'low' THEN 1 ELSE 0 END) AS c_low, "
            "SUM(CASE WHEN level = 'medium' THEN 1 ELSE 0 END) AS c_med, "
            "SUM(CASE WHEN level = 'high' THEN 1 ELSE 0 END) AS c_high "
        )
        stress_days_indexed = service.db._indexed_days(
            conn, TABLES["stress"], uid, start_date, next_day, dense_only=True
        )
        if stress_days_indexed is not None:
            stress_day_sql = (
                "SELECT ? AS day, ROUND(AVG(stress_score), 1) AS avg_score, "
                f"{stress_level_expr}"
                "FROM stress_samples "
                "WHERE user_id = ? AND timestamp >= ? AND timestamp < ?"
            )
            stress_rows = [
                conn.execute(
                    stress_day_sql,
                    (d, uid, max(start_date, d), min(next_day, _after_day_prefix(d))),
                ).fetchone()
                for d in stress_days_indexed
            ]
        else:
            stress_rows = conn.execute(
                "SELECT substr(timestamp, 1, 10) AS day, ROUND(AVG(stress_score), 1) AS avg_score, "
                f"{stress_level_expr}"
                "FROM stress_samples "
                "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
                "GROUP BY day ORDER BY day",
                (uid, start_date, next_day),
            ).fetchall()

        # 3) SpO2 aggregation: single yearly covering scan when indexed valid days cover the range.
        spo2_days_indexed = service.db._indexed_days(
            conn, TABLES["spo2"], uid, start_date, next_day, dense_only=True
        )
        spo2_valid_days: list[str] = []
        spo2_total_sum = 0.0
        spo2_total_cnt = 0
        spo2_min_val: int | None = None
        if spo2_days_indexed is not None:
            spo2_valid_days = [d for d in spo2_days_indexed if _valid_iso_day(d, start_date, end_date)]
            if spo2_valid_days and len(spo2_valid_days) == len(spo2_days_indexed):
                st_row = conn.execute(
                    "SELECT SUM(spo2_pct) AS total, COUNT(spo2_pct) AS cnt, MIN(spo2_pct) AS min_spo2 "
                    "FROM spo2_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ?",
                    (uid, start_date, next_day),
                ).fetchone()
                if st_row and st_row["cnt"]:
                    spo2_total_cnt = int(st_row["cnt"])
                    spo2_total_sum = float(st_row["total"] or 0.0)
                    spo2_min_val = int(st_row["min_spo2"])
            elif spo2_valid_days:
                spo2_day_sql = (
                    "SELECT SUM(spo2_pct) AS total, COUNT(spo2_pct) AS cnt, MIN(spo2_pct) AS min_spo2 "
                    "FROM spo2_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ?"
                )
                for d in spo2_valid_days:
                    r = conn.execute(
                        spo2_day_sql, (uid, max(start_date, d), min(next_day, _after_day_prefix(d)))
                    ).fetchone()
                    if r and r["cnt"]:
                        spo2_total_cnt += int(r["cnt"])
                        spo2_total_sum += float(r["total"] or 0.0)
                        rm = int(r["min_spo2"])
                        spo2_min_val = rm if spo2_min_val is None or rm < spo2_min_val else spo2_min_val
        else:
            for r in conn.execute(
                "SELECT substr(timestamp, 1, 10) AS day, SUM(spo2_pct) AS total, "
                "COUNT(spo2_pct) AS cnt, MIN(spo2_pct) AS min_spo2 "
                "FROM spo2_samples "
                "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
                "GROUP BY day ORDER BY day",
                (uid, start_date, next_day),
            ).fetchall():
                if r["cnt"] and _valid_iso_day(r["day"], start_date, end_date):
                    spo2_valid_days.append(str(r["day"]))
                    spo2_total_cnt += int(r["cnt"])
                    spo2_total_sum += float(r["total"] or 0.0)
                    rm = int(r["min_spo2"])
                    spo2_min_val = rm if spo2_min_val is None or rm < spo2_min_val else spo2_min_val

        # 4) Abnormal heart beat single query
        abn_rows = conn.execute(
            "SELECT substr(start_at, 1, 10) AS day, COUNT(*) AS cnt "
            "FROM abnormal_heart_beat_events "
            "WHERE user_id = ? AND start_at >= ? AND start_at < ? "
            "GROUP BY day",
            (uid, start_date, next_day),
        ).fetchall()

    # Assemble Heart Rate metrics
    rhr_valid: list[tuple[str, float]] = []
    for row in rhr_rows:
        d = _valid_iso_day(row["day"], start_date, end_date)
        if d is not None and row["avg_bpm"] is not None:
            rhr_valid.append((d, float(row["avg_bpm"])))
    observed_days |= hr_days

    rhr_values = [v for _, v in rhr_valid]
    avg_resting_bpm = _combine(rhr_values, "avg") if rhr_values else None
    lowest_resting_day = None
    if rhr_valid:
        low_d, low_v = min(rhr_valid, key=lambda pair: (pair[1], pair[0]))
        lowest_resting_day = {"date": low_d, "bpm": round(low_v, 1)}

    zone_total = z_rest + z_light + z_mod + z_vig
    zone_pct = (
        {
            "rest": round(z_rest / zone_total * 100.0, 1),
            "light": round(z_light / zone_total * 100.0, 1),
            "moderate": round(z_mod / zone_total * 100.0, 1),
            "vigorous": round(z_vig / zone_total * 100.0, 1),
        }
        if zone_total
        else {}
    )

    by_month_rhr: dict[int, list[float]] = defaultdict(list)
    for d, v in rhr_valid:
        by_month_rhr[int(d[5:7])].append(v)
    monthly_resting_hr = [
        {
            **m_info,
            "observed_days": len(by_month_rhr.get(m_info["month"], [])),
            "avg_bpm": statistics.fmean(by_month_rhr[m_info["month"]])
            if by_month_rhr.get(m_info["month"])
            else None,
        }
        for m_info in _month_skeleton(year)
    ]
    rhr_months = [m for m in monthly_resting_hr if m["avg_bpm"] is not None]
    calmest_rhr_month = min(rhr_months, key=lambda m: (m["avg_bpm"], m["month"])) if len(rhr_months) >= 2 else None

    hr_ev = metric_evidence(start_date, end_date, "bpm", len(hr_days), max(hr_days, default=None))
    hr_ev.update(aggregation="mean_of_samples", weighting="sample", sample_count=total_hr_samples)
    rhr_ev = metric_evidence(start_date, end_date, "bpm", len(rhr_valid), rhr_valid[-1][0] if rhr_valid else None)
    rhr_ev.update(aggregation="mean_of_daily_means", weighting="day")
    heart_rate_block = {
        "has_data": bool(hr_days or total_hr_samples),
        "observed_days": len(hr_days),
        "resting_days": len(rhr_valid),
        "total_samples": total_hr_samples,
        "avg_resting_bpm": avg_resting_bpm,
        "avg_all_bpm": service.db.sample_mean(total_hr_sum, total_hr_samples),
        "min_bpm": hr_min,
        "max_bpm": hr_max,
        "lowest_resting_day": lowest_resting_day,
        "highest_bpm_moment": highest_bpm_moment,
        "calmest_month": (
            {"month": calmest_rhr_month["month"], "label": calmest_rhr_month["label"], "avg_bpm": round(calmest_rhr_month["avg_bpm"], 1)}
            if calmest_rhr_month
            else None
        ),
        "zone_pct": zone_pct,
    }

    # Assemble Stress metrics
    stress_valid: list[tuple[str, float]] = []
    s_low = s_med = s_high = 0
    for row in stress_rows:
        d = _valid_iso_day(row["day"], start_date, end_date)
        if d is not None and row["avg_score"] is not None:
            stress_valid.append((d, float(row["avg_score"])))
            s_low += int(row["c_low"] or 0)
            s_med += int(row["c_med"] or 0)
            s_high += int(row["c_high"] or 0)
    observed_days |= {d for d, _ in stress_valid}
    stress_vals = [v for _, v in stress_valid]
    calmest_day = None
    tensest_day = None
    if stress_valid:
        c_d, c_v = min(stress_valid, key=lambda p: (p[1], p[0]))
        t_d, t_v = max(stress_valid, key=lambda p: (p[1], p[0]))
        calmest_day = {"date": c_d, "avg_stress": round(c_v, 1)}
        tensest_day = {"date": t_d, "avg_stress": round(t_v, 1)}
    s_tot = s_low + s_med + s_high
    stress_level_pct = (
        {
            "low": round(s_low / s_tot * 100.0, 1),
            "medium": round(s_med / s_tot * 100.0, 1),
            "high": round(s_high / s_tot * 100.0, 1),
        }
        if s_tot
        else {}
    )
    stress_ev = metric_evidence(
        start_date, end_date, "score (0-100)", len(stress_valid), stress_valid[-1][0] if stress_valid else None
    )
    stress_ev.update(aggregation="mean_of_daily_means", weighting="day")
    stress_block = {
        "has_data": bool(stress_valid),
        "observed_days": len(stress_valid),
        "avg_stress": round(statistics.fmean(stress_vals), 1) if stress_vals else None,
        "calmest_day": calmest_day,
        "tensest_day": tensest_day,
        "level_pct": stress_level_pct,
    }

    # Assemble SpO2 metrics
    observed_days.update(spo2_valid_days)
    spo2_ev = metric_evidence(
        start_date, end_date, "%", len(spo2_valid_days), max(spo2_valid_days) if spo2_valid_days else None
    )
    spo2_ev.update(aggregation="mean_of_samples", weighting="sample", sample_count=spo2_total_cnt)
    spo2_block = {
        "has_data": bool(spo2_valid_days and spo2_total_cnt),
        "observed_days": len(spo2_valid_days),
        "avg_spo2": service.db.sample_mean(spo2_total_sum, spo2_total_cnt),
        "min_spo2": spo2_min_val,
    }

    # Assemble Body measurements
    raw_body_rows = service.get_body_measurements(start_date, end_date, force_refresh=force_refresh)
    body_rows = sorted(
        (
            r for r in raw_body_rows
            if _valid_iso_day(str(r.get("timestamp") or "")[:10], start_date, end_date) is not None
        ),
        key=lambda r: timestamp_key(r["timestamp"]),
    )
    weights = [float(r["weight_kg"]) for r in body_rows if r.get("weight_kg") is not None]
    weight_days = {str(r["timestamp"])[:10] for r in body_rows if r.get("weight_kg") is not None}
    observed_days |= weight_days
    latest_body = body_rows[-1] if body_rows else None
    body_block = {
        "has_data": bool(weights),
        "measurement_count": len(body_rows),
        "observed_days": len(weight_days),
        "start_weight_kg": weights[0] if weights else None,
        "end_weight_kg": weights[-1] if weights else None,
        "weight_delta_kg": round(weights[-1] - weights[0], 2) if len(weights) >= 2 else None,
        "min_weight_kg": min(weights) if weights else None,
        "max_weight_kg": max(weights) if weights else None,
        "latest_bmi": round(float(latest_body["bmi"]), 1) if latest_body and latest_body.get("bmi") is not None else None,
        "latest_body_fat_pct": (
            round(float(latest_body["body_fat_pct"]), 1)
            if latest_body and latest_body.get("body_fat_pct") is not None
            else None
        ),
    }
    body_ev = metric_evidence(start_date, end_date, "kg", len(weight_days), max(weight_days) if weight_days else None)

    # Abnormal heart beat count (tracked in vitals, without fabricating a standalone dimension)
    abn_count = 0
    abn_days: set[str] = set()
    for row in abn_rows:
        d = _valid_iso_day(row["day"], start_date, end_date)
        if d is not None:
            abn_count += int(row["cnt"] or 0)
            abn_days.add(d)

    vitals_has_data = any(b["has_data"] for b in (heart_rate_block, stress_block, spo2_block, body_block))
    if vitals_has_data:
        observed_days |= abn_days

    vitals = {
        "has_data": vitals_has_data,
        "heart_rate": heart_rate_block,
        "stress": stress_block,
        "spo2": spo2_block,
        "body": body_block,
        "abnormal_heart_beat_count": abn_count,
        "monthly_resting_hr": monthly_resting_hr,
    }
    return (
        vitals,
        observed_days,
        {"heart_rate": hr_ev, "resting_heart_rate": rhr_ev, "stress": stress_ev, "spo2": spo2_ev, "body": body_ev},
    )


def _compose_seasons_summary(
    activity: dict[str, Any],
    sleep: dict[str, Any],
    workouts: dict[str, Any],
    vitals: dict[str, Any],
) -> list[dict[str, Any]]:
    """Fuse real monthly records across all dimensions into a unified Four-Season portrait."""
    act_by_m = {m["month"]: m for m in activity["monthly"]}
    slp_by_m = {m["month"]: m for m in sleep["monthly"]}
    wk_by_m = {m["month"]: m for m in workouts["monthly"]}
    rhr_by_m = {m["month"]: m for m in vitals["monthly_resting_hr"]}

    out: list[dict[str, Any]] = []
    for sid, label, poetic, months in _SEASONS:
        s_step_tot = sum(act_by_m[m]["total_steps"] for m in months if act_by_m[m]["total_steps"] is not None)
        s_step_days = sum(act_by_m[m]["observed_days"] for m in months)
        s_avg_steps = round(s_step_tot / s_step_days) if s_step_days else None

        slp_weighted_sum = sum(slp_by_m[m]["total_sleep_minutes"] or 0 for m in months)
        slp_days = sum(slp_by_m[m]["observed_days"] for m in months)
        s_avg_sleep = round(slp_weighted_sum / slp_days) if slp_days else None

        counts = [wk_by_m[m]["sessions"] for m in months]
        s_wk_sessions = sum(c for c in counts if c is not None) or (None if None in counts else 0)
        rhr_weighted_sum = sum(
            rhr_by_m[m]["avg_bpm"] * rhr_by_m[m]["observed_days"]
            for m in months
            if rhr_by_m[m]["avg_bpm"] is not None
        )
        rhr_days = sum(rhr_by_m[m]["observed_days"] for m in months)
        s_avg_rhr = round(rhr_weighted_sum / rhr_days, 1) if rhr_days else None

        has_any = any(x is not None for x in (s_avg_steps, s_avg_sleep, s_avg_rhr)) or bool(s_wk_sessions)
        out.append(
            {
                "id": sid,
                "label": label,
                "poetic": poetic,
                "has_data": has_any,
                "observed_step_days": s_step_days,
                "avg_steps": s_avg_steps,
                "avg_sleep_minutes": s_avg_sleep,
                "workout_sessions": s_wk_sessions,
                "avg_resting_bpm": s_avg_rhr,
            }
        )
    return out


def _classify_richness(companion_days: int) -> DataRichness:
    if companion_days <= 0:
        return "empty"
    if companion_days < 14:
        return "sparse"
    if companion_days < 90:
        return "partial"
    return "rich"


def extract_annual_metrics(
    service: AnalyticsService,
    *,
    year: int | None = None,
    step_goal: int = 8000,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Mine all real health dimensions for a calendar year with honest coverage & degradation."""
    step_goal = validate_step_goal(step_goal)

    with service._pin_cache_version():
        resolved_year, resolution = resolve_target_year(service, year, force_refresh=force_refresh)
        today_str = local_today_str()
        today_date = date.fromisoformat(today_str)
        year_start_date = date(resolved_year, 1, 1)
        year_end_date = date(resolved_year, 12, 31)
        is_future = year_start_date > today_date
        effective_end_date = year_end_date if is_future else min(year_end_date, today_date)
        start_str = year_start_date.isoformat()
        end_str = effective_end_date.isoformat()
        calendar_days_in_year = 366 if calendar.isleap(resolved_year) else 365
        days_elapsed = 0 if is_future else (effective_end_date - year_start_date).days + 1
        is_partial_year = (not is_future) and effective_end_date < year_end_date

        activity, act_days, act_ev = _extract_activity(
            service, resolved_year, start_str, end_str, step_goal,
            is_future=is_future, force_refresh=force_refresh,
        )
        sleep, sleep_days, sleep_ev = _extract_sleep(
            service, resolved_year, start_str, end_str,
            is_future=is_future, force_refresh=force_refresh,
        )
        workouts, workout_days, workout_ev = _extract_workouts(
            service, resolved_year, start_str, end_str,
            is_future=is_future, force_refresh=force_refresh,
        )
        vitals, vital_days, vital_evs = _extract_vitals(
            service, resolved_year, start_str, end_str,
            is_future=is_future, force_refresh=force_refresh,
        )

    all_days = act_days | sleep_days | workout_days | vital_days
    companion_days = len(all_days)
    richness = _classify_richness(companion_days)
    # Round only after seasonal averages have been computed from full-precision means.
    seasons = _compose_seasons_summary(activity, sleep, workouts, vitals)
    for month in vitals["monthly_resting_hr"]:
        if month["avg_bpm"] is not None:
            month["avg_bpm"] = round(month["avg_bpm"], 1)

    dim_flags = {
        "steps": activity["has_data"],
        "sleep": sleep["has_data"],
        "workouts": workouts["has_data"],
        "heart_rate": vitals["heart_rate"]["has_data"],
        "stress": vitals["stress"]["has_data"],
        "spo2": vitals["spo2"]["has_data"],
        "body": vitals["body"]["has_data"],
    }
    available_dimensions = [k for k, v in dim_flags.items() if v]
    missing_dimensions = [k for k, v in dim_flags.items() if not v]

    milestones: list[dict[str, Any]] = []
    if activity["peak_day"] and activity["peak_day"]["steps"] > 0:
        pd = activity["peak_day"]
        milestones.append(
            {
                "id": "peak_steps",
                "tag": "步数最多",
                "date": pd["date"],
                "headline": f"{pd['steps']:,} 步",
                "detail": f"约 {pd['distance_km']:.1f} 公里" if pd.get("distance_km") else "这一年步数最多的一天",
            }
        )
    if sleep["latest_bedtime_night"]:
        ln = sleep["latest_bedtime_night"]
        milestones.append(
            {
                "id": "latest_bedtime",
                "tag": "最晚合眼",
                "date": ln["bed_date"],
                "headline": ln["bed_clock"],
                "detail": f"该夜净睡 {ln['asleep_minutes'] // 60} 小时 {ln['asleep_minutes'] % 60} 分钟",
            }
        )
    if sleep["earliest_wake_day"]:
        ew = sleep["earliest_wake_day"]
        milestones.append(
            {
                "id": "earliest_wake",
                "tag": "最早迎晨",
                "date": ew["wake_date"],
                "headline": ew["wake_clock"],
                "detail": "这一年最早醒来迎见微光的一天",
            }
        )
    if sleep["longest_sleep_night"]:
        ls = sleep["longest_sleep_night"]
        milestones.append(
            {
                "id": "longest_sleep",
                "tag": "最长主睡眠",
                "date": ls["wake_date"],
                "headline": f"{ls['asleep_minutes'] // 60}h {ls['asleep_minutes'] % 60:02d}m",
                "detail": f"睡眠评分 {ls['sleep_score']} 分" if ls.get("sleep_score") else "这一年主睡眠最长的一天",
            }
        )
    if workouts["longest_workout"] and (workouts["longest_workout"].get("duration_minutes") or 0) > 0:
        lw = workouts["longest_workout"]
        milestones.append(
            {
                "id": "longest_workout",
                "tag": "最久奔赴",
                "date": lw["date"],
                "headline": f"{lw['duration_minutes']} 分钟",
                "detail": lw["label"] + (f" · {lw['distance_km']} km" if lw.get("distance_km") else ""),
            }
        )
    if vitals["stress"].get("calmest_day"):
        cd = vitals["stress"]["calmest_day"]
        milestones.append(
            {
                "id": "calmest_day",
                "tag": "最松弛日",
                "date": cd["date"],
                "headline": f"压力 {cd['avg_stress']}",
                "detail": "身心最为舒展平静的一天",
            }
        )
    elif vitals["heart_rate"].get("lowest_resting_day"):
        lr = vitals["heart_rate"]["lowest_resting_day"]
        milestones.append(
            {
                "id": "lowest_resting_hr",
                "tag": "脉搏最静",
                "date": lr["date"],
                "headline": f"{lr['bpm']} bpm",
                "detail": "这一年静息心率最从容的一天",
            }
        )

    evidence = {
        "steps": act_ev,
        "sleep": sleep_ev,
        "workouts": workout_ev,
        **vital_evs,
    }
    coverage_ratio = round(companion_days / days_elapsed, 3) if days_elapsed > 0 else 0.0
    if not math.isfinite(coverage_ratio):
        coverage_ratio = 0.0

    overview = {
        "companion_days": companion_days,
        "days_elapsed": days_elapsed,
        "calendar_days_in_year": calendar_days_in_year,
        "coverage_ratio": min(1.0, coverage_ratio),
        "first_recorded_date": min(all_days) if all_days else None,
        "last_recorded_date": max(all_days) if all_days else None,
        "data_richness": richness,
        "available_dimensions": available_dimensions,
        "missing_dimensions": missing_dimensions,
        "supported_data_types": list(DATA_TYPES),
    }

    return {
        "year": resolved_year,
        "year_resolution": resolution,
        "period": {
            "start_date": start_str,
            "end_date": end_str,
            "year_end_date": year_end_date.isoformat(),
            "days_elapsed": days_elapsed,
            "calendar_days": calendar_days_in_year,
            "is_partial_year": is_partial_year,
            "is_future_year": is_future,
        },
        "overview": overview,
        "activity": activity,
        "sleep": sleep,
        "workouts": workouts,
        "vitals": vitals,
        "seasons": seasons,
        "milestones": milestones[:6],
        "evidence": evidence,
    }
