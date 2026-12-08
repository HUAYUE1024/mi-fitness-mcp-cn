"""Mi Fitness activity records."""


from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import date, timedelta
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.models import (
    DailyActivity,
)

from .cloud_records import _readonly_fetch


class ActivityRecords:
    async def iter_daily_activity(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[DailyActivity]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        # The cloud filters by upload time in the region's clock. Include the
        # complete device-local measurement days and one full next upload day.
        first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
        fetch_start = (first - timedelta(days=1)).isoformat() if first > date.min else start_date
        fetch_end = (last + timedelta(days=min(2, (date.max - last).days))).isoformat()
        with _readonly_fetch():
            records, calorie_records = await self._fetch_pair("steps", "calories", fetch_start, fetch_end)
        # Deduplicate multi-source records (e.g., band + phone `hlth.gen_*`) per local
        # 30-minute bucket to match Mi Fitness App's half-hour bar aggregation:
        # - Records without `sid` share the "" bucket so single-source streams still sum normally.
        # - `steps` and `calories` streams are deduplicated independently because workout/basal
        #   calorie `sid`s do not always coincide 1:1 with step `sid`s.
        # - Within a 30-minute bucket, picking the winning source assumes overlapping wear/phone
        #   tracking of the same period (matching the mobile app's bar chart).
        bucket_seconds = 1800
        daily_meta: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "timezone": "UTC",
                "collected_at": None,
            }
        )
        step_buckets: dict[str, dict[int, dict[str, list[float]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0.0]))
        )
        step_days: set[str] = set()
        for item in records:
            payload = self._parse_value(item)
            if not payload:
                continue
            collected_at = self._record_datetime(item)
            raw_ts = self._optional_int(payload.get("time"), field="time") or int(collected_at.timestamp())
            zone_offset = int(item.get("zone_offset", 0) or 0)
            date_str = self._timestamp_to_datetime(raw_ts, zone_offset).date().isoformat()
            if not start_date <= date_str <= end_date:
                continue
            steps = self._parse_non_negative_float(payload.get("steps"), field="steps")
            distance = self._parse_non_negative_float(payload.get("distance"), field="distance")
            calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
            if steps is None and distance is None and calories is None:
                continue
            bucket = (raw_ts + zone_offset) // bucket_seconds
            sid = str(item.get("sid") or "")
            acc = step_buckets[date_str][bucket][sid]
            if steps is not None:
                if not steps.is_integer():
                    raise InvalidRecordError("invalid_step_count", field="steps", expected="integer", received=payload.get("steps"))
                step_days.add(date_str)
                acc[0] += int(steps)
            acc[1] += distance or 0.0
            acc[2] += calories or 0.0
            daily_meta[date_str]["timezone"] = item.get("zone_name") or daily_meta[date_str]["timezone"]
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at

        calorie_buckets: dict[str, dict[int, dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )
        for item in calorie_records:
            payload = self._parse_value(item)
            if not payload:
                continue
            collected_at = self._record_datetime(item)
            raw_ts = self._optional_int(payload.get("time"), field="time") or int(collected_at.timestamp())
            zone_offset = int(item.get("zone_offset", 0) or 0)
            date_str = self._timestamp_to_datetime(raw_ts, zone_offset).date().isoformat()
            if not start_date <= date_str <= end_date:
                continue
            calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
            if calories is None:
                continue
            bucket = (raw_ts + zone_offset) // bucket_seconds
            sid = str(item.get("sid") or "")
            calorie_buckets[date_str][bucket][sid] += calories
            daily_meta[date_str]["timezone"] = item.get("zone_name") or daily_meta[date_str]["timezone"]
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at

        for date_str in sorted(daily_meta):
            steps_total = 0
            distance_total = 0.0
            step_kcal_total = 0.0
            for sids in step_buckets.get(date_str, {}).values():
                winner = max(sids.values(), key=lambda vals: (vals[0], vals[1], vals[2]))
                steps_total += int(winner[0])
                distance_total += float(winner[1])
                step_kcal_total += float(winner[2])

            cal_date_buckets = calorie_buckets.get(date_str)
            if cal_date_buckets:
                active_kcal_total = sum(max(sids.values()) for sids in cal_date_buckets.values())
            else:
                active_kcal_total = step_kcal_total

            meta = daily_meta[date_str]
            yield DailyActivity(
                id=f"mi_fitness_activity_{date_str}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id=self.user_id or "unknown",
                timezone=str(meta["timezone"]),
                collected_at=meta["collected_at"],
                date=date_str,
                steps=steps_total,
                steps_recorded=date_str in step_days,
                distance_m=distance_total,
                active_kcal=active_kcal_total,
            )
