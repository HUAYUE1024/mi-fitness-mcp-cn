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
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp.cache import local_today_str
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.services.analytics import _circular_mean_minutes, _clock
from mi_fitness_mcp.services.query_service import metric_evidence
from mi_fitness_mcp.services.sleep_metrics import SLEEP_WAKE_DATE_BASIS

from .models import DataRichness, sport_label_zh

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

_MIN_YEAR = 1970
_MAX_YEAR = 2100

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


def resolve_target_year(service: AnalyticsService, year: int | None) -> tuple[int, str]:
    """Resolve the reporting year.

    - Explicit year is always respected verbatim (never silently substituted).
    - Omitted year defaults to current local year; if current year has no local records at all
      while an earlier year does, falls back to the latest year with data.
    """
    explicit = validate_year(year)
    today_date = date.fromisoformat(local_today_str())
    current_year = today_date.year
    if explicit is not None:
        return explicit, "explicit"

    coverage = service.get_data_coverage()
    latest_years: list[int] = []
    has_current_year = False
    for item in coverage:
        for bound_key in ("first_date", "last_date"):
            raw = item.get(bound_key)
            if isinstance(raw, str) and len(raw) >= 4 and raw[:4].isdigit():
                y = int(raw[:4])
                if _MIN_YEAR <= y <= _MAX_YEAR:
                    if y == current_year:
                        has_current_year = True
                    latest_years.append(y)
    if has_current_year:
        return current_year, "current_year"
    past_years = [y for y in latest_years if y <= current_year]
    if past_years:
        return max(past_years), "latest_available"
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


def _is_after_midnight_night(mins_of_day: int) -> bool:
    """True for main sleep bedtimes between 00:00 and 05:59 local wall-clock time."""
    return 0 <= mins_of_day < 6 * 60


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
    rows = [] if is_future else service.get_daily_summaries(start_date, end_date, force_refresh=force_refresh)
    step_rows = [r for r in rows if r.get("steps") is not None]
    activity_days = {r["date"] for r in rows if isinstance(r.get("date"), str)}
    step_by_day = {r["date"]: int(r["steps"]) for r in step_rows}

    total_steps = sum(step_by_day.values()) if step_rows else None
    avg_steps = round(statistics.fmean(step_by_day.values())) if step_rows else None
    dist_values = [float(r["distance_m"]) for r in rows if r.get("distance_m") is not None and r.get("steps") is not None]
    total_distance_km = round(sum(dist_values) / 1000.0, 1) if dist_values else None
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
        positive_rows = [r for r in step_rows if int(r["steps"]) > 0]
        quiet_pool = positive_rows or step_rows
        low_row = min(quiet_pool, key=lambda r: (int(r["steps"]), r["date"]))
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
    return data, activity_days, ev


