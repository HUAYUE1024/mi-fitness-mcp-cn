"""Mi Fitness samples records."""


from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    HeartRateSample,
    SpO2Sample,
    StressSample,
)

from .cloud_records import _padded_date_window, _readonly_fetch, active_sync_diagnostics


class SampleRecords:
    def _build_heart_rate_samples(
        self,
        records: list[dict[str, Any]],
        resting_records: list[dict[str, Any]],
        *,
        date_bounds: tuple[str, str] | None = None,
    ) -> list[HeartRateSample]:
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        diag = active_sync_diagnostics()
        if diag is not None:
            diag.record_upstream_fallback(len(records) + len(resting_records))
        samples: list[HeartRateSample] = []
        append = samples.append

        if records:
            for item in records:
                try:
                    payload = self._parse_value(item)
                    bpm = self._optional_int(payload.get("bpm"), field="bpm")
                    if bpm is None:
                        if diag is not None:
                            diag.record_skip("sentinel_value" if payload else "empty_value", fatal=False)
                        continue
                    sample_type = "active" if self._optional_int(payload.get("type"), field="type") else "passive"
                    raw_time = item.get("time", "")
                    dt = self._require_positive_record_datetime(item)
                except InvalidRecordError:
                    if date_bounds is not None:
                        item_day = self._item_day_if_known(item)
                        if item_day is not None and not (date_bounds[0] <= item_day <= date_bounds[1]):
                            if diag is not None:
                                diag.record_skip("out_of_range", fatal=False)
                            continue
                    raise
                if date_bounds is not None and not (date_bounds[0] <= dt.date().isoformat() <= date_bounds[1]):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                ts = int(dt.timestamp())
                if diag is not None:
                    diag.record_parsed()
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
                try:
                    payload = self._parse_value(item)
                    bpm = self._optional_int(payload.get("bpm"), field="bpm")
                    if bpm is None:
                        if diag is not None:
                            diag.record_skip("sentinel_value" if payload else "empty_value", fatal=False)
                        continue
                    raw_time = item.get("time", "")
                    collected_at = self._require_positive_record_datetime(item)
                    rec_ts = int(collected_at.timestamp())
                    ts = self._optional_int(payload.get("date_time"), field="date_time") or rec_ts
                    measured_at = collected_at if ts == rec_ts else self._timestamp_to_datetime(ts, item.get("zone_offset"))
                except InvalidRecordError:
                    if date_bounds is not None:
                        item_day = self._item_day_if_known(item)
                        if item_day is not None and not (date_bounds[0] <= item_day <= date_bounds[1]):
                            if diag is not None:
                                diag.record_skip("out_of_range", fatal=False)
                            continue
                    raise
                if date_bounds is not None and not (date_bounds[0] <= measured_at.date().isoformat() <= date_bounds[1]):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                if diag is not None:
                    diag.record_parsed()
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
        pad = self._request_timezone() == UTC
        fetch_start, fetch_end = _padded_date_window(start_date, end_date) if pad else (start_date, end_date)
        with _readonly_fetch():
            records, resting_records = await self._fetch_pair(
                "heart_rate", "resting_heart_rate", fetch_start, fetch_end
            )
        return self._build_heart_rate_samples(
            records, resting_records, date_bounds=(start_date, end_date) if pad else None
        )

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

        pad = self._request_timezone() == UTC
        fetch_start, fetch_end = _padded_date_window(start_date, end_date) if pad else (start_date, end_date)
        diag = active_sync_diagnostics()
        with _readonly_fetch():
            records = await self._fetch_key("spo2", fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records))
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        for item in records:
            measured_day: str | None = None
            try:
                payload = self._parse_value(item)
                collected_ts = self._optional_int(item.get("time"), strict=False)
                timestamp = self._optional_int(payload.get("time"), field="time") or collected_ts
                offset = item.get("zone_offset", 0)
                measured_at = self._optional_timestamp_datetime(timestamp, offset)
                if measured_at is not None:
                    measured_day = measured_at.date().isoformat()
                    if pad and not (start_date <= measured_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                spo2_val = self._optional_int(payload.get("spo2"), field="spo2", max_value=100)
                if spo2_val is None:
                    spo2_val = self._optional_int(payload.get("value"), field="value", max_value=100)
            except InvalidRecordError:
                if pad:
                    effective_day = measured_day or self._item_day_if_known(item)
                    if effective_day is not None and not (start_date <= effective_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                raise
            if measured_at is None:
                if pad:
                    item_day = self._item_day_if_known(item)
                    if item_day is not None and not (start_date <= item_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                if diag is not None:
                    diag.record_skip("invalid_timestamp" if (item.get("time") not in (None, "") or payload.get("time") not in (None, "")) else "missing_timestamp", fatal=True)
                continue
            if spo2_val is None:
                if diag is not None:
                    diag.record_skip("sentinel_value" if payload else "empty_value", fatal=False)
                continue
            if diag is not None:
                diag.record_parsed()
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

        pad = self._request_timezone() == UTC
        fetch_start, fetch_end = _padded_date_window(start_date, end_date) if pad else (start_date, end_date)
        diag = active_sync_diagnostics()
        with _readonly_fetch():
            records = await self._fetch_key("stress", fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records))
        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        for item in records:
            measured_day: str | None = None
            try:
                payload = self._parse_value(item)
                collected_ts = self._optional_int(item.get("time"), strict=False)
                timestamp = self._optional_int(payload.get("time"), field="time") or collected_ts
                offset = item.get("zone_offset", 0)
                measured_at = self._optional_timestamp_datetime(timestamp, offset)
                if measured_at is not None:
                    measured_day = measured_at.date().isoformat()
            except InvalidRecordError:
                if pad:
                    effective_day = measured_day or self._item_day_if_known(item)
                    if effective_day is not None and not (start_date <= effective_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                raise
            if measured_at is None:
                if pad:
                    item_day = self._item_day_if_known(item)
                    if item_day is not None and not (start_date <= item_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                if diag is not None:
                    diag.record_skip("invalid_timestamp" if (item.get("time") not in (None, "") or payload.get("time") not in (None, "")) else "missing_timestamp", fatal=True)
                continue
            if pad and not (start_date <= measured_at.date().isoformat() <= end_date):
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue
            score = None
            try:
                for key in ("stress", "score", "value"):
                    candidate = self._parse_non_negative_int(payload.get(key), field=key)
                    if candidate is not None and candidate <= 100:
                        score = candidate
                        break
            except InvalidRecordError:
                if pad:
                    effective_day = measured_day or self._item_day_if_known(item)
                    if effective_day is not None and not (start_date <= effective_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                raise
            if score is None:
                if diag is not None:
                    diag.record_skip("sentinel_value" if payload else "empty_value", fatal=False)
                continue
            if diag is not None:
                diag.record_parsed()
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

        pad = self._request_timezone() == UTC
        fetch_start, fetch_end = _padded_date_window(start_date, end_date) if pad else (start_date, end_date)
        diag = active_sync_diagnostics()
        with _readonly_fetch():
            records = await self._fetch_key("abnormal_heart_beat", fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records))
        for item in records:
            try:
                payload = self._parse_value(item)
                if not payload:
                    if diag is not None:
                        diag.record_skip("empty_value", fatal=False)
                    continue
                offset = item.get("zone_offset", 0)
                collected_ts = self._optional_int(item.get("time"), strict=False)
                start_ts = self._optional_int(payload.get("start_time"), field="start_time") or collected_ts
                start_at = self._optional_timestamp_datetime(start_ts, offset)
            except InvalidRecordError:
                if pad:
                    item_day = self._item_day_if_known(item)
                    if item_day is not None and not (start_date <= item_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                raise
            if start_at is None:
                if pad:
                    item_day = self._item_day_if_known(item)
                    if item_day is not None and not (start_date <= item_day <= end_date):
                        if diag is not None:
                            diag.record_skip("out_of_range", fatal=False)
                        continue
                if diag is not None:
                    diag.record_skip("invalid_timestamp" if (item.get("time") not in (None, "") or payload.get("start_time") not in (None, "")) else "missing_timestamp", fatal=True)
                continue
            if pad and not (start_date <= start_at.date().isoformat() <= end_date):
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue
            raw_end_ts = self._optional_int(payload.get("end_time"), field="end_time")
            end_at = self._optional_timestamp_datetime(raw_end_ts, offset) or start_at
            if end_at < start_at:
                if diag is not None:
                    diag.record_skip("invalid_order", fatal=True)
                continue
            duration_seconds = max(0, int((end_at - start_at).total_seconds()))
            event_id = f"{item.get('sid', self.user_id)}_{start_ts}"
            if diag is not None:
                diag.record_parsed()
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
