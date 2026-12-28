"""Local export serialization shared by the CLI and REST API."""

import csv
import io
import json
from collections.abc import Iterator
from sqlite3 import Cursor
from typing import Any

from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.storage.queries import csv_cell

SAMPLE_BATCH = 1024
EXPORT_SOURCES = {
    "daily_activity": AnalyticsService.get_daily_summaries,
    "activity_samples": AnalyticsService.get_activity_sample_rows,
    "heart_rate": AnalyticsService.get_heart_rate_samples,
    "sleep": AnalyticsService.get_sleep_sessions,
    "workouts": AnalyticsService.get_workouts,
    "body_measurements": AnalyticsService.get_body_measurements,
    "spo2": AnalyticsService.get_spo2_samples,
    "stress": AnalyticsService.get_stress_samples,
    "abnormal_heart_beat": AnalyticsService.get_abnormal_heart_beat_events,
}


def _to_csv(rows: list[dict[str, Any]]) -> str:
    """扁平化查询结果，嵌套值转为 JSON，并添加 Excel 可识别的 BOM。"""
    fieldnames = list(dict.fromkeys(name for row in rows for name in row))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else csv_cell(v))
                for k, v in row.items()
            }
        )
    return "\ufeff" + buf.getvalue()


def iter_sample_csv(cursor: Cursor, columns: tuple[str, ...]) -> Iterator[str]:
    buf = io.StringIO()
    writer = csv.writer(buf)
    rows = cursor.fetchmany(SAMPLE_BATCH)
    writer.writerow(columns if rows else ())
    yield "\ufeff" + buf.getvalue()
    while rows:
        buf.seek(0)
        buf.truncate(0)
        writer.writerows(map(csv_cell, row) for row in rows)
        yield buf.getvalue()
        rows = cursor.fetchmany(SAMPLE_BATCH)


def iter_sample_json(cursor: Cursor, columns: tuple[str, ...]) -> Iterator[str]:
    """Write the CLI's pretty-printed JSON array without materializing all rows."""
    encode = json.JSONEncoder(ensure_ascii=False, indent=2, default=str).encode
    separator = "\n"
    yield "["
    while rows := cursor.fetchmany(SAMPLE_BATCH):
        # Strip only the surrounding "[\n" and "\n]" from each nonempty batch.
        yield separator + encode([dict(zip(columns, row, strict=True)) for row in rows])[2:-2]
        separator = ",\n"
    yield "]" if separator == "\n" else "\n]"
