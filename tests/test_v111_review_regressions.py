"""Permanent regression tests for the v1.1.1 stability & bounded-pagination patch release.

Covers all 18 independent adversarial review cases from both v1.1.0 audits plus
multi-half-hour DST rollup pagination, default MCP/REST payload bounding, limit=0
contracts, and zero-churn differential upsert checks (100% synthetic data).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api, auth, server
from mi_fitness_mcp import config as config_module
from mi_fitness_mcp import storage as storage_mod
from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _context as api_ctx
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.demo import generate_demo_data
from mi_fitness_mcp.models import ActivitySample, DailyActivity, SleepSession
from mi_fitness_mcp.reporting import local_today_str
from mi_fitness_mcp.security import api_key_id
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.storage.maintenance import maintain

UID = "u_v111_regression"
DAY = "2026-12-20"


def _ts(hour: int, minute: int, day: int = 20) -> int:
    return int(datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())


def _step_item(
    ts: int,
    steps: int,
    distance: int,
    calories: float,
    *,
    sid: str = "band",
    tz_offset: int = 8,
    zone_name: str = "Asia/Shanghai",
) -> dict:
    return {
        "sid": sid,
        "time": ts,
        "value": json.dumps({"steps": steps, "distance": distance, "calories": calories, "time": ts}),
        "zone_offset": tz_offset * 3600,
        "zone_name": zone_name,
    }


def _raw_item(ts: int, payload: dict, *, sid: str = "band", tz_offset: int = 8) -> dict:
    return {
        "sid": sid,
        "time": ts,
        "value": json.dumps({**payload, "time": ts}),
        "zone_offset": tz_offset * 3600,
        "zone_name": "Asia/Shanghai" if tz_offset == 8 else "UTC",
    }


def _cal_item(ts: int, calories: float, *, sid: str = "band", tz_offset: int = 8) -> dict:
    return {
        "sid": sid,
        "time": ts,
        "value": json.dumps({"calories": calories, "time": ts}),
        "zone_offset": tz_offset * 3600,
    }


def _sync_activity(db: Database, pages: dict[str, list[dict]], start: str = DAY, end: str = DAY) -> dict:
    class _StubAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, start_date: str, end_date: str, region: str | None = None):
            return list(pages.get(key, []))

    adapter = _StubAdapter(user_id=UID, pass_token="synthetic-token", region="cn")
    adapter._ssecurity = "synthetic-sec"
    adapter._c_user_id = UID
    adapter._service_token = "synthetic-st"
    return asyncio.run(SyncService(adapter, db).sync_data_type("daily_activity", start, end, force_full=True))


# ------------------------------------------------------------------ Group 1: Activity parity & differential upsert


def test_step_only_resync_preserves_daily_intraday_energy_parity(tmp_path):
    t1, t2 = _ts(8, 1), _ts(8, 5)
    with closing(Database(tmp_path / "steps.db")) as db:
        assert _sync_activity(
            db,
            {"steps": [_step_item(t1, 100, 70, 4.0)], "calories": [_cal_item(t1, 10.0)]},
        )["status"] == "ok"
        assert _sync_activity(
            db,
            {"steps": [_step_item(t1, 200, 140, 8.0), _step_item(t2, 300, 210, 12.0)], "calories": []},
        )["status"] == "ok"
        qs = AnalyticsService(db, UID)
        daily = qs.get_daily_summaries(DAY, DAY)[0]
        minute = qs.get_activity_samples(DAY, DAY, granularity="minute")["items"]
        assert daily["steps"] == sum(r["steps"] or 0 for r in minute) == 500
        assert [r["active_kcal"] for r in minute] == [10.0, None]
        assert daily["active_kcal"] == pytest.approx(sum(r["active_kcal"] or 0 for r in minute))
        assert daily["active_kcal"] == pytest.approx(10.0)


def test_distance_only_step_payload_retains_intraday_samples(tmp_path):
    with closing(Database(tmp_path / "distance.db")) as db:
        res = _sync_activity(db, {"steps": [_raw_item(_ts(8, 0), {"distance": 500, "calories": 20})]})
        assert res["status"] == "ok"
        qs = AnalyticsService(db, UID)
        day = qs.get_daily_summaries(DAY, DAY)[0]
        rows = qs.get_activity_sample_rows(DAY, DAY)
        assert day["distance_m"] == 500
        assert sum(x["distance_m"] for x in rows) == 500
        assert all(x["steps"] is None for x in rows)


def test_calorie_only_followup_never_discards_distance_only_samples(tmp_path):
    with closing(Database(tmp_path / "distance_cal.db")) as db:
        assert _sync_activity(
            db,
            {
                "steps": [_raw_item(_ts(8, 0), {"distance": 500, "calories": 20})],
                "calories": [_raw_item(_ts(8, 0), {"calories": 25})],
            },
        )["status"] == "ok"
        assert _sync_activity(db, {"calories": [_raw_item(_ts(9, 0), {"calories": 30})]})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        day = qs.get_daily_summaries(DAY, DAY)[0]
        rows = qs.get_activity_sample_rows(DAY, DAY)
        assert day["distance_m"] == 500
        assert [(x["distance_m"], x["active_kcal"]) for x in rows] == [(500, None), (None, 30)]
        assert day["active_kcal"] == pytest.approx(30.0)


def test_legacy_daily_partial_calorie_backfill_keeps_steps_unknown_in_samples(tmp_path):
    with closing(Database(tmp_path / "legacy.db")) as db:
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id=f"mi_fitness_activity_{DAY}",
                    user_id=UID,
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date=DAY,
                    steps=1234,
                    steps_recorded=True,
                    distance_m=835,
                    active_kcal=70,
                )
            ],
        )
        assert _sync_activity(db, {"steps": [], "calories": [_cal_item(_ts(8, 1), 22.0)]})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        day = qs.get_daily_summaries(DAY, DAY)[0]
        samples = qs.get_activity_samples(DAY, DAY, granularity="minute")
        assert day["steps"] == 1234
        assert all(x["steps"] is None for x in samples["items"])


def test_same_epoch_under_conflicting_local_offsets_dedups_without_integrity_error(tmp_path):
    ts = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())
    with closing(Database(tmp_path / "offset.db")) as db:
        pages = {
            "steps": [
                _raw_item(ts, {"steps": 100, "distance": 70, "calories": 4}, tz_offset=0),
                _raw_item(ts, {"steps": 100, "distance": 70, "calories": 4}, tz_offset=8),
            ]
        }
        result = _sync_activity(db, pages, DAY, "2026-12-21")
        assert result["status"] == "ok"
        qs = AnalyticsService(db, UID)
        days = qs.get_daily_summaries(DAY, "2026-12-21")
        rows = qs.get_activity_sample_rows(DAY, "2026-12-21")
        assert len(days) == 1 and days[0]["date"] == "2026-12-21" and days[0]["steps"] == 100
        assert len(rows) == 1 and rows[0]["date"] == "2026-12-21" and rows[0]["steps"] == 100


def test_identical_activity_resync_preserves_rowids_and_cursor_stability(tmp_path):
    with closing(Database(tmp_path / "stable.db")) as db:
        pages = {
            "steps": [
                _raw_item(_ts(8, 0), {"steps": 100, "distance": 70, "calories": 4}),
                _raw_item(_ts(8, 1), {"steps": 200, "distance": 140, "calories": 8}),
            ]
        }
        assert _sync_activity(db, pages)["status"] == "ok"
        assert _sync_activity(
            db,
            {"steps": [_raw_item(_ts(8, 0, 21), {"steps": 50, "distance": 35, "calories": 2})]},
            "2026-12-21",
            "2026-12-21",
        )["status"] == "ok"
        with db._get_connection() as conn:
            rowids_before = [
                r[0]
                for r in conn.execute(
                    "SELECT rowid FROM activity_samples WHERE user_id = ? AND date = ? ORDER BY id",
                    (UID, DAY),
                ).fetchall()
            ]
        qs = AnalyticsService(db, UID)
        p1 = qs.get_activity_samples(DAY, DAY, granularity="minute", limit=1)
        assert p1["has_more"] is True and p1["next_cursor"]
        assert _sync_activity(db, pages)["status"] == "ok"
        with db._get_connection() as conn:
            rowids_after = [
                r[0]
                for r in conn.execute(
                    "SELECT rowid FROM activity_samples WHERE user_id = ? AND date = ? ORDER BY id",
                    (UID, DAY),
                ).fetchall()
            ]
        assert rowids_after == rowids_before
        p2 = qs.get_activity_samples(DAY, DAY, granularity="minute", limit=1, cursor=p1["next_cursor"])
        assert p1["items"][0]["timestamp"] != p2["items"][0]["timestamp"]
        assert [p1["items"][0]["steps"], p2["items"][0]["steps"]] == [100, 200]


# ------------------------------------------------------------------ Group 2: DST order, hourly rollup & bounded pagination


def test_dst_distinct_devices_chronological_order_and_hourly_offset_separation(tmp_path):
    dst_day = "2026-11-01"
    t1 = int(datetime(2026, 11, 1, 5, 5, tzinfo=UTC).timestamp())   # 01:05-04:00
    t2 = int(datetime(2026, 11, 1, 5, 45, tzinfo=UTC).timestamp())  # 01:45-04:00
    t3 = int(datetime(2026, 11, 1, 6, 15, tzinfo=UTC).timestamp())  # 01:15-05:00
    t4 = int(datetime(2026, 11, 1, 6, 45, tzinfo=UTC).timestamp())  # 01:45-05:00
    with closing(Database(tmp_path / "dst.db")) as db:
        assert _sync_activity(
            db,
            {
                "steps": [
                    _step_item(t1, 100, 70, 4.0, sid="band_one", tz_offset=-4, zone_name="America/New_York"),
                    _step_item(t2, 120, 85, 4.5, sid="band_one", tz_offset=-4, zone_name="America/New_York"),
                    _step_item(t3, 140, 100, 5.5, sid="band_two", tz_offset=-5, zone_name="America/New_York"),
                    _step_item(t4, 160, 115, 6.0, sid="band_two", tz_offset=-5, zone_name="America/New_York"),
                ],
                "calories": [],
            },
            dst_day,
            dst_day,
        )["status"] == "ok"
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries(dst_day, dst_day)[0]["steps"] == 520

        # Minute samples are strictly UTC chronological across the DST fold.
        mins = qs.get_activity_samples(dst_day, dst_day, granularity="minute")["items"]
        ticks = [datetime.fromisoformat(x["timestamp"]).timestamp() for x in mins]
        assert ticks == sorted(ticks)
        assert [x["steps"] for x in mins] == [100, 120, 140, 160]

        # 30m buckets keep all 4 distinct physical half-hours in chronological order.
        b30 = qs.get_activity_samples(dst_day, dst_day, granularity="30m")["items"]
        assert [x["bucket_start"] for x in b30] == [
            "2026-11-01T01:00:00-04:00",
            "2026-11-01T01:30:00-04:00",
            "2026-11-01T01:00:00-05:00",
            "2026-11-01T01:30:00-05:00",
        ]

        # Hourly rollup merges the two half-hours inside each offset without merging -04:00 and -05:00.
        h_all = qs.get_activity_samples(dst_day, dst_day, granularity="hour")
        assert h_all["count"] == 2 and h_all["total_available"] == 2
        assert [x["bucket_start"] for x in h_all["items"]] == [
            "2026-11-01T01:00:00-04:00",
            "2026-11-01T01:00:00-05:00",
        ]
        assert [x["steps"] for x in h_all["items"]] == [220, 300]
        assert [x["sample_minutes"] for x in h_all["items"]] == [2, 2]

        # Cursor pagination works on hour and rejects cross-granularity reuse.
        hp1 = qs.get_activity_samples(dst_day, dst_day, granularity="hour", limit=1)
        assert hp1["has_more"] is True and hp1["truncated"] is True and hp1["total_available"] == 2
        with pytest.raises(ValueError, match="Invalid pagination cursor"):
            qs.get_activity_samples(dst_day, dst_day, granularity="30m", limit=1, cursor=hp1["next_cursor"])
        hp2 = qs.get_activity_samples(dst_day, dst_day, granularity="hour", limit=1, cursor=hp1["next_cursor"])
        assert hp2["has_more"] is False and hp2["next_cursor"] is None
        assert [hp1["items"][0]["steps"], hp2["items"][0]["steps"]] == [220, 300]


def test_mcp_and_rest_default_limit_caps_large_intraday_30m_with_cursor(tmp_path, monkeypatch):
    start = date(2026, 1, 1)
    days = 30
    end = start + timedelta(days=days - 1)
    db_path = tmp_path / "bounded.db"
    with closing(Database(db_path)) as db:
        with db._write_connection() as conn:
            conn.execute(
                """
                WITH RECURSIVE seq(n) AS (VALUES(0) UNION ALL SELECT n+1 FROM seq WHERE n+1<?)
                INSERT INTO activity_samples (id,provider,source_type,user_id,date,timestamp,bucket_start,sid,steps,distance_m,active_kcal,calories_source)
                SELECT CAST(n AS TEXT), 'mi_fitness','cloud_session',?,
                    strftime('%Y-%m-%d',?,printf('+%d minutes',n*30)),
                    strftime('%Y-%m-%dT%H:%M:%S+00:00',?,printf('+%d minutes',n*30)),
                    strftime('%Y-%m-%dT%H:%M:%S+00:00',?,printf('+%d minutes',n*30)),
                    'band',100,70.0,4.0,'steps' FROM seq
                """,
                (days * 48, UID, start.isoformat(), start.isoformat(), start.isoformat()),
            )
            conn.commit()
        qs = AnalyticsService(db, UID)

        # limit=0 reports truncated/has_more without next_cursor.
        z = qs.get_activity_samples(start.isoformat(), end.isoformat(), granularity="30m", limit=0)
        assert z["count"] == 0 and z["has_more"] is True and z["truncated"] is True
        assert z["total_available"] == 1440 and z["next_cursor"] is None

        # MCP default 30m caps at 500 and pages through all 1,440 buckets cleanly.
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", True)
        monkeypatch.setattr(server, "agent_mode", False)
        seen = 0
        cursor = None
        pages_count = 0
        while True:
            args = {"start_date": start.isoformat(), "end_date": end.isoformat(), "granularity": "30m"}
            if cursor:
                args["cursor"] = cursor
            (resp,) = asyncio.run(server.call_tool("query_activity_samples", args))
            payload = json.loads(resp.text)
            assert payload["status"] == "ok"
            data = payload["data"]
            seen += data["count"]
            pages_count += 1
            if not data["has_more"]:
                break
            assert data["truncated"] is True and data["total_available"] == 1440 and data["next_cursor"]
            cursor = data["next_cursor"]
        assert seen == 1440 and pages_count == 3

        # REST default 30m caps at 500, supports cursor, and rejects invalid cursor with HTTP 400.
        key = "mif_sk_" + "a1" * 20
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key,label,user_id,pass_token,region,created_at,scopes) VALUES (?, 'act', ?, '', 'cn', '2026-01-01', ?)",
                (api_key_id(key), UID, json.dumps(["read:daily_activity"])),
            )
            conn.commit()

    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "synthetic-master")
    monkeypatch.setattr(config_module, "get_config_path", lambda: tmp_path / "config.json")
    config_module.save_config(Config(database_path=db_path))
    monkeypatch.setattr(api_ctx, "load_api_key_secret", lambda _: "synthetic-token")
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as cl:
        r1 = cl.get(
            "/api/activity-samples",
            params={"start_date": start.isoformat(), "end_date": end.isoformat(), "granularity": "30m"},
            headers={"X-API-Key": key},
        )
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["count"] == 500 and body1["truncated"] is True and body1["total_available"] == 1440
        assert body1["next_cursor"]
        r2 = cl.get(
            "/api/activity-samples",
            params={
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "granularity": "30m",
                "cursor": body1["next_cursor"],
            },
            headers={"X-API-Key": key},
        )
        assert r2.status_code == 200 and r2.json()["count"] == 500
        r_bad = cl.get(
            "/api/activity-samples",
            params={"start_date": start.isoformat(), "end_date": end.isoformat(), "cursor": "not-valid"},
            headers={"X-API-Key": key},
        )
        assert r_bad.status_code == 400


# ------------------------------------------------------------------ Group 3: Observer cache race, coverage 500 & schema columns


def test_external_commit_during_touch_api_key_last_used_not_swallowed(tmp_path, monkeypatch):
    path = tmp_path / "cache.db"
    with closing(Database(path)) as db:
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id="d",
                    user_id=UID,
                    provider="mi_fitness",
                    source_type="cloud_session",
                    date=DAY,
                    steps=100,
                    distance_m=70,
                    active_kcal=4,
                )
            ],
        )
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key,label,user_id,pass_token,region,created_at,revoked) "
                "VALUES ('synthetic','t',?,'','cn','2026-12-01',0)",
                (UID,),
            )
            conn.commit()
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries(DAY, DAY)[0]["steps"] == 100
        before = db.cache_token()
        original = storage_mod.begin_write

        def interleaved(conn):
            with closing(sqlite3.connect(path)) as external:
                external.execute("UPDATE daily_activity SET steps=999 WHERE id='d'")
                external.commit()
            original(conn)

        monkeypatch.setattr(storage_mod, "begin_write", interleaved)
        db.touch_api_key_last_used("synthetic", "2026-12-28T01:00:00+00:00")
        assert db.cache_token() != before
        assert qs.get_daily_summaries(DAY, DAY)[0]["steps"] == 999


def test_rest_activity_samples_field_coverage_returns_200(tmp_path, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")

    def _isolated(*_a, **_kw):
        db = Database(tmp_path / "coverage.db")
        generate_demo_data(db, days=7)
        return db

    monkeypatch.setattr(api_ctx, "demo_database", _isolated)
    with TestClient(
        api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000), raise_server_exceptions=False
    ) as cl:
        res = cl.get("/api/coverage", params={"data_types": "activity_samples", "include_fields": "true"})
        assert res.status_code == 200
        data = res.json()["data"]
        assert len(data) == 1 and data[0]["data_type"] == "activity_samples"
        assert "steps" in data[0]["field_counts"]


def test_v13_missing_activity_columns_rejected_at_open_and_in_diagnostics(tmp_path):
    path = tmp_path / "missing_col.db"
    Database(path).close()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE activity_samples DROP COLUMN calories_source")
        conn.commit()
    with pytest.raises(sqlite3.DatabaseError, match="activity_samples"):
        Database(path).close()
    diag = asyncio.run(diagnose_data_type(data_type="daily_activity", db_path=path))
    assert diag["local"]["error_code"] == "missing_columns"


def test_two_account_intraday_isolation_and_v13_health_backup(tmp_path, monkeypatch):
    path = tmp_path / "isolated.db"
    keys = {"alice": "mif_sk_" + "a1" * 20, "bob": "mif_sk_" + "b1" * 20, "sleep": "mif_sk_" + "c1" * 20}
    with closing(Database(path)) as db:
        for uid, steps in (("alice", 111), ("bob", 222)):
            db.upsert(
                "activity_samples",
                [
                    ActivitySample(
                        id="same-id",
                        user_id=uid,
                        provider="mi_fitness",
                        source_type="cloud_session",
                        date=DAY,
                        timestamp=datetime(2026, 12, 20, 8, 0, tzinfo=UTC),
                        bucket_start="2026-12-20T08:00:00+00:00",
                        sid="band",
                        steps=steps,
                    )
                ],
            )
        with db._write_connection() as conn:
            for label, key in keys.items():
                uid = "alice" if label == "sleep" else label
                scope = "read:sleep" if label == "sleep" else "read:daily_activity"
                conn.execute(
                    "INSERT INTO api_keys (key,label,user_id,pass_token,region,created_at,scopes) "
                    "VALUES (?, ?, ?, '', 'cn', '2026-12-01', ?)",
                    (api_key_id(key), label, uid, json.dumps([scope])),
                )
            conn.commit()

    # Health-only backup retains activity_samples but excludes api_keys.
    backup_out = tmp_path / "backup.db"
    maintained = maintain(path, backup_out)
    assert maintained["rows"]["activity_samples"] == 2
    with closing(Database(backup_out)) as bdb, bdb._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM activity_samples").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0] == 0

    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "synthetic-master")
    monkeypatch.setattr(config_module, "get_config_path", lambda: tmp_path / "config.json")
    config_module.save_config(Config(database_path=path))
    monkeypatch.setattr(api_ctx, "load_api_key_secret", lambda _: "synthetic-token")
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as cl:
        params = {"start_date": DAY, "end_date": DAY, "granularity": "minute"}
        for label, steps in (("alice", 111), ("bob", 222), ("alice", 111)):
            res = cl.get("/api/activity-samples", params=params, headers={"X-API-Key": keys[label]})
            assert res.status_code == 200 and res.json()["data"][0]["steps"] == steps
        assert cl.get("/api/activity-samples", params=params, headers={"X-API-Key": keys["sleep"]}).status_code == 403
        assert cl.get("/api/activity-samples", params=params).status_code == 401


# ------------------------------------------------------------------ Group 4: Prior 1.0.8 residuals


def test_diagnostic_bad_end_in_padding_day_counted_not_skipped(tmp_path):
    with closing(Database(tmp_path / "diag_pad.db")) as db:
        db.upsert(
            "sleep",
            [
                SleepSession(
                    id="a",
                    sleep_id="a",
                    user_id=UID,
                    provider="mi_fitness",
                    source_type="cloud_session",
                    collected_at="2026-12-21T09:00:00+08:00",
                    start_at="2026-12-20T23:00:00+08:00",
                    end_at="2026-12-21T07:00:00+08:00",
                    duration_minutes=480,
                    time_asleep_minutes=420,
                    time_awake_minutes=60,
                    is_nap=False,
                    sleep_score=80,
                )
            ],
        )
        with db._write_connection() as conn:
            conn.execute("UPDATE sleep_sessions SET end_at='2026-12-20T99:00:00+08:00' WHERE user_id=?", (UID,))
            conn.commit()
        out = asyncio.run(
            diagnose_data_type(data_type="sleep", db=db, user_id=UID, start_date="2026-12-21", end_date="2026-12-21")
        )["local"]
        assert out["invalid_session_count"] == 1
        assert out["sleep_stat_status"] == "invalid_records"


def test_suspected_mixed_tz_duplicate_flags_are_strictly_order_invariant():
    raw = [
        ("0", "2026-12-20T23:05:27+08:00", "2026-12-21T05:19:27+08:00", 374, 326, 48, False, 81, False),
        ("1", "2026-12-20T14:30:56", "2026-12-20T18:31:56", 241, 201, 40, None, 74, True),
        ("2", "2026-12-20T16:25:44", "2026-12-20T17:24:44", 59, 8, 51, False, 64, True),
        ("3", "2026-12-20T12:20:50-08:00", "2026-12-20T16:06:50-08:00", 226, 187, 39, False, 72, False),
        ("4", "2026-12-20T23:40:55", "2026-12-21T03:48:55", 248, 201, 47, True, 22, True),
        ("5", "2026-12-20T05:34:35-08:00", "2026-12-20T12:16:35-08:00", 402, 371, 31, None, 54, False),
        ("6", "2026-12-20T14:31:04-08:00", "2026-12-20T19:33:04-08:00", 302, 267, 35, None, 28, False),
    ]
    rows = [
        {
            "sleep_id": i,
            "start_at": s,
            "end_at": e,
            "duration_minutes": d,
            "time_asleep_minutes": n,
            "time_awake_minutes": a,
            "is_nap": nap,
            "sleep_score": score,
            "stages": json.dumps([{"stage": "light", "minutes": n}, {"stage": "awake", "minutes": a}] if staged else []),
        }
        for i, s, e, d, n, a, nap, score, staged in raw
    ]

    def _sig(items):
        return sorted(
            (s["sleep_id"], s["suspected_mixed_tz_duplicate"])
            for day_row in aggregate_sleep_days(items)
            for s in day_row["sessions"]
        )

    assert _sig(rows) == _sig(list(reversed(rows)))


def test_expired_retry_after_not_reused_on_unrelated_failure(monkeypatch, tmp_path):
    now = [1000.0]
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: now[0]))
    monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("review111"))
    with closing(Database(tmp_path / "retry.db")) as db:
        ad = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
        ad._record_cooldown(3600)
        now[0] = 4700.0
        assert ad.cooldown_remaining_seconds() == 0
        assert ad.last_retry_after is None
        cfg = Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "retry.db")
        monkeypatch.setattr(server, "config", cfg)
        monkeypatch.setattr(server, "adapter", ad)
        monkeypatch.setattr(auth, "load_default_account", lambda: (cfg, UID, "fake"))

        async def _fail(_args):
            return {"status": "error", "error": "unrelated failure"}

        monkeypatch.setattr(server, "_run_sync_data", _fail)
        today = local_today_str()
        try:
            assert not asyncio.run(server._recent_cloud_sync(AnalyticsService(db, UID), ["sleep"], today, today))
            assert server._last_recent_retry_after == 60
            assert server._last_recent_retry_after_truncated is False
        finally:
            server._last_recent_retry_after = 60
            server._last_recent_retry_after_truncated = False
