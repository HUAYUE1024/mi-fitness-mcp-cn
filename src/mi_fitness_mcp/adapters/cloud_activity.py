"""Mi Fitness activity records (daily summaries + deduplicated minute-level intraday samples)."""

from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from mi_fitness_mcp.adapters.base import InvalidRecordError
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

        # First pass: parse and range-filter both streams before per-day bucketing so we can
        # deterministically reconcile any physical epoch reported under conflicting local dates.
        # parsed_steps entries: (raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, steps_int, dist, kcal)
        parsed_steps: list[tuple[int, int, str, datetime, datetime, str, str, int | None, float, float]] = []
        for item in records:
            item_day = self._item_day_if_known(item)
            try:
                payload = self._parse_value(item)
                if not payload:
                    if diag is not None:
                        diag.record_skip("empty_value", fatal=False)
                    continue
                collected_at = self._record_datetime(item)
                raw_ts = self._optional_int(payload.get("time"), field="time") or int(collected_at.timestamp())
            except InvalidRecordError:
                if item_day is not None and not (start_date <= item_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise
            zone_offset = int(item.get("zone_offset", 0) or 0)
            measured_at = self._timestamp_to_datetime(raw_ts, zone_offset)
            date_str = measured_at.date().isoformat()
            if not start_date <= date_str <= end_date:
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
            sid = str(item.get("sid") or "")
            tz_name = str(item.get("zone_name") or "UTC")
            parsed_steps.append(
                (raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, steps_int, distance or 0.0, calories or 0.0)
            )

        # parsed_cals entries: (raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, kcal)
        parsed_cals: list[tuple[int, int, str, datetime, datetime, str, str, float]] = []
        for item in calorie_records:
            item_day = self._item_day_if_known(item)
            try:
                payload = self._parse_value(item)
                if not payload:
                    if diag is not None:
                        diag.record_skip("empty_value", fatal=False)
                    continue
                collected_at = self._record_datetime(item)
                raw_ts = self._optional_int(payload.get("time"), field="time") or int(collected_at.timestamp())
            except InvalidRecordError:
                if item_day is not None and not (start_date <= item_day <= end_date):
                    if diag is not None:
                        diag.record_skip("out_of_range", fatal=False)
                    continue
                raise
            zone_offset = int(item.get("zone_offset", 0) or 0)
            measured_at = self._timestamp_to_datetime(raw_ts, zone_offset)
            date_str = measured_at.date().isoformat()
            if not start_date <= date_str <= end_date:
                if diag is not None:
                    diag.record_skip("out_of_range", fatal=False)
                continue
            calories = self._parse_non_negative_float(payload.get("calories"), field="calories")
            if calories is None:
                if diag is not None:
                    diag.record_skip("sentinel_value", fatal=False)
                continue
            sid = str(item.get("sid") or "")
            tz_name = str(item.get("zone_name") or "UTC")
            parsed_cals.append((raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, calories))

        # If the same UTC epoch appears under multiple local dates in one chunk (e.g., UTC vs +08:00),
        # assign that physical instant to a single deterministic local date so it neither double-counts
        # across two days nor collides on the (user_id, id) primary key.
        ts_dates: dict[int, set[str]] = defaultdict(set)
        for entry in parsed_steps:
            ts_dates[entry[0]].add(entry[2])
        for entry in parsed_cals:
            ts_dates[entry[0]].add(entry[2])
        conflicting_ts = {ts for ts, dates in ts_dates.items() if len(dates) > 1}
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
                entry[0] for entry in parsed_steps if entry[0] in conflicting_ts and entry[2] == winners[entry[0]][1][1]
            }
            reconciled_steps = []
            for entry in parsed_steps:
                raw_ts = entry[0]
                if raw_ts not in conflicting_ts:
                    reconciled_steps.append(entry)
                    continue
                win_off, win_day, win_tz = winners[raw_ts][1]
                if entry[2] == win_day:
                    reconciled_steps.append(entry)
                elif raw_ts in step_has_win:
                    if diag is not None:
                        diag.record_skip("ambiguous_offset_duplicate", fatal=False)
                else:
                    new_mat = self._timestamp_to_datetime(raw_ts, win_off)
                    reconciled_steps.append((raw_ts, win_off, win_day, new_mat, entry[4], win_tz, entry[6], entry[7], entry[8], entry[9]))
            parsed_steps = reconciled_steps

            cal_has_win = {
                entry[0] for entry in parsed_cals if entry[0] in conflicting_ts and entry[2] == winners[entry[0]][1][1]
            }
            reconciled_cals = []
            for entry in parsed_cals:
                raw_ts = entry[0]
                if raw_ts not in conflicting_ts:
                    reconciled_cals.append(entry)
                    continue
                win_off, win_day, win_tz = winners[raw_ts][1]
                if entry[2] == win_day:
                    reconciled_cals.append(entry)
                elif raw_ts in cal_has_win:
                    if diag is not None:
                        diag.record_skip("ambiguous_offset_duplicate", fatal=False)
                else:
                    new_mat = self._timestamp_to_datetime(raw_ts, win_off)
                    reconciled_cals.append((raw_ts, win_off, win_day, new_mat, entry[4], win_tz, entry[6], entry[7]))
            parsed_cals = reconciled_cals

        # Deduplicate multi-source records (e.g., band + phone `hlth.gen_*`) per physical
        # 30-minute bucket to match Mi Fitness App's half-hour bar aggregation:
        # - Records without `sid` share the "" bucket so single-source streams still sum normally.
        # - `steps` and `calories` streams are deduplicated independently because workout/basal
        #   calorie `sid`s do not always coincide 1:1 with step `sid`s.
        # - Retaining per-minute slices for the winning `sid` per 30-minute bucket ensures
        #   `SUM(activity_samples) == daily_activity` with zero multi-device double counting.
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
        # step_minutes[date][bucket][sid][raw_ts] = [steps_int_or_None, dist, step_kcal, measured_at, collected_at, tz]
        step_minutes: dict[str, dict[int, dict[str, dict[int, list[Any]]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(dict))
        )
        step_days: set[str] = set()

        for raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, steps_int, distance, calories in parsed_steps:
            if steps_int is not None:
                step_days.add(date_str)
            bucket = _physical_bucket_utc(raw_ts, zone_offset, bucket_seconds)
            acc = step_buckets[date_str][bucket][sid]
            if steps_int is not None:
                acc[0] += steps_int
            acc[1] += distance
            acc[2] += calories

            if tz_name != "UTC" or daily_meta[date_str]["timezone"] == "UTC":
                daily_meta[date_str]["timezone"] = tz_name
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at

            m_entry = step_minutes[date_str][bucket][sid].get(raw_ts)
            if m_entry is None:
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
                    m_entry[0] = (m_entry[0] or 0) + steps_int
                m_entry[1] += distance
                m_entry[2] += calories
                if collected_at > m_entry[4]:
                    m_entry[4] = collected_at
                if tz_name != "UTC":
                    m_entry[5] = tz_name

        calorie_buckets: dict[str, dict[int, dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )
        # cal_minutes[date][bucket][sid][raw_ts] = [kcal, measured_at, collected_at, tz]
        cal_minutes: dict[str, dict[int, dict[str, dict[int, list[Any]]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(dict))
        )
        for raw_ts, zone_offset, date_str, measured_at, collected_at, tz_name, sid, calories in parsed_cals:
            bucket = _physical_bucket_utc(raw_ts, zone_offset, bucket_seconds)
            calorie_buckets[date_str][bucket][sid] += calories

            if tz_name != "UTC" or daily_meta[date_str]["timezone"] == "UTC":
                daily_meta[date_str]["timezone"] = tz_name
            if (
                daily_meta[date_str]["collected_at"] is None
                or collected_at > daily_meta[date_str]["collected_at"]
            ):
                daily_meta[date_str]["collected_at"] = collected_at

            c_entry = cal_minutes[date_str][bucket][sid].get(raw_ts)
            if c_entry is None:
                cal_minutes[date_str][bucket][sid][raw_ts] = [calories, measured_at, collected_at, tz_name]
            else:
                c_entry[0] += calories
                if collected_at > c_entry[2]:
                    c_entry[2] = collected_at
                if tz_name != "UTC":
                    c_entry[3] = tz_name

        uid = self.user_id or "unknown"
        daily_records: list[DailyActivity] = []
        sample_records: list[ActivitySample] = []
        day_streams: dict[str, tuple[bool, bool]] = {}

        for date_str in sorted(daily_meta):
            steps_total = 0
            distance_total = 0.0
            step_kcal_total = 0.0
            # winning_steps_by_ts[raw_ts] = (steps_int_or_None, dist, step_kcal, measured_at, collected_at, tz, sid)
            winning_steps_by_ts: dict[int, list[Any]] = {}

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
                steps_total += int(winner[0])
                distance_total += float(winner[1])
                step_kcal_total += float(winner[2])
                for raw_ts, m_entry in step_minutes[date_str][bucket][win_sid].items():
                    prev = winning_steps_by_ts.get(raw_ts)
                    if prev is None:
                        winning_steps_by_ts[raw_ts] = [*m_entry, win_sid]
                    else:
                        if m_entry[0] is not None:
                            prev[0] = (prev[0] or 0) + m_entry[0]
                        prev[1] += m_entry[1]
                        prev[2] += m_entry[2]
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
                    cal_stream_total += float(sids[win_cal_sid])
                    for raw_ts, c_entry in cal_minutes[date_str][bucket][win_cal_sid].items():
                        prev = winning_cals_by_ts.get(raw_ts)
                        if prev is None:
                            winning_cals_by_ts[raw_ts] = [*c_entry, win_cal_sid]
                        else:
                            prev[0] += c_entry[0]
                            if c_entry[2] > prev[2]:
                                prev[2] = c_entry[2]

            # Never discard positive step-embedded calories when the standalone calorie stream only emitted 0.0.
            use_standalone_cal = bool(cal_date_buckets) and (cal_stream_total > 0.0 or step_kcal_total == 0.0)
            active_kcal_total = cal_stream_total if use_standalone_cal else step_kcal_total

            meta = daily_meta[date_str]
            has_steps_observed = date_str in step_days
            has_activity_stream = bool(step_buckets.get(date_str))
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
                    distance_m=distance_total,
                    active_kcal=active_kcal_total,
                )
            )

            all_ts = sorted(set(winning_steps_by_ts) | (set(winning_cals_by_ts) if use_standalone_cal else set()))
            for raw_ts in all_ts:
                s_row = winning_steps_by_ts.get(raw_ts)
                c_row = winning_cals_by_ts.get(raw_ts) if use_standalone_cal else None
                if s_row is not None and c_row is not None:
                    measured_at = s_row[3]
                    collected_at = max(s_row[4], c_row[2])
                    tz_name = s_row[5] if s_row[5] != "UTC" else c_row[3]
                    sid_val = s_row[6] or c_row[4]
                    steps_val = s_row[0]
                    dist_val = float(s_row[1])
                    kcal_val = float(c_row[0])
                    cal_src = "calories"
                elif s_row is not None:
                    measured_at = s_row[3]
                    collected_at = s_row[4]
                    tz_name = s_row[5]
                    sid_val = s_row[6]
                    steps_val = s_row[0]
                    dist_val = float(s_row[1])
                    kcal_val = 0.0 if use_standalone_cal else float(s_row[2])
                    cal_src = "none" if use_standalone_cal else "steps"
                else:
                    assert c_row is not None
                    measured_at = c_row[1]
                    collected_at = c_row[2]
                    tz_name = c_row[3]
                    sid_val = c_row[4]
                    steps_val = None
                    dist_val = 0.0
                    kcal_val = float(c_row[0])
                    cal_src = "calories"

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
                        bucket_start=_bucket_start_iso(measured_at),
                        sid=sid_val,
                        steps=steps_val,
                        distance_m=dist_val,
                        active_kcal=kcal_val,
                        calories_source=cal_src,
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
