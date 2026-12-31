"""Analytics on top of the local database: reports, records, gaps, overview."""

import math
import statistics
from datetime import date, datetime, timedelta
from typing import Any

from mi_fitness_mcp.cache import _clone, cache_enabled, local_today_str, readonly_cache_reads
from mi_fitness_mcp.constants import (
    ANOMALY_SERIES,
    BASELINE_SERIES,
    DEVIATION_RULES,
    HEALTH_CONTEXT_METRICS,
    METRIC_UNITS,
    REPORT_CHARTS,
    SERIES_METRICS,
    SINGLE_DAY_FACTOR,
)
from mi_fitness_mcp.services.query_service import (
    QueryService,
    _combine,
    _date,
    _day,
    _pct_change,
    _quality_label,
    _round,
    _validate_range,
    aggregate_sleep_stages,
    metric_evidence,
    workout_cutoff,
    workout_evidence,
    workout_total,
)
from mi_fitness_mcp.services.sleep_metrics import (
    SLEEP_WAKE_DATE_BASIS,
    _aggregate_sleep_days_bundle,
    empty_sleep_day,
    normalize_is_nap,
    summarize_sleep_days,
)
from mi_fitness_mcp.storage import validate_date
from mi_fitness_mcp.storage.queries import _next_day, timestamp_key
from mi_fitness_mcp.storage.schema import TABLES
from mi_fitness_mcp.storage.sleep import select_main_sleep

DEFAULT_GAP_TYPES = ("daily_activity", "heart_rate", "sleep", "spo2", "stress")
DEFAULT_CONTEXT_METRICS = ("sleep", "steps", "heart_rate", "stress", "spo2")
ALL_TIME = ("1970-01-01", "2100-01-01")
_CHART_GROUP = {"steps": "steps", "sleep_minutes": "sleep", "avg_heart_rate": "heart_rate",
                "workout_minutes": "workouts"}


_SAMPLED_MEANS = {"avg_sleep_minutes", "avg_heart_rate", "avg_resting_heart_rate",
                  "avg_spo2", "min_spo2", "avg_stress"}


