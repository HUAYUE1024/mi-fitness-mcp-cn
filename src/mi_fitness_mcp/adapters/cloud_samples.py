"""Mi Fitness samples records."""


from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    HeartRateSample,
    SpO2Sample,
    StressSample,
)

from .cloud_records import _readonly_fetch


class SampleRecords:
    def _build_heart_rate_samples(
        self, records: list[dict[str, Any]], resting_records: list[dict[str, Any]]
    ) -> list[HeartRateSample]:
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        samples: list[HeartRateSample] = []
        append = samples.append

        if records:
            for item in records:
                payload = self._parse_value(item)
                bpm = self._optional_int(payload.get("bpm"), field="bpm")
                if bpm is None:
                    continue
                sample_type = "active" if self._optional_int(payload.get("type"), field="type") else "passive"
                raw_time = item.get("time", "")
                dt = self._record_datetime(item)
                ts = int(dt.timestamp())
                append(
                    HeartRateSample(
                        id=f"mi_fitness_hr_{ts}",
                        provider="mi_fitness",
                        source_type="cloud_session",
                        source_record_id=str(raw_time) or None,
                        user_id=uid,
                        timezone=item.get("zone_name") or "UTC",
                        collected_at=dt,
                        timestamp=dt,
                        bpm=bpm,
                        sample_type=sample_type,
                        created_at=now,
                        updated_at=now,
                    )
                )

        if resting_records:
            for item in resting_records:
                payload = self._parse_value(item)
                bpm = self._optional_int(payload.get("bpm"), field="bpm")
                if bpm is None:
                    continue
                raw_time = item.get("time", "")
                collected_at = self._record_datetime(item)
                rec_ts = int(collected_at.timestamp())
                ts = self._optional_int(payload.get("date_time"), field="date_time") or rec_ts
                measured_at = collected_at if ts == rec_ts else self._timestamp_to_datetime(ts, item.get("zone_offset"))
                append(
                    HeartRateSample(
                        id=f"mi_fitness_resting_hr_{ts}",
                        provider="mi_fitness",
                        source_type="cloud_session",
                        source_record_id=str(raw_time) or None,
                        user_id=uid,
                        timezone=item.get("zone_name") or "UTC",
                        collected_at=collected_at,
                        timestamp=measured_at,
                        bpm=bpm,
                        sample_type="resting",
                        created_at=now,
                        updated_at=now,
                    )
                )
        return samples

    async def fetch_heart_rate_batch(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[HeartRateSample]:
        if not self.is_connected() or not start_date or not end_date:
            return []
        with _readonly_fetch():
            records, resting_records = await self._fetch_pair(
                "heart_rate", "resting_heart_rate", start_date, end_date
            )
        return self._build_heart_rate_samples(records, resting_records)

    async def iter_heart_rate(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[HeartRateSample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        for sample in await self.fetch_heart_rate_batch(start_date, end_date):
            yield sample

    def _stress_level(self, score: int) -> str:
        if score < 30:
            return "low"
        if score < 60:
            return "medium"
        return "high"

    async def iter_spo2(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SpO2Sample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("spo2", start_date, end_date)
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        for item in records:
            payload = self._parse_value(item)
            collected_ts = self._optional_int(item.get("time"), strict=False)
            timestamp = self._optional_int(payload.get("time"), field="time") or collected_ts
            offset = item.get("zone_offset", 0)
            measured_at = self._optional_timestamp_datetime(timestamp, offset)
            field = "spo2" if payload.get("spo2") is not None else "value"
            spo2_val = self._optional_int(payload.get(field), field=field, max_value=100)
            if measured_at is None or spo2_val is None:
                continue
            yield SpO2Sample(
                id=f"mi_fitness_spo2_{timestamp}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=uid,
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._optional_timestamp_datetime(collected_ts, offset) or measured_at,
                timestamp=measured_at,
                spo2_pct=spo2_val,
                created_at=now,
                updated_at=now,
            )

    async def iter_stress(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[StressSample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("stress", start_date, end_date)
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        for item in records:
            payload = self._parse_value(item)
            collected_ts = self._optional_int(item.get("time"), strict=False)
            timestamp = self._optional_int(payload.get("time"), field="time") or collected_ts
            offset = item.get("zone_offset", 0)
            measured_at = self._optional_timestamp_datetime(timestamp, offset)
            field = next((key for key in ("stress", "score") if payload.get(key) is not None), "value")
            score = self._parse_non_negative_int(payload.get(field), field=field)
            if measured_at is None or score is None or score > 100:
                continue
            yield StressSample(
                id=f"mi_fitness_stress_{timestamp}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=uid,
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._optional_timestamp_datetime(collected_ts, offset) or measured_at,
                timestamp=measured_at,
                stress_score=score,
                level=self._stress_level(score),
                created_at=now,
                updated_at=now,
            )

    async def iter_abnormal_heart_beat(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[AbnormalHeartBeatEvent]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        with _readonly_fetch():
            records = await self._fetch_key("abnormal_heart_beat", start_date, end_date)
        for item in records:
            payload = self._parse_value(item)
            if not payload:
                continue
            offset = item.get("zone_offset", 0)
            collected_ts = self._optional_int(item.get("time"), strict=False)
            start_ts = self._optional_int(payload.get("start_time"), field="start_time") or collected_ts
            start_at = self._optional_timestamp_datetime(start_ts, offset)
            if start_at is None:
                continue
            end_at = self._optional_timestamp_datetime(self._optional_int(payload.get("end_time"), field="end_time"), offset) or start_at
            duration_seconds = max(0, int((end_at - start_at).total_seconds()))
            event_id = f"{item.get('sid', self.user_id)}_{start_ts}"
            yield AbnormalHeartBeatEvent(
                id=f"mi_fitness_abnormal_hr_{event_id}",
                provider="mi_fitness",
                source_type="cloud_session",
                source_record_id=str(item.get("time", "")) or None,
                user_id=self.user_id or "unknown",
                timezone=item.get("zone_name") or "UTC",
                collected_at=self._optional_timestamp_datetime(collected_ts, offset) or start_at,
                event_id=event_id,
                start_at=start_at,
                end_at=end_at,
                duration_seconds=duration_seconds,
            )
