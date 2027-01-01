"""Mi Fitness activity records (daily summaries + deduplicated minute-level intraday samples)."""

import math
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError
from mi_fitness_mcp.constants import MAX_SQLITE_LIMIT
from mi_fitness_mcp.models import ActivitySample, DailyActivity

from .cloud_records import _padded_date_window, _readonly_fetch, active_sync_diagnostics


def _bucket_start_iso(measured_at: datetime) -> str:
    """Format the local 30-minute bucket start timestamp matching measured_at's offset."""
    half_min = 0 if measured_at.minute < 30 else 30
    return measured_at.replace(minute=half_min, second=0, microsecond=0).isoformat()


def _physical_bucket_utc(raw_ts: int, zone_offset: int, bucket_seconds: int = 1800) -> int:
    """Return the physical UTC epoch start of the device-local 30-minute bucket.

    Using local floor mapped back to UTC keeps DST fall-back repeated half-hours
    (e.g., 01:00-04:00 vs 01:00-05:00) distinct while still deduplicating devices
    in the same physical half-hour and supporting half/quarter-hour timezone offsets.
    """
    return ((raw_ts + zone_offset) // bucket_seconds) * bucket_seconds - zone_offset


class ActivityRecords:
    async def fetch_daily_activity_bundle(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> tuple[list[DailyActivity], list[ActivitySample], dict[str, tuple[bool, bool]]]:
        """Fetch daily activity summaries and deduplicated minute-level samples in one upstream round-trip.

        Returns `(daily_records, sample_records, day_streams)` where `day_streams[date]` is
        `(has_activity_stream, has_standalone_calories_stream)`.
        """
        if not self.is_connected() or not start_date or not end_date:
            return [], [], {}

        # The cloud filters by upload time in the region's clock. Include the
        # complete device-local measurement days and one full next upload day.
        fetch_start, fetch_end = _padded_date_window(start_date, end_date, before_days=1, after_days=2)
        diag = active_sync_diagnostics()
        with _readonly_fetch():
            records, calorie_records = await self._fetch_pair("steps", "calories", fetch_start, fetch_end)
        if diag is not None:
            diag.record_upstream_fallback(len(records) + len(calorie_records))

        # First pass: parse ALL records across the padded window BEFORE range filtering so
        # cross-chunk boundary epochs with conflicting offsets (e.g. UTC vs +08:00 across a
        # 7-day chunk boundary) resolve to the exact same winning local date in every chunk.
        # parsed_steps: (raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, steps_int, dist, kcal)
        parsed_steps: list[tuple[int, int, str, datetime, datetime, str, str, int | None, float | None, float | None]] = []
        for item in records:
            measured_day: str | None = None
            try:
                payload = self._parse_value(item)
                if not payload:
                    if diag is not None:
                        diag.record_skip("empty_value", fatal=False)
                    continue
                collected_ts = self._optional_int(item.get("time"), strict=False)
                raw_ts = self._optional_int(payload.get("time"), field="time") or collected_ts
                zone_offset = item.get("zone_offset", 0)
                self._validate_zone_offset(zone_offset)
                if not raw_ts or raw_ts <= 0:
                    raise InvalidRecordError(
                        "invalid_timestamp", field="time", expected="positive Unix timestamp", received=payload.get("time", item.get("time"))
                    )
                zone_offset = int(zone_offset or 0)
                measured_at = self._timestamp_to_datetime(raw_ts, zone_offset)
                collected_at = self._optional_timestamp_datetime(collected_ts, zone_offset) or measured_at
                date_str = measured_at.date().isoformat()
                measured_day = date_str
                if not (fetch_start <= date_str <= fetch_end):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                steps = self._parse_non_negative_float(payload.get("steps"), field="steps")
                distance = self._parse_non_negative_float(payload.get("distance"), field="distance")
                calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
                if steps is None and distance is None and calories is None:
                    if diag is not None:
                        diag.record_skip("sentinel_value", fatal=False)
                    continue
                steps_int: int | None = None
                if steps is not None:
                    if not steps.is_integer():
                        raise InvalidRecordError(
                            "invalid_step_count", field="steps", expected="integer", received=payload.get("steps")
                        )
                    steps_int = int(steps)
                    if steps_int > MAX_SQLITE_LIMIT:
                        raise InvalidRecordError(
                            "invalid_step_count", field="steps", expected="<= MAX_SQLITE_LIMIT", received=payload.get("steps")
                        )
            except InvalidRecordError:
                effective_day = measured_day or self._item_day_if_known(item)
                if effective_day is not None and not (start_date <= effective_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise
            sid = str(item.get("sid") or "")
            tz_name = str(item.get("zone_name") or "UTC")
            parsed_steps.append(
                (raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, steps_int, distance, calories)
            )

        # parsed_cals: (raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, kcal)
        parsed_cals: list[tuple[int, int, str, datetime, datetime, str, str, float]] = []
        for item in calorie_records:
            measured_day = None
            try:
                payload = self._parse_value(item)
                if not payload:
                    if diag is not None:
                        diag.record_skip("empty_value", fatal=False)
                    continue
                collected_ts = self._optional_int(item.get("time"), strict=False)
                raw_ts = self._optional_int(payload.get("time"), field="time") or collected_ts
                zone_offset = item.get("zone_offset", 0)
                self._validate_zone_offset(zone_offset)
                if not raw_ts or raw_ts <= 0:
                    raise InvalidRecordError(
                        "invalid_timestamp", field="time", expected="positive Unix timestamp", received=payload.get("time", item.get("time"))
                    )
                zone_offset = int(zone_offset or 0)
                measured_at = self._timestamp_to_datetime(raw_ts, zone_offset)
                collected_at = self._optional_timestamp_datetime(collected_ts, zone_offset) or measured_at
                date_str = measured_at.date().isoformat()
                measured_day = date_str
                if not (fetch_start <= date_str <= fetch_end):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
                if calories is None:
                    if diag is not None:
                        diag.record_skip("sentinel_value", fatal=False)
                    continue
            except InvalidRecordError:
                effective_day = measured_day or self._item_day_if_known(item)
                if effective_day is not None and not (start_date <= effective_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise
            sid = str(item.get("sid") or "")
            tz_name = str(item.get("zone_name") or "UTC")
            parsed_cals.append((raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, calories))

        # Reconcile ANY physical epoch reported under multiple zone_offsets (whether spanning
        # two local dates across a chunk boundary or different sub-hour offsets on the same date)
        # BEFORE filtering to [start_date, end_date].
        ts_offsets: dict[int, set[int]] = defaultdict(set)
        for entry in parsed_steps:
            ts_offsets[entry[0]].add(entry[1])
        for entry in parsed_cals:
            ts_offsets[entry[0]].add(entry[1])
        conflicting_ts = {ts for ts, offsets in ts_offsets.items() if len(offsets) > 1}
        if conflicting_ts:
            # Winner preference: non-UTC offset/zone > latest upload > non-phone device > deterministic tie-break.
            winners: dict[int, tuple[tuple[Any, ...], tuple[int, str, str]]] = {}
            for raw_ts, zoff, dstr, _mat, cat, tzn, sid, *_ in parsed_steps:
                if raw_ts not in conflicting_ts:
                    continue
                rank = (int(zoff != 0 or tzn != "UTC"), cat, 0 if sid.startswith("hlth.gen_") else 1, zoff, dstr, tzn)
                prev = winners.get(raw_ts)
                if prev is None or rank > prev[0]:
                    winners[raw_ts] = (rank, (zoff, dstr, tzn))
            for raw_ts, zoff, dstr, _mat, cat, tzn, sid, _kcal in parsed_cals:
                if raw_ts not in conflicting_ts:
                    continue
                rank = (int(zoff != 0 or tzn != "UTC"), cat, 0 if sid.startswith("hlth.gen_") else 1, zoff, dstr, tzn)
                prev = winners.get(raw_ts)
                if prev is None or rank > prev[0]:
                    winners[raw_ts] = (rank, (zoff, dstr, tzn))

            step_has_win = {
                entry[0]
                for entry in parsed_steps
                if entry[0] in conflicting_ts and entry[1] == winners[entry[0]][1][0]
            }
            reconciled_steps = []
            for entry in parsed_steps:
                raw_ts = entry[0]
                if raw_ts not in conflicting_ts:
                    reconciled_steps.append(entry)
                    continue
                win_off, win_day, win_tz = winners[raw_ts][1]
                if entry[1] == win_off:
                    reconciled_steps.append(entry)
                elif raw_ts in step_has_win:
                    if diag is not None:
                        diag.record_skip("ambiguous_offset_duplicate", fatal=False)
                else:
                    new_mat = self._timestamp_to_datetime(raw_ts, win_off)
                    reconciled_steps.append((raw_ts, win_off, win_day, new_mat, entry[4], win_tz, entry[6], entry[7], entry[8], entry[9]))
            parsed_steps = reconciled_steps

            cal_has_win = {
                entry[0]
                for entry in parsed_cals
                if entry[0] in conflicting_ts and entry[1] == winners[entry[0]][1][0]
            }
            reconciled_cals = []
            for entry in parsed_cals:
                raw_ts = entry[0]
                if raw_ts not in conflicting_ts:
                    reconciled_cals.append(entry)
                    continue
                win_off, win_day, win_tz = winners[raw_ts][1]
                if entry[1] == win_off:
                    reconciled_cals.append(entry)
                elif raw_ts in cal_has_win:
                    if diag is not None:
                        diag.record_skip("ambiguous_offset_duplicate", fatal=False)
                else:
                    new_mat = self._timestamp_to_datetime(raw_ts, win_off)
                    reconciled_cals.append((raw_ts, win_off, win_day, new_mat, entry[4], win_tz, entry[6], entry[7]))
            parsed_cals = reconciled_cals

        # Now apply the requested [start_date, end_date] filter and deduplicate exact pagination repeats
        # (same sid, measurement epoch, upload timestamp, offset, and values) while still summing
        # distinct late delta uploads that carry different upload timestamps.
        bucket_seconds = 1800
        daily_meta: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "timezone": "UTC",
                "collected_at": None,
            }
        )
        # step_minutes[date][bucket][sid][raw_ts] = [steps_int_or_None, dist, step_kcal, measured_at, collected_at, tz]
        step_minutes: dict[str, dict[int, dict[str, dict[int, list[Any]]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(dict))
        )
        seen_step_items: set[tuple[Any, ...]] = set()
        for entry in parsed_steps:
            raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, steps_int, distance, calories = entry
            if not (start_date <= date_str <= end_date):
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue
            dedup_key = (sid, raw_ts, int(collected_at.timestamp()), zone_offset, steps_int, distance, calories)
            if dedup_key in seen_step_items:
                continue
            seen_step_items.add(dedup_key)
            bucket = _physical_bucket_utc(raw_ts, zone_offset, bucket_seconds)
            if tz_name != "UTC" or daily_meta[date_str]["timezone"] == "UTC":
                daily_meta[date_str]["timezone"] = tz_name
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at
            prev = step_minutes[date_str][bucket][sid].get(raw_ts)
            if prev is None:
                step_minutes[date_str][bucket][sid][raw_ts] = [
                    steps_int,
                    distance,
                    calories,
                    measured_at,
                    collected_at,
                    tz_name,
                ]
            else:
                if steps_int is not None:
                    prev[0] = (prev[0] or 0) + steps_int
                if distance is not None:
                    prev[1] = (prev[1] or 0.0) + distance
                if calories is not None:
                    prev[2] = (prev[2] or 0.0) + calories
                if collected_at > prev[4]:
                    prev[4] = collected_at
                if tz_name != "UTC":
                    prev[5] = tz_name

        # cal_minutes[date][bucket][sid][raw_ts] = [kcal, measured_at, collected_at, tz]
        cal_minutes: dict[str, dict[int, dict[str, dict[int, list[Any]]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(dict))
        )
        seen_cal_items: set[tuple[Any, ...]] = set()
        for entry in parsed_cals:
            raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, calories = entry
            if not (start_date <= date_str <= end_date):
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue
            dedup_key = (sid, raw_ts, int(collected_at.timestamp()), zone_offset, calories)
            if dedup_key in seen_cal_items:
                continue
            seen_cal_items.add(dedup_key)
            bucket = _physical_bucket_utc(raw_ts, zone_offset, bucket_seconds)
            if tz_name != "UTC" or daily_meta[date_str]["timezone"] == "UTC":
                daily_meta[date_str]["timezone"] = tz_name
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at
            prev = cal_minutes[date_str][bucket][sid].get(raw_ts)
            if prev is None:
                cal_minutes[date_str][bucket][sid][raw_ts] = [calories, measured_at, collected_at, tz_name]
            else:
                prev[0] += calories
                if collected_at > prev[2]:
                    prev[2] = collected_at
                if tz_name != "UTC":
                    prev[3] = tz_name

        # Deduplicate multi-source records (e.g., band + phone `hlth.gen_*`) per physical
        # 30-minute bucket from the deduplicated minute slices.
        step_buckets: dict[str, dict[int, dict[str, tuple[int, float, float]]]] = {}
        for date_str, buckets in step_minutes.items():
            bmap: dict[int, dict[str, tuple[int, float, float]]] = {}
            for bucket, sids in buckets.items():
                smap: dict[str, tuple[int, float, float]] = {}
                for sid, ts_map in sids.items():
                    s_sum = 0
                    d_sum = 0.0
                    k_sum = 0.0
                    for m_entry in ts_map.values():
                        if m_entry[0] is not None:
                            s_sum += m_entry[0]
                        d_sum += m_entry[1] or 0.0
                        k_sum += m_entry[2] or 0.0
                    if s_sum > MAX_SQLITE_LIMIT or not math.isfinite(d_sum) or not math.isfinite(k_sum):
                        raise InvalidRecordError(
                            "invalid_activity_total",
                            field="steps/distance/calories",
                            expected="finite bounded values",
                            received=(s_sum, d_sum, k_sum),
                        )
                    smap[sid] = (s_sum, d_sum, k_sum)
                bmap[bucket] = smap
            step_buckets[date_str] = bmap

        calorie_buckets: dict[str, dict[int, dict[str, float]]] = {}
        for date_str, buckets in cal_minutes.items():
            bmap_c: dict[int, dict[str, float]] = {}
            for bucket, sids in buckets.items():
                smap_c: dict[str, float] = {}
                for sid, ts_map in sids.items():
                    k_sum = sum(c_entry[0] for c_entry in ts_map.values())
                    if not math.isfinite(k_sum):
                        raise InvalidRecordError(
                            "invalid_activity_total",
                            field="calories",
                            expected="finite non-negative float",
                            received=k_sum,
                        )
                    smap_c[sid] = k_sum
                bmap_c[bucket] = smap_c
            calorie_buckets[date_str] = bmap_c

        now = datetime.now(UTC).replace(tzinfo=None)
        uid = self.user_id or "unknown"
        daily_records: list[DailyActivity] = []
        sample_records: list[ActivitySample] = []
        day_streams: dict[str, tuple[bool, bool]] = {}
        bucket_iso_cache: dict[tuple[str, int, int, Any], str] = {}

        for date_str in sorted(daily_meta):
            steps_total = 0
            distance_total = 0.0
            step_kcal_total = 0.0
            # winning_steps_by_ts[raw_ts] = [steps_int_or_None, dist, step_kcal, measured_at, collected_at, tz, sid]
            winning_steps_by_ts: dict[int, list[Any]] = {}
            discarded_steps: set[int] = set()
            discarded_cals: set[int] = set()

            for bucket, sids in step_buckets.get(date_str, {}).items():
                win_sid = max(
                    sids.keys(),
                    key=lambda s: (
                        sids[s][0],
                        sids[s][1],
                        sids[s][2],
                        0 if s.startswith("hlth.gen_") else 1,
                        s,
                    ),
                )
                winner = sids[win_sid]
                for sid in sids:
                    if sid != win_sid:
                        discarded_steps.update(step_minutes[date_str][bucket][sid])
                steps_total += winner[0]
                distance_total += winner[1]
                step_kcal_total += winner[2]
                for raw_ts, m_entry in step_minutes[date_str][bucket][win_sid].items():
                    prev = winning_steps_by_ts.get(raw_ts)
                    if prev is None:
                        winning_steps_by_ts[raw_ts] = [*m_entry, win_sid]
                    else:
                        if m_entry[0] is not None:
                            prev[0] = (prev[0] or 0) + m_entry[0]
                        for idx in (1, 2):
                            if m_entry[idx] is not None:
                                prev[idx] = (prev[idx] or 0.0) + m_entry[idx]
                        if m_entry[4] > prev[4]:
                            prev[4] = m_entry[4]

            cal_date_buckets = calorie_buckets.get(date_str)
            cal_stream_total = 0.0
            winning_cals_by_ts: dict[int, list[Any]] = {}
            if cal_date_buckets:
                for bucket, sids in cal_date_buckets.items():
                    win_cal_sid = max(
                        sids.keys(),
                        key=lambda s: (sids[s], 0 if s.startswith("hlth.gen_") else 1, s),
                    )
                    cal_stream_total += sids[win_cal_sid]
                    for sid in sids:
                        if sid != win_cal_sid:
                            discarded_cals.update(cal_minutes[date_str][bucket][sid])
                    for raw_ts, c_entry in cal_minutes[date_str][bucket][win_cal_sid].items():
                        prev = winning_cals_by_ts.get(raw_ts)
                        if prev is None:
                            winning_cals_by_ts[raw_ts] = [*c_entry, win_cal_sid]
                        else:
                            prev[0] += c_entry[0]
                            if c_entry[2] > prev[2]:
                                prev[2] = c_entry[2]

            if (
                steps_total > MAX_SQLITE_LIMIT
                or not math.isfinite(distance_total)
                or not math.isfinite(step_kcal_total)
                or not math.isfinite(cal_stream_total)
            ):
                raise InvalidRecordError(
                    "invalid_activity_total",
                    field="steps/distance/calories",
                    expected="finite bounded values",
                    received=(steps_total, distance_total, step_kcal_total, cal_stream_total),
                )

            # Never discard positive step-embedded calories when the standalone calorie stream only emitted 0.0.
            use_standalone_cal = bool(cal_date_buckets) and (cal_stream_total > 0.0 or step_kcal_total == 0.0)
            # Bucket scores use zero as the additive identity; evidence comes only from winners.
            observed_distance = any(r[1] is not None for r in winning_steps_by_ts.values())
            observed_kcal = use_standalone_cal or any(r[2] is not None for r in winning_steps_by_ts.values())
            active_kcal_total = round(cal_stream_total if use_standalone_cal else step_kcal_total, 2)

            meta = daily_meta[date_str]
            has_activity_stream = bool(winning_steps_by_ts)
            has_steps_observed = any(s_row[0] is not None for s_row in winning_steps_by_ts.values())
            day_streams[date_str] = (has_activity_stream, use_standalone_cal)

            if diag is not None:
                diag.record_parsed()
            daily_records.append(
                DailyActivity(
                    id=f"mi_fitness_activity_{date_str}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    user_id=uid,
                    timezone=str(meta["timezone"]),
                    collected_at=meta["collected_at"],
                    date=date_str,
                    steps=steps_total,
                    steps_recorded=has_steps_observed,
                    distance_m=round(distance_total, 2) if observed_distance else None,
                    active_kcal=active_kcal_total if observed_kcal else None,
                    created_at=now,
                    updated_at=now,
                )
            )

            all_ts = sorted(set(winning_steps_by_ts) | (set(winning_cals_by_ts) if use_standalone_cal else set()))
            for raw_ts in all_ts:
                s_row = winning_steps_by_ts.get(raw_ts)
                c_row = winning_cals_by_ts.get(raw_ts) if use_standalone_cal else None
                discarded = None
                if s_row is None and raw_ts in discarded_steps:
                    discarded = "steps"
                elif use_standalone_cal and c_row is None and raw_ts in discarded_cals:
                    discarded = "calories"
                if s_row is not None and c_row is not None:
                    measured_at = s_row[3]
                    collected_at = max(s_row[4], c_row[2])
                    tz_name = s_row[5] if s_row[5] != "UTC" else c_row[3]
                    sid_val = s_row[6] or c_row[4]
                    steps_val = s_row[0]
                    dist_val = s_row[1]
                    kcal_val = float(c_row[0])
                    cal_src = "calories"
                elif s_row is not None:
                    measured_at = s_row[3]
                    collected_at = s_row[4]
                    tz_name = s_row[5]
                    sid_val = s_row[6]
                    steps_val = s_row[0]
                    dist_val = s_row[1]
                    kcal_val = None if use_standalone_cal else s_row[2]
                    cal_src = "none" if kcal_val is None else "steps"
                else:
                    assert c_row is not None
                    measured_at = c_row[1]
                    collected_at = c_row[2]
                    tz_name = c_row[3]
                    sid_val = c_row[4]
                    steps_val = None
                    dist_val = None
                    kcal_val = float(c_row[0])
                    cal_src = "calories"

                bkey = (date_str, measured_at.hour, 0 if measured_at.minute < 30 else 30, measured_at.tzinfo)
                bucket_start = bucket_iso_cache.get(bkey)
                if bucket_start is None:
                    bucket_start = _bucket_start_iso(measured_at)
                    bucket_iso_cache[bkey] = bucket_start

                sample_records.append(
                    ActivitySample(
                        id=f"mi_fitness_act_min_{raw_ts}",
                        provider="mi_fitness",
                        source_type="cloud_session",
                        source_record_id=str(raw_ts),
                        user_id=uid,
                        timezone=str(tz_name or meta["timezone"]),
                        collected_at=collected_at,
                        date=date_str,
                        timestamp=measured_at,
                        bucket_start=bucket_start,
                        sid=sid_val,
                        steps=steps_val,
                        distance_m=dist_val,
                        active_kcal=kcal_val,
                        calories_source=cal_src,
                        calories_sid=c_row[4] if c_row is not None else None,
                        discarded_stream=discarded,
                        created_at=now,
                        updated_at=now,
                    )
                )

        return daily_records, sample_records, day_streams

    async def iter_daily_activity(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[DailyActivity]:
        daily_records, _, _ = await self.fetch_daily_activity_bundle(start_date, end_date)
        for record in daily_records:
            yield record