def _valid_iso_day(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _deviation_level(name: str, values: list[float], prior: float) -> tuple[str | None, int]:
    """Require a window-level change plus two supporting days or one large observation."""
    rule = DEVIATION_RULES[name]
    limits = []
    if "percent" in rule:
        limits.append(prior * rule["percent"] / 100)
    if "absolute" in rule:
        limits.append(rule["absolute"])
    limit = min(limits) if rule.get("either") else max(limits)
    delta = statistics.fmean(values) - prior
    if abs(delta) < limit or rule["direction"] not in ("both", "up" if delta > 0 else "down"):
        return None, 0
    aligned = [(v - prior) * (1 if delta > 0 else -1) for v in values]
    count = sum(v >= limit for v in aligned)
    if abs(delta) >= limit * SINGLE_DAY_FACTOR and max(aligned) >= limit * SINGLE_DAY_FACTOR:
        return "large", count
    return ("repeated" if count >= 2 else None), count


def _comparable(key: str, ev: dict) -> bool:
    cov = ev["coverage"]
    if cov.get("future_days") or ev.get("field_coverage", {}).get("missing_records"):
        return False
    if key == "weight_kg_end":
        return cov["observed_days"] > 0
    closed = cov.get("denominator_days", cov["days_in_range"])
    if key == "avg_sleep_minutes" and ev["includes_in_progress_day"] and ev.get("sleep_scope", "main") == "main":
        closed += 1  # The wake date can still be in progress, the recorded main night is complete.
    if not closed:
        return False
    observed = closed - cov["missing_days"]
    if key in _SAMPLED_MEANS:
        return observed >= min(7, max(3, (closed + 1) // 2))
    return observed == closed


def _rich_evidence(
    start: str,
    end: str,
    unit: str,
    observed_days: int,
    data_through: str | None,
    *,
    source: str | None = "device_recorded",
    sample_count: int | None = None,
) -> dict[str, Any]:
    ev = metric_evidence(start, end, unit, observed_days, data_through)
    if source is not None:
        ev["source"] = source if observed_days else "none"
    if sample_count is not None:
        ev["sample_count"] = sample_count
    return ev


def _step_stats(activity: list[dict[str, Any]], start: str, end: str) -> dict[str, Any]:
    observed = [row for row in activity if row["steps"] is not None]
    values = [row["steps"] for row in observed]
    through = observed[-1]["date"] if observed else None
    coverage = metric_evidence(start, end, "steps", len(values), through)["coverage"]
    return {
        "total_steps": sum(values) if values else None,
        "avg_steps": round(statistics.fmean(values)) if values else None,
        "best_steps": max(values, default=None),
        "days_with_data": len(values),
        "missing_days": coverage["missing_days"],
        "data_through": through,
    }


def _previous_period(start: str, days: int) -> dict[str, str]:
    first = date.fromisoformat(start)
    if first.toordinal() <= days:
        raise ValueError("date range is out of supported bounds")
    return {
        "start_date": (first - timedelta(days=days)).isoformat(),
        "end_date": (first - timedelta(days=1)).isoformat(),
    }


def _minutes_of_day(iso: str) -> int:
    dt = datetime.fromisoformat(iso)
    return dt.hour * 60 + dt.minute


def _clock(minutes: float) -> str:
    total = round(minutes) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def _circular_mean_minutes(values: list[int]) -> float:
    """Circular mean on a 24-hour clock (minutes in [0, 1440))."""
    two_pi = 2.0 * math.pi
    sin_sum = sum(math.sin(two_pi * m / 1440.0) for m in values)
    cos_sum = sum(math.cos(two_pi * m / 1440.0) for m in values)
    if math.hypot(sin_sum, cos_sum) < 1e-9:
        # A zero resultant has no circular mean; use an order-independent convention.
        return float(statistics.median(values))
    return (math.atan2(sin_sum, cos_sum) * 1440.0 / two_pi) % 1440.0


class AnalyticsService(QueryService):
    """QueryService plus derived insights. Same constructor, same data scope."""

    @staticmethod
    def _summarize_sleep_sessions(
        sessions: list[dict[str, Any]], *, include_daily: bool = False, overlap_excluded: int | None = None,
    ) -> dict[str, Any]:
        if not sessions:
            return {"nights": 0, "daily": []} if include_daily else {"nights": 0}
        if overlap_excluded is None:
            original_count = len(sessions)
            sessions = select_main_sleep(sessions)
            overlap_excluded = original_count - len(sessions)
        stage_days = set()
        stage_minutes: dict[str, int] = {}
        for session in sessions:
            for stage in session.get("stages") or []:
                stage_days.add(session["end_at"][:10])
                name = stage["stage"]
                stage_minutes[name] = stage_minutes.get(name, 0) + stage["minutes"]
        staged = sum(stage_minutes.values())
        bed_mins: list[int] = []
        wake_mins: list[int] = []
        for s in sessions:
            try:
                b, w = _minutes_of_day(s["start_at"]), _minutes_of_day(s["end_at"])
            except (TypeError, ValueError):
                continue
            bed_mins.append(b)
            wake_mins.append(w)
        avg_bed = _circular_mean_minutes(bed_mins) if bed_mins else None
        avg_wake = _circular_mean_minutes(wake_mins) if wake_mins else None
        bed_offsets = (
            [((m - avg_bed + 720.0) % 1440.0) - 720.0 for m in bed_mins]
            if avg_bed is not None
            else []
        )
        scores = [
            s["sleep_score"]
            for s in sessions
            if isinstance(s.get("sleep_score"), (int, float))
            and not isinstance(s.get("sleep_score"), bool)
            and math.isfinite(s["sleep_score"])
            and 0 <= s["sleep_score"] <= 100
        ]
        # Single pass over sessions for both asleep and duration daily means.
        asleep_nights: dict[str, list[float]] = {}
        duration_nights: dict[str, list[float]] = {}
        for session in sessions:
            end_at = session.get("end_at")
            if not isinstance(end_at, str) or len(end_at) < 10:
                continue
            day_key = end_at[:10]
            val_a = session.get("time_asleep_minutes")
            if not isinstance(val_a, bool) and isinstance(val_a, (int, float)) and math.isfinite(val_a) and val_a >= 0:
                asleep_nights.setdefault(day_key, []).append(val_a)
            val_d = session.get("duration_minutes")
            if not isinstance(val_d, bool) and isinstance(val_d, (int, float)) and math.isfinite(val_d) and val_d >= 0:
                duration_nights.setdefault(day_key, []).append(val_d)
        nightly = {day: round(sum(v) / len(v)) for day, v in asleep_nights.items()}
        dur_nightly = {day: round(sum(v) / len(v)) for day, v in duration_nights.items()} if nightly else {}
        return {
            "nights": len(nightly),
            **({"daily": [{"date": d, "value": v} for d, v in sorted(nightly.items())]} if include_daily else {}),
            "stage_nights": len(stage_days),
            "overlap_excluded": overlap_excluded,
            "aggregation": REPORT_CHARTS["sleep_minutes"],
            "avg_asleep_minutes": round(statistics.fmean(nightly.values())) if nightly else None,
            "avg_duration_minutes": round(statistics.fmean(dur_nightly.values())) if dur_nightly else None,
            "avg_score": _round(statistics.fmean(scores)) if scores else None,
            "avg_bedtime": _clock(avg_bed) if avg_bed is not None else None,
            "avg_wake_time": _clock(avg_wake) if avg_wake is not None else None,
            "bedtime_variability_minutes": round(statistics.pstdev(bed_offsets)) if bed_offsets else None,
            "stage_share_pct": (
                {n: round(m / staged * 100, 1) for n, m in stage_minutes.items()} if staged else {}
            ),
            "short_nights_under_6h": sum(v < 360 for v in nightly.values()),
        }

    def _sleep_padded_bounds(self, start_date: str, end_date: str) -> tuple[str, str]:
        start_dt = date.fromisoformat(start_date)
        end_dt = date.fromisoformat(end_date)
        # Offsets span up to 26h (-12 to +14) plus overnight sleep up to 24h -> +/-2 days keeps dedup window-invariant.
        pad_start = (start_dt - timedelta(days=2)).isoformat() if start_dt.toordinal() > 2 else date.min.isoformat()
        pad_end = (end_dt + timedelta(days=2)).isoformat() if end_dt.toordinal() <= date.max.toordinal() - 2 else date.max.isoformat()
        return pad_start, pad_end

    def get_sleep_summary(
        self,
        start_date: str,
        end_date: str,
        *,
        force_refresh: bool = False,
        include_daily: bool = False,
        include_timeline: bool = False,
    ) -> dict[str, Any]:
        """Unified sleep summary: main sleep (legacy fields) + all-day total, naps, unknown, and dedup stats."""
        validate_date(start_date, "start_date")
        validate_date(end_date, "end_date")
        if start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        through = min(end_date, local_today_str())

        def _compute() -> dict[str, Any]:
            if start_date > through:
                return summarize_sleep_days(
                    [],
                    start_date=start_date,
                    end_date=end_date,
                    include_daily=include_daily,
                    include_timeline=include_timeline,
                    main_summary_builder=self._summarize_sleep_sessions,
                )
            pad_start, pad_end = self._sleep_padded_bounds(start_date, through)
            with readonly_cache_reads():
                all_sessions = self.get_sleep_sessions(
                    pad_start, pad_end, include_naps=True, compact_stages=False, force_refresh=force_refresh
                )
            return summarize_sleep_days(
                all_sessions,
                start_date=start_date,
                end_date=through,
                include_daily=include_daily,
                include_timeline=include_timeline,
                main_summary_builder=self._summarize_sleep_sessions,
            )

        with self._pin_cache_version():
            return self._cached(
                "sleep_summary",
                {"s": start_date, "e": end_date, "daily": include_daily, "tl": include_timeline},
                end_date,
                _compute,
                force_refresh=force_refresh,
            )

    def get_period_report(
        self, start_date: str, end_date: str, *, force_refresh: bool = False, for_dashboard: bool = False,
        chart_metric: str | None = None, metrics: list[str] | None = None, compare: bool = True,
        sleep_scope: str = "main",
    ) -> dict[str, Any]:
        """Read only requested groups. A single chart also scopes its report by default."""
        if sleep_scope not in ("main", "total"):
            raise ValueError("sleep_scope must be 'main' or 'total'")
        start = date.fromisoformat(validate_date(start_date, "start_date"))
        end = date.fromisoformat(validate_date(end_date, "end_date"))
        length = (end - start).days + 1
        limit = 366 if chart_metric else 3660
        if not 1 <= length <= limit:
            raise ValueError(f"period must contain 1–{limit} days")
        if chart_metric is not None and chart_metric not in (*REPORT_CHARTS, "all"):
            raise ValueError("unsupported chart_metric")
        group = _CHART_GROUP.get(chart_metric)
        all_activity = metrics is None and group is None
        if metrics is None:
            metrics = [group] if group else list(HEALTH_CONTEXT_METRICS)
        if not metrics or not set(metrics) <= HEALTH_CONTEXT_METRICS.keys() or group and group not in metrics:
            raise ValueError("invalid metrics or chart_metric not selected")
        wanted = tuple(dict.fromkeys(metrics))
        prior = _previous_period(start_date, length) if compare else None
        today = local_today_str()

        def _slice_group_part(source_part: dict[str, Any], groups: tuple[str, ...]) -> dict[str, Any]:
            group_metric_keys = {
                "steps": ("total_steps", "avg_daily_steps", "days_with_activity", "total_distance_km", "total_active_kcal"),
                "sleep": ("avg_sleep_minutes",),
                "heart_rate": ("avg_heart_rate", "avg_resting_heart_rate"),
                "spo2": ("avg_spo2", "min_spo2"),
                "stress": ("avg_stress",),
                "workouts": ("workout_count", "workout_minutes", "workout_kcal"),
                "weight": ("weight_kg_start", "weight_kg_end", "weight_kg_change"),
            }
            group_cov_keys = {
                "steps": ("steps_days", "steps_missing_days", "steps_data_through", "activity_days"),
                "sleep": ("sleep_days",),
                "heart_rate": ("heart_rate_samples", "resting_heart_rate_samples", "heart_rate_days", "resting_heart_rate_days"),
                "spo2": ("spo2_samples", "spo2_days"),
                "stress": ("stress_samples", "stress_days"),
                "workouts": ("workout_synced_days", "workout_recorded_days", "workout_kcal_records"),
                "weight": (),
            }
            m_keys = {k for g in groups for k in group_metric_keys.get(g, ())}
            c_keys = {k for g in groups for k in group_cov_keys.get(g, ())}
            return {
                "metrics": {k: v for k, v in source_part["metrics"].items() if k in m_keys},
                "evidence": {k: v for k, v in source_part["evidence"].items() if k in m_keys},
                "coverage": {k: v for k, v in source_part["coverage"].items() if k in c_keys},
            }

        def _compute() -> dict[str, Any]:
            options = {"wanted": wanted, "activity": all_activity, "force_refresh": force_refresh, "sleep_scope": sleep_scope}
            current = self._period_metrics(start_date, end_date, **options, daily_samples=for_dashboard)
            cov = {"current": current["coverage"]}
            result = {**current, "coverage": cov, "change_pct": {},
                      "period": {"start_date": start_date, "end_date": end_date, "days": length}}
            if prior:
                previous = self._period_metrics(**prior, **options, summary=False)
                cov["previous"] = previous["coverage"]
                suppressed = {}
                if chart_metric == "all":
                    result["previous_evidence"] = previous["evidence"]
                result.update(previous_period=prior, previous_metrics=previous["metrics"],
                              change_pct_suppressed=suppressed)
                # Compare the same positions in both original windows. Never divide a
                # partial day by a full day, even if today's observation is missing.
                blocked = "future_days" if end_date > today else None
                trim = int(end_date == today)
                trims = dict.fromkeys(wanted, trim)
                if "weight" in trims:
                    trims["weight"] = 0
                if (
                    "sleep" in trims
                    and sleep_scope == "main"
                    and current["evidence"]["avg_sleep_minutes"]["includes_in_progress_day"]
                ):
                    trims["sleep"] = 0
                if "workouts" in trims and not blocked:
                    trims["workouts"] = max(0, (end - workout_cutoff()).days)
                left, right = current, previous
                unavailable = set()
                if not blocked and any(trims.values()):
                    left, right = ({k: {} for k in ("metrics", "evidence", "coverage")} for _ in range(2))
                    windows = {}
                    for skip in sorted(set(trims.values())):
                        groups = tuple(k for k in wanted if trims[k] == skip)
                        if skip >= length:
                            if "workouts" in groups:
                                unavailable.update(("workout_count", "workout_minutes", "workout_kcal"))
                            continue
                        pair = {}
                        for field, first, target, reuse_src in (
                            ("period", start, left, current),
                            ("previous_period", start - timedelta(days=length), right, previous),
                        ):
                            bounds = {"start_date": first.isoformat(),
                                      "end_date": (first + timedelta(days=length - skip - 1)).isoformat()}
                            pair[field] = {**bounds, "days": length - skip}
                            if skip == 0:
                                # Exact same bounds as current/previous: reuse without redundant DB/dedup scans.
                                part = _slice_group_part(reuse_src, groups)
                            else:
                                part = self._period_metrics(
                                    **bounds,
                                    wanted=groups,
                                    activity=all_activity,
                                    force_refresh=force_refresh,
                                    summary=False,
                                    sleep_scope=sleep_scope,
                                )
                            for k in target:
                                target[k].update(part[k])
                        windows[skip] = pair
                    if any(windows):  # A sole untrimmed window (skip=0) uses the displayed dates.
                        primary = trim if trim in windows else next(iter(windows))
                        result["comparison"] = {
                            "basis": "closed_days", **windows[primary],
                            "metrics": left["metrics"], "previous_metrics": right["metrics"],
                            "coverage": {"current": left["coverage"], "previous": right["coverage"]},
                        }
                        if len(windows) > 1:
                            result["comparison"]["metric_periods"] = {
                                name: windows[n] for name, n in trims.items() if n != primary and n in windows
                            }
                    elif not windows:
                        blocked = "no_closed_days"
                    for key in current["metrics"].keys() - left["metrics"].keys():
                        left["metrics"][key] = right["metrics"][key] = None
                for key, value in left["metrics"].items():
                    if key.endswith("_change"):
                        continue
                    old = right["metrics"][key]
                    if key in unavailable:
                        suppressed[key] = "upload_grace"
                    elif blocked or key not in left["evidence"]:
                        suppressed[key] = blocked or "no_closed_days"
                    elif value is None or old is None or not all(
                        _comparable(key, w["evidence"][key]) for w in (left, right)
                    ):
                        suppressed[key] = "insufficient_coverage"
                    elif key == "min_spo2" and (
                        min(left["coverage"]["spo2_days"], right["coverage"]["spo2_days"]) * 4
                        < max(left["coverage"]["spo2_days"], right["coverage"]["spo2_days"]) * 3
                    ):
                        suppressed[key] = "unequal_observation_days"
                    elif not old:
                        suppressed[key] = "zero_baseline"
                    else:
                        result["change_pct"][key] = _pct_change(value, old)
                for name, key in (("steps", "total_steps"), ("activity", "total_distance_km")):
                    if key in left["metrics"]:
                        cov[name + "_comparable"] = not blocked and key in left["evidence"] and all(
                            _comparable(key, w["evidence"][key]) for w in (left, right)
                        )
            return result

        with self._pin_cache_version():
            report = self._cached(
                "period_report", {"s": start_date, "e": end_date, "groups": wanted, "activity": all_activity,
                                  "compare": compare, "prior_ev": chart_metric == "all", "ss": sleep_scope},
                end_date, _compute, force_refresh=force_refresh,
            )
            if chart_metric is None:
                return report
            first = date.fromisoformat(prior["start_date"]) if prior else start
            dates = [(first + timedelta(days=i)).isoformat() for i in range((end - first).days + 1)]
            daily = {}
            for metric, aggregation in REPORT_CHARTS.items():
                if chart_metric not in ("all", metric) or _CHART_GROUP[metric] not in wanted:
                    continue
                series_metric = "total_sleep_minutes" if (metric == "sleep_minutes" and sleep_scope == "total") else metric
                points, _ = self.get_metric_series_with_evidence(series_metric, dates[0], end_date, force_refresh=force_refresh)
                values = {p["date"]: p["value"] for p in points}
                series = [values.get(day) for day in dates]
                daily[metric] = {
                    "unit": METRIC_UNITS[series_metric],
                    "aggregation": "sum_all_sleep_net_by_wake_date" if series_metric == "total_sleep_minutes" else aggregation,
                    "previous": series[:-length], "current": series[-length:],
                }
            return {**report, "daily": daily}

    def _sample_stats(
        self, metric: str, start: str, end: str, *, daily: bool = False, force_refresh: bool = False,
    ) -> dict[str, Any]:
        data_type, column, _ = SERIES_METRICS[metric]
        if metric == "stress":  # Use the same daily means as the personal baseline.
            rows = [
                r for r in self._daily_stats(data_type, column, start, end, force_refresh=force_refresh)
                if _valid_iso_day(r.get("bucket"))
            ]
            return {"count": sum(r["count"] for r in rows), "days": [r["bucket"] for r in rows],
                    "avg": _round(statistics.fmean(r["avg"] for r in rows)) if rows else None}
        if daily and cache_enabled():  # The overview also needs these exact rows for the charts.
            rows = self._daily_stats(data_type, column, start, end, force_refresh=force_refresh)
            count = sum(r["count"] for r in rows)
            return {
                "count": count,
                "min": min((r["min"] for r in rows), default=None),
                "avg": self.db.sample_mean(sum(r["sum"] for r in rows), count),
                "days": [r["bucket"] for r in rows],
            }
        else:  # Avoid calculating hundreds of daily buckets for a single report value.
            rows = self._range_parts(
                f"period:{metric}", start, end,
                lambda a, b: self.db.aggregate(data_type, self.user_id, a, b, column)[0],
                data_type=data_type, force_refresh=force_refresh,
            )
            if len(rows) == 1:
                return rows[0]
            rows = [row for row in rows if row["count"]]
        count = sum(r["count"] for r in rows)
        return {
            "count": count, "min": min((r["min"] for r in rows), default=None),
            "avg": self.db.sample_mean(sum(r["sum"] for r in rows), count),
        }

    def get_dashboard_metrics(self, start: str, end: str) -> dict[str, Any]:
        """Only the three report values displayed next to the overview charts."""
        _validate_range(start, end)
        end = min(end, local_today_str())
        if start > end:
            return {"avg_daily_steps": None, "min_spo2": None, "avg_stress": None}
        steps = _step_stats(self.get_daily_summaries(start, end), start, end)
        return {
            "avg_daily_steps": steps["avg_steps"],
            "min_spo2": self._sample_stats("spo2", start, end, daily=True)["min"],
            "avg_stress": self._sample_stats("stress", start, end, daily=True)["avg"],
        }

    def _period_metrics(
        self, start_date: str, end_date: str, *, wanted: tuple[str, ...], activity: bool,
        daily_samples: bool = False, force_refresh: bool = False, summary: bool = True,
        sleep_scope: str = "main",
    ) -> dict[str, Any]:
        # Device time may be ahead. Restrict every input, not just the coverage denominator.
        uid, start, end = self.user_id, start_date, min(end_date, local_today_str())
        future = start > end
        values, cov, evidence = {}, {}, {}
        result = {"metrics": values, "coverage": cov, "evidence": evidence}

        def put(key, value, unit, days, **meta):
            values[key] = value
            evidence[key] = _rich_evidence(start, end_date, unit, len(days), max(days, default=None), **meta)

        if "steps" in wanted:
            with readonly_cache_reads():
                rows = [] if future else self.get_daily_summaries(start, end, force_refresh=force_refresh)
            stats = _step_stats(rows, start, end_date)
            days = [r["date"] for r in rows if r["steps"] is not None]
            cov.update(steps_days=len(days), steps_missing_days=stats["missing_days"],
                       steps_data_through=stats["data_through"])
            for key, field, unit in (("total_steps", "total_steps", "steps"), ("avg_daily_steps", "avg_steps", "steps/day")):
                values[key] = stats[field]
                evidence[key] = metric_evidence(start, end_date, unit, len(days), stats["data_through"])
            if start < end_date == local_today_str():
                # Use the same daily snapshot as the display average, even when compare is off.
                closed = [r["steps"] for r in rows if r["date"] < end_date and r["steps"] is not None]
                if closed:
                    evidence["avg_daily_steps"]["closed_day_mean"] = round(statistics.fmean(closed))
            put("days_with_activity", sum((r["steps"] or 0) > 0 for r in rows) if days else None, "days", days)
            if activity:
                dates = {r["date"] for r in rows}
                cov["activity_days"] = len(dates)
                dist_rows = [d["distance_m"] for d in rows if d.get("distance_m") is not None]
                kcal_rows = [d["active_kcal"] for d in rows if d.get("active_kcal") is not None]
                dist_dates = {r["date"] for r in rows if r.get("distance_m") is not None}
                kcal_dates = {r["date"] for r in rows if r.get("active_kcal") is not None}
                put("total_distance_km", round(sum(dist_rows) / 1000, 2) if dist_rows else None,
                    "km", dist_dates)
                put("total_active_kcal", round(sum(kcal_rows)) if kcal_rows else None, "kcal", kcal_dates)
        if "sleep" in wanted:
            if future:
                all_sessions: list[dict[str, Any]] = []
            else:
                pad_start, pad_end = self._sleep_padded_bounds(start, end)
                with readonly_cache_reads():
                    all_sessions = self.get_sleep_sessions(
                        pad_start, pad_end, include_naps=True, compact_stages=False, force_refresh=force_refresh
                    )
            sleep_sum = summarize_sleep_days(
                all_sessions,
                start_date=start,
                end_date=end,
                include_daily=True,
                main_summary_builder=self._summarize_sleep_sessions,
            )
            daily_main = {p["date"]: p["value"] for p in sleep_sum.pop("daily", [])}
            daily_total = {p["date"]: p["value"] for p in sleep_sum.pop("daily_total", [])}
            sleep_sum.pop("daily_breakdown", None)
            if sleep_scope == "total":
                chosen_days = daily_total
                mean = sleep_sum["avg_total_sleep_minutes"]
                agg_label = "sum_all_sleep_net_by_wake_date"
            else:
                chosen_days = daily_main
                mean = sleep_sum["avg_asleep_minutes"]
                agg_label = REPORT_CHARTS["sleep_minutes"]
            cov["sleep_days"] = len(chosen_days)
            put("avg_sleep_minutes", mean, "min/night" if sleep_scope == "main" else "min/day", chosen_days)
            evidence["avg_sleep_minutes"].update(
                aggregation=agg_label,
                sleep_scope=sleep_scope,
                wake_date_basis=SLEEP_WAKE_DATE_BASIS,
                overlap_excluded=sleep_sum["overlap_excluded"] if sleep_scope == "main" else sleep_sum["total_overlap_excluded"],
                total_overlap_excluded=sleep_sum["total_overlap_excluded"],
                overlap_uncertain_days=sleep_sum["overlap_uncertain_days"],
                stage_nights=sleep_sum["stage_nights"],
                total_stage_days=sleep_sum["total_stage_days"],
                stage_coverage_ratio=sleep_sum["stage_coverage_ratio"],
                avg_total_sleep_minutes=sleep_sum["avg_total_sleep_minutes"],
                avg_main_sleep_minutes=sleep_sum["avg_asleep_minutes"],
                nap_count=sleep_sum["nap_count"],
                unknown_count=sleep_sum["unknown_count"],
            )
            if summary:
                result["sleep"] = sleep_sum
        if "heart_rate" in wanted:
            heart = [] if future else self._range_parts(
                "period_heart", start, end, lambda a, b: self.db.period_heart_rate_totals(uid, a, b),
                data_type="heart_rate", force_refresh=force_refresh,
            )
            for i, key in enumerate(("heart_rate", "resting_heart_rate")):
                count = cov[key + "_samples"] = sum(r[i + 2] for r in heart)
                if i:
                    rows = [
                        r for r in (
                            self._daily_stats(
                                "heart_rate", "bpm", start, end, is_resting=True, force_refresh=force_refresh,
                            ) if count else []
                        )
                        if _valid_iso_day(r.get("bucket"))
                    ]
                    days = [r["bucket"] for r in rows]
                    value = _combine([r["sum"] / r["count"] for r in rows], "avg") if rows else None
                else:
                    days = self._valid_days_in_range(key, start, end) if count else []
                    value = self.db.sample_mean(sum(r[i] for r in heart), count)
                cov[key + "_days"] = len(days)
                put("avg_" + key, value, "bpm", days, source="resting" if i else "all_samples", sample_count=count)
                evidence["avg_" + key].update(aggregation="mean_of_daily_means" if i else "mean_of_samples",
                                              weighting="day" if i else "sample")
        for key, unit in (("spo2", "%"), ("stress", "score")):
            if key not in wanted:
                continue
            stats = self._sample_stats(key, start, end, daily=daily_samples, force_refresh=force_refresh) if not future else {
                "count": 0, "avg": None, "min": None, "days": [],
            }
            count = cov[key + "_samples"] = stats["count"]
            days = (
                stats["days"]
                if "days" in stats
                else (self._valid_days_in_range(key, start, end) if count else [])
            )
            cov[key + "_days"] = len(days)
            put("avg_" + key, stats["avg"], unit, days, sample_count=count)
            if key == "stress":
                evidence["avg_stress"].update(aggregation="mean_of_daily_means", weighting="day")
            if key == "spo2":
                evidence["avg_spo2"].update(aggregation="mean_of_samples", weighting="sample")
                put("min_spo2", stats["min"], unit, days, sample_count=count)
        if "workouts" in wanted:
            rows, synced = ({}, set()) if future else self._workout_days(start, end, force_refresh=force_refresh)
            grace_synced = False
            if not future and not synced and not rows:
                with self.db._get_connection() as conn:
                    grace_synced = (
                        conn.execute(
                            "SELECT 1 FROM sync_days WHERE user_id=? AND data_type='workouts' AND day BETWEEN ? AND ? LIMIT 1",
                            (uid, start, end),
                        ).fetchone()
                        is not None
                    )
            recorded = set(rows)
            count = sum(r["sessions"] for r in rows.values())
            kcal_count = sum(r["kcal_count"] for r in rows.values())
            cov.update(workout_synced_days=len(synced), workout_recorded_days=len(recorded),
                       workout_kcal_records=kcal_count)
            for key, column, unit in (("workout_count", "sessions", "sessions"),
                                      ("workout_minutes", "duration_minutes", "min"),
                                      ("workout_kcal", "calories_kcal", "kcal")):
                observed = {d: row[column] for d, row in rows.items() if row[column] is not None}
                measured = kcal_count if key == "workout_kcal" else count
                ev = workout_evidence(
                    start, end_date, unit, synced, recorded, set(observed),
                    total=count, measured=measured, grace_synced=grace_synced,
                )
                evidence[key] = ev
                values[key] = workout_total(observed.values(), ev)
        if "weight" in wanted:
            weights = [] if future else [
                w for w in self.db.query("body_measurements", uid, start, end, columns=("timestamp", "weight_kg"))
                if _valid_iso_day(str(w.get("timestamp") or "")[:10])
            ]
            weights.sort(key=lambda r: timestamp_key(r["timestamp"]))
            days = {w["timestamp"][:10] for w in weights}
            put("weight_kg_end", weights[-1]["weight_kg"] if weights else None, "kg", days)
            put("weight_kg_change", round(weights[-1]["weight_kg"] - weights[0]["weight_kg"], 2)
                if len(weights) > 1 else None, "kg", days)
        return result

    def _valid_days_in_range(self, data_type: str, start_date: str, end_date: str) -> list[str]:
        valid: list[str] = []
        for day in self.db.distinct_dates(data_type, self.user_id, start_date, end_date):
            try:
                if date.fromisoformat(day).isoformat() == day and start_date <= day <= end_date:
                    valid.append(day)
            except (TypeError, ValueError):
                continue
        return sorted(set(valid))

    def get_overview(
        self, as_of: str | None = None, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """某天（默认今天）的健康快照：当日数据 + 近 7 天对比 + 最近一次体重。"""
        day = validate_date(as_of or local_today_str(), "as_of")
        try:
            day_dt = _date(day)
            week_start = _day(day_dt - timedelta(days=6))
            sleep_start = _day(day_dt - timedelta(days=1))
        except OverflowError as exc:
            raise ValueError("date is out of supported bounds") from exc

        def _compute() -> dict[str, Any]:
            through = min(day, local_today_str())
            week_days = self.get_daily_summaries(
                week_start, through, force_refresh=force_refresh
            ) if week_start <= through else []
            today = next((d for d in week_days if d["date"] == day), None)
            steps = _step_stats(week_days, week_start, day)

            if day == through:
                pad_start, pad_end = self._sleep_padded_bounds(sleep_start, through)
                with readonly_cache_reads():
                    all_sessions = self.get_sleep_sessions(
                        pad_start, pad_end, include_naps=True, compact_stages=False, force_refresh=force_refresh,
                    )
                day_buckets, selected_mains, _ = _aggregate_sleep_days_bundle(
                    all_sessions, start_date=day, end_date=day, include_timeline=False
                )
                night = next((s for s in reversed(selected_mains) if str(s.get("end_at") or "")[:10] == day), None)
                if night is not None:
                    # Detach night dict from read-only cached session before returning to caller.
                    if night.get("stage_mismatch"):
                        night = {k: v for k, v in night.items() if k != "stages"}
                    else:
                        night = {
                            **night,
                            **({"stages": aggregate_sleep_stages(night["stages"])} if night.get("stages") else {}),
                        }
                sleep_day = day_buckets[0] if day_buckets else empty_sleep_day(day)
                if night is not None and (sleep_day["mixed_timezone_detected"] or sleep_day["overlap_uncertain"]):
                    night = {
                        **night,
                        "mixed_timezone_detected": sleep_day["mixed_timezone_detected"],
                        "overlap_uncertain": sleep_day["overlap_uncertain"],
                    }
            else:
                night = None
                sleep_day = empty_sleep_day(day)

            def latest(data_type: str, column: str, where: dict | None = None) -> Any:
                if week_start > through:
                    return None
                rows = self.db.query_latest(
                    data_type,
                    self.user_id,
                    week_start,
                    through,
                    where=where,
                    columns=("timestamp", column),
                )
                return rows[0][column] if rows else None

            body = self.db.query_latest(
                "body_measurements",
                self.user_id,
                min(ALL_TIME[0], through),
                through,
                columns=("timestamp", "weight_kg", "bmi", "body_fat_pct"),
            )
            evidence = metric_evidence(week_start, day, "steps", steps["days_with_data"], steps["data_through"])
            workouts = self._period_metrics(
                week_start, day, wanted=("workouts",), activity=False, force_refresh=force_refresh,
            )
            return {
                "date": day,
                "today": today,
                "sleep_last_night": night,
                "sleep_summary": sleep_day,
                "resting_heart_rate": latest("heart_rate", "bpm", {"sample_type": "resting"}),
                "latest_heart_rate": latest("heart_rate", "bpm"),
                "latest_spo2": latest("spo2", "spo2_pct"),
                "latest_stress": latest("stress", "stress_score"),
                "latest_weight": body[0] if body else None,
                "evidence": {
                    "avg_steps": {**evidence, "unit": "steps/day"}, "total_steps": evidence,
                    "workouts": workouts["evidence"]["workout_count"],
                },
                "last_7_days": {
                    **steps,
                    "start_date": week_start,
                    "end_date": day,
                    "workouts": workouts["metrics"]["workout_count"],
                },
            }

        with self._pin_cache_version():
            return self._cached(
                "overview",
                {"d": day},
                day,
                _compute,
                force_refresh=force_refresh,
            )

    def get_anomalies(
        self, *, end_date: str | None = None, days: int = 7, metrics: list[str] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Compare observed daily means to a disjoint baseline, not a clinical threshold."""
        if type(days) is not int or not 1 <= days <= 31:
            raise ValueError("days must be 1–31")
        wanted = ["sleep", "steps", "heart_rate"] if metrics is None else list(dict.fromkeys(metrics))
        if not wanted or set(wanted) - ANOMALY_SERIES.keys():
            raise ValueError("metrics must select " + ", ".join(ANOMALY_SERIES))
        today = date.fromisoformat(local_today_str())
        end = date.fromisoformat(validate_date(end_date, "end_date")) if end_date is not None else today - timedelta(days=1)
        if end > today or end.toordinal() < days + 30:
            raise ValueError("end_date must allow 30 baseline days and be no later than today")
        start = (end - timedelta(days=days - 1)).isoformat()
        last = end.isoformat()
        with self._pin_cache_version():
            with readonly_cache_reads():
                baseline = self.get_personal_insights(
                    start,
                    30,
                    selected=tuple(ANOMALY_SERIES[k] for k in wanted),
                    include_current=False,
                    include_associations=False,
                    force_refresh=force_refresh,
                )
            results, evidence, deviations = {}, {}, []
            for name in wanted:
                metric = ANOMALY_SERIES[name]
                points, ev = self.get_metric_series_with_evidence(metric, start, last, force_refresh=force_refresh)
                # A completed main sleep or weigh-in belongs to its recorded day; daily streams still accumulate.
                ongoing = name not in ("sleep", "weight") and end == today
                if ongoing and points and points[-1]["date"] == last:
                    points = points[:-1]
                    ev = metric_evidence(start, last, ev["unit"], len(points), points[-1]["date"] if points else None)
                values = [p["value"] for p in points]
                value = _round(statistics.fmean(values)) if values else None
                prior = baseline["baseline"][metric]["mean"]
                prior_std = baseline["baseline"][metric].get("std")
                history = baseline["evidence"][metric]
                reason = None
                if ongoing and days == 1:
                    reason = "day_not_closed"
                elif len(values) < (days + 1) // 2:
                    reason = "insufficient_observations"
                elif prior is None:
                    reason = "insufficient_baseline"
                elif prior == 0 and "percent" in DEVIATION_RULES[name]:
                    reason = "zero_baseline"
                pct = _pct_change(value, prior) if reason is None else None
                level, count = _deviation_level(name, values, prior) if reason is None else (None, 0)
                if count == 1 and not level:
                    reason = "needs_repeated_deviation"
                z_score = (
                    round((value - prior) / prior_std, 2)
                    if reason != "insufficient_observations"
                    and value is not None
                    and prior is not None
                    and prior_std is not None
                    and prior_std > 0
                    else None
                )
                item = {"metric": name, "unit": ev["unit"], "value": value, "observed_days": len(values),
                        "baseline_mean": prior, "baseline_std": prior_std, "z_score": z_score,
                        "baseline_days": history["coverage"]["observed_days"],
                        "baseline_delta": _round(value - prior) if value is not None and prior is not None and reason != "insufficient_observations" else None,
                        "deviation_pct": pct, "reason": reason, "level": level, "supporting_days": count,
                        "threshold": dict(DEVIATION_RULES[name])}
                if level and z_score is not None and abs(z_score) < 1.5:
                    item["variance_note"] = "high_baseline_variability"
                results[name] = item
                if name == "heart_rate":
                    ev = {**ev, "aggregation": "mean_of_daily_means", "daily_aggregation": "avg",
                          "source": "resting" if values else "none", "day_mean": value}
                evidence[name] = {**ev, "weighting": "day", "baseline": _clone(history)}
                if level:
                    deviations.append(item)
            return {
                "period": {"start_date": start, "end_date": last, "days": days},
                "baseline_period": _previous_period(start, 30), "metrics": results, "evidence": evidence,
                "anomalies": deviations, "threshold_pct": DEVIATION_RULES["sleep"]["percent"],
                "threshold_pct_scope": "legacy_sleep_only", "single_day_factor": SINGLE_DAY_FACTOR,
                "minimum_baseline_days": 7,
                "note": "仅描述偏离个人基线。以各项 threshold 为准；有效日等权，需两天同向或大幅偏离。缺测不补零。",
            }

    def get_personal_insights(
        self, end_date: str | None = None, window: int = 30, *, force_refresh: bool = False, steps_only: bool = False,
        selected: tuple[str, ...] | None = None, include_current: bool = True, include_associations: bool = True,
    ) -> dict[str, Any]:
        """Compare a day to observed days strictly before it. Pair by calendar date, never row index."""
        if type(window) is not int or window not in (30, 90):
            raise ValueError("window must be 30 or 90")
        if end_date is None:
            end_date = (date.fromisoformat(local_today_str()) - timedelta(days=1)).isoformat()
        day = date.fromisoformat(validate_date(end_date, "end_date"))
        if day.toordinal() <= window:
            raise ValueError("date is out of supported bounds")
        first = (day - timedelta(days=window)).isoformat()
        last = (day - timedelta(days=1)).isoformat()
        today = local_today_str()
        yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
        closed = end_date < today

        def compute() -> dict[str, Any]:
            baseline, evidence, history = {}, {}, {}
            minimum, min_pairs = 7, 14
            metrics = ("steps",) if steps_only else selected or ("steps", "sleep_minutes", "stress", "workout_minutes")
            query_end = end_date if include_current else last
            for metric in metrics:
                points, meta = self.get_metric_series_with_evidence(
                    metric, first, query_end, force_refresh=force_refresh,
                )
                values = {p["date"]: p["value"] for p in points}
                current = values.pop(end_date, None) if include_current else None
                # Historical baseline and correlations must only include strictly closed days (< today).
                if last >= today:
                    values = {d: v for d, v in values.items() if d <= yesterday}
                history[metric] = values
                if metric == "workout_minutes":
                    if include_current:
                        _, hist_meta = self.get_metric_series_with_evidence(
                            metric, first, last, force_refresh=force_refresh,
                        )
                        evidence[metric] = hist_meta
                    else:
                        evidence[metric] = meta
                else:
                    evidence[metric] = metric_evidence(first, last, meta["unit"], len(values), max(values, default=None))
                if metric in ("sleep_minutes", "total_sleep_minutes"):
                    for key in ("aggregation", "sleep_scope", "wake_date_basis"):
                        if key in meta:
                            evidence[metric][key] = meta[key]
                mean = statistics.fmean(values.values()) if len(values) >= minimum else None
                std = statistics.stdev(values.values()) if len(values) >= max(2, minimum) else None
                baseline[metric] = {
                    "value": current, "mean": _round(mean), "std": _round(std, 2),
                    "delta": _round(current - mean) if closed and current is not None and mean is not None else None,
                }
                if not closed:
                    baseline[metric]["delta_suppressed"] = "future_days" if end_date > today else "day_not_closed"

            if steps_only:
                return {"baseline": baseline, "evidence": evidence}
            associations = []
            if include_associations:
                sleep_metric = "total_sleep_minutes" if "total_sleep_minutes" in history else "sleep_minutes"
                for left, right, lag in (
                    (sleep_metric, "stress", 0),
                    ("steps", "stress", 0),
                    ("workout_minutes", sleep_metric, 1),
                ):
                    if left not in history or right not in history:
                        continue
                    x, y = [], []
                    for key, value in history[left].items():
                        paired = (date.fromisoformat(key) + timedelta(days=lag)).isoformat()
                        if paired in history[right]:
                            x.append(value)
                            y.append(history[right][paired])
                    reason = None
                    if len(x) < min_pairs:
                        reason = "too_few_pairs"
                    elif min(x) == max(x) or min(y) == max(y):
                        reason = "constant"
                    associations.append({
                        "left": left, "right": right, "lag_days": lag, "pairs": len(x),
                        "pearson_r": None if reason else round(statistics.correlation(x, y), 3),
                        "reason": reason,
                    })
            return {
                "date": end_date, "window": window, "min_days": minimum, "min_pairs": min_pairs,
                "baseline": baseline, "evidence": evidence, "associations": associations,
                "note": "相关系数仅描述历史样本，未经显著性检验，不代表因果。",
            }

        with self._pin_cache_version():
            return self._cached(
                "personal_insights",
                {
                    "d": end_date, "w": window, "steps": steps_only,
                    "selected": selected, "ic": include_current, "ia": include_associations,
                },
                end_date if include_current else last,
                compute,
                force_refresh=force_refresh,
            )

    def _best_main_sleep_score(self, uid: str, *, end_date: str | None = None) -> dict[str, Any] | None:
        """Return highest valid deduplicated main-sleep score (1..100), capped at end_date.

        Evaluates descending score candidates against ALL sessions (including unscored authoritative
        sessions) within each candidate's ±2 day overlap window so excluded overlap duplicates can
        never win the all-time best sleep score, while avoiding O(N) full-history stage JSON parsing.
        """
        clauses = [
            "user_id = ?",
            "typeof(sleep_score) IN ('integer', 'real')",
            "sleep_score > 0",
            "sleep_score <= 100",
        ]
        params: list[Any] = [uid]
        if end_date is not None:
            validate_date(end_date, "end_date")
            clauses.append("end_at < ?")
            params.append(_next_day(end_date))
        with self.db._get_connection() as conn:
            candidates = conn.execute(
                "SELECT sleep_id, end_at, sleep_score, is_nap "
                f"FROM sleep_sessions WHERE {' AND '.join(clauses)} "
                "ORDER BY sleep_score DESC, end_at DESC, sleep_id DESC",
                params,
            ).fetchall()
            if not candidates:
                return None

            checked_windows: dict[str, dict[str, dict[str, Any]]] = {}
            best: dict[str, Any] | None = None
            best_key: tuple[float, str, str] | None = None
            for cand in candidates:
                if normalize_is_nap(cand["is_nap"]) is not False:
                    continue
                sc = cand["sleep_score"]
                if isinstance(sc, bool) or not isinstance(sc, (int, float)) or not (0 < sc <= 100):
                    continue
                # Candidates are ordered by sleep_score DESC; once score drops below best we are done.
                if best_key is not None and float(sc) < best_key[0]:
                    break
                end_at_str = str(cand["end_at"] or "")
                wake_day = end_at_str[:10]
                if not _valid_iso_day(wake_day):
                    continue
                if wake_day not in checked_windows:
                    pad_start, pad_end = self._sleep_padded_bounds(wake_day, wake_day)
                    win_rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT sleep_id, start_at, end_at, duration_minutes, time_asleep_minutes, "
                            "time_awake_minutes, sleep_score, is_nap, stages "
                            "FROM sleep_sessions WHERE user_id = ? AND end_at >= ? AND end_at < ?",
                            (uid, pad_start, _next_day(pad_end)),
                        ).fetchall()
                    ]
                    main_rows = [r for r in win_rows if normalize_is_nap(r.get("is_nap")) is False]
                    surviving = select_main_sleep(main_rows)
                    checked_windows[wake_day] = {
                        str(r.get("sleep_id") or ""): r
                        for r in surviving
                        if str(r.get("end_at") or "")[:10] == wake_day
                    }
                winner = checked_windows[wake_day].get(str(cand["sleep_id"] or ""))
                if winner is None:
                    continue
                w_sc = winner.get("sleep_score")
                if isinstance(w_sc, bool) or not isinstance(w_sc, (int, float)) or not (0 < w_sc <= 100):
                    continue
                cand_key = (float(w_sc), str(winner.get("end_at") or ""), str(winner.get("sleep_id") or ""))
                if best_key is None or cand_key > best_key:
                    best_key = cand_key
                    best = {
                        "start_at": winner.get("start_at"),
                        "sleep_score": int(w_sc) if float(w_sc).is_integer() else w_sc,
                        "time_asleep_minutes": winner.get("time_asleep_minutes"),
                    }
            return best

    def get_personal_records(
        self, step_goal: int = 8000, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """全部历史中的个人纪录，以及连续达成步数目标的天数。"""
        if type(step_goal) is not int or step_goal < 1:
            raise ValueError("step_goal must be a positive integer >= 1")
        today = local_today_str()

        def _compute() -> dict[str, Any]:
            uid = self.user_id
            resting = {"sample_type": "resting"}
            daily_steps = self.db.daily_max_steps(uid)
            longest_streak = run = 0
            last_met_day: str | None = None
            most_steps_day: dict[str, Any] | None = None
            for day, steps in daily_steps:
                try:
                    day_dt = _date(day)
                except ValueError:
                    continue
                if day <= today and steps > 0 and (most_steps_day is None or steps > most_steps_day["steps"]):
                    most_steps_day = {"date": day, "steps": steps}
                if steps >= step_goal:
                    consecutive = (
                        last_met_day is not None and (day_dt - _date(last_met_day)).days == 1
                    )
                    run = run + 1 if consecutive else 1
                    longest_streak = max(longest_streak, run)
                    last_met_day = day
            # 目前仍在进行的连续达标：最后一个达标日必须是今天或昨天（含 ±1 天跨时区容差）
            ongoing = (
                last_met_day is not None
                and -1 <= (_date(today) - _date(last_met_day)).days <= 1
            )
            return {
                "most_steps_day": most_steps_day,
                "longest_workout": self.db.top(
                    "workouts",
                    uid,
                    "duration_minutes",
                    columns=("start_at", "activity_type", "duration_minutes"),
                    end_date=today,
                ),
                "farthest_workout": self.db.top(
                    "workouts",
                    uid,
                    "distance_m",
                    columns=("start_at", "activity_type", "distance_m"),
                    end_date=today,
                ),
                "most_calories_workout": self.db.top(
                    "workouts",
                    uid,
                    "calories_kcal",
                    columns=("start_at", "activity_type", "calories_kcal"),
                    end_date=today,
                ),
                "best_sleep_score": self._best_main_sleep_score(uid, end_date=today),
                "lowest_resting_heart_rate": self.db.top(
                    "heart_rate",
                    uid,
                    "bpm",
                    descending=False,
                    where=resting,
                    columns=("timestamp", "bpm"),
                    end_date=today,
                ),
                "lowest_weight": self.db.top(
                    "body_measurements",
                    uid,
                    "weight_kg",
                    descending=False,
                    columns=("timestamp", "weight_kg"),
                    end_date=today,
                ),
                "step_goal": step_goal,
                "longest_goal_streak_days": longest_streak,
                "current_goal_streak_days": run if ongoing else 0,
            }

        with self._pin_cache_version():
            return self._cached(
                "personal_records",
                {"g": step_goal, "today": today},
                None,
                _compute,
                force_refresh=force_refresh,
            )

    def find_data_gaps(
        self,
        start_date: str,
        end_date: str,
        data_types: list[str] | None = None,
        *,
        force_refresh: bool = False, primary_only: bool = False, sleep_scope: str = "main",
    ) -> list[dict[str, Any]]:
        """每类数据在区间内没有任何记录的日期，合并成连续区间，帮助判断是没戴还是没同步。"""
        if sleep_scope not in ("main", "total"):
            raise ValueError("sleep_scope must be 'main' or 'total'")
        if data_types is not None and not data_types:
            raise ValueError("data_types must not be empty")
        wanted = data_types or list(DEFAULT_GAP_TYPES)
        unknown = sorted(set(wanted) - set(TABLES))
        if unknown:
            raise ValueError(f"未知数据类型: {', '.join(unknown)}")
        start_ord = date.fromisoformat(validate_date(start_date, "start_date")).toordinal()
        end_ord = date.fromisoformat(validate_date(end_date, "end_date")).toordinal()
        if start_ord > end_ord:
            raise ValueError("start_date must not be after end_date")
        total_days = end_ord - start_ord + 1

        def _compute() -> list[dict[str, Any]]:
            report = []
            sleep_metric = "total_sleep_minutes" if sleep_scope == "total" else "sleep_minutes"
            primary = {"daily_activity": "steps", "sleep": sleep_metric, "heart_rate": "resting_heart_rate"}
            failed_by_type = (
                self.db.failed_sync_days_batch(self.user_id, wanted, start_date, end_date)
                if hasattr(self.db, "failed_sync_days_batch")
                else {
                    dt: set(self.db.failed_sync_days(self.user_id, dt, start_date, end_date))
                    if hasattr(self.db, "failed_sync_days")
                    else set()
                    for dt in wanted
                }
            )
            for data_type in wanted:
                present = set()
                if primary_only and data_type in primary:
                    metric = primary[data_type]
                    with readonly_cache_reads():
                        points = self.get_metric_series(metric, start_date, end_date, force_refresh=force_refresh)
                    dates = (p["date"] for p in points)
                else:
                    dates = self.db.distinct_dates(data_type, self.user_id, start_date, end_date)
                failed_days = set(failed_by_type.get(data_type, ()))
                for day in dates:
                    if day in failed_days:
                        continue
                    try:
                        parsed = date.fromisoformat(day)
                    except (TypeError, ValueError):
                        continue
                    ordinal = parsed.toordinal()
                    if start_ord <= ordinal <= end_ord and parsed.isoformat() == day:
                        present.add(ordinal)
                gaps: list[dict[str, Any]] = []
                cursor = start_ord
                for ordinal in (*sorted(present), end_ord + 1):
                    if cursor < ordinal:
                        gaps.append({
                            "start_date": date.fromordinal(cursor).isoformat(),
                            "end_date": date.fromordinal(ordinal - 1).isoformat(),
                            "days": ordinal - cursor,
                        })
                    cursor = ordinal + 1
                report.append(
                    {
                        "data_type": data_type,
                        "days_in_range": total_days,
                        "days_with_data": len(present),
                        "missing_days": total_days - len(present),
                        "gaps": gaps,
                    }
                )
            return report

        with self._pin_cache_version():
            return self._cached(
                "data_gaps",
                {"s": start_date, "e": end_date, "t": list(wanted), "primary": primary_only, "ss": sleep_scope},
                end_date,
                _compute,
                force_refresh=force_refresh,
            )

    def get_health_context(
        self,
        *,
        end_date: str | None = None,
        start_date: str | None = None,
        days: int | None = None,
        include_baseline: bool | None = None,
        metrics: list[str] | None = None,
        compare: str = "previous_period",
        detail: str = "compact",
        baseline_window: int = 30,
        sleep_scope: str = "main",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Single-call multi-metric health bundle designed to cut AI round-trips and tokens."""
        if sleep_scope not in ("main", "total"):
            raise ValueError("sleep_scope must be 'main' or 'total'")
        anchor = validate_date(local_today_str() if end_date is None else end_date, "end_date")
        end_dt = date.fromisoformat(anchor)
        if start_date is not None:
            if days is not None:
                raise ValueError("use start_date or days, not both")
            days = (end_dt - date.fromisoformat(validate_date(start_date, "start_date"))).days + 1
        elif days is None:
            days = 30
        if include_baseline is None:
            include_baseline = compare == "previous_period"
        if type(include_baseline) is not bool:
            raise ValueError("include_baseline must be a boolean")
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("days must be an integer between 1 and 365")
        if compare not in ("previous_period", "none"):
            raise ValueError("compare must be 'previous_period' or 'none'")
        if detail not in ("summary", "compact", "full"):
            raise ValueError("detail must be 'summary', 'compact', or 'full'")
        if type(baseline_window) is not int or baseline_window not in (30, 90):
            raise ValueError("baseline_window must be 30 or 90")
        if metrics is not None:
            if not metrics:
                raise ValueError("metrics must not be empty")
            unknown = sorted(set(metrics) - set(HEALTH_CONTEXT_METRICS))
            if unknown:
                raise ValueError(f"Unsupported metrics: {', '.join(unknown)}")
            wanted = tuple(dict.fromkeys(metrics))
        else:
            wanted = DEFAULT_CONTEXT_METRICS

        if end_dt.toordinal() < days:
            raise ValueError("end_date is out of supported bounds for requested days")
        start = (end_dt - timedelta(days=days - 1)).isoformat()

        def _compute() -> dict[str, Any]:
            with readonly_cache_reads():
                report = self.get_period_report(
                    start, anchor, metrics=list(wanted), compare=compare == "previous_period",
                    force_refresh=force_refresh, sleep_scope=sleep_scope,
                )
            rep_metrics, rep_evidence = report["metrics"], report["evidence"]
            rep_change = report["change_pct"]
            comparison = report.get("comparison")
            # A baseline-only request must not fetch the previous period or re-query untrimmed groups.
            if not comparison and include_baseline and compare == "none" and start < anchor == local_today_str():
                closed = {"start_date": start, "end_date": (end_dt - timedelta(days=1)).isoformat()}
                untrimmed: list[str] = []
                if "weight" in wanted:
                    untrimmed.append("weight")
                if (
                    "sleep" in wanted
                    and sleep_scope == "main"
                    and rep_evidence.get("avg_sleep_minutes", {}).get("includes_in_progress_day")
                ):
                    untrimmed.append("sleep")
                trimmed = tuple(g for g in wanted if g not in untrimmed and g != "workouts")
                if trimmed or "workouts" in wanted:
                    comp_metrics: dict[str, Any] = {}
                    metric_periods: dict[str, Any] = {}
                    if trimmed:
                        comp_metrics.update(
                            self._period_metrics(
                                **closed, wanted=trimmed, activity=False, force_refresh=force_refresh, summary=False,
                                sleep_scope=sleep_scope,
                            )["metrics"]
                        )
                    if "workouts" in wanted:
                        w_end = min(closed["end_date"], workout_cutoff().isoformat())
                        if start <= w_end:
                            w_days = (date.fromisoformat(w_end) - date.fromisoformat(start)).days + 1
                            comp_metrics.update(
                                self._period_metrics(
                                    start, w_end, wanted=("workouts",), activity=False, force_refresh=force_refresh,
                                    summary=False, sleep_scope=sleep_scope,
                                )["metrics"]
                            )
                            if w_end != closed["end_date"]:
                                metric_periods["workouts"] = {
                                    "period": {"start_date": start, "end_date": w_end, "days": w_days}
                                }
                    if comp_metrics:
                        for g in untrimmed:
                            for key in (
                                ("weight_kg_end", "weight_kg_change") if g == "weight" else ("avg_sleep_minutes",)
                            ):
                                if key in rep_metrics:
                                    comp_metrics[key] = rep_metrics[key]
                            metric_periods[g] = {"period": report["period"]}
                        comparison = {
                            "basis": "closed_days",
                            "period": {**closed, "days": days - 1},
                            "metrics": comp_metrics,
                        }
                        if metric_periods:
                            comparison["metric_periods"] = metric_periods
            compared = comparison or report
            rep_prev = compared.get("previous_metrics", {})
            day_not_closed = not comparison and anchor >= local_today_str()
            insights = None
            series = {name: BASELINE_SERIES[name] for name in wanted if name in BASELINE_SERIES}
            if sleep_scope == "total" and "sleep" in series:
                series["sleep"] = "total_sleep_minutes"
            if include_baseline and series and date.fromisoformat(start).toordinal() > baseline_window:
                with readonly_cache_reads():
                    insights = self.get_personal_insights(
                        start,
                        baseline_window,
                        force_refresh=force_refresh,
                        selected=tuple(series.values()),
                        include_current=False,
                        include_associations=detail == "full",
                    )
            baseline = insights["baseline"] if insights else {}

            selected_metrics: dict[str, Any] = {}
            evidence: dict[str, Any] = {}
            highlights: list[dict[str, Any]] = []
            gap_types: list[str] = []

            for name in wanted:
                rep_key, base_key, data_type = HEALTH_CONTEXT_METRICS[name]
                if data_type in DEFAULT_GAP_TYPES:
                    gap_types.append(data_type)
                ev = _clone(rep_evidence[rep_key])
                val = rep_metrics.get(rep_key)
                evidence[name] = ev
                entry: dict[str, Any] = {
                    "value": val,
                    "unit": ev["unit"],
                    "observed_days": ev["coverage"]["observed_days"],
                    "missing_days": ev["coverage"]["missing_days"],
                    "coverage": round(ev["coverage"]["ratio"], 3),
                    "data_through": ev["data_through"],
                    "stale": ev["stale"], "staleness_days": ev["staleness_days"],
                    "quality": ev.get("quality") or _quality_label(ev["coverage"]),
                }
                for field in ("aggregation", "weighting", "source"):
                    if field in ev:
                        entry[field] = ev[field]
                comparison_value = None if day_not_closed else compared["metrics"].get(rep_key)
                if anchor == local_today_str() and (
                    name == "weight" or (name == "sleep" and sleep_scope == "main" and ev["includes_in_progress_day"])
                ):
                    comparison_value = val
                if comparison:
                    entry["comparison_value"] = comparison_value
                if compare == "previous_period":
                    entry["previous_value"] = report["previous_metrics"].get(rep_key)
                    if comparison:
                        entry["comparison_previous_value"] = rep_prev.get(rep_key)
                    if rep_key in report.get("change_pct_suppressed", {}):
                        entry["change_pct_suppressed"] = report["change_pct_suppressed"][rep_key]
                    if rep_key in rep_change:
                        entry["change_pct"] = rep_change[rep_key]
                        if abs(rep_change[rep_key]) >= 10.0:
                            highlights.append({
                                "metric": name,
                                "kind": "period_change",
                                "change_pct": rep_change[rep_key],
                                "current": comparison_value,
                                "previous": rep_prev.get(rep_key),
                            })
                if base_key and series[name] in baseline:
                    b_mean = baseline[series[name]].get("mean")
                    if b_mean is not None:
                        entry["baseline_mean"] = b_mean
                        if comparison_value is not None:
                            entry["baseline_delta"] = _round(comparison_value - b_mean)
                        elif day_not_closed or (anchor >= local_today_str() and start == anchor):
                            entry["baseline_delta_suppressed"] = "day_not_closed"
                if name == "steps":
                    entry["total_steps"] = rep_metrics.get("total_steps")
                elif name == "heart_rate":
                    entry["statistic"] = rep_key
                    evidence[name] = {**ev, "fields": {"avg_heart_rate": _clone(rep_evidence["avg_heart_rate"])}}
                    entry["avg_heart_rate"] = rep_metrics.get("avg_heart_rate")
                    entry["avg_resting_heart_rate"] = rep_metrics.get("avg_resting_heart_rate")
                elif name == "spo2":
                    entry["min_spo2"] = rep_metrics.get("min_spo2")
                elif name == "workouts":
                    entry["statistic"] = rep_key
                    entry["workout_kcal_quality"] = rep_evidence["workout_kcal"]["quality"]
                    evidence[name] = {**ev, "fields": {k: _clone(rep_evidence[k]) for k in ("workout_minutes", "workout_kcal")}}
                    entry["workout_minutes"] = rep_metrics.get("workout_minutes")
                    entry["workout_kcal"] = rep_metrics.get("workout_kcal")
                    wm_base = baseline.get("workout_minutes", {}).get("mean")
                    if wm_base is not None:
                        entry["workout_minutes_baseline_mean"] = wm_base
                elif name == "weight":
                    entry["weight_kg_change"] = rep_metrics.get("weight_kg_change")
                selected_metrics[name] = entry

            result: dict[str, Any] = {
                "period": _clone(report["period"]),
                "detail": detail,
                "metrics": selected_metrics,
                "highlights": highlights,
                "evidence": evidence,
            }
            if comparison:
                result["comparison"] = {
                    k: _clone(comparison[k])
                    for k in ("basis", "period", "previous_period", "metric_periods")
                    if k in comparison
                }
            if "previous_period" in report:
                result["previous_period"] = _clone(report["previous_period"])
                result["change_pct_suppressed"] = _clone(report["change_pct_suppressed"])
            if insights:
                result["baseline_period"] = _previous_period(start, baseline_window)
                result["baseline_evidence"] = _clone(insights["evidence"])
            if "sleep" in wanted and detail != "summary":
                result["sleep"] = _clone(report["sleep"])
            if gap_types and detail != "summary" and start < local_today_str():
                last = min(anchor, (date.fromisoformat(local_today_str()) - timedelta(days=1)).isoformat())
                gaps = self.find_data_gaps(
                    start, last, gap_types, force_refresh=force_refresh, primary_only=True, sleep_scope=sleep_scope
                )
                result["gaps"] = [
                    {
                        "data_type": g["data_type"],
                        "missing_days": g["missing_days"],
                        "ranges": g["gaps"],
                    }
                    for g in gaps
                ]
            if detail == "full":
                result["coverage"] = _clone(report["coverage"])
                if insights:
                    result["baseline_window"] = baseline_window
                    result["associations"] = _clone(insights["associations"])
                    if insights["associations"]:
                        result["association_note"] = insights["note"]
            return result

        with self._pin_cache_version():
            return self._cached(
                "health_context",
                {
                    "e": anchor, "d": days, "m": list(wanted),
                    "c": compare, "dt": detail, "bw": baseline_window, "baseline": include_baseline, "ss": sleep_scope,
                },
                anchor,
                _compute,
                force_refresh=force_refresh,
            )
