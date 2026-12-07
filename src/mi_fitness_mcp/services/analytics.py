"""Analytics on top of the local database: reports, records, gaps, overview."""

import statistics
from datetime import datetime, timedelta
from typing import Any

from mi_fitness_mcp.cache import local_today_str
from mi_fitness_mcp.services.query_service import (
    QueryService,
    _date,
    _day,
    _days_between,
    _pct_change,
    _round,
)
from mi_fitness_mcp.storage import validate_date
from mi_fitness_mcp.storage.schema import TABLES

DEFAULT_GAP_TYPES = ("daily_activity", "heart_rate", "sleep", "spo2", "stress")
ALL_TIME = ("1970-01-01", "2100-01-01")
_ACTIVITY_METRICS = {
    "total_steps", "avg_daily_steps", "total_distance_km", "total_active_kcal", "days_with_activity",
}


def _minutes_of_day(iso: str) -> int:
    dt = datetime.fromisoformat(iso)
    return dt.hour * 60 + dt.minute


def _clock(minutes: float) -> str:
    total = round(minutes) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


class AnalyticsService(QueryService):
    """QueryService plus derived insights. Same constructor, same data scope."""

    @staticmethod
    def _summarize_sleep_sessions(sessions: list[dict[str, Any]]) -> dict[str, Any]:
        if not sessions:
            return {"nights": 0}
        stage_minutes: dict[str, int] = {}
        for session in sessions:
            for stage in session.get("stages", []):
                stage_minutes[stage["stage"]] = (
                    stage_minutes.get(stage["stage"], 0) + stage["minutes"]
                )
        staged = sum(stage_minutes.values())
        # 以 18:00 为起点计分钟，使 23:30 与 00:30 的入睡时间在数轴上相邻
        bedtimes = [(_minutes_of_day(s["start_at"]) - 18 * 60) % 1440 for s in sessions]
        wakes = [_minutes_of_day(s["end_at"]) for s in sessions]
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
            "avg_bedtime": _clock(statistics.fmean(bedtimes) + 18 * 60),
            "avg_wake_time": _clock(statistics.fmean(wakes)),
            "bedtime_variability_minutes": round(statistics.pstdev(bedtimes)),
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
                self.get_sleep_sessions(start_date, end_date, include_naps=False)
            ),
            force_refresh=force_refresh,
        )

    def get_period_report(
        self, start_date: str, end_date: str, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """某段时间的健康指标，并与紧邻的、等长的上一段对比（周报/月报）。"""
        start = _date(validate_date(start_date, "start_date"))
        end = _date(validate_date(end_date, "end_date"))
        if start > end:
            raise ValueError("start_date must not be after end_date")

        def _compute() -> dict[str, Any]:
            length = (end - start).days + 1
            prev_end = start - timedelta(days=1)
            prev_start = prev_end - timedelta(days=length - 1)
            current_sleeps = self.get_sleep_sessions(start_date, end_date, include_naps=False)
            current, current_coverage = self._period_metrics(start_date, end_date, sleeps=current_sleeps)
            previous, previous_coverage = self._period_metrics(_day(prev_start), _day(prev_end))
            activity_comparable = min(
                current_coverage["activity_days"], previous_coverage["activity_days"]
            ) == length
            changes = {
                key: _pct_change(value, previous.get(key))
                for key, value in current.items()
                if isinstance(value, (int, float)) and not key.endswith("_change")
                and (activity_comparable or key not in _ACTIVITY_METRICS)
            }
            return {
                "period": {"start_date": start_date, "end_date": end_date, "days": length},
                "previous_period": {"start_date": _day(prev_start), "end_date": _day(prev_end)},
                "metrics": current,
                "previous_metrics": previous,
                "change_pct": {k: v for k, v in changes.items() if v is not None},
                "coverage": {
                    "current": current_coverage,
                    "previous": previous_coverage,
                    "activity_comparable": activity_comparable,
                },
                "sleep": self._summarize_sleep_sessions(current_sleeps),
            }

        return self._cached(
            "period_report",
            {"s": start_date, "e": end_date},
            end_date,
            _compute,
            force_refresh=force_refresh,
        )

    def _period_metrics(
        self,
        start_date: str,
        end_date: str,
        *,
        sleeps: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        uid = self.user_id
        activity = self.get_daily_summaries(start_date, end_date)
        active_days = [d for d in activity if d["steps"] > 0]
        if sleeps is None:
            sleeps = self.get_sleep_sessions(
                start_date, end_date, include_naps=False, include_stages=False
            )
        workout_count, workout_minutes, workout_kcal = self.db.period_workout_stats(
            uid, start_date, end_date
        )
        avg_hr, avg_resting_hr, hr_count, resting_count = self.db.period_heart_rate_stats(
            uid, start_date, end_date
        )
        spo2 = self.db.aggregate("spo2", uid, start_date, end_date, "spo2_pct")[0]
        stress = self.db.aggregate("stress", uid, start_date, end_date, "stress_score")[0]
        weights = self.db.query(
            "body_measurements", uid, start_date, end_date, columns=("weight_kg",)
        )
        metrics = {
            "total_steps": sum(d["steps"] for d in activity) if activity else None,
            "avg_daily_steps": (
                round(statistics.fmean(d["steps"] for d in activity)) if activity else None
            ),
            "total_distance_km": round(sum(d["distance_m"] for d in activity) / 1000, 2) if activity else None,
            "total_active_kcal": round(sum(d["active_kcal"] for d in activity)) if activity else None,
            "days_with_activity": len(active_days),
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
            "sleep_days": len({session["end_at"][:10] for session in sleeps}),
            "heart_rate_samples": hr_count,
            "resting_heart_rate_samples": resting_count,
            "spo2_samples": spo2["count"],
            "stress_samples": stress["count"],
        }
        return metrics, coverage

    def get_overview(
        self, as_of: str | None = None, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """某天（默认今天）的健康快照：当日数据 + 近 7 天对比 + 最近一次体重。"""
        day = validate_date(as_of or _day(datetime.now()), "as_of")

        def _compute() -> dict[str, Any]:
            week_start = _day(_date(day) - timedelta(days=6))
            week_days = self.get_daily_summaries(week_start, day)
            today = next((d for d in week_days if d["date"] == day), None)
            week_steps = [d["steps"] for d in week_days if d["steps"] > 0]

            night = next(
                (
                    s
                    for s in reversed(
                        self.get_sleep_sessions(
                            _day(_date(day) - timedelta(days=1)),
                            day,
                            False,
                            compact_stages=True,
                        )
                    )
                    if s["end_at"][:10] == day
                ),
                None,
            )

            def latest(data_type: str, column: str, where: dict | None = None) -> Any:
                rows = self.db.query(
                    data_type,
                    self.user_id,
                    week_start,
                    day,
                    where=where,
                    limit=1,
                    descending=True,
                    columns=(column,),
                )
                return rows[0][column] if rows else None

            body = self.db.query(
                "body_measurements",
                self.user_id,
                ALL_TIME[0],
                day,
                limit=1,
                descending=True,
                columns=("timestamp", "weight_kg", "bmi", "body_fat_pct"),
            )
            return {
                "date": day,
                "today": today,
                "sleep_last_night": night,
                "resting_heart_rate": latest("heart_rate", "bpm", {"sample_type": "resting"}),
                "latest_heart_rate": latest("heart_rate", "bpm"),
                "latest_spo2": latest("spo2", "spo2_pct"),
                "latest_stress": latest("stress", "stress_score"),
                "latest_weight": body[0] if body else None,
                "last_7_days": {
                    "avg_steps": round(statistics.fmean(week_steps)) if week_steps else None,
                    "best_steps": max(week_steps, default=None),
                    "days_with_data": len(week_steps),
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

    def get_personal_records(
        self, step_goal: int = 8000, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        """全部历史中的个人纪录，以及连续达成步数目标的天数。"""
        today = local_today_str()

        def _compute() -> dict[str, Any]:
            uid = self.user_id
            resting = {"sample_type": "resting"}
            daily_steps = self.db.daily_max_steps(uid)
            longest_streak = run = 0
            previous: str | None = None
            most_steps_day: dict[str, Any] | None = None
            for day, steps in daily_steps:
                if steps > 0 and (most_steps_day is None or steps > most_steps_day["steps"]):
                    most_steps_day = {"date": day, "steps": steps}
                met = steps >= step_goal
                consecutive = previous is not None and (_date(day) - _date(previous)).days == 1
                run = run + 1 if met and consecutive else int(met)
                longest_streak = max(longest_streak, run)
                previous = day
            # 目前仍在进行的连续达标：最后一个达标日必须是今天或昨天
            ongoing = bool(previous) and run > 0 and (datetime.now() - _date(previous)).days <= 1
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
        wanted = data_types or list(DEFAULT_GAP_TYPES)
        unknown = sorted(set(wanted) - set(TABLES))
        if unknown:
            raise ValueError(f"未知数据类型: {', '.join(unknown)}")
        validate_date(start_date, "start_date")
        validate_date(end_date, "end_date")
        if start_date > end_date:
            raise ValueError("start_date must not be after end_date")

        def _compute() -> list[dict[str, Any]]:
            all_days = _days_between(start_date, end_date)
            report = []
            for data_type in wanted:
                present = set(self.db.distinct_dates(data_type, self.user_id, start_date, end_date))
                gaps: list[dict[str, Any]] = []
                for day in (d for d in all_days if d not in present):
                    if gaps and (_date(day) - _date(gaps[-1]["end_date"])).days == 1:
                        gaps[-1]["end_date"] = day
                        gaps[-1]["days"] += 1
                    else:
                        gaps.append({"start_date": day, "end_date": day, "days": 1})
                report.append(
                    {
                        "data_type": data_type,
                        "days_in_range": len(all_days),
                        "days_with_data": len(present),
                        "missing_days": len(all_days) - len(present),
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
