"""Mi Fitness sleep records."""


import logging
from collections.abc import AsyncIterator
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.models import (
    SleepSession,
    SleepStage,
)

from .cloud_records import _readonly_fetch

logger = logging.getLogger(__name__)


class SleepRecords:
    _UNVERIFIED_SLEEP_STAGE_WARNED: set[int] = set()

    _SLEEP_STAGES = {2: "deep", 3: "light", 4: "rem", 5: "awake"}

    def _sleep_stage_name(self, state: Any) -> str:
        # Verified against Mi Fitness CN cloud top-level sleep_deep/light/rem/awake
        # durations: 2=deep, 3=light, 4=rem, 5=awake (unobserved 1 falls back to light).
        try:
            code = int(state)
        except Exception:
            return "light"
        name = self._SLEEP_STAGES.get(code)
        if name is not None:
            return name
        if code not in self._UNVERIFIED_SLEEP_STAGE_WARNED:
            self._UNVERIFIED_SLEEP_STAGE_WARNED.add(code)
            logger.warning("Observed an unverified Mi Fitness sleep stage; displaying it as 'light'")
        return "light"

    async def iter_sleep_sessions(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SleepSession]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("sleep", start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            zone_offset = item.get("zone_offset", 0)
            sleep_start = (
                self._optional_int(payload.get("bedtime"), field="bedtime")
                or self._optional_int(payload.get("device_bedtime"), field="device_bedtime")
                or self._optional_int(payload.get("bed_timestamp"), field="bed_timestamp")
            )
            sleep_end = (
                self._optional_int(payload.get("wake_up_time"), field="wake_up_time")
                or self._optional_int(payload.get("device_wake_up_time"), field="device_wake_up_time")
                or self._optional_int(payload.get("out_bed_timestamp"), field="out_bed_timestamp")
                or self._optional_int(item.get("time"), strict=False)
            )
            if not sleep_start or not sleep_end:
                continue

            start_at = self._timestamp_to_datetime(sleep_start, zone_offset)
            end_at = self._timestamp_to_datetime(sleep_end, zone_offset)
            span_minutes = max(0, (sleep_end - sleep_start) // 60)
            reported_awake = self._parse_non_negative_int(payload.get("awake_duration"), field="awake_duration")
            if reported_awake is None:
                reported_awake = self._parse_non_negative_int(payload.get("sleep_awake_duration"), field="sleep_awake_duration")
            stage_values = [
                self._parse_non_negative_int(payload.get(k), field=k)
                for k in ("sleep_deep_duration", "sleep_light_duration", "sleep_rem_duration")
            ]
            has_stage_totals = any(v is not None for v in stage_values)
            stage_asleep_sum = sum(v for v in stage_values if v is not None)

            stages: list[SleepStage] = []
            intervals: list[tuple[int, int, str]] = []
            segments = payload.get("items")
            if segments not in (None, "") and not isinstance(segments, list):
                raise InvalidRecordError("invalid_field_type", field="items", expected="array", received=segments)
            complete = bool(segments)
            for segment in segments or []:
                if not isinstance(segment, dict):
                    raise InvalidRecordError("invalid_field_type", field="items[]", expected="object", received=segment)
                start = self._optional_int(segment.get("start_time"), field="items[].start_time")
                end = self._optional_int(segment.get("end_time"), field="items[].end_time")
                state = self._optional_int(segment.get("state"), field="items[].state")
                if start is None or end is None or start >= end:
                    complete = False
                    continue
                if state not in self._SLEEP_STAGES:
                    complete = False
                stage = self._sleep_stage_name(state)
                intervals.append((start, end, stage))
                if (minutes := (end - start) // 60):
                    stages.append(SleepStage(stage=stage, minutes=minutes))

            # A complete partition has neither gaps nor overlaps and spans the recorded session.
            cursor = sleep_start
            for start, end, _ in sorted(intervals):
                if start != cursor:
                    complete = False
                    break
                cursor = end
            if complete and cursor == sleep_end:
                duration_minutes = sum(end - start for start, end, _ in intervals) // 60
                asleep_minutes = sum(end - start for start, end, stage in intervals if stage != "awake") // 60
                awake_minutes = duration_minutes - asleep_minutes
                method = "stages"
            else:
                duration_minutes = span_minutes
                awake_minutes = min(span_minutes, reported_awake or 0)
                asleep_minutes = duration_minutes - awake_minutes
                method = "span_inconsistent_stages" if segments else "span_missing_stages"
            logger.debug("Mi Fitness sleep duration method=%s", method)

            explicit_nap = self._parse_optional_bool(payload.get("is_nap"))
            if explicit_nap is not None:
                is_nap = explicit_nap
            else:
                # Mi Fitness CN omits `is_nap` on daytime naps (< 3h) and sends empty `items`
                # with explicitly zeroed `sleep_*_duration` totals. Require `has_stage_totals`
                # so legacy payloads that omit stage metadata are not misclassified as naps.
                is_nap = (
                    has_stage_totals
                    and not stages
                    and asleep_minutes < 180
                    and stage_asleep_sum == 0
                )

            sleep_id = f"{item.get('sid', self.user_id)}_{item.get('time', int(sleep_end))}"
            yield SleepSession(
                id=f"mi_fitness_sleep_{sleep_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._record_datetime(item),
                sleep_id=sleep_id,
                start_at=start_at,
                end_at=end_at,
                duration_minutes=duration_minutes,
                time_asleep_minutes=asleep_minutes,
                time_awake_minutes=awake_minutes,
                sleep_score=self._optional_int(payload.get("score"), field="score", max_value=100)
                or self._optional_int(payload.get("sleep_score"), field="sleep_score", max_value=100),
                is_nap=is_nap,
                stages=stages,
            )