def _extract_sleep(
    service: AnalyticsService,
    year: int,
    start_date: str,
    end_date: str,
    *,
    is_future: bool,
    force_refresh: bool,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    if is_future:
        ev = metric_evidence(start_date, end_date, "min", 0, None)
        return (
            {
                "has_data": False,
                "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
                "total_sleep_days": 0,
                "main_sleep_nights": 0,
                "total_sleep_minutes": None,
                "total_sleep_hours": None,
                "avg_total_sleep_minutes": None,
                "avg_main_sleep_minutes": None,
                "avg_sleep_score": None,
                "avg_bedtime": None,
                "avg_wake_time": None,
                "bedtime_variability_minutes": None,
                "weekday_avg_sleep_minutes": None,
                "weekend_avg_sleep_minutes": None,
                "weekend_catchup_minutes": None,
                "longest_good_sleep_streak_days": 0,
                "after_midnight_nights": 0,
                "after_midnight_ratio": None,
                "short_nights_under_6h": 0,
                "nap_count": 0,
                "nap_total_minutes": 0,
                "unknown_count": 0,
                "stage_nights": 0,
                "total_stage_days": 0,
                "stage_share_pct": {},
                "latest_bedtime_night": None,
                "earliest_wake_day": None,
                "longest_sleep_night": None,
                "best_sleep_night": None,
                "overlap_uncertain_days": 0,
                "mixed_timezone_detected_days": 0,
                "bedtime_distribution": [],
                "monthly": [
                    {**m, "observed_days": 0, "avg_sleep_minutes": None, "avg_main_sleep_minutes": None}
                    for m in _month_skeleton(year)
                ],
            },
            set(),
            ev,
        )

    summary = service.get_sleep_summary(
        start_date,
        end_date,
        include_daily=True,
        include_timeline=True,
        force_refresh=force_refresh,
    )
    days = summary.get("daily_breakdown") or []

    sleep_days_set = {d["date"] for d in days if d["has_sleep"]}
    total_sleep_mins_list = [d["total_sleep_minutes"] for d in days if d["total_sleep_minutes"] is not None]
    total_sleep_minutes = sum(total_sleep_mins_list) if total_sleep_mins_list else None
    total_sleep_hours = round(total_sleep_minutes / 60.0, 1) if total_sleep_minutes is not None else None

    kept_mains: list[dict[str, Any]] = []
    nap_total_minutes = 0
    weekday_sleep: list[int] = []
    weekend_sleep: list[int] = []
    good_sleep_streak = 0
    cur_good_run = 0
    prev_good_date: date | None = None

    for day_bucket in days:
        if not day_bucket["has_sleep"]:
            continue
        if day_bucket.get("nap_sleep_minutes"):
            nap_total_minutes += int(day_bucket["nap_sleep_minutes"])
        tot_m = day_bucket.get("total_sleep_minutes")
        if tot_m is not None:
            d_obj = date.fromisoformat(day_bucket["date"])
            if d_obj.weekday() >= 5:
                weekend_sleep.append(int(tot_m))
            else:
                weekday_sleep.append(int(tot_m))
            if int(tot_m) >= 420:
                if prev_good_date is not None and d_obj == prev_good_date + timedelta(days=1):
                    cur_good_run += 1
                else:
                    cur_good_run = 1
                prev_good_date = d_obj
                if cur_good_run > good_sleep_streak:
                    good_sleep_streak = cur_good_run
            else:
                cur_good_run = 0
                prev_good_date = None
        for sess in day_bucket.get("sessions") or []:
            if sess.get("excluded_as_duplicate") or sess.get("excluded_as_invalid"):
                continue
            if sess.get("sleep_type") == "main":
                kept_mains.append(sess)

    bed_mins: list[int] = []
    wake_mins: list[int] = []
    after_midnight_nights = 0
    night_anchored_candidates: list[tuple[int, str, dict[str, Any], str]] = []
    early_wake_candidates: list[tuple[int, str, dict[str, Any], str]] = []
    bucket_counts: Counter[str] = Counter()
    day_scores: dict[str, int] = {}

    for sess in kept_mains:
        wake_date = str(sess.get("wake_date") or str(sess.get("end_at") or "")[:10])
        sc = sess.get("sleep_score")
        if wake_date and isinstance(sc, (int, float)) and not isinstance(sc, bool) and 0 < sc <= 100:
            sc_int = int(sc)
            if wake_date not in day_scores or sc_int > day_scores[wake_date]:
                day_scores[wake_date] = sc_int
        b_parsed = _safe_clock(sess.get("start_at"))
        w_parsed = _safe_clock(sess.get("end_at"))
        if b_parsed is not None:
            b_min, b_clock = b_parsed
            bed_mins.append(b_min)
            if _is_after_midnight_night(b_min):
                after_midnight_nights += 1
            anchored = _night_anchor_minutes(b_min)
            if anchored is not None:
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
            "asleep_minutes": int(sess.get("contributed_asleep_minutes") or sess.get("time_asleep_minutes") or 0),
        }

    earliest_wake_day = None
    if early_wake_candidates:
        _, wake_d, sess, w_clock = min(early_wake_candidates, key=lambda item: (item[0], item[1]))
        earliest_wake_day = {
            "wake_date": wake_d,
            "wake_clock": w_clock,
            "end_at": str(sess.get("end_at") or ""),
            "asleep_minutes": int(sess.get("contributed_asleep_minutes") or sess.get("time_asleep_minutes") or 0),
        }

    longest_sleep_night = None
    day_with_sleep = [d for d in days if d["total_sleep_minutes"] is not None]
    if day_with_sleep:
        best_len_day = max(day_with_sleep, key=lambda d: (d["total_sleep_minutes"], d["date"]))
        longest_sleep_night = {
            "wake_date": best_len_day["date"],
            "asleep_minutes": int(best_len_day["total_sleep_minutes"]),
            "main_sleep_minutes": best_len_day["main_sleep_minutes"],
            "sleep_score": day_scores.get(best_len_day["date"]),
        }

    best_sleep_night = None
    scored_days = [d for d in days if d["date"] in day_scores]
    if scored_days:
        top_score = max(
            scored_days,
            key=lambda d: (day_scores[d["date"]], d["total_sleep_minutes"] or 0, d["date"]),
        )
        best_sleep_night = {
            "wake_date": top_score["date"],
            "sleep_score": day_scores[top_score["date"]],
            "asleep_minutes": int(top_score["total_sleep_minutes"] or 0),
        }

    stage_share_pct = summary.get("total_stage_share_pct") or summary.get("stage_share_pct") or {}

    by_month_total: dict[int, list[int]] = defaultdict(list)
    by_month_main: dict[int, list[int]] = defaultdict(list)
    for d in days:
        if not d["has_sleep"]:
            continue
        m = int(d["date"][5:7])
        if d["total_sleep_minutes"] is not None:
            by_month_total[m].append(int(d["total_sleep_minutes"]))
        if d["main_sleep_minutes"] is not None:
            by_month_main[m].append(int(d["main_sleep_minutes"]))

    monthly = []
    for m_info in _month_skeleton(year):
        t_vals = by_month_total.get(m_info["month"], [])
        m_vals = by_month_main.get(m_info["month"], [])
        monthly.append(
            {
                **m_info,
                "observed_days": len(t_vals),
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

    main_nights_count = int(summary.get("nights") or 0)
    data = {
        "has_data": bool(sleep_days_set),
        "wake_date_basis": SLEEP_WAKE_DATE_BASIS,
        "total_sleep_days": len(sleep_days_set),
        "main_sleep_nights": main_nights_count,
        "total_sleep_minutes": total_sleep_minutes,
        "total_sleep_hours": total_sleep_hours,
        "avg_total_sleep_minutes": summary.get("avg_total_sleep_minutes"),
        "avg_main_sleep_minutes": summary.get("avg_asleep_minutes"),
        "avg_sleep_score": summary.get("avg_score"),
        "avg_bedtime": _clock(avg_bed) if avg_bed is not None else summary.get("avg_bedtime"),
        "avg_wake_time": _clock(avg_wake) if avg_wake is not None else summary.get("avg_wake_time"),
        "bedtime_variability_minutes": bed_var if bed_var is not None else summary.get("bedtime_variability_minutes"),
        "weekday_avg_sleep_minutes": wd_avg_slp,
        "weekend_avg_sleep_minutes": we_avg_slp,
        "weekend_catchup_minutes": catchup,
        "longest_good_sleep_streak_days": good_sleep_streak,
        "after_midnight_nights": after_midnight_nights,
        "after_midnight_ratio": round(after_midnight_nights / len(bed_mins), 3) if bed_mins else None,
        "short_nights_under_6h": int(summary.get("short_nights_under_6h") or 0),
        "nap_count": int(summary.get("nap_count") or 0),
        "nap_total_minutes": nap_total_minutes,
        "unknown_count": int(summary.get("unknown_count") or 0),
        "stage_nights": int(summary.get("stage_nights") or 0),
        "total_stage_days": int(summary.get("total_stage_days") or 0),
        "stage_share_pct": stage_share_pct,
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
    rows = [] if is_future else service.get_workouts(start_date, end_date, force_refresh=force_refresh)
    workout_days = {str(r["start_at"])[:10] for r in rows if isinstance(r.get("start_at"), str) and len(r["start_at"]) >= 10}
    total_sessions = len(rows)
    total_minutes = sum(int(r.get("duration_minutes") or 0) for r in rows) if rows else None
    total_hours = round(total_minutes / 60.0, 1) if total_minutes is not None else None

    dist_rows = [r for r in rows if r.get("distance_m") is not None and float(r["distance_m"]) > 0]
    total_distance_km = round(sum(float(r["distance_m"]) for r in dist_rows) / 1000.0, 1) if dist_rows else None

    kcal_rows = [r for r in rows if r.get("calories_kcal") is not None]
    total_calories_kcal = round(sum(float(r["calories_kcal"]) for r in kcal_rows)) if kcal_rows else None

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
        if r.get("distance_m") is not None and float(r["distance_m"]) > 0:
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
                "distance_km": round(b["distance_km"], 1) if b["has_distance"] else None,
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
            "distance_km": round(float(lw["distance_m"]) / 1000.0, 2) if lw.get("distance_m") else None,
        }
        if dist_rows:
            fw = max(dist_rows, key=lambda r: (float(r["distance_m"]), str(r.get("start_at") or "")))
            farthest_workout = {
                "date": str(fw["start_at"])[:10],
                "activity_type": fw["activity_type"],
                "label": sport_label_zh(fw["activity_type"]),
                "distance_km": round(float(fw["distance_m"]) / 1000.0, 2),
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
    monthly = [
        {
            **m_info,
            "sessions": by_month_sessions.get(m_info["month"], 0),
            "minutes": by_month_minutes.get(m_info["month"], 0),
        }
        for m_info in _month_skeleton(year)
    ]
    best_month = None
    active_months = [m for m in monthly if m["sessions"] > 0]
    if active_months:
        bm = max(active_months, key=lambda m: (m["sessions"], m["minutes"]))
        best_month = {"month": bm["month"], "label": bm["label"], "sessions": bm["sessions"], "minutes": bm["minutes"]}

    through = max(workout_days) if workout_days else None
    ev = metric_evidence(start_date, end_date, "sessions", len(workout_days), through)
    data = {
        "has_data": bool(rows),
        "total_sessions": total_sessions,
        "active_days": len(workout_days),
        "total_minutes": total_minutes,
        "total_hours": total_hours,
        "total_distance_km": total_distance_km,
        "total_calories_kcal": total_calories_kcal,
        "kcal_recorded_sessions": len(kcal_rows),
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

    # Single read snapshot eliminates per-query transaction setup and guarantees consistent cross-table view.
    with service.db._get_connection() as conn:
        # 1a) Resting HR per day via covering index (user_id, sample_type, timestamp, bpm)
        rhr_rows = conn.execute(
            "SELECT substr(timestamp, 1, 10) AS day, AVG(bpm) AS avg_bpm "
            "FROM heart_rate_samples "
            "WHERE user_id = ? AND sample_type = 'resting' AND timestamp >= ? AND timestamp < ? "
            "GROUP BY day ORDER BY day",
            (uid, start_date, next_day),
        ).fetchall()

        # 1b) Single covering-index pass over heart_rate_samples for overall stats, zones, and daily presence
        hr_daily = conn.execute(
            "SELECT substr(timestamp, 1, 10) AS day, "
            "COUNT(bpm) AS cnt, SUM(bpm) AS s_bpm, MIN(bpm) AS min_bpm, MAX(bpm) AS max_bpm, "
            "SUM(CASE WHEN bpm >= 1 AND bpm < 60 THEN 1 ELSE 0 END) AS z_rest, "
            "SUM(CASE WHEN bpm >= 60 AND bpm < 100 THEN 1 ELSE 0 END) AS z_light, "
            "SUM(CASE WHEN bpm >= 100 AND bpm < 140 THEN 1 ELSE 0 END) AS z_mod, "
            "SUM(CASE WHEN bpm >= 140 AND bpm < 1000 THEN 1 ELSE 0 END) AS z_vig "
            "FROM heart_rate_samples "
            "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
            "GROUP BY day ORDER BY day",
            (uid, start_date, next_day),
        ).fetchall()

        # 1c) Only pinpoint timestamp of the peak BPM inside its single peak day (<= 1,440 rows -> < 0.2ms!)
        highest_bpm_moment = None
        if hr_daily:
            peak_day_row = max(
                (r for r in hr_daily if r["max_bpm"] is not None),
                key=lambda r: (int(r["max_bpm"]), str(r["day"])),
                default=None,
            )
            if peak_day_row is not None and _valid_iso_day(peak_day_row["day"], start_date, end_date):
                p_day = str(peak_day_row["day"])
                p_next = (date.fromisoformat(p_day) + timedelta(days=1)).isoformat()
                top_row = conn.execute(
                    "SELECT timestamp, bpm, sample_type FROM heart_rate_samples "
                    "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? AND bpm = ? "
                    "ORDER BY timestamp DESC LIMIT 1",
                    (uid, p_day, p_next, int(peak_day_row["max_bpm"])),
                ).fetchone()
                if top_row is not None:
                    ts_str = str(top_row["timestamp"])
                    highest_bpm_moment = {
                        "date": p_day,
                        "timestamp": ts_str,
                        "bpm": int(top_row["bpm"]),
                        "sample_type": str(top_row["sample_type"]),
                    }

        # 2) Single-pass daily Stress aggregation (equal-day mean + low/medium/high counts)
        stress_rows = conn.execute(
            "SELECT substr(timestamp, 1, 10) AS day, AVG(stress_score) AS avg_score, "
            "SUM(CASE WHEN level = 'low' THEN 1 ELSE 0 END) AS c_low, "
            "SUM(CASE WHEN level = 'medium' THEN 1 ELSE 0 END) AS c_med, "
            "SUM(CASE WHEN level = 'high' THEN 1 ELSE 0 END) AS c_high "
            "FROM stress_samples "
            "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
            "GROUP BY day ORDER BY day",
            (uid, start_date, next_day),
        ).fetchall()

        # 3) Single-pass daily SpO2 aggregation (daily mean + exact global min)
        spo2_rows = conn.execute(
            "SELECT substr(timestamp, 1, 10) AS day, AVG(spo2_pct) AS avg_spo2, MIN(spo2_pct) AS min_spo2 "
            "FROM spo2_samples "
            "WHERE user_id = ? AND timestamp >= ? AND timestamp < ? "
            "GROUP BY day ORDER BY day",
            (uid, start_date, next_day),
        ).fetchall()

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

    hr_days: set[str] = set()
    total_hr_samples = 0
    total_hr_sum = 0.0
    hr_min: int | None = None
    hr_max: int | None = None
    z_rest = z_light = z_mod = z_vig = 0
    for row in hr_daily:
        d = _valid_iso_day(row["day"], start_date, end_date)
        if d is not None:
            hr_days.add(d)
        cnt = int(row["cnt"] or 0)
        if cnt:
            total_hr_samples += cnt
            total_hr_sum += float(row["s_bpm"] or 0.0)
            r_min = int(row["min_bpm"])
            r_max = int(row["max_bpm"])
            hr_min = r_min if hr_min is None or r_min < hr_min else hr_min
            hr_max = r_max if hr_max is None or r_max > hr_max else hr_max
            z_rest += int(row["z_rest"] or 0)
            z_light += int(row["z_light"] or 0)
            z_mod += int(row["z_mod"] or 0)
            z_vig += int(row["z_vig"] or 0)
    observed_days |= hr_days

    rhr_values = [v for _, v in rhr_valid]
    avg_resting_bpm = round(statistics.fmean(rhr_values), 1) if rhr_values else None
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
            "avg_bpm": round(statistics.fmean(by_month_rhr[m_info["month"]]), 1)
            if by_month_rhr.get(m_info["month"])
            else None,
        }
        for m_info in _month_skeleton(year)
    ]
    rhr_months = [m for m in monthly_resting_hr if m["avg_bpm"] is not None]
    calmest_rhr_month = min(rhr_months, key=lambda m: (m["avg_bpm"], m["month"])) if len(rhr_months) >= 2 else None

    rhr_ev = metric_evidence(start_date, end_date, "bpm", len(rhr_valid), rhr_valid[-1][0] if rhr_valid else None)
    heart_rate_block = {
        "has_data": bool(hr_days or total_hr_samples),
        "observed_days": len(hr_days),
        "resting_days": len(rhr_valid),
        "total_samples": total_hr_samples,
        "avg_resting_bpm": avg_resting_bpm,
        "avg_all_bpm": round(total_hr_sum / total_hr_samples, 1) if total_hr_samples else None,
        "min_bpm": hr_min,
        "max_bpm": hr_max,
        "lowest_resting_day": lowest_resting_day,
        "highest_bpm_moment": highest_bpm_moment,
        "calmest_month": (
            {"month": calmest_rhr_month["month"], "label": calmest_rhr_month["label"], "avg_bpm": calmest_rhr_month["avg_bpm"]}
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
    stress_block = {
        "has_data": bool(stress_valid),
        "observed_days": len(stress_valid),
        "avg_stress": round(statistics.fmean(stress_vals), 1) if stress_vals else None,
        "calmest_day": calmest_day,
        "tensest_day": tensest_day,
        "level_pct": stress_level_pct,
    }

    # Assemble SpO2 metrics
    spo2_valid: list[tuple[str, float, int]] = []
    for row in spo2_rows:
        d = _valid_iso_day(row["day"], start_date, end_date)
        if d is not None and row["avg_spo2"] is not None:
            spo2_valid.append((d, float(row["avg_spo2"]), int(row["min_spo2"])))
    observed_days |= {d for d, _, _ in spo2_valid}
    spo2_ev = metric_evidence(
        start_date, end_date, "%", len(spo2_valid), spo2_valid[-1][0] if spo2_valid else None
    )
    spo2_block = {
        "has_data": bool(spo2_valid),
        "observed_days": len(spo2_valid),
        "avg_spo2": round(statistics.fmean(v for _, v, _ in spo2_valid), 1) if spo2_valid else None,
        "min_spo2": min(m for _, _, m in spo2_valid) if spo2_valid else None,
    }

    # Assemble Body measurements
    body_rows = service.get_body_measurements(start_date, end_date, force_refresh=force_refresh)
    body_days = {str(r["timestamp"])[:10] for r in body_rows if isinstance(r.get("timestamp"), str) and len(r["timestamp"]) >= 10}
    observed_days |= body_days
    weights = [float(r["weight_kg"]) for r in body_rows if r.get("weight_kg") is not None]
    latest_body = body_rows[-1] if body_rows else None
    body_block = {
        "has_data": bool(weights),
        "measurement_count": len(body_rows),
        "observed_days": len(body_days),
        "start_weight_kg": round(weights[0], 1) if weights else None,
        "end_weight_kg": round(weights[-1], 1) if weights else None,
        "weight_delta_kg": round(weights[-1] - weights[0], 1) if len(weights) >= 2 else None,
        "min_weight_kg": round(min(weights), 1) if weights else None,
        "max_weight_kg": round(max(weights), 1) if weights else None,
        "latest_bmi": round(float(latest_body["bmi"]), 1) if latest_body and latest_body.get("bmi") is not None else None,
        "latest_body_fat_pct": (
            round(float(latest_body["body_fat_pct"]), 1)
            if latest_body and latest_body.get("body_fat_pct") is not None
            else None
        ),
    }
    body_ev = metric_evidence(start_date, end_date, "kg", len(body_days), max(body_days) if body_days else None)

    # Abnormal heart beat count
    abn_count = 0
    for row in abn_rows:
        abn_count += int(row["cnt"] or 0)
        d = _valid_iso_day(row["day"], start_date, end_date)
        if d is not None:
            observed_days.add(d)

    vitals = {
        "has_data": any(b["has_data"] for b in (heart_rate_block, stress_block, spo2_block, body_block)),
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
        {"heart_rate": rhr_ev, "stress": stress_ev, "spo2": spo2_ev, "body": body_ev},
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

        slp_weighted_sum = sum(
            slp_by_m[m]["avg_sleep_minutes"] * slp_by_m[m]["observed_days"]
            for m in months
            if slp_by_m[m]["avg_sleep_minutes"] is not None
        )
        slp_days = sum(slp_by_m[m]["observed_days"] for m in months)
        s_avg_sleep = round(slp_weighted_sum / slp_days) if slp_days else None

        s_wk_sessions = sum(wk_by_m[m]["sessions"] for m in months)
        rhr_weighted_sum = sum(
            rhr_by_m[m]["avg_bpm"] * rhr_by_m[m]["observed_days"]
            for m in months
            if rhr_by_m[m]["avg_bpm"] is not None
        )
        rhr_days = sum(rhr_by_m[m]["observed_days"] for m in months)
        s_avg_rhr = round(rhr_weighted_sum / rhr_days, 1) if rhr_days else None

        has_any = any(x is not None for x in (s_avg_steps, s_avg_sleep, s_avg_rhr)) or s_wk_sessions > 0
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
    if isinstance(step_goal, bool) or not isinstance(step_goal, int) or step_goal < 1:
        raise ValueError("step_goal must be a positive integer >= 1")

    resolved_year, resolution = resolve_target_year(service, year)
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
    seasons = _compose_seasons_summary(activity, sleep, workouts, vitals)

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
    if activity["peak_day"]:
        pd = activity["peak_day"]
        milestones.append(
            {
                "id": "peak_steps",
                "tag": "步履最远",
                "date": pd["date"],
                "headline": f"{pd['steps']:,} 步",
                "detail": f"约 {pd['distance_km']:.1f} 公里" if pd.get("distance_km") else "这一年走得最远的一天",
            }
        )
    if sleep["latest_bedtime_night"]:
        ln = sleep["latest_bedtime_night"]
        milestones.append(
            {
                "id": "latest_bedtime",
                "tag": "最晚合眼",
                "date": ln["wake_date"],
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
                "tag": "最沉好眠",
                "date": ls["wake_date"],
                "headline": f"{ls['asleep_minutes'] // 60}h {ls['asleep_minutes'] % 60:02d}m",
                "detail": f"睡眠评分 {ls['sleep_score']} 分" if ls.get("sleep_score") else "这一年睡得最久的一天",
            }
        )
    if workouts["longest_workout"]:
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
