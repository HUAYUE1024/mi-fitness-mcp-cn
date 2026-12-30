"""Mi Fitness measurements records."""


from collections.abc import AsyncIterator
from datetime import UTC

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.models import (
    BodyMeasurement,
    Workout,
)

from .cloud_records import _padded_date_window, _readonly_fetch, active_sync_diagnostics


class MeasurementRecords:
    async def iter_workouts(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[Workout]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        pad = self._request_timezone() == UTC and "_fetch_sport_records_by_time" not in self.__dict__
        fetch_start, fetch_end = _padded_date_window(start_date, end_date) if pad else (start_date, end_date)
        diag = active_sync_diagnostics()
        with _readonly_fetch():
            records = await self._fetch_sport_records_by_time(fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records))
        for item in records:
            measured_day: str | None = None
            try:
                payload = self._parse_value(item)
                if not payload:
                    if diag is not None:
                        diag.record_skip("empty_value", fatal=False)
                    continue
                zone_offset = item.get("zone_offset", 0)
                collected_ts = self._optional_int(item.get("time"), strict=False)
                start_ts = self._optional_int(payload.get("start_time"), field="start_time") or collected_ts
                end_ts = self._optional_int(payload.get("end_time"), field="end_time")
                raw_duration = self._parse_non_negative_int(payload.get("duration"), field="duration")
                duration_seconds = raw_duration or 0
                if not end_ts and start_ts:
                    end_ts = int(start_ts) + duration_seconds
                if not start_ts or not end_ts:
                    if pad:
                        item_day = self._item_day_if_known(item)
                        if item_day is not None and not (start_date <= item_day <= end_date):
                            if diag is not None:
                                diag.record_skip("out_of_range", fatal=False)
                            continue
                    if diag is not None:
                        has_ts = payload.get("start_time") not in (None, "") or item.get("time") not in (None, "")
                        diag.record_skip("invalid_timestamp" if has_ts else "missing_timestamp", fatal=True)
                    continue
                start_at = self._timestamp_to_datetime(start_ts, zone_offset)
                measured_day = start_at.date().isoformat()
                if pad and not (start_date <= measured_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                if int(end_ts) < int(start_ts):
                    if diag is not None:
                        diag.record_skip("invalid_order", fatal=True)
                    continue
                end_at = self._timestamp_to_datetime(end_ts, zone_offset)
                if raw_duration is not None:
                    duration_minutes = max(0, int(raw_duration // 60))
                else:
                    duration_minutes = max(0, (int(end_ts) - int(start_ts)) // 60)

                workout_id = (
                    f"{item.get('sid') or self.user_id}_{item.get('key') or 'workout'}_"
                    f"{collected_ts if collected_ts is not None else start_ts}"
                )
                # Zero is a reading, not a request to fall back to an alternate field.
                calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
                if calories is None:
                    calories = self._parse_non_negative_float(payload.get("total_cal"), field="total_cal")
                steps = self._parse_non_negative_int(payload.get("steps"), field="steps")
                if steps is None:
                    steps = self._parse_non_negative_int(payload.get("total_steps"), field="total_steps")
                collected_at = self._optional_timestamp_datetime(collected_ts, zone_offset) or start_at
                distance_m = self._parse_non_negative_float(payload.get("distance"), field="distance")
                avg_hrm = self._optional_int(payload.get("avg_hrm"), field="avg_hrm")
                max_hrm = self._optional_int(payload.get("max_hrm"), field="max_hrm")
                avg_pace = self._optional_float(payload.get("avg_pace"), field="avg_pace")
                max_pace = self._optional_float(payload.get("max_pace"), field="max_pace")
            except InvalidRecordError:
                if pad:
                    effective_day = measured_day or self._item_day_if_known(item)
                    if effective_day is not None and not (start_date <= effective_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                raise
            if diag is not None:
                diag.record_parsed()
            yield Workout(
                id=f"mi_fitness_workout_{workout_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=collected_at,
                workout_id=workout_id,
                activity_type=str(
                    item.get("category")
                    or item.get("key")
                    or payload.get("sport_type")
                    or "workout"
                ),
                start_at=start_at,
                end_at=end_at,
                duration_minutes=duration_minutes,
                distance_m=distance_m,
                calories_kcal=calories,
                avg_heart_rate_bpm=avg_hrm,
                max_heart_rate_bpm=max_hrm,
                avg_pace_sec_per_km=avg_pace,
                max_pace_sec_per_km=max_pace,
                total_steps=steps,
            )

    async def iter_body_measurements(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[BodyMeasurement]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        pad = self._request_timezone() == UTC and "_fetch_key" not in self.__dict__
        fetch_start, fetch_end = _padded_date_window(start_date, end_date) if pad else (start_date, end_date)
        diag = active_sync_diagnostics()
        with _readonly_fetch():
            records = await self._fetch_key("weight", fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records))
        for item in records:
            measured_day: str | None = None
            try:
                measured_at = self._require_positive_record_datetime(item)
                measured_day = measured_at.date().isoformat()
                if pad and not (start_date <= measured_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                payload = self._parse_value(item)
                weight_kg = self._optional_float(payload.get("weight"), field="weight")
                if weight_kg is None or weight_kg <= 0:
                    if diag is not None:
                        diag.record_skip("sentinel_value" if payload else "empty_value", fatal=False)
                    continue
                bmi = self._optional_float(payload.get("bmi"), field="bmi")
                body_fat_pct = self._optional_float(payload.get("body_fat_rate"), field="body_fat_rate", max_value=100.0)
                muscle_mass_kg = self._optional_float(payload.get("muscle_rate"), field="muscle_rate")
                water_pct = self._optional_float(payload.get("moisture_rate"), field="moisture_rate", max_value=100.0)
                bone_mass_kg = self._optional_float(payload.get("bone_mass"), field="bone_mass")
                visceral_fat = self._optional_float(payload.get("visceral_fat"), field="visceral_fat")
                basal_metab = self._optional_int(payload.get("basal_metabolism"), field="basal_metabolism")
                metabolic_age = self._optional_int(payload.get("body_age"), field="body_age")
            except InvalidRecordError:
                if pad:
                    effective_day = measured_day or self._item_day_if_known(item)
                    if effective_day is not None and not (start_date <= effective_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                raise
            if diag is not None:
                diag.record_parsed()
            yield BodyMeasurement(
                id=f"mi_fitness_weight_{int(measured_at.timestamp())}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=measured_at,
                timestamp=measured_at,
                weight_kg=weight_kg,
                bmi=bmi if (bmi is not None and bmi > 0) else None,
                body_fat_pct=body_fat_pct,
                muscle_mass_kg=muscle_mass_kg,
                water_pct=water_pct,
                bone_mass_kg=bone_mass_kg,
                visceral_fat_score=visceral_fat,
                basal_metabolism_kcal=basal_metab,
                metabolic_age=metabolic_age,
            )
