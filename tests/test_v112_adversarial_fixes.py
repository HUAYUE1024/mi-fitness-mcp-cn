"""Permanent regression tests for v1.1.2 deep adversarial audit fixes (synthetic data only).

Covers every P0/P1/P2/P3 finding across activity backfill parity, observer locking,
query pagination/export/coverage at scale, sleep order-invariance, cloud cooldowns,
schema diagnostics, and frontend data view contracts.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api, auth, server
from mi_fitness_mcp import config as config_module
from mi_fitness_mcp import main as cli
from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _context as api_ctx
from mi_fitness_mcp.config import Config
from mi_fitness_mcp.constants import MAX_SQLITE_LIMIT
from mi_fitness_mcp.models import ActivitySample, DailyActivity
from mi_fitness_mcp.reporting import local_today_str
from mi_fitness_mcp.security import api_key_id
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.query_service import _cursor_scope, encode_activity_cursor
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database, DatabaseNotReadyError
from mi_fitness_mcp.storage.sleep import select_main_sleep

UID = "u_v112_adv"
DAY = "2026-12-20"


def _ts(hour: int, minute: int, day: int = 20, *, tz: str = "Asia/Shanghai") -> int:
    return int(datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo(tz)).timestamp())


def _item(ts: int, payload: dict, *, sid: str = "band", offset_hours: float = 8.0, zone_name: str | None = None) -> dict:
    zoff = int(offset_hours * 3600)
    zname = zone_name if zone_name is not None else ("Asia/Shanghai" if zoff == 28800 else "UTC")
    return {
        "sid": sid,
        "time": ts,
        "value": json.dumps({**payload, "time": ts}),
        "zone_offset": zoff,
        "zone_name": zname,
    }


def _sync(
    db: Database,
    pages: dict[str, list[dict]],
    start: str = DAY,
    end: str = DAY,
    *,
    chunk_days: int = 7,
) -> dict:
    class _StubAdapter(MiFitnessCloudAdapter):
        def is_connected(self) -> bool:
            return True

        async def _fetch_key(self, key: str, start_date: str, end_date: str, region: str | None = None):
            return list(pages.get(key, []))

    ad = _StubAdapter(user_id=UID, pass_token="synthetic", region="cn")
    ad._ssecurity = "synthetic"
    ad._c_user_id = UID
    ad._service_token = "synthetic"
    return asyncio.run(
        SyncService(ad, db, chunk_days=chunk_days).sync_data_type("daily_activity", start, end, force_full=True)
    )


# ------------------------------------------------------------------ P0: Activity backfill parity


def test_p0_cross_chunk_cross_offset_epoch_no_theft_or_double_count(tmp_path):
    t_d1 = _ts(10, 0, 20)
    t_ev = int(datetime(2026, 12, 20, 20, 0, tzinfo=UTC).timestamp())  # 2026-12-20 UTC vs 2026-12-21 +08:00
    pages = {
        "steps": [
            _item(t_d1, {"steps": 1000, "distance": 700, "calories": 40.0}, sid="band", offset_hours=8),
            _item(t_ev, {"steps": 100, "distance": 70, "calories": 4.0}, sid="hlth.gen_phone", offset_hours=0),
            _item(t_ev, {"steps": 100, "distance": 70, "calories": 4.0}, sid="band", offset_hours=8),
        ]
    }
    # A) 7-day chunk boundary splits 2026-12-14..2026-12-20 and 2026-12-21..2026-12-27.
    with closing(Database(tmp_path / "chunk.db")) as db:
        res = _sync(db, pages, "2026-12-14", "2026-12-27", chunk_days=7)
        assert res["status"] == "ok"
        qs = AnalyticsService(db, UID)
        dailies = {d["date"]: d for d in qs.get_daily_summaries("2026-12-14", "2026-12-27")}
        for day_str in ("2026-12-20", "2026-12-21"):
            rows = qs.get_activity_sample_rows(day_str, day_str)
            assert dailies[day_str]["steps"] == sum(r["steps"] or 0 for r in rows)
            assert dailies[day_str]["active_kcal"] == pytest.approx(sum(r["active_kcal"] for r in rows))
        assert dailies["2026-12-20"]["steps"] == 1000
        assert dailies["2026-12-21"]["steps"] == 100

    # B) Separate single-day syncs moving an epoch across dates via calorie-only fetch reconcile BOTH days.
    with closing(Database(tmp_path / "cal_move.db")) as db:
        assert _sync(db, {"steps": [_item(t_ev, {"steps": 100, "distance": 70, "calories": 4.0}, offset_hours=0)]}, "2026-12-20", "2026-12-20")["status"] == "ok"
        assert _sync(db, {"calories": [_item(t_ev, {"calories": 50.0}, offset_hours=8)]}, "2026-12-21", "2026-12-21")["status"] == "ok"
        qs = AnalyticsService(db, UID)
        d20 = qs.get_daily_summaries("2026-12-20", "2026-12-20")
        d21 = qs.get_daily_summaries("2026-12-21", "2026-12-21")[0]
        r20 = qs.get_activity_sample_rows("2026-12-20", "2026-12-20")
        r21 = qs.get_activity_sample_rows("2026-12-21", "2026-12-21")
        assert d20 == [] and r20 == []
        assert d21["active_kcal"] == pytest.approx(50.0)
        assert len(r21) == 1 and r21[0]["date"] == "2026-12-21" and r21[0]["active_kcal"] == pytest.approx(50.0)

    # C) Separate sync moving a step row onto a standalone-calorie day never mixes calorie sources.
    t_d2_cal = _ts(10, 0, 21)
    with closing(Database(tmp_path / "step_move.db")) as db:
        assert _sync(db, {"steps": [_item(t_ev, {"steps": 100, "distance": 70, "calories": 15.0}, offset_hours=0)]}, "2026-12-20", "2026-12-20")["status"] == "ok"
        assert _sync(db, {"calories": [_item(t_d2_cal, {"calories": 100.0}, offset_hours=8)]}, "2026-12-21", "2026-12-21")["status"] == "ok"
        assert _sync(db, {"steps": [_item(t_ev, {"steps": 100, "distance": 70, "calories": 15.0}, offset_hours=8)]}, "2026-12-21", "2026-12-21")["status"] == "ok"
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries("2026-12-20", "2026-12-20") == []
        d21 = qs.get_daily_summaries("2026-12-21", "2026-12-21")[0]
        r21 = qs.get_activity_sample_rows("2026-12-21", "2026-12-21")
        assert d21["active_kcal"] == pytest.approx(100.0)
        assert sum(r["active_kcal"] for r in r21) == pytest.approx(100.0)
        assert d21["steps"] == sum(r["steps"] or 0 for r in r21) == 100


def test_p0_zero_calorie_stream_never_wipes_or_poisons_positive_calories(tmp_path):
    t1 = _ts(8, 0)
    with closing(Database(tmp_path / "zero_cal.db")) as db:
        assert _sync(db, {"steps": [_item(t1, {"steps": 500, "distance": 350, "calories": 22.0})]})["status"] == "ok"
        # Zero-only calorie fetch must NOT wipe existing positive calories.
        assert _sync(db, {"steps": [], "calories": [_item(t1, {"calories": 0.0})]})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries(DAY, DAY)[0]["active_kcal"] == pytest.approx(22.0)
        assert sum(r["active_kcal"] for r in qs.get_activity_sample_rows(DAY, DAY)) == pytest.approx(22.0)

        # Follow-up step-only sync with 35.0 kcal must NOT be poisoned to 0.0.
        assert _sync(db, {"steps": [_item(t1, {"steps": 800, "distance": 560, "calories": 35.0})], "calories": []})["status"] == "ok"
        assert qs.get_daily_summaries(DAY, DAY)[0]["active_kcal"] == pytest.approx(35.0)
        assert sum(r["active_kcal"] for r in qs.get_activity_sample_rows(DAY, DAY)) == pytest.approx(35.0)

    # Clean DB with (0, 0) followed by step-only 12.0 kcal must not stay poisoned at 0.0.
    with closing(Database(tmp_path / "zero_clean.db")) as db:
        assert _sync(db, {"steps": [_item(t1, {"steps": 0, "distance": 0, "calories": 0.0})], "calories": [_item(t1, {"calories": 0.0})]})["status"] == "ok"
        assert _sync(db, {"steps": [_item(t1, {"steps": 300, "distance": 200, "calories": 12.0})], "calories": []})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries(DAY, DAY)[0]["active_kcal"] == pytest.approx(12.0)


def test_p0_pagination_duplicates_and_same_day_non_30m_offsets_no_double_count(tmp_path):
    t1 = _ts(8, 5)
    dup_step = _item(t1, {"steps": 100, "distance": 70, "calories": 4.0}, sid="band")
    dup_cal = _item(t1, {"calories": 15.0}, sid="band")
    with closing(Database(tmp_path / "dup.db")) as db:
        assert _sync(db, {"steps": [dup_step, dup_step], "calories": [dup_cal, dup_cal]})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        d = qs.get_daily_summaries(DAY, DAY)[0]
        rows = qs.get_activity_sample_rows(DAY, DAY)
        assert d["steps"] == 100 and d["distance_m"] == 70 and d["active_kcal"] == pytest.approx(15.0)
        assert len(rows) == 1 and rows[0]["steps"] == 100 and rows[0]["active_kcal"] == pytest.approx(15.0)

    # Same UTC instant on the same date with non-30m-aligned offsets (+00:00 vs +05:45).
    t_same = int(datetime(2026, 12, 20, 8, 5, tzinfo=UTC).timestamp())
    with closing(Database(tmp_path / "subhour.db")) as db:
        assert _sync(
            db,
            {
                "steps": [
                    _item(t_same, {"steps": 100, "distance": 70, "calories": 4.0}, sid="hlth.gen_phone", offset_hours=0),
                    _item(t_same, {"steps": 100, "distance": 70, "calories": 4.0}, sid="band", offset_hours=5.75, zone_name="Asia/Kathmandu"),
                ]
            },
        )["status"] == "ok"
        qs = AnalyticsService(db, UID)
        assert qs.get_daily_summaries(DAY, DAY)[0]["steps"] == 100
        assert len(qs.get_activity_sample_rows(DAY, DAY)) == 1


# ------------------------------------------------------------------ P0/P1: Observer locking & best-effort touch


def test_p0_touch_api_key_last_used_rolls_back_on_upgrade_and_skips_when_locked(tmp_path):
    db_path = tmp_path / "lock.db"
    with closing(Database(db_path)) as db:
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key,label,user_id,pass_token,region,created_at,revoked) "
                "VALUES ('k1','t',?,'','cn','2026-12-01',0)",
                (UID,),
            )
            conn.commit()
        db.cache_token()

        # 1) External lock held: touch_api_key_last_used skips immediately (< 1s) instead of blocking 30s!
        with closing(sqlite3.connect(db_path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            t0 = time.monotonic()
            db.touch_api_key_last_used("k1", "2026-12-28T01:00:00+00:00")
            elapsed = time.monotonic() - t0
            blocker.rollback()
        assert elapsed < 1.0
        assert not db._observer.in_transaction

        # 2) External schema upgrade v13 -> v14: touch raises ValueError AND rolls back obs transaction cleanly!
        with closing(sqlite3.connect(db_path)) as upgrader:
            upgrader.execute("PRAGMA user_version = 14")
            upgrader.commit()
        with pytest.raises(ValueError, match="高于当前支持"):
            db.touch_api_key_last_used("k1", "2026-12-28T02:00:00+00:00")
        assert not db._observer.in_transaction
        # Verify another writer is NOT locked out!
        with closing(sqlite3.connect(db_path, timeout=1)) as ext:
            ext.execute("BEGIN IMMEDIATE")
            ext.execute("PRAGMA user_version = 13")
            ext.commit()


# ------------------------------------------------------------------ P1: Distance-only parity, failure rewind, overflow, export, coverage


def test_p1_distance_only_steps_stream_preserves_existing_steps_with_parity(tmp_path):
    t1, t2 = _ts(8, 0), _ts(9, 0)
    with closing(Database(tmp_path / "dist_keep.db")) as db:
        assert _sync(db, {"steps": [_item(t1, {"steps": 5000, "distance": 3500, "calories": 200.0})]})["status"] == "ok"
        assert _sync(db, {"steps": [_item(t2, {"distance": 500, "calories": 20.0})]})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        day = qs.get_daily_summaries(DAY, DAY)[0]
        rows = qs.get_activity_sample_rows(DAY, DAY)
        assert day["steps"] == sum(r["steps"] or 0 for r in rows) == 5000
        assert day["distance_m"] == pytest.approx(sum(r["distance_m"] for r in rows)) == pytest.approx(500.0)
        assert day["active_kcal"] == pytest.approx(sum(r["active_kcal"] for r in rows)) == pytest.approx(20.0)


def test_p1_ancient_sync_failure_does_not_starve_incremental_sync(tmp_path):
    with closing(Database(tmp_path / "ancient.db")) as db:
        db.record_sync_failure(UID, "daily_activity", "2024-05-01", "2024-05-01", "timeout")
        # User already synced 2026-12-25..2026-12-27 cleanly.
        db.upsert_with_cursor(
            "daily_activity",
            [DailyActivity(id="mi_fitness_activity_2026-12-27", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-27", steps=1000, distance_m=700, active_kcal=40)],
            UID,
            "2026-12-27",
            completed=("2026-12-25", "2026-12-27"),
        )
        ad = MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
        svc = SyncService(ad, db, default_lookback_days=30)
        start_dt, end_dt = svc._resolve_range("daily_activity", None, "2026-12-28", force_full=False)
        assert start_dt.date().isoformat() == "2026-12-24"
        assert end_dt.date().isoformat() == "2026-12-28"


def test_p1_limit_max_sqlite_and_crafted_cursor_no_overflow_500(tmp_path, monkeypatch):
    db_path = tmp_path / "overflow.db"
    key = "mif_sk_" + "d1" * 20
    with closing(Database(db_path)) as db:
        assert _sync(db, {"steps": [_item(_ts(8, 0), {"steps": 100, "distance": 70, "calories": 4.0})]})["status"] == "ok"
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO api_keys (key,label,user_id,pass_token,region,created_at,scopes) "
                "VALUES (?, 'act', ?, '', 'cn', '2026-12-01', ?)",
                (api_key_id(key), UID, json.dumps(["read:daily_activity"])),
            )
            conn.commit()
        qs = AnalyticsService(db, UID)
        res = qs.get_activity_samples(DAY, DAY, granularity="30m", limit=MAX_SQLITE_LIMIT)
        assert res["count"] == 1 and res["has_more"] is False

        scope = _cursor_scope(DAY, DAY, {"granularity": "30m"})
        bad_epoch_cursor = encode_activity_cursor("30m", DAY, 1 << 63, f"{DAY}T08:00:00+08:00", scope=scope)
        bad_date_cursor = encode_activity_cursor("30m", "2026-99-99", 0, f"{DAY}T08:00:00+08:00", scope=scope)
        with pytest.raises(ValueError, match="Invalid pagination cursor"):
            qs.get_activity_samples(DAY, DAY, granularity="30m", cursor=bad_epoch_cursor)
        with pytest.raises(ValueError, match="Invalid pagination cursor"):
            qs.get_activity_samples(DAY, DAY, granularity="30m", cursor=bad_date_cursor)

    monkeypatch.setenv("MI_FITNESS_DEMO", "0")
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "synthetic-master")
    monkeypatch.setattr(config_module, "get_config_path", lambda: tmp_path / "config.json")
    config_module.save_config(Config(database_path=db_path))
    monkeypatch.setattr(api_ctx, "load_api_key_secret", lambda _: "synthetic-token")
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000), raise_server_exceptions=False) as cl:
        r_max = cl.get(
            "/api/activity-samples",
            params={"start_date": DAY, "end_date": DAY, "granularity": "30m", "limit": str(MAX_SQLITE_LIMIT)},
            headers={"X-API-Key": key},
        )
        assert r_max.status_code == 200 and r_max.json()["count"] == 1
        r_bad = cl.get(
            "/api/activity-samples",
            params={"start_date": DAY, "end_date": DAY, "granularity": "30m", "cursor": bad_epoch_cursor},
            headers={"X-API-Key": key},
        )
        assert r_bad.status_code == 400


def test_p1_export_activity_samples_chronological_across_berlin_dst_fallback(tmp_path):
    berlin_day = "2026-10-25"
    times = [
        (int(datetime(2026, 10, 25, 0, 5, tzinfo=UTC).timestamp()), 2, 100),   # 02:05+02:00
        (int(datetime(2026, 10, 25, 0, 35, tzinfo=UTC).timestamp()), 2, 200),  # 02:35+02:00
        (int(datetime(2026, 10, 25, 1, 5, tzinfo=UTC).timestamp()), 1, 300),   # 02:05+01:00
        (int(datetime(2026, 10, 25, 1, 35, tzinfo=UTC).timestamp()), 1, 400),  # 02:35+01:00
    ]
    with closing(Database(tmp_path / "berlin.db")) as db:
        assert _sync(
            db,
            {"steps": [_item(ts, {"steps": s, "distance": s, "calories": 1.0}, offset_hours=off, zone_name="Europe/Berlin") for ts, off, s in times]},
            berlin_day,
            berlin_day,
        )["status"] == "ok"
        with db.export_rows(
            "activity_samples", UID, berlin_day, berlin_day, ("timestamp", "steps"), as_json=True
        ) as (_, cur):
            exported = [json.loads(r[0]) for r in cur.fetchall()]
        assert [row["steps"] for row in exported] == [100, 200, 300, 400]
        epochs = [datetime.fromisoformat(row["timestamp"]).timestamp() for row in exported]
        assert epochs == sorted(epochs)


def test_p1_get_data_coverage_reports_real_sync_days_for_activity_samples(tmp_path, monkeypatch):
    with closing(Database(tmp_path / "cov.db")) as db:
        assert _sync(db, {"steps": [_item(_ts(8, 0), {"steps": 100, "distance": 70, "calories": 4.0})]})["status"] == "ok"
        qs = AnalyticsService(db, UID)
        cov = qs.get_data_coverage(["activity_samples"], start_date=DAY, end_date=DAY)
        assert len(cov) == 1
        assert cov[0]["sync"]["synced_days"] == 1
        assert cov[0]["sync"]["last_synced_date"] == DAY
        # MCP get_data_coverage schema also accepts activity_samples.
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", False)
        (resp,) = asyncio.run(
            server.call_tool("get_data_coverage", {"data_types": ["activity_samples"], "start_date": DAY, "end_date": DAY})
        )
        payload = json.loads(resp.text)
        assert payload["status"] == "ok"
        assert payload["data"]["evidence"]["activity_samples"]["sync"]["synced_days"] == 1


# ------------------------------------------------------------------ P1/P2: Sleep order invariance, notes, cloud cooldown & cookie jar


def test_p1_sleep_dedup_order_invariant_and_non_contradictory_notes():
    a1 = {"sleep_id": "s1", "start_at": "2026-04-01T23:00:00+08:00", "end_at": "2026-04-02T07:00:00+08:00", "duration_minutes": 480, "time_asleep_minutes": 480, "time_awake_minutes": 0, "is_nap": False}
    a2 = {"sleep_id": "s1", "start_at": "2026-04-01T22:00:00+07:00", "end_at": "2026-04-02T06:00:00+07:00", "duration_minutes": 480, "time_asleep_minutes": 480, "time_awake_minutes": 0, "is_nap": False}
    n1 = {"sleep_id": "n1", "start_at": "2026-04-01T23:00:00", "end_at": "2026-04-02T07:00:00", "duration_minutes": 480, "time_asleep_minutes": 480, "time_awake_minutes": 0, "is_nap": False}
    assert aggregate_sleep_days([a1, a2, n1])[0]["total_sleep_minutes"] == aggregate_sleep_days([a2, a1, n1])[0]["total_sleep_minutes"]
    assert select_main_sleep([a1, a2])[0]["start_at"] == select_main_sleep([a2, a1])[0]["start_at"]

    # Unmerged suspected mixed-tz duplicate must NOT emit contradictory "merged & deduplicated" note.
    nv = {"sleep_id": "nv", "start_at": "2026-04-01T22:00:00", "end_at": "2026-04-02T06:00:00", "duration_minutes": 480, "time_asleep_minutes": 480, "time_awake_minutes": 0, "is_nap": False}
    aw = {"sleep_id": "aw", "start_at": "2026-04-01T23:30:00+08:00", "end_at": "2026-04-02T07:30:00+08:00", "duration_minutes": 480, "time_asleep_minutes": 480, "time_awake_minutes": 0, "is_nap": False}
    day_out = aggregate_sleep_days([nv, aw])[0]
    assert day_out["total_sleep_minutes"] == 960
    assert "证据不足以安全合并" in (day_out["overlap_note"] or "")
    assert "已按保守规则合并去重" not in (day_out["overlap_note"] or "")


def test_p1_cloud_cooldown_never_clobbers_and_cookie_jar_stages_cleanly(monkeypatch, tmp_path):
    now = [1000.0]
    monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: now[0]))
    monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("v112_cd"))
    ad1 = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
    ad1._record_cooldown(7200)
    ad1._persist_long_cooldown()

    # Second adapter with shorter Retry-After must NOT shrink _LONG_COOLDOWNS.
    ad2 = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
    ad2._record_cooldown(600)
    ad2._persist_long_cooldown()
    now[0] = 1700.0
    assert ad2.cooldown_remaining_seconds() == pytest.approx(6500.0)

    # _recent_cloud_sync must use remaining time (6500s), not re-add elapsed time (7200s).
    with closing(Database(tmp_path / "cd.db")) as db:
        cfg = Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "cd.db")
        monkeypatch.setattr(server, "config", cfg)
        monkeypatch.setattr(server, "adapter", ad1)
        monkeypatch.setattr(auth, "load_default_account", lambda: (cfg, UID, "fake"))

        async def _fail(_args):
            return {"status": "error"}

        monkeypatch.setattr(server, "_run_sync_data", _fail)
        today = local_today_str()
        try:
            assert not asyncio.run(server._recent_cloud_sync(AnalyticsService(db, UID), ["sleep"], today, today))
            assert 6499 <= server._last_recent_retry_after <= 6501
        finally:
            server._last_recent_retry_after = 60
            server._last_recent_retry_after_truncated = False

    # Reset retry_after_truncated after expired >30d cooldown.
    ad3 = cloud.MiFitnessCloudAdapter(user_id="other_u", pass_token="fake", region="cn")
    ad3._record_cooldown(1e9)
    assert ad3.retry_after_truncated is True
    now[0] += 31 * 86400
    ad3._record_cooldown(10.0)
    assert ad3.retry_after_truncated is False

    # Cookie jar staging: failed step 2 restores original jar without Set-Cookie leaks.
    async def _check_cookie_staging():
        async def handler(request: httpx.Request) -> httpx.Response:
            if "serviceLogin" in str(request.url):
                return httpx.Response(
                    200,
                    text='&&&START&&&{"userId":"u_ck","passToken":"pt2","ssecurity":"c2Vj","location":"https://sts.api.io.mi.com/ok"}',
                    headers={"Set-Cookie": "leaked_cookie=bad; Path=/"},
                )
            return httpx.Response(500, text="boom")

        ad = cloud.MiFitnessCloudAdapter(user_id="u_ck", pass_token="pt1", region="cn")
        ad._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ad._client.cookies.set("orig", "good")
        with pytest.raises(httpx.HTTPStatusError):
            await ad._login_with_token("u_ck", "pt1")
        assert ad._client.cookies.get("orig") == "good"
        assert ad._client.cookies.get("leaked_cookie") is None
        await ad._client.aclose()

    asyncio.run(_check_cookie_staging())


# ------------------------------------------------------------------ P2: Padding huge ts, overflow, no-op stats, MCP fields, diagnostics, frontend


def test_p2_padding_huge_timestamp_overflow_and_winning_sid_steps_recorded(tmp_path):
    t_valid = _ts(8, 0, 20)
    t_pad = _ts(8, 0, 18)
    with closing(Database(tmp_path / "pad.db")) as db:
        res = _sync(
            db,
            {
                "steps": [
                    {
                        "sid": "band",
                        "time": t_pad,
                        "value": json.dumps({"steps": 100, "time": 99999999999999}),
                        "zone_offset": 28800,
                        "zone_name": "Asia/Shanghai",
                    },
                    _item(t_valid, {"steps": 120, "distance": 80, "calories": 5.0}),
                ]
            },
        )
        assert res["status"] == "ok"
        assert AnalyticsService(db, UID).get_daily_summaries(DAY, DAY)[0]["steps"] == 120

        # Losing phone sid with steps=0 must NOT pollute steps_recorded when band wins with steps=None.
        t_d2 = _ts(8, 0, 21)
        res2 = _sync(
            db,
            {
                "steps": [
                    _item(t_d2, {"steps": 0, "distance": 0, "calories": 0.0}, sid="hlth.gen_phone"),
                    _item(t_d2, {"distance": 500, "calories": 20.0}, sid="band"),
                ]
            },
            "2026-12-21",
            "2026-12-21",
        )
        assert res2["status"] == "ok"
        with db._get_connection() as conn:
            assert conn.execute("SELECT steps_recorded FROM daily_activity WHERE date='2026-12-21'").fetchone()[0] == 0

        # Overflow distance=1e308 x2 is rejected as invalid_record instead of committing inf to SQLite!
        t2 = _ts(8, 1, 20)
        res_inf = _sync(
            db,
            {
                "steps": [
                    _item(t_valid, {"steps": 10, "distance": 1e308, "calories": 1.0}),
                    _item(t2, {"steps": 10, "distance": 1e308, "calories": 1.0}),
                ]
            },
        )
        assert res_inf["status"] == "incomplete" and res_inf["error_code"] == "invalid_record"


def test_p2_noop_step_resync_on_standalone_cal_day_reports_zero_updates(tmp_path):
    t1 = _ts(8, 0)
    with closing(Database(tmp_path / "noop.db")) as db:
        assert _sync(db, {"steps": [_item(t1, {"steps": 500, "distance": 350, "calories": 20.0})], "calories": [_item(t1, {"calories": 50.0})]})["status"] == "ok"
        r2 = _sync(db, {"steps": [_item(t1, {"steps": 500, "distance": 350, "calories": 20.0})], "calories": []})
        assert r2["status"] == "ok"
        assert r2["updated"] == 0 and r2["skipped"] == 1


def test_p2_mcp_activity_fields_granularity_and_default_limit_zero(tmp_path, monkeypatch):
    with closing(Database(tmp_path / "mcp_f.db")) as db:
        rows = [
            ActivitySample(
                id=f"s_{i}",
                user_id=UID,
                provider="mi_fitness",
                source_type="cloud_session",
                date=DAY,
                timestamp=datetime(2026, 12, 20, i // 60, i % 60, tzinfo=UTC),
                bucket_start=f"{DAY}T{i // 60:02d}:{(0 if i % 60 < 30 else 30):02d}:00+00:00",
                sid="band",
                steps=10,
            )
            for i in range(600)
        ]
        db.upsert("activity_samples", rows)
        qs = AnalyticsService(db, UID)
        monkeypatch.setattr(server, "query_service", qs)
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", False)

        # Incompatible field for hour ("sid") rejected cleanly instead of returning [{}].
        (bad,) = asyncio.run(
            server.call_tool("query_activity_samples", {"start_date": DAY, "end_date": DAY, "granularity": "hour", "fields": ["sid"]})
        )
        assert json.loads(bad.text)["status"] == "error"

        # MI_FITNESS_DEFAULT_SAMPLE_LIMIT=0 returns all 600 minute samples without contradictory limit_applied: null.
        monkeypatch.setenv("MI_FITNESS_DEFAULT_SAMPLE_LIMIT", "0")
        (unbounded,) = asyncio.run(
            server.call_tool("query_activity_samples", {"start_date": DAY, "end_date": DAY, "granularity": "minute"})
        )
        body = json.loads(unbounded.text)
        assert body["status"] == "ok" and body["data"]["count"] == 600 and body["data"]["has_more"] is False


def test_p2_diagnostics_readonly_and_doctor_catch_missing_columns(tmp_path, monkeypatch):
    path = tmp_path / "missing_col.db"
    Database(path).close()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE activity_samples DROP COLUMN calories_source")
        conn.commit()

    # read_only=True rejects missing column cleanly with DatabaseNotReadyError!
    with pytest.raises(DatabaseNotReadyError):
        Database(path, read_only=True)._get_connection().__enter__()

    # diagnose_data_type classifies as "missing_columns" and names the exact table.column!
    diag = asyncio.run(diagnose_data_type(data_type="sleep", db_path=path))
    assert diag["diagnosis"] == "missing_columns"
    assert "activity_samples.calories_source" in diag["local"]["missing_columns"]
    assert any("activity_samples.calories_source" in h for h in diag["hints"])

    # doctor --offline also catches missing columns and exits non-zero!
    monkeypatch.setattr("mi_fitness_mcp.config.get_config_path", lambda: tmp_path / "config.json")
    config_module.save_config(Config(database_path=path, mode="mi_fitness_cloud"))
    parser = cli.build_parser()
    args = parser.parse_args(["doctor", "--offline"])
    with pytest.raises(SystemExit) as exc_info:
        cli.cmd_doctor(args)
    assert exc_info.value.code != 0


def test_p2_hour_rollup_subsecond_space_normalization_and_data_js_contract(tmp_path):
    with closing(Database(tmp_path / "fmt.db")) as db:
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO activity_samples (id,provider,source_type,user_id,date,timestamp,bucket_start,sid,steps,distance_m,active_kcal,calories_source) "
                "VALUES ('a','mi_fitness','cloud_session',?,?,'2026-05-01 08:05:00.900000+00:00','2026-05-01 08:00:00.900000+00:00','band',100,70,4,'steps'),"
                "('b','mi_fitness','cloud_session',?,?,'2026-05-01T08:35:00+00:00','2026-05-01T08:30:00+00:00','band',200,140,8,'steps')",
                (UID, "2026-05-01", UID, "2026-05-01"),
            )
            conn.commit()
        qs = AnalyticsService(db, UID)
        hr = qs.get_activity_samples("2026-05-01", "2026-05-01", granularity="hour")
        assert hr["count"] == 1
        assert hr["items"][0]["bucket_start"] == "2026-05-01T08:00:00+00:00"
        assert hr["items"][0]["steps"] == 300

    data_js = (api.WEB_ASSETS_DIR / "static" / "js" / "views" / "data.js").read_text(encoding="utf-8")
    assert "rawResp.has_more" in data_js
    assert "rawResp.total_available" in data_js
    assert "dupTimeHeads" in data_js
