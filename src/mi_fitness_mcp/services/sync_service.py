"""Sync service: pulls records from an adapter and upserts them in per-chunk transactions."""

import asyncio
import contextlib
import logging
import os
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from operator import attrgetter
from typing import Any

from pydantic import ValidationError

from mi_fitness_mcp.adapters.base import DataAdapter, IncompletePageError, InvalidRecordError
from mi_fitness_mcp.adapters.cloud_records import SyncDiagnostics, collect_sync_diagnostics
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.constants import SYNC_LOOKBACK_DAYS
from mi_fitness_mcp.reporting import local_today_str, timezone_name
from mi_fitness_mcp.security import FileLockBusyError
from mi_fitness_mcp.services._async import _finish_worker_on_cancel
from mi_fitness_mcp.services.analytics import DEFAULT_GAP_TYPES, AnalyticsService
from mi_fitness_mcp.storage import Database, validate_date
from mi_fitness_mcp.storage.schema import TABLES

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]
DEFAULT_SYNC_CONCURRENCY = 3

ADAPTER_ITERATORS = {
    "daily_activity": "iter_daily_activity",
    "sleep": "iter_sleep_sessions",
    "workouts": "iter_workouts",
    "body_measurements": "iter_body_measurements",
    "heart_rate": "iter_heart_rate",
    "spo2": "iter_spo2",
    "stress": "iter_stress",
    "abnormal_heart_beat": "iter_abnormal_heart_beat",
}


def validate_gap_request(data_types: list[str] | None, start: str | None, end: str | None, full: bool) -> None:
    if full or not start or not end or not data_types or not set(data_types) <= set(DEFAULT_GAP_TYPES):
        raise ValueError("gaps_only requires explicit dates, core data types and no force_full_sync")
    days = (datetime.fromisoformat(validate_date(end)) - datetime.fromisoformat(validate_date(start))).days
    if not 0 <= days < 90:
        raise ValueError("gaps_only requires a range of 1 to 90 days")


def _chunks(ranges: list[dict], size: int) -> Iterator[tuple[datetime, datetime]]:
    for span in ranges:
        cursor = datetime.fromisoformat(span["start_date"])
        end = datetime.fromisoformat(span["end_date"])
        while True:
            last = cursor + timedelta(days=min(size - 1, (end - cursor).days))
            yield cursor, last
            if last == end:
                break
            cursor = last + timedelta(days=1)


class SyncInProgressError(RuntimeError):
    def __init__(self):
        super().__init__("Another synchronization is already in progress")


class _SkippedInvalidRecordsError(RuntimeError):
    """Raised internally when a chunk skips unparseable upstream records."""

    def __init__(self, diagnostics: SyncDiagnostics, persisted: dict[str, int], *, failure_recorded: bool = False):
        reasons = ", ".join(f"{k}={v}" for k, v in sorted(diagnostics.reason_counts.items()))
        super().__init__(
            f"{diagnostics.data_type} {diagnostics.requested_start}..{diagnostics.requested_end}: "
            f"skipped {diagnostics.skipped_records} invalid record(s) ({reasons})"
        )
        self.diagnostics = diagnostics
        self.persisted = persisted
        self.failure_recorded = failure_recorded


def _merge_diagnostics(total: SyncDiagnostics, part: SyncDiagnostics | None) -> None:
    if part is None:
        return
    if part.fetch_start and (total.fetch_start is None or part.fetch_start < total.fetch_start):
        total.fetch_start = part.fetch_start
    if part.fetch_end and (total.fetch_end is None or part.fetch_end > total.fetch_end):
        total.fetch_end = part.fetch_end
    if part.request_timezone:
        total.request_timezone = part.request_timezone
    total.pages_fetched += part.pages_fetched
    total.upstream_records += part.upstream_records
    total.parsed_records += part.parsed_records
    total.skipped_records += part.skipped_records
    total.filtered_records += part.filtered_records
    for reason, count in part.reason_counts.items():
        total.reason_counts[reason] = total.reason_counts.get(reason, 0) + count


def _default_concurrency() -> int:
    raw = os.environ.get("MI_FITNESS_SYNC_CONCURRENCY")
    if not raw:
        return DEFAULT_SYNC_CONCURRENCY
    try:
        return max(1, min(8, int(raw.strip())))
    except ValueError:
        return DEFAULT_SYNC_CONCURRENCY


