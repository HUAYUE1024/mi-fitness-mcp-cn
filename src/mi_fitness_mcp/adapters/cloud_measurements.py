"""Mi Fitness measurements records."""


from collections.abc import AsyncIterator

from mi_fitness_mcp.models import (
    BodyMeasurement,
    Workout,
)

from .cloud_records import _readonly_fetch


class MeasurementRecords:
    async def iter_workouts(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[Workout]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_sport_records_by_time(start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            if not payload:
                continue
            zone_offset = item.get("zone_offset", 0)
            start_ts = self._optional_int(payload.get("start_time"), field="start_time") or self._optional_int(item.get("time"), strict=False)
            end_ts = self._optional_int(payload.get("end_time"), field="end_time")
            duration_seconds = self._parse_non_negative_int(payload.get("duration"), field="duration") or 0
            if not end_ts and start_ts:
                end_ts = int(start_ts) + duration_seconds
            if not start_ts or not end_ts:
                continue

            start_at = self._timestamp_to_datetime(start_ts, zone_offset)
            end_at = self._timestamp_to_datetime(end_ts, zone_offset)
            duration_minutes = max(0, int(duration_seconds // 60))
            if duration_minutes == 0:
                duration_minutes = max(0, (int(end_ts) - int(start_ts)) // 60)

            workout_id = f"{item.get('sid', self.user_id)}_{item.get('key', 'workout')}_{item.get('time', start_ts)}"
            # Zero is a reading, not a request to fall back to an alternate field.
            calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
            if calories is None:
                calories = self._parse_non_negative_float(payload.get("total_cal"), field="total_cal")
            steps = self._parse_non_negative_int(payload.get("steps"), field="steps")
            if steps is None:
                steps = self._parse_non_negative_int(payload.get("total_steps"), field="total_steps")
            yield Workout(
                id=f"mi_fitness_workout_{workout_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._record_datetime(item),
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
                distance_m=self._parse_non_negative_float(payload.get("distance"), field="distance"),
                calories_kcal=calories,
                avg_heart_rate_bpm=self._optional_int(payload.get("avg_hrm"), field="avg_hrm"),
                max_heart_rate_bpm=self._optional_int(payload.get("max_hrm"), field="max_hrm"),
                avg_pace_sec_per_km=self._optional_float(payload.get("avg_pace"), field="avg_pace"),
                max_pace_sec_per_km=self._optional_float(payload.get("max_pace"), field="max_pace"),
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

        with _readonly_fetch():
            records = await self._fetch_key("weight", start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            weight_kg = self._optional_float(payload.get("weight"), field="weight")
            if weight_kg is None or weight_kg <= 0:
                continue
            measured_at = self._record_datetime(item)
            bmi = self._optional_float(payload.get("bmi"), field="bmi")
            yield BodyMeasurement(
                id=f"mi_fitness_weight_{int(item.get('time', 0))}",
                provider="mi_fitness",
                source_type="cloud_session",
                user_id=self.user_id or "unknown",
                timestamp=measured_at,
                weight_kg=weight_kg,
                bmi=bmi if (bmi is not None and bmi > 0) else None,
                body_fat_pct=self._optional_float(payload.get("body_fat_rate"), field="body_fat_rate", max_value=100.0),
                muscle_mass_kg=self._optional_float(payload.get("muscle_rate"), field="muscle_rate"),
                water_pct=self._optional_float(payload.get("moisture_rate"), field="moisture_rate", max_value=100.0),
                bone_mass_kg=self._optional_float(payload.get("bone_mass"), field="bone_mass"),
                visceral_fat_score=self._optional_float(payload.get("visceral_fat"), field="visceral_fat"),
                basal_metabolism_kcal=self._optional_int(payload.get("basal_metabolism"), field="basal_metabolism"),
                metabolic_age=self._optional_int(payload.get("body_age"), field="body_age"),
            )
