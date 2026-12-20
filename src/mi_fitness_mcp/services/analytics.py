"""Analytics on top of the local database: reports, records, gaps, overview."""

import math
import statistics
from datetime import date, datetime, timedelta
from typing import Any

from mi_fitness_mcp.cache import cache_enabled, local_today_str
from mi_fitness_mcp.constants import (
    HEALTH_CONTEXT_METRICS,
    METRIC_UNITS,
    REPORT_CHARTS,
    SERIES_METRICS,
)
from mi_fitness_mcp.services.query_service import (
    QueryService,
    _date,
    _day,
    _pct_change,
    _round,
    metric_evidence,
)
from mi_fitness_mcp.storage import validate_date
from mi_fitness_mcp.storage.queries import timestamp_key
from mi_fitness_mcp.storage.schema import TABLES

DEFAULT_GAP_TYPES = ("daily_activity", "heart_rate", "sleep", "spo2", "stress")
DEFAULT_CONTEXT_METRICS = ("sleep", "steps", "heart_rate", "stress", "spo2")
ALL_TIME = ("1970-01-01", "2100-01-01")
_STEP_METRICS = {"total_steps", "avg_daily_steps", "days_with_activity"}
_ACTIVITY_METRICS = {"total_distance_km", "total_active_kcal"}


def _quality_label(observed_days: int, days_in_range: int) -> str:
    if observed_days <= 0:
        return "empty"
    return "complete" if observed_days >= days_in_range else "partial"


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
    ev["quality"] = _quality_label(observed_days, ev["coverage"]["days_in_range"])
    if source is not None:
        ev["source"] = source
    if sample_count is not None:
        ev["sample_count"] = sample_count
    return ev