class SyncService:
    """Synchronizes adapter data into the local database, one date chunk at a time."""

    def __init__(
        self,
        adapter: DataAdapter,
        db: Database,
        default_lookback_days: int = 30,
        chunk_days: int = 7,
        max_concurrency: int | None = None,
    ):
        if chunk_days < 1:
            raise ValueError("chunk_days must be at least 1")
        self.adapter = adapter
        self.db = db
        self.default_lookback_days = default_lookback_days
        self.chunk_days = chunk_days
        self.max_concurrency = max(1, max_concurrency or _default_concurrency())
        self._sync_lock = asyncio.Lock()
        self._db_write_lock = asyncio.Lock()
        self._sync_active = False

    @property
    def sync_in_progress(self) -> bool:
        return self._sync_active or self._sync_lock.locked()

    @property
    def user_id(self) -> str:
        return self.adapter.get_user_id() or "unknown"

    @contextlib.asynccontextmanager
    async def _sync_reservation(self) -> AsyncIterator[None]:
        if self.sync_in_progress:
            raise SyncInProgressError()
        self._sync_active = True
        try:
            async with self._sync_lock:
                lock = getattr(self.db, "sync_lock", None)
                reserve = lock(self.user_id) if lock is not None else contextlib.nullcontext()
                bypass = getattr(self.adapter, "bypass_cache", None)
                # A later sync must not replay cloud data cached before another process's write.
                fresh = bypass(True) if callable(bypass) else contextlib.nullcontext()
                with reserve, fresh:
                    yield
        except FileLockBusyError as exc:
            raise SyncInProgressError() from exc
        finally:
            self._sync_active = False

    async def sync_data_type(
        self,
        data_type: str,
        start_date: str | None = None,
        end_date: str | None = None,
        force_full: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> dict:
        """Synchronize one data type; overlapping syncs are rejected, never queued."""
        async with self._sync_reservation():
            return await self._sync_data_type_unlocked(data_type, start_date, end_date, force_full, on_progress)

    def _resolve_range(
        self, data_type: str, start_date: str | None, end_date: str | None, force_full: bool
    ) -> tuple[datetime, datetime]:
        try:
            end_dt = datetime.strptime(end_date or local_today_str(), "%Y-%m-%d")
            start_dt = datetime.strptime(start_date, "%Y-%m-%d") if start_date else None
        except ValueError as exc:
            raise ValueError("Dates must use YYYY-MM-DD format") from exc

        if start_dt is None:
            state = None if force_full else self.db.get_sync_state(self.user_id, data_type)
            lookback = max(0, self.default_lookback_days - 1)
            rewind_floor_dt = datetime.fromordinal(max(1, end_dt.toordinal() - lookback))
            rewind_floor = rewind_floor_dt.date().isoformat()
            earliest_failed = (
                self.db.earliest_failed_sync_day(self.user_id, data_type)
                if (not force_full and hasattr(self.db, "earliest_failed_sync_day"))
                else None
            )
            cursor = state and max(
                state.get("completed_through") or "", (state.get("last_record_timestamp") or "")[:10],
            )
            if (
                not force_full
                and earliest_failed
                and earliest_failed < rewind_floor
                and hasattr(self.db, "latest_synced_day")
            ):
                # An ancient unresolved failure clamps completed_through/last_record_timestamp
                # so gaps are never silently skipped; consult sync_days so incremental syncs
                # still advance cleanly instead of re-scanning years of history and timing out.
                latest_day = self.db.latest_synced_day(self.user_id, data_type)
                if latest_day and (not cursor or latest_day > cursor):
                    cursor = latest_day
            if cursor:
                try:
                    last = datetime.fromisoformat(cursor).toordinal()
                except ValueError:
                    start_dt = rewind_floor_dt
                else:
                    start_dt = datetime.fromordinal(max(1, min(last, end_dt.toordinal()) - SYNC_LOOKBACK_DAYS))
            else:
                start_dt = rewind_floor_dt
            if earliest_failed and earliest_failed < rewind_floor and start_dt < rewind_floor_dt:
                start_dt = rewind_floor_dt
            recent_failed = earliest_failed
            if earliest_failed and earliest_failed < rewind_floor and hasattr(self.db, "earliest_failed_sync_day"):
                try:
                    recent_failed = self.db.earliest_failed_sync_day(self.user_id, data_type, since=rewind_floor)
                except TypeError:
                    recent_failed = None
            if recent_failed and rewind_floor <= recent_failed <= end_dt.date().isoformat():
                with contextlib.suppress(ValueError):
                    start_dt = min(start_dt, datetime.fromisoformat(recent_failed))
        if start_dt > end_dt:
            raise ValueError("start_date must not be after end_date")
        return start_dt, end_dt

    async def _require_connection(self) -> None:
        if self.adapter.is_connected():
            return
        wait = getattr(self.adapter, "wait_for_connection", None)
        if wait is None or not await wait():
            raise RuntimeError("Adapter not connected")

    async def _sync_data_type_unlocked(
        self,
        data_type: str,
        start_date: str | None,
        end_date: str | None,
        force_full: bool,
        on_progress: ProgressCallback | None,
        timeout_seconds: float | None = None,
        gaps_only: bool = False,
    ) -> dict:
        if data_type not in TABLES:
            raise ValueError(f"Unknown data type: {data_type}")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds if timeout_seconds is not None else None
        start_dt, end_dt = self._resolve_range(data_type, start_date, end_date, force_full)
        start_date, end_date = start_dt.date().isoformat(), end_dt.date().isoformat()

        totals = {"added": 0, "updated": 0, "skipped": 0}
        chunks: list[dict[str, Any]] = []
        type_diag = SyncDiagnostics(
            data_type=data_type,
            requested_start=start_date,
            requested_end=end_date,
            reporting_timezone=timezone_name(),
        )
        ranges = [{"start_date": start_date, "end_date": end_date}]
        if gaps_only:
            # Re-plan under the sync reservation with ContextVars propagated and timeout applied.
            query = AnalyticsService(self.db, self.user_id)
            async with asyncio.timeout_at(deadline):
                report = await _finish_worker_on_cancel(asyncio.ensure_future(asyncio.to_thread(
                    query.find_data_gaps, start_date, end_date, [data_type],
                )))
            ranges = report[0]["gaps"]

        def _build_diag_payload(*, retryable: bool, affected_range: dict[str, str] | None = None) -> dict[str, Any]:
            last_observed = None
            last_synced = None
            with contextlib.suppress(Exception):
                state = self.db.get_sync_state(self.user_id, data_type)
                if state:
                    raw_ts = state.get("last_record_timestamp")
                    if isinstance(raw_ts, str) and len(raw_ts) >= 10:
                        last_observed = raw_ts[:10]
                    last_synced = state.get("completed_through")
            payload = {
                **type_diag.to_dict(),
                "added": totals["added"],
                "updated": totals["updated"],
                "unchanged": totals["skipped"],
                "last_observed_date": last_observed,
                "last_synced_date": last_synced,
                "retryable": retryable,
            }
            if affected_range is not None:
                payload["affected_range"] = affected_range
            return payload

        planned = list(_chunks(ranges, self.chunk_days))
        for idx, (cursor, chunk_end) in enumerate(planned):
            chunk = {
                "start_date": cursor.date().isoformat(),
                "end_date": chunk_end.date().isoformat(),
            }
            chunk_diag: SyncDiagnostics | None = None
            try:
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError
                with collect_sync_diagnostics(
                    data_type, chunk["start_date"], chunk["end_date"], reporting_timezone=timezone_name()
                ) as chunk_diag:
                    async with asyncio.timeout_at(deadline) as timeout:
                        if not chunks:
                            await self._require_connection()
                        result = await self._sync_range(
                            data_type, chunk["start_date"], chunk["end_date"], timeout, gaps_only=gaps_only,
                        )
            except Exception as exc:
                failure_status = "error"
                retryable = True
                if isinstance(exc, _SkippedInvalidRecordsError):
                    failure_status, code, message = "incomplete", "skipped_invalid_records", str(exc)
                    for key in totals:
                        totals[key] += exc.persisted.get(key, 0)
                    logger.warning("%s", message)
                elif isinstance(exc, TimeoutError):
                    code, message = "timeout", "Data type synchronization timed out"
                elif isinstance(exc, (InvalidRecordError, ValidationError)):
                    failure_status, code = "incomplete", "invalid_record"
                    category = str(exc) if isinstance(exc, InvalidRecordError) else "invalid_record_fields"
                    if chunk_diag is not None:
                        diag_reason = "invalid_json" if category == "invalid_json" else "invalid_field"
                        chunk_diag.record_skip(diag_reason, fatal=True)
                    message = f"{data_type} {chunk['start_date']}..{chunk['end_date']}: {category}"
                    if isinstance(exc, InvalidRecordError):
                        message += f" ({exc.diagnostic})"
                    logger.warning("%s", message)
                elif isinstance(exc, IncompletePageError):
                    failure_status, code, message = "incomplete", "incomplete_page", str(exc)
                    if chunk_diag is not None and not chunk_diag.reason_counts.get("pagination_incomplete"):
                        chunk_diag.record_skip("pagination_incomplete", fatal=True)
                else:
                    code, message = type(exc).__name__, str(exc)
                _merge_diagnostics(type_diag, chunk_diag)
                if (
                    not getattr(exc, "failure_recorded", False)
                    and not isinstance(exc, sqlite3.Error)
                    and hasattr(self.db, "record_sync_failure")
                ):
                    with contextlib.suppress(Exception):
                        async with self._db_write_lock:
                            await _finish_worker_on_cancel(
                                asyncio.ensure_future(
                                    asyncio.to_thread(
                                        self.db.record_sync_failure,
                                        self.user_id,
                                        data_type,
                                        chunk["start_date"],
                                        chunk["end_date"],
                                        code,
                                    )
                                )
                            )
                chunks.append(
                    {
                        **chunk,
                        "status": failure_status,
                        "error_code": code,
                        "error": message,
                    }
                )
                if on_progress:
                    on_progress({"data_type": data_type, **chunks[-1]})
                return {
                    "status": "partial" if chunks[0]["status"] == "ok" else failure_status,
                    "data_type": data_type,
                    **totals,
                    "start_date": start_date,
                    "end_date": end_date,
                    "chunks": chunks,
                    "error_code": code,
                    "error": message,
                    "diagnostics": _build_diag_payload(retryable=retryable, affected_range=dict(chunk)),
                    **(
                        {
                            "unprocessed_range": {
                                "start_date": planned[idx + 1][0].date().isoformat(),
                                "end_date": planned[-1][1].date().isoformat(),
                            }
                        }
                        if idx + 1 < len(planned)
                        else {}
                    ),
                }
            if chunk_diag is not None and chunk_diag.upstream_records == 0 and chunk_diag.skipped_records == 0:
                chunk_diag.record_skip("upstream_empty", fatal=False)
            _merge_diagnostics(type_diag, chunk_diag)
            for key in totals:
                totals[key] += result[key]
            chunks.append({**chunk, "status": "ok", **{k: result[k] for k in totals}})
            if on_progress:
                on_progress({"data_type": data_type, **chunks[-1]})

        return {
            "status": "ok",
            "data_type": data_type,
            **totals,
            "start_date": start_date,
            "end_date": end_date,
            "chunks": chunks,
            "diagnostics": _build_diag_payload(retryable=False),
        }

    def _persist_chunk(
        self,
        data_type: str,
        records: list[Any],
        cursor_attr: str | None,
        completed: tuple[str, str] | None = None,
        *,
        activity_samples: list[Any] | None = None,
        day_streams: dict[str, tuple[bool, bool]] | None = None,
    ) -> dict[str, int]:
        if data_type == "daily_activity" and day_streams is not None and hasattr(self.db, "upsert_activity_bundle"):
            latest = None
            if cursor_attr is not None and records:
                get_time = attrgetter(cursor_attr)
                for rec in records:
                    t = get_time(rec)
                    if t is not None and (latest is None or t > latest):
                        latest = t
            return self.db.upsert_activity_bundle(
                records,
                activity_samples or [],
                self.user_id,
                day_streams,
                None if cursor_attr is None else latest,
                completed=None if cursor_attr is None else completed,
                clear_failures=completed if cursor_attr is None else None,
            )
        if cursor_attr is None:
            # A historical repair commits rows AND clears failure markers in one transaction,
            # without advancing incremental cursor/sync_days.
            if hasattr(self.db, "upsert_with_cursor"):
                return self.db.upsert_with_cursor(
                    data_type, records, self.user_id, None, clear_failures=completed
                )
            stats = self.db.upsert(data_type, records)
            if completed is not None and hasattr(self.db, "clear_sync_failures"):
                self.db.clear_sync_failures(self.user_id, data_type, completed[0], completed[1])
            return stats
        latest = None
        if records:
            get_time = attrgetter(cursor_attr)
            for rec in records:
                t = get_time(rec)
                if t is not None and (latest is None or t > latest):
                    latest = t
        if hasattr(self.db, "upsert_with_cursor"):
            return self.db.upsert_with_cursor(data_type, records, self.user_id, latest, completed=completed)
        stats = self.db.upsert(data_type, records)
        if latest is not None:
            # Compatibility for lightweight storage implementations without chunk transactions.
            self.db.update_sync_state(self.user_id, data_type, latest)
        return stats

    def _persist_partial_failure(
        self,
        data_type: str,
        records: list[Any],
        start_date: str,
        end_date: str,
        reason: str,
        *,
        activity_samples: list[Any] | None = None,
        day_streams: dict[str, tuple[bool, bool]] | None = None,
    ) -> tuple[dict[str, int], bool]:
        """Atomically persist valid partial records and sync_failures in one transaction."""
        if data_type == "daily_activity" and day_streams is not None and hasattr(self.db, "upsert_activity_bundle"):
            return (
                self.db.upsert_activity_bundle(
                    records,
                    activity_samples or [],
                    self.user_id,
                    day_streams,
                    sync_failure=(start_date, end_date, reason),
                ),
                True,
            )
        if hasattr(self.db, "upsert_with_failure"):
            return (
                self.db.upsert_with_failure(data_type, records, self.user_id, start_date, end_date, reason),
                True,
            )
        stats = self.db.upsert(data_type, records) if records else {"added": 0, "updated": 0, "skipped": 0}
        return stats, False

    async def _sync_range(
        self, data_type: str, start_date: str, end_date: str, timeout: asyncio.Timeout, *, gaps_only: bool,
    ) -> dict:
        from mi_fitness_mcp.adapters.cloud_records import active_sync_diagnostics

        cursor_attr = None if gaps_only else TABLES[data_type].cursor_attr
        iterator = getattr(self.adapter, ADAPTER_ITERATORS[data_type], None)
        if iterator is None:
            raise ValueError(f"Adapter does not support {data_type}")

        # An earlier chunk or another type may have started a session refresh.
        await self._require_connection()
        activity_samples: list[Any] | None = None
        day_streams: dict[str, tuple[bool, bool]] | None = None
        if (
            data_type == "heart_rate"
            and isinstance(self.adapter, MiFitnessCloudAdapter)
            and type(self.adapter).iter_heart_rate is MiFitnessCloudAdapter.iter_heart_rate
            and "iter_heart_rate" not in self.adapter.__dict__
        ):
            records = await self.adapter.fetch_heart_rate_batch(start_date, end_date)
        elif (
            data_type == "daily_activity"
            and isinstance(self.adapter, MiFitnessCloudAdapter)
            and type(self.adapter).iter_daily_activity is MiFitnessCloudAdapter.iter_daily_activity
            and "iter_daily_activity" not in self.adapter.__dict__
        ):
            records, activity_samples, day_streams = await self.adapter.fetch_daily_activity_bundle(
                start_date, end_date
            )
        else:
            records_iter = iterator(start_date, end_date)
            if hasattr(records_iter, "__aiter__"):
                records = [record async for record in records_iter]
            else:
                records = list(records_iter)

        diag = active_sync_diagnostics()
        if diag is not None and diag.skipped_records > 0:
            # Atomically persist valid partial records AND failure markers in ONE SQLite
            # transaction (never advancing sync_cursor or sync_days), always offloaded off the event loop.
            async with self._db_write_lock:
                expires_at = timeout.when()
                if expires_at is not None:
                    if asyncio.get_running_loop().time() >= expires_at:
                        raise TimeoutError
                    timeout.reschedule(None)
                partial_kwargs = (
                    {"activity_samples": activity_samples, "day_streams": day_streams}
                    if activity_samples is not None or day_streams is not None
                    else {}
                )
                write = asyncio.ensure_future(asyncio.to_thread(
                    self._persist_partial_failure,
                    data_type,
                    records,
                    start_date,
                    end_date,
                    "skipped_invalid_records",
                    **partial_kwargs,
                ))
                persisted, recorded = await _finish_worker_on_cancel(write)
            raise _SkippedInvalidRecordsError(diag, persisted, failure_recorded=recorded)

        async with self._db_write_lock:
            expires_at = timeout.when()
            if expires_at is not None:
                if asyncio.get_running_loop().time() >= expires_at:
                    raise TimeoutError
                # A started SQLite write must finish; count it and check the
                # original deadline again before starting the next chunk.
                timeout.reschedule(None)
            # Always offload SQLite BEGIN IMMEDIATE writes off the asyncio event loop to avoid busy_timeout stalls.
            persist_kwargs = (
                {"activity_samples": activity_samples, "day_streams": day_streams}
                if activity_samples is not None or day_streams is not None
                else {}
            )
            write = asyncio.ensure_future(asyncio.to_thread(
                self._persist_chunk,
                data_type,
                records,
                cursor_attr,
                (start_date, end_date),
                **persist_kwargs,
            ))
            stats = await _finish_worker_on_cancel(write)

        logger.info("Synced %s %s..%s: %s", data_type, start_date, end_date, stats)
        return {"data_type": data_type, **stats, "start_date": start_date, "end_date": end_date}

    async def sync_many(
        self,
        data_types: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        force_full: bool = False,
        timeout_seconds: float | None = None,
        sync_id: str | None = None,
        on_progress: ProgressCallback | None = None,
        *, gaps_only: bool = False,
    ) -> dict:
        """受控并发同步多种数据（Semaphore 限流防风控），单类型失败/超时不影响其它类型。"""
        if data_types is not None and not data_types:
            raise ValueError("data_types must not be empty")
        if start_date is not None:
            validate_date(start_date, "start_date")
        if end_date is not None:
            validate_date(end_date, "end_date")
        if start_date is not None and end_date is not None and start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        if gaps_only:
            validate_gap_request(data_types, start_date, end_date, force_full)
        started_at = datetime.now(UTC)
        sem = asyncio.Semaphore(self.max_concurrency)

        async def _sync_one(data_type: str) -> dict[str, Any]:
            async with sem:
                began = datetime.now(UTC)
                try:
                    result = await self._sync_data_type_unlocked(
                        data_type, start_date, end_date, force_full, on_progress, timeout_seconds, gaps_only,
                    )
                except Exception as exc:
                    logger.exception("Failed to sync %s", data_type)
                    result = {
                        "data_type": data_type,
                        "status": "error",
                        "error_code": type(exc).__name__,
                        "error": str(exc),
                    }
                return {
                    **result,
                    "duration_seconds": (datetime.now(UTC) - began).total_seconds(),
                }

        async with self._sync_reservation():
            supported = list(self.adapter.get_available_data_types())
            if not supported:
                await self._require_connection()
                supported = list(self.adapter.get_available_data_types())
            if not supported:
                raise ValueError("No data types available to sync")
            requested = list(dict.fromkeys(supported if data_types is None else data_types))
            unknown = sorted(set(requested) - set(supported))
            if unknown:
                raise ValueError(f"Unsupported data types: {', '.join(unknown)}")
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(_sync_one(dt)) for dt in requested]
            details = [task.result() for task in tasks]

        totals = {"added": 0, "updated": 0, "skipped": 0}
        for item in details:
            for key in totals:
                totals[key] += item.get(key, 0)

        succeeded = [d["data_type"] for d in details if d["status"] == "ok"]
        if not details:
            status = "error"
        elif len(succeeded) == len(details):
            status = "ok"
        elif succeeded or any(d["status"] == "partial" for d in details):
            status = "partial"
        elif any(d["status"] == "incomplete" for d in details):
            status = "incomplete"
        else:
            status = "error"
        return {
            "status": status,
            "sync_id": sync_id or str(uuid.uuid4()),
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            "records_added": totals["added"],
            "records_updated": totals["updated"],
            "records_skipped": totals["skipped"],
            "data_types_synced": succeeded,
            "results": details,
            **({"gaps_only": True} if gaps_only else {}),
        }
