"""Regression tests for Issue #17 intraday activity samples, SQLite v13 migration,
deep-review bugfixes, and performance invariants (synthetic data only).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api, server
from mi_fitness_mcp import main as cli
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.annual import build_annual_report
from mi_fitness_mcp.cache import TTLCache
from mi_fitness_mcp.config import Config, load_config, save_config
from mi_fitness_mcp.demo import DEMO_USER_ID, generate_annual_demo_data, generate_demo_data
from mi_fitness_mcp.models import (
    DailyActivity,
    HeartRateSample,
    SleepSession,
    SpO2Sample,
    StressSample,
)
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.security import api_key_id
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import (
    SCHEMA_VERSION,
    Database,
    DatabaseNotReadyError,
)
from mi_fitness_mcp.storage import maintenance as maintenance_mod
from mi_fitness_mcp.storage import migrations as migrations_mod
from mi_fitness_mcp.storage import queries as queries_mod

UID = "u_intraday_test"


def _make_cloud_adapter(pages_by_key: dict[str, list[dict]], *, region: str = "cn") -> MiFitnessCloudAdapter:
    class _StubCloudAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, start_date: str, end_date: str, region: str | None = None):
            return list(pages_by_key.get(key, []))

    adapter = _StubCloudAdapter(user_id=UID, pass_token="synthetic-token", region=region)
    adapter._ssecurity = "synthetic-sec"
    adapter._c_user_id = UID
    adapter._service_token = "synthetic-st"
    return adapter


def _step_item(
    ts: int,
    steps: int,
    distance: int,
    calories: float,
    *,
    sid: str,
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


def _cal_item(ts: int, calories: float, *, sid: str, tz_offset: int = 8) -> dict:
    return {
        "sid": sid,
        "time": ts,
        "value": json.dumps({"calories": calories, "time": ts}),
        "zone_offset": tz_offset * 3600,
    }


# ------------------------------------------------------------------ 1. Issue #17 intraday activity


def test_intraday_multi_sid_dedup_exact_parity_with_daily_activity(tmp_path):
    tz_cn = ZoneInfo("Asia/Shanghai")
    # Bucket 08:00..08:29: band reports 180 + 120 = 300 steps; phone reports 200 steps -> band wins.
    # Bucket 09:00..09:29: tie at 150 steps -> real device ("band_9pro") beats phone ("hlth.gen_phone").
    # Bucket 10:00..10:29: calorie-only minute with zero steps -> preserved alongside step minutes.
    t0801 = int(datetime(2026, 12, 20, 8, 1, tzinfo=tz_cn).timestamp())
    t0805 = int(datetime(2026, 12, 20, 8, 5, tzinfo=tz_cn).timestamp())
    t0902 = int(datetime(2026, 12, 20, 9, 2, tzinfo=tz_cn).timestamp())
    t1003 = int(datetime(2026, 12, 20, 10, 3, tzinfo=tz_cn).timestamp())

    adapter = _make_cloud_adapter(
        {
            "steps": [
                _step_item(t0801, 180, 130, 8.0, sid="band_9pro"),
                _step_item(t0805, 120, 90, 5.0, sid="band_9pro"),
                _step_item(t0801, 200, 145, 9.0, sid="hlth.gen_phone"),
                _step_item(t0902, 150, 110, 6.0, sid="hlth.gen_phone"),
                _step_item(t0902, 150, 115, 6.5, sid="band_9pro"),
            ],
            "calories": [
                _cal_item(t0801, 9.0, sid="band_9pro"),
                _cal_item(t0805, 6.0, sid="band_9pro"),
                _cal_item(t0902, 7.0, sid="band_9pro"),
                _cal_item(t1003, 12.5, sid="band_9pro"),
            ],
        }
    )

    with closing(Database(tmp_path / "intraday.db")) as db:
        svc = SyncService(adapter, db)
        res = asyncio.run(svc.sync_data_type("daily_activity", "2026-12-20", "2026-12-20"))
        assert res["status"] == "ok" and res["added"] == 1

        qs = AnalyticsService(db, UID)
        daily = qs.get_daily_summaries("2026-12-20", "2026-12-20")
        assert len(daily) == 1
        assert daily[0]["steps"] == 450
        assert daily[0]["distance_m"] == 335
        assert daily[0]["active_kcal"] == pytest.approx(34.5)

        minute_page = qs.get_activity_samples("2026-12-20", "2026-12-20", granularity="minute")
        assert minute_page["count"] == 4
        assert all(item["sid"] == "band_9pro" for item in minute_page["items"])
        assert sum(item["steps"] or 0 for item in minute_page["items"]) == daily[0]["steps"]
        assert sum(item["distance_m"] or 0 for item in minute_page["items"]) == daily[0]["distance_m"]
        assert round(sum(item["active_kcal"] or 0.0 for item in minute_page["items"]), 2) == daily[0]["active_kcal"]

        # 30-min buckets and hourly buckets sum to identical daily totals.
        b30 = qs.get_activity_samples("2026-12-20", "2026-12-20", granularity="30m")
        assert b30["count"] == 3
        assert sum(b["steps"] or 0 for b in b30["items"]) == 450
        assert round(sum(b["active_kcal"] or 0.0 for b in b30["items"]), 2) == 34.5

        bhr = qs.get_activity_samples("2026-12-20", "2026-12-20", granularity="hour")
        assert bhr["count"] == 3
        assert [b["bucket_start"] for b in bhr["items"]] == [
            "2026-12-20T08:00:00+08:00",
            "2026-12-20T09:00:00+08:00",
            "2026-12-20T10:00:00+08:00",
        ]
        assert sum(b["steps"] or 0 for b in bhr["items"]) == 450


def test_intraday_all_zero_calorie_stream_keeps_step_calories(tmp_path):
    tz_cn = ZoneInfo("Asia/Shanghai")
    t0801 = int(datetime(2026, 12, 20, 8, 1, tzinfo=tz_cn).timestamp())
    adapter = _make_cloud_adapter(
        {
            "steps": [_step_item(t0801, 500, 350, 22.0, sid="band_9pro")],
            "calories": [_cal_item(t0801, 0.0, sid="band_9pro")],
        }
    )
    with closing(Database(tmp_path / "zero_cal.db")) as db:
        res = asyncio.run(SyncService(adapter, db).sync_data_type("daily_activity", "2026-12-20", "2026-12-20"))
        assert res["status"] == "ok"
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries("2026-12-20", "2026-12-20")[0]["active_kcal"] == pytest.approx(22.0)
        samples = qs.get_activity_sample_rows("2026-12-20", "2026-12-20")
        assert len(samples) == 1 and samples[0]["active_kcal"] == pytest.approx(22.0)


def test_intraday_resync_prunes_losing_sid_and_calorie_only_preserves_steps_and_timezone(tmp_path):
    tz_cn = ZoneInfo("Asia/Shanghai")
    t0801 = int(datetime(2026, 12, 20, 8, 1, tzinfo=tz_cn).timestamp())
    t0805 = int(datetime(2026, 12, 20, 8, 5, tzinfo=tz_cn).timestamp())
    t1100 = int(datetime(2026, 12, 20, 11, 0, tzinfo=tz_cn).timestamp())

    with closing(Database(tmp_path / "resync.db")) as db:
        # 1) Initial sync: phone only (100 steps at 08:01).
        a1 = _make_cloud_adapter({"steps": [_step_item(t0801, 100, 70, 4.0, sid="hlth.gen_phone")], "calories": []})
        asyncio.run(SyncService(a1, db).sync_data_type("daily_activity", "2026-12-20", "2026-12-20", force_full=True))

        # 2) Band uploads later in same 30m bucket at 08:05 (300 steps) -> old 08:01 losing phone row pruned!
        a2 = _make_cloud_adapter(
            {
                "steps": [
                    _step_item(t0801, 100, 70, 4.0, sid="hlth.gen_phone"),
                    _step_item(t0805, 300, 210, 12.0, sid="band_9pro"),
                ],
                "calories": [],
            }
        )
        asyncio.run(SyncService(a2, db).sync_data_type("daily_activity", "2026-12-20", "2026-12-20", force_full=True))
        qs = AnalyticsService(db, UID)
        rows = qs.get_activity_sample_rows("2026-12-20", "2026-12-20")
        assert len(rows) == 1 and rows[0]["steps"] == 300 and rows[0]["sid"] == "band_9pro"
        with db._get_connection() as conn:
            tz_before = conn.execute("SELECT timezone, collected_at FROM daily_activity WHERE date='2026-12-20'").fetchone()

        # 3) Calorie-only fetch (steps stream empty) must preserve existing step rows, timezone, and collected_at!
        a3 = _make_cloud_adapter({"steps": [], "calories": [_cal_item(t1100, 18.0, sid="band_9pro")]})
        asyncio.run(SyncService(a3, db).sync_data_type("daily_activity", "2026-12-20", "2026-12-20", force_full=True))
        qs.clear_cache()
        rows_after = qs.get_activity_sample_rows("2026-12-20", "2026-12-20")
        assert len(rows_after) == 2
        assert sum(r["steps"] or 0 for r in rows_after) == 300
        with db._get_connection() as conn:
            tz_after = conn.execute("SELECT timezone, collected_at FROM daily_activity WHERE date='2026-12-20'").fetchone()
        assert tz_after["timezone"] == tz_before["timezone"] == "Asia/Shanghai"
        assert tz_after["collected_at"] is not None


def test_intraday_dst_fallback_uses_epoch_pk_without_collision(tmp_path):
    # America/New_York DST fall-back on 2026-11-01: 01:15 occurs twice (EDT -04:00 then EST -05:00).
    t_edt = int(datetime(2026, 11, 1, 5, 15, tzinfo=UTC).timestamp())
    t_est = int(datetime(2026, 11, 1, 6, 15, tzinfo=UTC).timestamp())
    adapter = _make_cloud_adapter(
        {
            "steps": [
                _step_item(t_edt, 110, 80, 4.0, sid="band_us", tz_offset=-4),
                _step_item(t_est, 140, 100, 5.5, sid="band_us", tz_offset=-5),
            ],
            "calories": [],
        },
        region="us",
    )
    with closing(Database(tmp_path / "dst.db")) as db:
        res = asyncio.run(SyncService(adapter, db).sync_data_type("daily_activity", "2026-11-01", "2026-11-01"))
        assert res["status"] == "ok"
        rows = AnalyticsService(db, UID).get_activity_sample_rows("2026-11-01", "2026-11-01")
        assert len(rows) == 2
        assert sum(r["steps"] for r in rows) == 250


def test_intraday_cursor_pagination_mcp_rest_scopes_and_cli_export(tmp_path, monkeypatch):
    with closing(Database(tmp_path / "full.db")) as db:
        generate_demo_data(db, days=7)
        qs = AnalyticsService(db, DEMO_USER_ID)
        daily = qs.get_daily_summaries("2000-01-01", "2100-01-01")
        sample_day = daily[-2]["date"]

        # Exact demo parity between daily_activity and activity_samples.
        day_samples = qs.get_activity_sample_rows(sample_day, sample_day)
        assert day_samples
        assert sum(r["steps"] or 0 for r in day_samples) == daily[-2]["steps"]
        assert round(sum(r["active_kcal"] or 0.0 for r in day_samples), 1) == pytest.approx(daily[-2]["active_kcal"], abs=0.2)

        # Cursor pagination recovers all rows cleanly across minute, 30m, and hour; invalid cursors are rejected.
        collected = []
        cursor = None
        while True:
            page = qs.get_activity_samples(sample_day, sample_day, granularity="minute", limit=5, cursor=cursor)
            collected.extend(page["items"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        assert len(collected) == len(day_samples)

        collected_30m = []
        cursor = None
        while True:
            page = qs.get_activity_samples(sample_day, sample_day, granularity="30m", limit=2, cursor=cursor)
            collected_30m.extend(page["items"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        assert len(collected_30m) == qs.get_activity_samples(sample_day, sample_day, granularity="30m")["count"]

        with pytest.raises(ValueError, match="Invalid pagination cursor"):
            qs.get_activity_samples(sample_day, sample_day, granularity="30m", cursor="abc")

        # MCP full mode exposes query_activity_samples; agent mode blocks it and keeps 6 tools.
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", True)
        monkeypatch.setattr(server, "agent_mode", False)
        full_tools = asyncio.run(server.list_tools())
        assert "query_activity_samples" in {t.name for t in full_tools}
        (c30,) = asyncio.run(server.call_tool("query_activity_samples", {"start_date": sample_day, "end_date": sample_day, "granularity": "30m"}))
        p30 = json.loads(c30.text)
        assert p30["status"] == "ok" and p30["data"]["granularity"] == "30m" and p30["data"]["count"] > 0

        (cmin,) = asyncio.run(server.call_tool("query_activity_samples", {"start_date": sample_day, "end_date": sample_day, "granularity": "minute", "limit": 3}))
        pmin = json.loads(cmin.text)
        assert pmin["status"] == "ok" and pmin["data"]["count"] == 3 and pmin["data"]["has_more"] is True and pmin["data"]["next_cursor"]

        monkeypatch.setattr(server, "agent_mode", True)
        agent_tools = asyncio.run(server.list_tools())
        assert len(agent_tools) == 6 and "query_activity_samples" not in {t.name for t in agent_tools}
        (denied,) = asyncio.run(server.call_tool("query_activity_samples", {"start_date": sample_day, "end_date": sample_day}))
        assert json.loads(denied.text)["error_code"] == "unknown_tool"

    # REST API + scope isolation: read:daily_activity allowed, read:sleep rejected with 403.
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setattr(
        api._context,
        "demo_database",
        lambda *_a, **_kw: _isolated_demo_db(tmp_path / "api_demo.db"),
    )
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as cl:
        app_db = api.app.state.db
        key_act = "mif_sk_intraday_act_0123456789abcdef"
        key_slp = "mif_sk_intraday_slp_0123456789abcdef"
        with app_db._write_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked, scopes) VALUES (?, ?, ?, '', 'cn', '2026-12-20', 0, ?)",
                (api_key_id(key_act), "act", DEMO_USER_ID, json.dumps(["read:daily_activity"])),
            )
            conn.execute(
                "INSERT OR REPLACE INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked, scopes) VALUES (?, ?, ?, '', 'cn', '2026-12-20', 0, ?)",
                (api_key_id(key_slp), "slp", DEMO_USER_ID, json.dumps(["read:sleep"])),
            )
            conn.commit()
        monkeypatch.setattr(api._context, "load_api_key_secret", lambda _kid: "synthetic-pass")
        days = cl.get("/api/summary", params={"start_date": "2000-01-01", "end_date": "2100-01-01"}).json()["data"]
        d = days[-2]["date"]

        r_ok = cl.get("/api/activity-samples", params={"start_date": d, "end_date": d, "granularity": "30m"}, headers={"X-API-Key": key_act})
        assert r_ok.status_code == 200 and r_ok.json()["count"] > 0

        r_forbid = cl.get("/api/activity-samples", params={"start_date": d, "end_date": d}, headers={"X-API-Key": key_slp})
        assert r_forbid.status_code == 403

        r_exp_ok = cl.get("/api/export", params={"data_type": "activity_samples", "start_date": d, "end_date": d, "format": "csv"}, headers={"X-API-Key": key_act})
        assert r_exp_ok.status_code == 200 and r_exp_ok.text.startswith("\ufeffdate,timestamp,bucket_start,sid,steps,distance_m,active_kcal")

        r_exp_forbid = cl.get("/api/export", params={"data_type": "activity_samples", "start_date": d, "end_date": d, "format": "csv"}, headers={"X-API-Key": key_slp})
        assert r_exp_forbid.status_code == 403

    # CLI export --type activity_samples --demo works cleanly.
    out_csv = tmp_path / "intraday_demo.csv"
    monkeypatch.setattr("mi_fitness_mcp.demo.demo_database", lambda *_a, **_kw: _isolated_demo_db(tmp_path / "cli_demo.db"))
    parser = cli.build_parser()
    args = parser.parse_args(["export", "--type", "activity_samples", "--format", "csv", "--demo", "-o", str(out_csv)])
    with reporting_time("UTC"):
        cli.cmd_export(args)
    assert out_csv.exists() and "bucket_start" in out_csv.read_text(encoding="utf-8-sig").splitlines()[0]


def _isolated_demo_db(path):
    db = Database(path)
    generate_demo_data(db, days=7)
    return db


def test_annual_demo_data_populates_intraday_samples(tmp_path):
    with closing(Database(tmp_path / "annual_demo.db")) as db:
        generate_annual_demo_data(db, year=2026)
        assert db.count("activity_samples", DEMO_USER_ID, "2026-01-01", "2026-12-31") > 1000


# ------------------------------------------------------------------ 2. SQLite v12 -> v13 migration


def test_v12_to_v13_migration_preserves_all_data_and_v12_rejects_v13(tmp_path, monkeypatch):
    db_path = tmp_path / "v12.db"
    with closing(Database(db_path)) as db:
        db.upsert(
            "daily_activity",
            [DailyActivity(id="d1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-20", steps=6500, distance_m=4500, active_kcal=220)],
        )
        db.record_sync_failure(UID, "sleep", "2026-12-19", "2026-12-19", "test_gap")
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked, scopes) VALUES (?, 'syncer', ?, '', 'cn', '2026-12-01', 0, ?)",
                (api_key_id("mif_sk_v12_sync_key_0123456789ab"), UID, json.dumps(["read", "sync"])),
            )
            conn.commit()

    # Downgrade schema cleanly to exact v12 shape (no activity_samples, no sleep start_at index).
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE activity_samples")
        conn.execute("DROP INDEX IF EXISTS idx_sleep_sessions_user_start_at")
        conn.execute("PRAGMA user_version = 12")
        conn.commit()

    backup_v12 = tmp_path / "backup_v12.db"
    shutil.copy2(db_path, backup_v12)

    # Offline maintenance check succeeds on v12 BEFORE upgrade.
    checked = maintenance_mod.maintain(db_path)
    assert checked["integrity"] == "ok" and checked["rows"]["activity_samples"] == 0 and checked["rows"]["daily_activity"] == 1

    # Upgrade v12 -> v13 preserves every row, sync failure, and existing ["read", "sync"] key scope.
    with closing(Database(db_path)) as db, db._get_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 13
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='activity_samples'").fetchone()
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_sleep_sessions_user_start_at'").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM daily_activity").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sync_failures").fetchone()[0] == 1
        scopes = json.loads(conn.execute("SELECT scopes FROM api_keys").fetchone()["scopes"])
        assert scopes == ["read", "sync"]

    # Simulated older v12 binary rejects v13 DB on open and read-only export.
    monkeypatch.setattr(migrations_mod, "SCHEMA_VERSION", 12)
    monkeypatch.setattr("mi_fitness_mcp.storage.SCHEMA_VERSION", 12)
    monkeypatch.setattr(queries_mod, "SCHEMA_VERSION", 12, raising=False)
    with pytest.raises(ValueError, match="高于当前支持"):
        Database(db_path)
    with (
        closing(Database(db_path, read_only=True)) as ro,
        pytest.raises(DatabaseNotReadyError),
        ro.export_rows("daily_activity", UID, "2026-12-01", "2026-12-31", ("date", "steps")),
    ):
        pass

    # Pre-upgrade snapshot restores cleanly back to v12.
    restored = tmp_path / "restored_v12.db"
    shutil.copy2(backup_v12, restored)
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 12
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='activity_samples'").fetchone() is None


# ------------------------------------------------------------------ 3. Deep review bugfixes & performance invariants


def test_touch_api_key_last_used_preserves_cache_while_external_write_invalidates(tmp_path):
    db_path = tmp_path / "touch.db"
    kid = api_key_id("mif_sk_touch_test_0123456789abcdef")
    with closing(Database(db_path)) as db:
        db.upsert(
            "daily_activity",
            [DailyActivity(id="d1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-20", steps=5000, distance_m=3000, active_kcal=180)],
        )
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked) VALUES (?, 't', ?, '', 'cn', '2026-12-01', 0)",
                (kid, UID),
            )
            conn.commit()
        qs = AnalyticsService(db, UID)
        first = qs.get_daily_summaries("2026-12-20", "2026-12-20")
        assert first[0]["steps"] == 5000
        tok_before = db.cache_token()
        hits_before = qs.cache_stats()["hits"]

        # Touching last_used_at updates SQLite WITHOUT bumping cache_token() or wiping caches!
        db.touch_api_key_last_used(kid, "2026-12-28T01:02:03+00:00")
        with db._get_connection() as conn:
            assert conn.execute("SELECT last_used_at FROM api_keys WHERE key = ?", (kid,)).fetchone()[0] == "2026-12-28T01:02:03+00:00"
        assert db.cache_token() == tok_before
        second = qs.get_daily_summaries("2026-12-20", "2026-12-20")
        assert second[0]["steps"] == 5000
        assert qs.cache_stats()["hits"] == hits_before + 1

        # External SQLite write MUST still bump cache_token() and invalidate QueryService._cache!
        with closing(sqlite3.connect(db_path)) as ext:
            ext.execute("UPDATE daily_activity SET steps = 9999 WHERE id = 'd1'")
            ext.commit()
        assert db.cache_token() != tok_before
        third = qs.get_daily_summaries("2026-12-20", "2026-12-20")
        assert third[0]["steps"] == 9999


def test_poison_pill_failure_rewind_bounded_by_lookback_days(tmp_path):
    adapter = _make_cloud_adapter({})
    with closing(Database(tmp_path / "rewind.db")) as db:
        db.update_sync_state(UID, "sleep", "2026-12-25T08:00:00+08:00")
        # Ancient 200-day-old failure must NOT starve incremental syncs.
        db.record_sync_failure(UID, "sleep", "2026-05-01", "2026-05-01", "ancient_corrupt")
        svc = SyncService(adapter, db, default_lookback_days=30)
        start_dt, end_dt = svc._resolve_range("sleep", None, "2026-12-27", force_full=False)
        assert start_dt.date().isoformat() >= "2026-11-28"
        assert end_dt.date().isoformat() == "2026-12-27"

        # Recent failure within default_lookback_days DOES still rewind properly.
        db.clear_sync_failures(UID, "sleep", "2026-05-01", "2026-05-01")
        db.record_sync_failure(UID, "sleep", "2026-12-10", "2026-12-10", "recent_gap")
        start_dt2, _ = svc._resolve_range("sleep", None, "2026-12-27", force_full=False)
        assert start_dt2.date().isoformat() == "2026-12-10"


def test_padded_out_of_range_corrupt_items_ignored_in_stress_abnormal_body():
    tz_cn = ZoneInfo("Asia/Shanghai")
    in_ts = int(datetime(2026, 12, 20, 10, 0, tzinfo=tz_cn).timestamp())
    out_ts = int(datetime(2026, 12, 18, 10, 0, tzinfo=tz_cn).timestamp())  # Outside 2026-12-20..2026-12-20
    adapter = _make_cloud_adapter(
        {
            "stress": [
                {"time": out_ts, "value": "not-json", "zone_offset": 28800},
                {"time": in_ts, "value": json.dumps({"stress": 38, "time": in_ts}), "zone_offset": 28800},
            ],
            "abnormal_heart_beat": [
                {"time": out_ts, "value": "not-json", "zone_offset": 28800},
                {"time": in_ts, "value": json.dumps({"start_time": in_ts, "end_time": in_ts + 60, "duration": 60}), "zone_offset": 28800},
            ],
            "weight": [
                {"time": out_ts, "value": "not-json", "zone_offset": 28800},
                {"time": in_ts, "value": json.dumps({"weight": 68.4, "time": in_ts}), "zone_offset": 28800},
            ],
        },
        region="us",
    )

    async def run():
        st = [r async for r in adapter.iter_stress("2026-12-20", "2026-12-20")]
        ab = [r async for r in adapter.iter_abnormal_heart_beat("2026-12-20", "2026-12-20")]
        bm = [r async for r in adapter.iter_body_measurements("2026-12-20", "2026-12-20")]
        return st, ab, bm

    st, ab, bm = asyncio.run(run())
    assert len(st) == 1 and st[0].stress_score == 38
    assert len(ab) == 1 and ab[0].duration_seconds == 60
    assert len(bm) == 1 and bm[0].weight_kg == pytest.approx(68.4)


def test_mcp_sleep_summary_count_and_find_data_gaps_failure_exclusion(tmp_path, monkeypatch):
    with closing(Database(tmp_path / "mcp_fixes.db")) as db:
        tz = ZoneInfo("Asia/Shanghai")
        db.upsert(
            "sleep",
            [
                SleepSession(
                    id="s1", user_id=UID, provider="mi_fitness", source_type="cloud_session", sleep_id="s1",
                    start_at=datetime(2026, 12, 19, 23, 0, tzinfo=tz), end_at=datetime(2026, 12, 20, 7, 0, tzinfo=tz),
                    duration_minutes=480, time_asleep_minutes=450, time_awake_minutes=30, is_nap=False,
                ),
                SleepSession(
                    id="s2", user_id=UID, provider="mi_fitness", source_type="cloud_session", sleep_id="s2",
                    start_at=datetime(2026, 12, 20, 13, 0, tzinfo=tz), end_at=datetime(2026, 12, 20, 13, 30, tzinfo=tz),
                    duration_minutes=30, time_asleep_minutes=30, time_awake_minutes=0, is_nap=True,
                ),
                SleepSession(
                    id="s3", user_id=UID, provider="mi_fitness", source_type="cloud_session", sleep_id="s3",
                    start_at=datetime(2026, 12, 20, 23, 0, tzinfo=tz), end_at=datetime(2026, 12, 21, 7, 0, tzinfo=tz),
                    duration_minutes=480, time_asleep_minutes=450, time_awake_minutes=30, is_nap=False,
                ),
            ],
        )
        # Mark 2026-12-21 as failed sync so find_data_gaps excludes it from both gaps AND data_through.
        db.record_sync_failure(UID, "sleep", "2026-12-21", "2026-12-21", "skipped_invalid_records")
        qs = AnalyticsService(db, UID)
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", False)
        monkeypatch.setattr(server, "config", SimpleNamespace(timezone="Asia/Shanghai"))

        (c_slp,) = asyncio.run(server.call_tool("query_sleep", {"start_date": "2026-12-20", "end_date": "2026-12-20", "detail": "summary"}))
        p_slp = json.loads(c_slp.text)
        assert p_slp["status"] == "ok" and p_slp["data"]["count"] == 2

        (c_gap,) = asyncio.run(server.call_tool("find_data_gaps", {"start_date": "2026-12-20", "end_date": "2026-12-21", "data_types": ["sleep"]}))
        p_gap = json.loads(c_gap.text)
        assert p_gap["data"]["evidence"]["sleep"]["data_through"] == "2026-12-20"
        assert p_gap["data"]["gaps"][0]["days_with_data"] == 1


def test_rest_sleep_summary_include_timeline_auto_enables_daily_breakdown(tmp_path, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setattr(
        api._context,
        "demo_database",
        lambda *_a, **_kw: _isolated_demo_db(tmp_path / "timeline_demo.db"),
    )
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as cl:
        days = cl.get("/api/summary", params={"start_date": "2000-01-01", "end_date": "2100-01-01"}).json()["data"]
        d = days[-2]["date"]
        res = cl.get("/api/sleep-summary", params={"start_date": d, "end_date": d, "include_timeline": "true"})
        assert res.status_code == 200
        data = res.json()["data"]
        assert "daily_breakdown" in data
        assert all("sessions" in item for item in data["daily_breakdown"])


def test_sample_mean_half_up_exact_parity_with_sqlite_round():
    with closing(sqlite3.connect(":memory:")) as conn:
        for total, count in ((241, 4), (241.4, 4), (1, 20), (5, 4), (7, 4), (-5, 4), (1000, 3)):
            expected = conn.execute("SELECT ROUND(1.0 * ? / ?, 1)", (total, count)).fetchone()[0]
            assert Database.sample_mean(total, count) == expected
    assert Database.sample_mean(100, 0) is None
    assert Database.sample_mean(None, 5) is None


def test_ttl_cache_stats_enabled_respects_ignore_env_disable(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_CACHE_ENABLED", "0")
    assert TTLCache("q").stats()["enabled"] is False
    assert TTLCache("sec", ignore_env_disable=True).stats()["enabled"] is True


def test_lazy_imports_save_cli_and_api_cold_start():
    # cache.py must not eagerly import asyncio.
    p1 = subprocess.run(
        [sys.executable, "-c", "import sys, mi_fitness_mcp.cache; assert 'asyncio' not in sys.modules"],
        capture_output=True, text=True, check=False,
    )
    assert p1.returncode == 0, p1.stderr

    # api._static_version_and_sig() must not eagerly import mi_fitness_mcp.annual.
    p2 = subprocess.run(
        [sys.executable, "-c", "import sys, mi_fitness_mcp.api as a; assert a._static_version_and_sig(); assert 'mi_fitness_mcp.annual' not in sys.modules"],
        capture_output=True, text=True, check=False,
    )
    assert p2.returncode == 0, p2.stderr


def test_config_loads_legacy_store_raw_payloads_but_excludes_on_save(tmp_path, monkeypatch):
    monkeypatch.setattr("mi_fitness_mcp.config.get_config_dir", lambda: tmp_path)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"region": "cn", "store_raw_payloads": True}), encoding="utf-8")
    loaded = load_config(initialize=False)
    assert loaded.region == "cn"
    save_config(Config(region="cn"))
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "store_raw_payloads" not in saved


def test_annual_vitals_dense_indexed_path_matches_group_by_fallback(tmp_path, monkeypatch):
    with closing(Database(tmp_path / "dense_annual.db")) as db:
        tz = ZoneInfo("Asia/Shanghai")
        hr_rows = []
        stress_rows = []
        spo2_rows = []
        # 5 days * 40 samples/day = 200 samples (> 32/day dense threshold in _indexed_days!)
        for day_i in range(5):
            day = date(2026, 6, 1) + timedelta(days=day_i)
            for m in range(40):
                ts = datetime(day.year, day.month, day.day, 8 + m // 20, (m % 20) * 3, tzinfo=tz)
                bpm = 55 + (m % 5) * 25
                hr_rows.append(
                    HeartRateSample(
                        id=f"hr_{day_i}_{m}", user_id=UID, provider="mi_fitness", source_type="cloud_session",
                        timestamp=ts, bpm=bpm, sample_type="resting" if m == 0 else "passive",
                    )
                )
                stress_rows.append(
                    StressSample(
                        id=f"st_{day_i}_{m}", user_id=UID, provider="mi_fitness", source_type="cloud_session",
                        timestamp=ts, stress_score=25 + (m % 3) * 25,
                        level=("low", "medium", "high")[m % 3],
                    )
                )
                spo2_rows.append(
                    SpO2Sample(
                        id=f"sp_{day_i}_{m}", user_id=UID, provider="mi_fitness", source_type="cloud_session",
                        timestamp=ts, spo2_pct=96 + (m % 4),
                    )
                )
        db.upsert("heart_rate", hr_rows)
        db.upsert("stress", stress_rows)
        db.upsert("spo2", spo2_rows)

        svc = AnalyticsService(db, UID)
        with reporting_time("Asia/Shanghai"):
            fast_report = build_annual_report(svc, year=2026, force_refresh=True)
            monkeypatch.setattr(db, "_indexed_days", lambda *a, **kw: None)
            svc.clear_cache()
            fallback_report = build_annual_report(svc, year=2026, force_refresh=True)
        assert fast_report["vitals"] == fallback_report["vitals"]
        assert fast_report["vitals"]["heart_rate"]["total_samples"] == 200
        assert fast_report["vitals"]["heart_rate"]["highest_bpm_moment"]["bpm"] == 155


def test_frontend_intraday_data_tab_and_overview_total_sleep_cache_seed():
    static_js = api.WEB_ASSETS_DIR / "static" / "js"
    data_js = (static_js / "views" / "data.js").read_text(encoding="utf-8")
    overview_js = (static_js / "views" / "overview.js").read_text(encoding="utf-8")
    access_js = (static_js / "views" / "access.js").read_text(encoding="utf-8")
    app_js = (static_js / "app.js").read_text(encoding="utf-8")

    assert "activity_samples:" in data_js and "/api/activity-samples" in data_js
    assert "total_sleep_evidence: totalSleepEvidence" in overview_js
    assert "primeTrendCache(start, end, series, evidence, totalSleepSeries, totalSleepEvidence)" in overview_js
    assert "/api/activity-samples" in access_js and "完整 26 工具模式" in access_js
    assert "refreshCalendar(true)" in app_js and "loadViewModule(routeId())" in app_js