def _step_stats(activity: list[dict[str, Any]], start: str, end: str) -> dict[str, Any]:
    observed = [row for row in activity if row["steps"] is not None]
    values = [row["steps"] for row in observed]
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    return {
        "total_steps": sum(values) if values else None,
        "avg_steps": round(statistics.fmean(values)) if values else None,
        "best_steps": max(values, default=None),
        "days_with_data": len(values),
        "missing_days": days - len(values),
        "data_through": observed[-1]["date"] if observed else None,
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
    def _summarize_sleep_sessions(sessions: list[dict[str, Any]]) -> dict[str, Any]:
        if not sessions:
            return {"nights": 0}
        stage_minutes: dict[str, int] = {}
        for session in sessions:
            for stage in session.get("stages") or []:
                if (
                    isinstance(stage, dict)
                    and stage.get("stage")
                    and (stage.get("minutes") or 0) > 0
                ):
                    stage_minutes[stage["stage"]] = (
                        stage_minutes.get(stage["stage"], 0) + int(stage["minutes"])
                    )
        staged = sum(stage_minutes.values())
        bed_mins = [_minutes_of_day(s["start_at"]) for s in sessions]
        wake_mins = [_minutes_of_day(s["end_at"]) for s in sessions]
        avg_bed = _circular_mean_minutes(bed_mins)
        avg_wake = _circular_mean_minutes(wake_mins)
        bed_offsets = [((m - avg_bed + 720.0) % 1440.0) - 720.0 for m in bed_mins]
        scores = [s["sleep_score"] for s in sessions if s.get("sleep_score")]
        return {
            "nights": len(sessions),
            "avg_asleep_minutes": round(
                statistics.fmean(s["time_asleep_minutes"] for s in sessions)
            ),
            "avg_duration_minutes": round(
                statistics.fmean(s["duration_minutes"] for s in sessions)
            ),
            "avg_score": _round(statistics.fmean(scores)) if scores else None,
            "avg_bedtime": _clock(avg_bed),
            "avg_wake_time": _clock(avg_wake),
            "bedtime_variability_minutes": round(statistics.pstdev(bed_offsets)),
            "stage_share_pct": (
                {n: round(m / staged * 100, 1) for n, m in stage_minutes.items()} if staged else {}
            ),
            "short_nights_under_6h": sum(1 for s in sessions if s["time_asleep_minutes"] < 360),
        }

    def get_sleep_summary(
        self, start_date: str, end_date: str, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """睡眠均值、各阶段占比与作息规律（入睡时间的离散程度越小越规律）。"""
        validate_date(start_date, "start_date")
        validate_date(end_date, "end_date")
        if start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        return self._cached(
            "sleep_summary",
            {"s": start_date, "e": end_date},
            end_date,
            lambda: self._summarize_sleep_sessions(
                self.get_sleep_sessions(
                    start_date, end_date, include_naps=False, force_refresh=force_refresh
                )
            ),
            force_refresh=force_refresh,
        )

    def get_period_report(
        self, start_date: str, end_date: str, *, force_refresh: bool = False, for_dashboard: bool = False,
        chart_metric: str | None = None,
    ) -> dict[str, Any]:
        """某段时间的健康指标，并与紧邻的、等长的上一段对比（周报/月报）。"""
        start = _date(validate_date(start_date, "start_date"))
        end = _date(validate_date(end_date, "end_date"))
        if start > end:
            raise ValueError("start_date must not be after end_date")
        length = (end - start).days + 1
        prior = _previous_period(start_date, length)
        if chart_metric is not None:
            if chart_metric not in (*REPORT_CHARTS, "all"):
                raise ValueError("unsupported chart_metric")
            if length > 366:
                raise ValueError("chart_metric supports at most 366 days per period")

        def _compute() -> dict[str, Any]:
            current_sleeps = self.get_sleep_sessions(
                start_date, end_date, include_naps=False, force_refresh=force_refresh
            )
            # Only the current period is also plotted. This is a read-plan
            # hint, not a different report or a separate cache entry.
            current, current_coverage = self._period_metrics(
                start_date, end_date, sleeps=current_sleeps, force_refresh=force_refresh,
                daily_samples=for_dashboard,
            )
            previous, previous_coverage = self._period_metrics(
                **prior, force_refresh=force_refresh
            )
            activity_comparable = min(
                current_coverage["activity_days"], previous_coverage["activity_days"]
            ) == length
            steps_comparable = min(current_coverage["steps_days"], previous_coverage["steps_days"]) == length
            evidence = metric_evidence(
                start_date, end_date, "steps", current_coverage["steps_days"], current_coverage["steps_data_through"],
            )
            full_evidence: dict[str, Any] = {
                "total_steps": evidence,
                "avg_daily_steps": {**evidence, "unit": "steps/day"},
                **self._build_report_evidence(
                    start_date, end_date, current_coverage, sleeps=current_sleeps, force_refresh=force_refresh
                ),
            }
            changes = {
                key: _pct_change(value, previous.get(key))
                for key, value in current.items()
                if isinstance(value, (int, float)) and not key.endswith("_change")
                and (activity_comparable or key not in _ACTIVITY_METRICS)
                and (steps_comparable or key not in _STEP_METRICS)
            }
            return {
                "period": {"start_date": start_date, "end_date": end_date, "days": length},
                "previous_period": prior,
                "metrics": current,
                "previous_metrics": previous,
                "change_pct": {k: v for k, v in changes.items() if v is not None},
                "evidence": full_evidence,
                "coverage": {
                    "current": current_coverage,
                    "previous": previous_coverage,
                    "activity_comparable": activity_comparable,
                    "steps_comparable": steps_comparable,
                },
                "sleep": self._summarize_sleep_sessions(current_sleeps),
            }

        report = self._cached(
            "period_report",
            {"s": start_date, "e": end_date},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )
        if chart_metric is None:
            return report

        # One read across both windows per metric. Keep the cached plain report unchanged.
        first = date.fromisoformat(prior["start_date"])
        dates = [(first + timedelta(days=i)).isoformat() for i in range(length * 2)]
        daily = {}
        for metric, aggregation in REPORT_CHARTS.items():
            if chart_metric not in ("all", metric):
                continue
            if metric == "sleep_minutes":
                # Unlike query_metric_series (total sleep), reports exclude naps.
                nights: dict[str, list[int]] = {}
                for session in self.get_sleep_sessions(
                    dates[0], end_date, include_naps=False, include_stages=False, force_refresh=force_refresh,
                ):
                    nights.setdefault(session["end_at"][:10], []).append(session["time_asleep_minutes"])
                values = {day: round(statistics.fmean(minutes)) for day, minutes in nights.items()}
            else:
                points, _ = self.get_metric_series_with_evidence(
                    metric, dates[0], end_date, force_refresh=force_refresh,
                )
                values = {p["date"]: p["value"] for p in points}
            series = [values.get(day) for day in dates]
            daily[metric] = {
                "unit": METRIC_UNITS[metric], "aggregation": aggregation,
                "previous": series[:length], "current": series[length:],
            }
        return {**report, "daily": daily}

    def _sample_stats(
        self, metric: str, start: str, end: str, *, daily: bool = False, force_refresh: bool = False,
    ) -> dict[str, Any]:
        data_type, column, _ = SERIES_METRICS[metric]
        if daily and cache_enabled():  # The overview also needs these exact rows for the charts.
            rows = self._daily_stats(data_type, column, start, end, force_refresh=force_refresh)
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
        steps = _step_stats(self.get_daily_summaries(start, end), start, end)
        return {
            "avg_daily_steps": steps["avg_steps"],
            "min_spo2": self._sample_stats("spo2", start, end, daily=True)["min"],
            "avg_stress": self._sample_stats("stress", start, end, daily=True)["avg"],
        }

    def _period_metrics(
        self,
        start_date: str,
        end_date: str,
        *,
        sleeps: list[dict[str, Any]] | None = None,
        daily_samples: bool = False,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        uid = self.user_id
        activity = self.get_daily_summaries(start_date, end_date, force_refresh=force_refresh)
        steps = _step_stats(activity, start_date, end_date)
        if sleeps is None:
            sleeps = self.get_sleep_sessions(
                start_date,
                end_date,
                include_naps=False,
                include_stages=False,
                force_refresh=force_refresh,
            )
        workout_count, workout_minutes, workout_kcal = self.db.period_workout_stats(
            uid, start_date, end_date
        )
        heart = self._range_parts(
            "period_heart", start_date, end_date,
            lambda a, b: self.db.period_heart_rate_totals(uid, a, b),
            data_type="heart_rate", force_refresh=force_refresh,
        )
        hr_count, resting_count = sum(r[2] for r in heart), sum(r[3] for r in heart)
        avg_hr = self.db.sample_mean(sum(r[0] for r in heart), hr_count)
        avg_resting_hr = self.db.sample_mean(sum(r[1] for r in heart), resting_count)
        spo2 = self._sample_stats("spo2", start_date, end_date, daily=daily_samples, force_refresh=force_refresh)
        stress = self._sample_stats("stress", start_date, end_date, daily=daily_samples, force_refresh=force_refresh)
        weights = self.db.query(
            "body_measurements", uid, start_date, end_date, columns=("timestamp", "weight_kg")
        )
        if len(weights) > 1:
            weights.sort(key=lambda r: timestamp_key(r["timestamp"]))
        metrics = {
            "total_steps": steps["total_steps"],
            "avg_daily_steps": steps["avg_steps"],
            "total_distance_km": round(sum(d["distance_m"] for d in activity) / 1000, 2) if activity else None,
            "total_active_kcal": round(sum(d["active_kcal"] for d in activity)) if activity else None,
            "days_with_activity": sum(d["steps"] is not None and d["steps"] > 0 for d in activity),
            "avg_sleep_minutes": (
                round(statistics.fmean(s["time_asleep_minutes"] for s in sleeps))
                if sleeps
                else None
            ),
            "avg_heart_rate": avg_hr,
            "avg_resting_heart_rate": avg_resting_hr,
            "avg_spo2": spo2["avg"],
            "min_spo2": spo2["min"],
            "avg_stress": stress["avg"],
            "workout_count": workout_count,
            "workout_minutes": workout_minutes,
            "workout_kcal": round(workout_kcal),
            "weight_kg_end": weights[-1]["weight_kg"] if weights else None,
            "weight_kg_change": (
                round(weights[-1]["weight_kg"] - weights[0]["weight_kg"], 2)
                if len(weights) > 1
                else None
            ),
        }
        coverage = {
            "activity_days": len({day["date"] for day in activity}),
            "steps_days": steps["days_with_data"],
            "steps_missing_days": steps["missing_days"],
            "steps_data_through": steps["data_through"],
            "sleep_days": len({session["end_at"][:10] for session in sleeps}),
            "heart_rate_samples": hr_count,
            "resting_heart_rate_samples": resting_count,
            "spo2_samples": spo2["count"],
            "stress_samples": stress["count"],
        }
        return metrics, coverage

    def _valid_days_in_range(self, data_type: str, start_date: str, end_date: str) -> list[str]:
        valid: list[str] = []
        for day in self.db.distinct_dates(data_type, self.user_id, start_date, end_date):
            try:
                if date.fromisoformat(day).isoformat() == day and start_date <= day <= end_date:
                    valid.append(day)
            except (TypeError, ValueError):
                continue
        return sorted(set(valid))

    def _build_report_evidence(
        self,
        start_date: str,
        end_date: str,
        cov: dict[str, Any],
        *,
        sleeps: list[dict[str, Any]] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Build per-metric structured evidence using fast indexed day lookups."""
        act_days = self._valid_days_in_range("daily_activity", start_date, end_date) if cov["activity_days"] else []
        if sleeps is not None:
            sleep_days = sorted({
                d
                for s in sleeps
                if (d := str(s.get("end_at", ""))[:10])
                and len(d) == 10
                and start_date <= d <= end_date
            })
        elif cov["sleep_days"]:
            main_sleeps = self.get_sleep_sessions(
                start_date, end_date, include_naps=False, force_refresh=force_refresh
            )
            sleep_days = sorted({
                d
                for s in main_sleeps
                if (d := str(s.get("end_at", ""))[:10])
                and len(d) == 10
                and start_date <= d <= end_date
            })
        else:
            sleep_days = []
        hr_days = self._valid_days_in_range("heart_rate", start_date, end_date) if cov["heart_rate_samples"] else []
        spo2_days = self._valid_days_in_range("spo2", start_date, end_date) if cov["spo2_samples"] else []
        stress_days = self._valid_days_in_range("stress", start_date, end_date) if cov["stress_samples"] else []
        workout_days = self._valid_days_in_range("workouts", start_date, end_date)
        weight_days = self._valid_days_in_range("body_measurements", start_date, end_date)

        act_through = act_days[-1] if act_days else None
        sleep_through = sleep_days[-1] if sleep_days else None
        hr_through = hr_days[-1] if hr_days else None
        spo2_through = spo2_days[-1] if spo2_days else None
        stress_through = stress_days[-1] if stress_days else None
        workout_through = workout_days[-1] if workout_days else None
        weight_through = weight_days[-1] if weight_days else None

        resting_samples = cov["resting_heart_rate_samples"]
        resting_rows = (
            self._daily_stats(
                "heart_rate", "bpm", start_date, end_date, is_resting=True, force_refresh=force_refresh
            )
            if resting_samples
            else []
        )
        valid_resting_days: list[str] = []
        for row in resting_rows:
            bucket = row.get("bucket")
            try:
                if isinstance(bucket, str) and date.fromisoformat(bucket).isoformat() == bucket and start_date <= bucket <= end_date:
                    valid_resting_days.append(bucket)
            except ValueError:
                continue
        resting_days = len(valid_resting_days)
        resting_through = valid_resting_days[-1] if valid_resting_days else None

        return {
            "total_distance_km": _rich_evidence(start_date, end_date, "km", len(act_days), act_through),
            "total_active_kcal": _rich_evidence(start_date, end_date, "kcal", len(act_days), act_through),
            "avg_sleep_minutes": _rich_evidence(start_date, end_date, "min/night", len(sleep_days), sleep_through),
            "avg_heart_rate": _rich_evidence(
                start_date, end_date, "bpm", len(hr_days), hr_through, sample_count=cov["heart_rate_samples"],
            ),
            "avg_resting_heart_rate": _rich_evidence(
                start_date,
                end_date,
                "bpm",
                resting_days,
                resting_through,
                source="resting" if resting_samples else "none",
                sample_count=resting_samples,
            ),
            "avg_spo2": _rich_evidence(
                start_date, end_date, "%", len(spo2_days), spo2_through, sample_count=cov["spo2_samples"],
            ),
            "min_spo2": _rich_evidence(
                start_date, end_date, "%", len(spo2_days), spo2_through, sample_count=cov["spo2_samples"],
            ),
            "avg_stress": _rich_evidence(
                start_date, end_date, "score", len(stress_days), stress_through, sample_count=cov["stress_samples"],
            ),
            "workout_count": _rich_evidence(
                start_date, end_date, "sessions", len(workout_days), workout_through,
            ),
            "weight_kg_end": _rich_evidence(
                start_date, end_date, "kg", len(weight_days), weight_through,
            ),
        }

    def get_overview(
        self, as_of: str | None = None, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """某天（默认今天）的健康快照：当日数据 + 近 7 天对比 + 最近一次体重。"""
        day = validate_date(as_of or _day(datetime.now()), "as_of")
        try:
            day_dt = _date(day)
            week_start = _day(day_dt - timedelta(days=6))
            sleep_start = _day(day_dt - timedelta(days=1))
        except OverflowError as exc:
            raise ValueError("date is out of supported bounds") from exc

        def _compute() -> dict[str, Any]:
            week_days = self.get_daily_summaries(
                week_start, day, force_refresh=force_refresh
            )
            today = next((d for d in week_days if d["date"] == day), None)
            steps = _step_stats(week_days, week_start, day)

            night = next(
                (
                    s
                    for s in reversed(
                        self.get_sleep_sessions(
                            sleep_start,
                            day,
                            False,
                            compact_stages=True,
                            force_refresh=force_refresh,
                        )
                    )
                    if s["end_at"][:10] == day
                ),
                None,
            )

            def latest(data_type: str, column: str, where: dict | None = None) -> Any:
                rows = self.db.query_latest(
                    data_type,
                    self.user_id,
                    week_start,
                    day,
                    where=where,
                    columns=("timestamp", column),
                )
                return rows[0][column] if rows else None

            body = self.db.query_latest(
                "body_measurements",
                self.user_id,
                min(ALL_TIME[0], day),
                day,
                columns=("timestamp", "weight_kg", "bmi", "body_fat_pct"),
            )
            evidence = metric_evidence(week_start, day, "steps", steps["days_with_data"], steps["data_through"])
            return {
                "date": day,
                "today": today,
                "sleep_last_night": night,
                "resting_heart_rate": latest("heart_rate", "bpm", {"sample_type": "resting"}),
                "latest_heart_rate": latest("heart_rate", "bpm"),
                "latest_spo2": latest("spo2", "spo2_pct"),
                "latest_stress": latest("stress", "stress_score"),
                "latest_weight": body[0] if body else None,
                "evidence": {
                    "avg_steps": {**evidence, "unit": "steps/day"}, "total_steps": evidence,
                },
                "last_7_days": {
                    **steps,
                    "start_date": week_start,
                    "end_date": day,
                    "workouts": self.db.count("workouts", self.user_id, week_start, day),
                },
            }

        return self._cached(
            "overview",
            {"d": day},
            day,
            _compute,
            force_refresh=force_refresh,
        )

    def get_personal_insights(
        self, end_date: str, window: int = 30, *, force_refresh: bool = False, steps_only: bool = False,
    ) -> dict[str, Any]:
        """Compare a day to observed days strictly before it. Pair by calendar date, never row index."""
        if type(window) is not int or window not in (30, 90):
            raise ValueError("window must be 30 or 90")
        day = date.fromisoformat(validate_date(end_date, "end_date"))
        if day.toordinal() <= window:
            raise ValueError("date is out of supported bounds")
        first = (day - timedelta(days=window)).isoformat()
        last = (day - timedelta(days=1)).isoformat()

        def compute() -> dict[str, Any]:
            baseline, evidence, history = {}, {}, {}
            minimum = 7
            metrics = ("steps",) if steps_only else ("steps", "sleep_minutes", "stress", "workout_minutes")
            for metric in metrics:
                points, meta = self.get_metric_series_with_evidence(
                    metric, first, end_date, force_refresh=force_refresh,
                )
                values = {p["date"]: p["value"] for p in points}
                current = values.pop(end_date, None)
                history[metric] = values
                evidence[metric] = metric_evidence(first, last, meta["unit"], len(values), max(values, default=None))
                mean = statistics.fmean(values.values()) if len(values) >= minimum else None
                baseline[metric] = {
                    "value": current, "mean": _round(mean),
                    "delta": _round(current - mean) if current is not None and mean is not None else None,
                }

            if steps_only:
                return {"baseline": baseline, "evidence": evidence}
            associations = []
            for left, right, lag in (
                ("sleep_minutes", "stress", 0),
                ("steps", "stress", 0),
                ("workout_minutes", "sleep_minutes", 1),
            ):
                x, y = [], []
                for key, value in history[left].items():
                    paired = (date.fromisoformat(key) + timedelta(days=lag)).isoformat()
                    if paired in history[right]:
                        x.append(value)
                        y.append(history[right][paired])
                reason = None
                if len(x) < minimum:
                    reason = "too_few_pairs"
                elif min(x) == max(x) or min(y) == max(y):
                    reason = "constant"
                associations.append({
                    "left": left, "right": right, "lag_days": lag, "pairs": len(x),
                    "pearson_r": None if reason else round(statistics.correlation(x, y), 3),
                    "reason": reason,
                })
            return {
                "date": end_date, "window": window, "min_days": minimum,
                "baseline": baseline, "evidence": evidence, "associations": associations,
                "note": "仅为历史相关性，不代表因果。睡眠按醒来日汇总，含小睡；没有运动记录的日期不计为零。",
            }

        return self._cached(
            "personal_insights", {"d": end_date, "w": window, "steps": steps_only}, end_date, compute,
            force_refresh=force_refresh,
        )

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
                if steps > 0 and (most_steps_day is None or steps > most_steps_day["steps"]):
                    most_steps_day = {"date": day, "steps": steps}
                if steps >= step_goal:
                    consecutive = (
                        last_met_day is not None and (_date(day) - _date(last_met_day)).days == 1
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
                ),
                "farthest_workout": self.db.top(
                    "workouts",
                    uid,
                    "distance_m",
                    columns=("start_at", "activity_type", "distance_m"),
                ),
                "most_calories_workout": self.db.top(
                    "workouts",
                    uid,
                    "calories_kcal",
                    columns=("start_at", "activity_type", "calories_kcal"),
                ),
                "best_sleep_score": self.db.top(
                    "sleep",
                    uid,
                    "sleep_score",
                    columns=("start_at", "sleep_score", "time_asleep_minutes"),
                ),
                "lowest_resting_heart_rate": self.db.top(
                    "heart_rate",
                    uid,
                    "bpm",
                    descending=False,
                    where=resting,
                    columns=("timestamp", "bpm"),
                ),
                "lowest_weight": self.db.top(
                    "body_measurements",
                    uid,
                    "weight_kg",
                    descending=False,
                    columns=("timestamp", "weight_kg"),
                ),
                "step_goal": step_goal,
                "longest_goal_streak_days": longest_streak,
                "current_goal_streak_days": run if ongoing else 0,
            }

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
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """每类数据在区间内没有任何记录的日期，合并成连续区间，帮助判断是没戴还是没同步。"""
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
            for data_type in wanted:
                present = set()
                for day in self.db.distinct_dates(data_type, self.user_id, start_date, end_date):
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

        return self._cached(
            "data_gaps",
            {"s": start_date, "e": end_date, "t": list(wanted)},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def get_health_context(
        self,
        *,
        end_date: str | None = None,
        days: int = 30,
        metrics: list[str] | None = None,
        compare: str = "previous_period",
        detail: str = "compact",
        baseline_window: int = 30,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Single-call multi-metric health bundle designed to cut AI round-trips and tokens."""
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

        anchor = validate_date(end_date or local_today_str(), "end_date")
        end_dt = date.fromisoformat(anchor)
        if end_dt.toordinal() <= days:
            raise ValueError("end_date is out of supported bounds for requested days")
        start = (end_dt - timedelta(days=days - 1)).isoformat()

        def _compute() -> dict[str, Any]:
            steps_only = wanted == ("steps",) and detail != "full"
            if steps_only:
                # Full detail also includes cross-metric coverage and associations.
                def steps_for(first: str, last: str) -> dict[str, Any]:
                    rows = self.get_daily_summaries(first, last, force_refresh=force_refresh)
                    return _step_stats(rows, first, last)

                period_info = {"start_date": start, "end_date": anchor, "days": days}
                previous_period_info = None
                stats = steps_for(start, anchor)
                rep_metrics = {"avg_daily_steps": stats["avg_steps"], "total_steps": stats["total_steps"]}
                rep_evidence = {"avg_daily_steps": metric_evidence(
                    start, anchor, "steps/day", stats["days_with_data"], stats["data_through"]
                )}
                rep_prev, rep_change = {}, {}
                if compare == "previous_period":
                    previous_period_info = _previous_period(start, days)
                    prev = steps_for(previous_period_info["start_date"], previous_period_info["end_date"])
                    rep_prev["avg_daily_steps"] = prev["avg_steps"]
                    change = _pct_change(stats["avg_steps"], prev["avg_steps"])
                    if not stats["missing_days"] and not prev["missing_days"] and change is not None:
                        rep_change["avg_daily_steps"] = change
            elif compare == "previous_period":
                report = self.get_period_report(start, anchor, force_refresh=force_refresh)
                period_info = report["period"]
                previous_period_info = report["previous_period"]
                rep_metrics = report["metrics"]
                rep_prev = report["previous_metrics"]
                rep_change = report["change_pct"]
                rep_evidence = report["evidence"]
                rep_coverage = report["coverage"]
                rep_sleep = report["sleep"]
            else:
                current_sleeps = self.get_sleep_sessions(
                    start, anchor, include_naps=False, force_refresh=force_refresh
                )
                rep_metrics, current_cov = self._period_metrics(
                    start, anchor, sleeps=current_sleeps, force_refresh=force_refresh
                )
                period_info = {"start_date": start, "end_date": anchor, "days": days}
                previous_period_info = None
                rep_prev = {}
                rep_change = {}
                steps_ev = metric_evidence(
                    start, anchor, "steps", current_cov["steps_days"], current_cov["steps_data_through"],
                )
                rep_evidence = {
                    "total_steps": steps_ev,
                    "avg_daily_steps": {**steps_ev, "unit": "steps/day"},
                    **self._build_report_evidence(
                        start, anchor, current_cov, sleeps=current_sleeps, force_refresh=force_refresh
                    ),
                }
                rep_coverage = {"current": current_cov}
                rep_sleep = self._summarize_sleep_sessions(current_sleeps)

            insights = None
            sleep_baseline_mean: float | None = None
            if end_dt.toordinal() > baseline_window:
                insights = self.get_personal_insights(
                    anchor, baseline_window, force_refresh=force_refresh, steps_only=steps_only,
                )
                if "sleep" in wanted:
                    b_first = (end_dt - timedelta(days=baseline_window)).isoformat()
                    b_last = (end_dt - timedelta(days=1)).isoformat()
                    base_sleeps = self.get_sleep_sessions(
                        b_first, b_last, include_naps=False, force_refresh=force_refresh
                    )
                    if len(base_sleeps) >= 7:
                        sleep_baseline_mean = _round(
                            statistics.fmean(s["time_asleep_minutes"] for s in base_sleeps)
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
                ev = rep_evidence[rep_key]
                val = rep_metrics.get(rep_key)
                if (
                    name == "heart_rate"
                    and val is None
                    and rep_metrics.get("avg_heart_rate") is not None
                ):
                    rep_key = "avg_heart_rate"
                    val = rep_metrics["avg_heart_rate"]
                    ev = {**rep_evidence["avg_heart_rate"], "source": "all_samples_fallback"}
                evidence[name] = ev
                entry: dict[str, Any] = {
                    "value": val,
                    "unit": ev["unit"],
                    "observed_days": ev["coverage"]["observed_days"],
                    "missing_days": ev["coverage"]["missing_days"],
                    "coverage": round(ev["coverage"]["ratio"], 3),
                    "data_through": ev["data_through"],
                    "quality": ev.get("quality") or _quality_label(
                        ev["coverage"]["observed_days"], ev["coverage"]["days_in_range"]
                    ),
                }
                if "source" in ev:
                    entry["source"] = ev["source"]
                if compare == "previous_period":
                    entry["previous_value"] = rep_prev.get(rep_key)
                    if rep_key in rep_change:
                        entry["change_pct"] = rep_change[rep_key]
                        if abs(rep_change[rep_key]) >= 10.0:
                            highlights.append({
                                "metric": name,
                                "kind": "period_change",
                                "change_pct": rep_change[rep_key],
                                "current": val,
                                "previous": rep_prev.get(rep_key),
                            })
                if name == "sleep" and sleep_baseline_mean is not None:
                    entry["baseline_mean"] = sleep_baseline_mean
                    if val is not None:
                        entry["baseline_delta"] = _round(val - sleep_baseline_mean)
                elif base_key and base_key in baseline:
                    b_mean = baseline[base_key].get("mean")
                    if b_mean is not None:
                        entry["baseline_mean"] = b_mean
                        if val is not None:
                            entry["baseline_delta"] = _round(val - b_mean)
                if name == "steps":
                    entry["total_steps"] = rep_metrics.get("total_steps")
                elif name == "heart_rate":
                    entry["avg_heart_rate"] = rep_metrics.get("avg_heart_rate")
                    entry["avg_resting_heart_rate"] = rep_metrics.get("avg_resting_heart_rate")
                elif name == "spo2":
                    entry["min_spo2"] = rep_metrics.get("min_spo2")
                elif name == "workouts":
                    entry["workout_minutes"] = rep_metrics.get("workout_minutes")
                    entry["workout_kcal"] = rep_metrics.get("workout_kcal")
                    wm_base = baseline.get("workout_minutes", {}).get("mean")
                    if wm_base is not None:
                        entry["workout_minutes_baseline_mean"] = wm_base
                elif name == "weight":
                    entry["weight_kg_change"] = rep_metrics.get("weight_kg_change")
                selected_metrics[name] = entry

            result: dict[str, Any] = {
                "period": period_info,
                "detail": detail,
                "metrics": selected_metrics,
                "highlights": highlights,
                "evidence": evidence,
            }
            if compare == "previous_period" and previous_period_info is not None:
                result["previous_period"] = previous_period_info
            if "sleep" in wanted and detail != "summary":
                result["sleep"] = rep_sleep
            if gap_types:
                gaps = self.find_data_gaps(start, anchor, gap_types, force_refresh=force_refresh)
                result["gaps"] = [
                    {
                        "data_type": g["data_type"],
                        "missing_days": g["missing_days"],
                        **({} if detail == "summary" else {"ranges": g["gaps"]}),
                    }
                    for g in gaps
                ]
            if detail == "full":
                result["coverage"] = rep_coverage
                if insights:
                    result["baseline_window"] = baseline_window
                    result["associations"] = insights["associations"]
            return result

        return self._cached(
            "health_context",
            {
                "e": anchor, "d": days, "m": list(wanted),
                "c": compare, "dt": detail, "bw": baseline_window,
            },
            anchor,
            _compute,
            force_refresh=force_refresh,
        )
