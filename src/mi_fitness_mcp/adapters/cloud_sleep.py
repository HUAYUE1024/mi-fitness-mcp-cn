"""Mi Fitness sleep records."""


import logging
from collections.abc import AsyncIterator
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.models import (
    SleepSession,
    SleepStage,
)

from .cloud_records import _padded_date_window, _readonly_fetch, active_sync_diagnostics

logger = logging.getLogger(__name__)


class SleepRecords:
    _UNVERIFIED_SLEEP_STAGE_WARNED: set[int] = set()

    _SLEEP_STAGES = {2: "deep", 3: "light", 4: "rem", 5: "awake"}

    def _sleep_stage_name(self, state: Any) -> str | None:
        # Verified against Mi Fitness CN cloud top-level sleep_deep/light/rem/awake
        # durations: 2=deep, 3=light, 4=rem, 5=awake (other codes have no verified stage).
        try:
            code = int(state)
        except (TypeError, ValueError, OverflowError):
            return None
        name = self._SLEEP_STAGES.get(code)
        if name is not None:
            return name
        if code == 6:
            # Observed on Mi Fitness CN phone-tracked coarse sleep (`sleep_trace_duration`):
            # asleep without deep/light/REM staging; intentionally omit stage breakdown.
            logger.debug("Observed Mi Fitness coarse sleep-trace stage code 6; omitting stage breakdown")
            return None
        if code not in self._UNVERIFIED_SLEEP_STAGE_WARNED and len(self._UNVERIFIED_SLEEP_STAGE_WARNED) < 64:
            self._UNVERIFIED_SLEEP_STAGE_WARNED.add(code)
            logger.warning("Observed an unverified Mi Fitness sleep stage; omitting the stage breakdown")
        return None

    async def iter_sleep_sessions(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SleepSession]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        diag = active_sync_diagnostics()
        # Pad the cloud query window to cover overnight bedtimes (day-1) and late uploads (day+2).
        fetch_start, fetch_end = _padded_date_window(start_date, end_date, before_days=1, after_days=2)
        if diag is not None:
            diag.record_fetch_window(fetch_start, fetch_end, str(self._request_timezone()))
        with _readonly_fetch():
            records = await self._fetch_key("sleep", fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records))
        for item in records:
            item_day = self._item_day_if_known(item)
            try:
                payload = self._parse_value(item)
            except InvalidRecordError:
                if item_day is not None and not (start_date <= item_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise
            if not payload:
                if diag is not None:
                    diag.record_skip("empty_value", fatal=False)
                continue
            zone_offset = item.get("zone_offset", 0)
            try:
                self._validate_zone_offset(zone_offset)
            except InvalidRecordError:
                if item_day is not None and not (start_date <= item_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise

            # Determine wake date BEFORE failing on start/order/field errors so out-of-range
            # padded records (day-1 / day+1 / day+2 / future) never poison [start_date, end_date].
            has_end_key = (
                any(payload.get(k) not in (None, "") for k in ("wake_up_time", "device_wake_up_time", "out_bed_timestamp"))
                or item.get("time") not in (None, "")
            )
            try:
                sleep_end = (
                    self._optional_int(payload.get("wake_up_time"), field="wake_up_time")
                    or self._optional_int(payload.get("device_wake_up_time"), field="device_wake_up_time")
                    or self._optional_int(payload.get("out_bed_timestamp"), field="out_bed_timestamp")
                    or self._optional_int(item.get("time"), strict=False)
                )
            except InvalidRecordError:
                if item_day is not None and not (start_date <= item_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise

            end_at = None
            if sleep_end:
                try:
                    end_at = self._timestamp_to_datetime(sleep_end, zone_offset)
                except InvalidRecordError:
                    end_at = None

            effective_day = end_at.date().isoformat() if end_at is not None else item_day
            if effective_day is not None and not (start_date <= effective_day <= end_date):
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue

            has_start_key = any(payload.get(k) not in (None, "") for k in ("bedtime", "device_bedtime", "bed_timestamp"))
            sleep_start = (
                self._optional_int(payload.get("bedtime"), field="bedtime")
                or self._optional_int(payload.get("device_bedtime"), field="device_bedtime")
                or self._optional_int(payload.get("bed_timestamp"), field="bed_timestamp")
            )
            if not sleep_start or not sleep_end:
                if diag is not None:
                    reason = (
                        "invalid_timestamp"
                        if (not sleep_start and has_start_key) or (not sleep_end and has_end_key)
                        else "missing_timestamp"
                    )
                    diag.record_skip(reason, fatal=True)
                continue
            if sleep_end <= sleep_start:
                if diag is not None:
                    diag.record_skip("invalid_order", fatal=True)
                continue

            try:
                start_at = self._timestamp_to_datetime(sleep_start, zone_offset)
                if end_at is None:
                    end_at = self._timestamp_to_datetime(sleep_end, zone_offset)
            except InvalidRecordError:
                if diag is not None:
                    diag.record_skip("invalid_timestamp", fatal=True)
                continue

            wake_day = end_at.date().isoformat()
            if not (start_date <= wake_day <= end_date):
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue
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
            intervals: list[tuple[int, int, str | None]] = []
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
                intervals.append((start, end, self._sleep_stage_name(state)))

            # Only a partition of known states can support a hypnogram. A coarse
            # timeline (e.g. codes 5/6) may still establish time spent awake.
            intervals.sort(key=lambda item: item[0])
            cursor = sleep_start
            for start, end, _ in intervals:
                if start != cursor:
                    complete = False
                    break
                cursor = end
            complete = complete and cursor == sleep_end
            unclassified = any(stage is None for _, _, stage in intervals)
            awake_seconds = sum(end - start for start, end, stage in intervals if stage == "awake")
            span_seconds = sleep_end - sleep_start
            if complete and (not unclassified or reported_awake is None):
                asleep_minutes = (span_seconds - awake_seconds) // 60
                awake_minutes = span_minutes - asleep_minutes
                method = "stages" if not unclassified else "span_timed_awake"
            else:
                awake_minutes = min(span_minutes, reported_awake or 0)
                asleep_minutes = span_minutes - awake_minutes
                method = "span_inconsistent_stages" if segments else "span_missing_stages"

            # Accept the cloud's extra rounded minute only with corroborating
            # awake time and a fractional span. Never trust duration in isolation.
            reported = self._optional_int(payload.get("duration"), field="duration")
            if (
                reported == asleep_minutes + 1 and reported_awake == awake_minutes
                and span_seconds > 0 and span_seconds % 60
                and (not complete or unclassified or stage_asleep_sum == reported)
            ):
                asleep_minutes = reported
            duration_minutes = asleep_minutes + awake_minutes
            if complete and not unclassified:
                # Carry fractions separately so stage totals reconcile with the
                # displayed asleep/awake minutes even for sub-minute intervals.
                carry = {
                    True: max(0, awake_minutes * 60 - awake_seconds),
                    False: max(0, asleep_minutes * 60 - (span_seconds - awake_seconds)),
                }
                for start, end, stage in intervals:
                    awake = stage == "awake"
                    minutes, carry[awake] = divmod(end - start + carry[awake], 60)
                    if minutes:
                        stages.append(SleepStage(stage=stage, minutes=minutes))
            logger.debug("Mi Fitness sleep duration method=%s", method)

            explicit_nap = self._parse_optional_bool(payload.get("is_nap"))
            if explicit_nap is not None:
                is_nap: bool | None = explicit_nap
            elif (
                has_stage_totals
                and not segments
                and asleep_minutes < 180
                and stage_asleep_sum == 0
            ):
                # Upstream omitted `is_nap` and sent empty `items` with zeroed stage totals.
                # Never assert nap purely from duration < 180 min; preserve as unknown (None)
                # so fragmented short sleep still counts toward all-day total sleep.
                is_nap = None
            else:
                is_nap = False

            raw_score = self._parse_non_negative_int(payload.get("score"), field="score")
            if raw_score is None or raw_score > 100:
                raw_score = self._parse_non_negative_int(payload.get("sleep_score"), field="sleep_score")
            sleep_score = raw_score if raw_score is not None and raw_score <= 100 else None

            collected_at = self._optional_timestamp_datetime(
                self._optional_int(item.get("time"), strict=False), zone_offset
            ) or end_at
            raw_record_time = self._optional_int(item.get("time"), strict=False)
            sleep_id = f"{item.get('sid', self.user_id)}_{raw_record_time if raw_record_time is not None else int(sleep_end)}"
            if diag is not None:
                diag.record_parsed()
            yield SleepSession(
                id=f"mi_fitness_sleep_{sleep_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=collected_at,
                sleep_id=sleep_id,
                start_at=start_at,
                end_at=end_at,
                duration_minutes=duration_minutes,
                time_asleep_minutes=asleep_minutes,
                time_awake_minutes=awake_minutes,
                sleep_score=sleep_score,
                is_nap=is_nap,
                stages=stages,
                unclassified_stages=unclassified,
            )
