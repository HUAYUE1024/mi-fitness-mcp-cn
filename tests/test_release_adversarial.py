"""Adversarial release-review regression tests for cursor continuity, gap repair, window isolation, sync_recent, and doctor diagnostics."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from mi_fitness_mcp import config as config_mod
from mi_fitness_mcp import main as cli_module
from mi_fitness_mcp import server
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.constants import DATA_TYPES
from mi_fitness_mcp.models import DailyActivity
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sync_service import SyncService
from mi_fitness_mcp.storage import Database

CST = timezone(timedelta(hours=8))
PST = timezone(timedelta(hours=-8))


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def _sleep_row(
    *,
    bedtime: object = None,
    wake_up_time: object = None,
    time_field: object = None,
    zone_offset: int = 28800,
    zone_name: str = "Asia/Shanghai",
    sid: str = "band9pro",
    extra: dict | None = None,
    raw_value: object = None,
) -> dict:
    if raw_value is not None:
        val = raw_value
    else:
        payload: dict = {}
        if bedtime is not None:
            payload["bedtime"] = bedtime
        if wake_up_time is not None:
            payload["wake_up_time"] = wake_up_time
        if extra:
            payload.update(extra)
        val = json.dumps(payload)
    return {
        "key": "sleep",
        "sid": sid,
        "time": wake_up_time if time_field is None else time_field,
        "zone_offset": zone_offset,
        "zone_name": zone_name,
        "value": val,
    }


def _wired_adapter(monkeypatch, handler, *, region: str = "cn", user_id: str = "u_adv") -> MiFitnessCloudAdapter:
    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token="pt_adv_secret", region=region)
    adapter._connected = True
    adapter._client = object()
    adapter._available_types = list(DATA_TYPES)
    monkeypatch.setattr(adapter, "_request", handler)
    return adapter


# ------------------------------------------------------------------ 1. Continuous cursor across middle chunk failure & restart


@pytest.mark.asyncio
async def test_middle_chunk_failure_prevents_cursor_crossing_even_after_later_chunk_and_restart(tmp_path, monkeypatch):
    """Chunk 1 succeeds, Chunk 2 partially fails, Chunk 3 succeeds later -> cursor MUST stay before Chunk 2 across restart."""
    db_path = tmp_path / "cursor_continuity.db"
    d1, d2, d3 = "2026-04-01", "2026-04-08", "2026-04-15"
    repaired = False

    def good_night(day: str, sid: str = "band9pro") -> dict:
        wake = datetime.fromisoformat(f"{day}T07:30:00+08:00")
        bed = wake - timedelta(hours=8)
        return _sleep_row(bedtime=int(bed.timestamp()), wake_up_time=int(wake.timestamp()), sid=sid, extra={"duration": 480})

    def rows_now() -> list[dict]:
        items = [good_night(d1), good_night(d3)]
        if repaired:
            items.append(good_night(d2, sid="band9pro"))
        else:
            # d2 has BOTH a valid nap AND a bad night on the same day!
            nap_s = _ts(f"{d2}T13:00:00+08:00")
            nap_e = _ts(f"{d2}T13:35:00+08:00")
            items.append(_sleep_row(bedtime=nap_s, wake_up_time=nap_e, sid="band_nap", extra={"duration": 35, "sleep_deep_duration": 0, "sleep_light_duration": 0}))
            items.append(_sleep_row(time_field=_ts(f"{d2}T07:30:00+08:00"), extra={"duration": 450}))  # missing_timestamp!
        return items

    async def request(_base, _path, payload):
        return {
            "data_list": [r for r in rows_now() if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    with closing(Database(db_path)) as db:
        adapter = _wired_adapter(monkeypatch, request)
        svc = SyncService(adapter, db, chunk_days=1)

        # Chunk 1 succeeds
        r1 = await svc.sync_data_type("sleep", d1, d1)
        assert r1["status"] == "ok" and r1["added"] == 1
        assert db.get_sync_state("u_adv", "sleep")["completed_through"] == d1

        # Chunk 2 partially succeeds (valid nap saved) and fails on bad night
        r2 = await svc.sync_data_type("sleep", d2, d2)
        assert r2["status"] == "incomplete" and r2["added"] == 1

        # Later Chunk 3 succeeds explicitly!
        r3 = await svc.sync_data_type("sleep", d3, d3)
        assert r3["status"] == "ok" and r3["added"] == 1

        # Continuous cursor MUST NOT cross failed d2!
        state = db.get_sync_state("u_adv", "sleep")
        assert state["completed_through"] == d1
        assert (state["last_record_timestamp"] or "")[:10] < d2

    # Simulate full process restart (reopen DB from disk)
    with closing(Database(db_path)) as db2:
        state_after_restart = db2.get_sync_state("u_adv", "sleep")
        assert state_after_restart["completed_through"] == d1
        assert db2.failed_sync_days("u_adv", "sleep", d1, d3) == [d2]

        # Normal incremental sync must resolve start_date <= d2 so d2 is retried!
        adapter2 = _wired_adapter(monkeypatch, request)
        svc2 = SyncService(adapter2, db2, chunk_days=7)
        start_dt, _ = svc2._resolve_range("sleep", None, "2026-04-16", force_full=False)
        assert start_dt.date().isoformat() <= d2

        # Once upstream is repaired, retrying d2 clears failure and advances continuous cursor to d3!
        repaired = True
        fix = await svc2.sync_data_type("sleep", d2, d2)
        assert fix["status"] == "ok" and fix["added"] == 1
        assert db2.failed_sync_days("u_adv", "sleep", d1, d3) == []
        assert db2.get_sync_state("u_adv", "sleep")["completed_through"] == d3


# ------------------------------------------------------------------ 2. Same day valid + bad record: normal gaps_only MUST retry!


@pytest.mark.asyncio
async def test_same_day_valid_and_bad_record_is_retried_by_normal_gap_repair(tmp_path, monkeypatch):
    """When a day has 1 persisted valid record AND 1 bad record, gaps_only MUST NOT skip that day."""
    db_path = tmp_path / "same_day_gap.db"
    day = "2026-12-20"
    repaired = False

    nap_s = _ts(f"{day}T13:10:00+08:00")
    nap_e = _ts(f"{day}T13:45:00+08:00")
    night_s = _ts("2026-12-19T23:30:00+08:00")
    night_e = _ts(f"{day}T07:20:00+08:00")

    async def request(_base, _path, payload):
        rows = [
            _sleep_row(bedtime=nap_s, wake_up_time=nap_e, sid="band_nap", extra={"duration": 35, "sleep_deep_duration": 0, "sleep_light_duration": 0}),
        ]
        if repaired:
            rows.append(_sleep_row(bedtime=night_s, wake_up_time=night_e, sid="band_night", extra={"duration": 470}))
        else:
            rows.append(_sleep_row(time_field=night_e, sid="band_night", extra={"duration": 470}))
        return {
            "data_list": [r for r in rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    with closing(Database(db_path)) as db:
        adapter = _wired_adapter(monkeypatch, request)
        svc = SyncService(adapter, db, chunk_days=1)

        first = await svc.sync_data_type("sleep", day, day)
        assert first["status"] == "incomplete" and first["added"] == 1
        assert db.count("sleep", "u_adv", day, day) == 1  # Nap is in DB!

        # find_data_gaps MUST still treat day as incomplete/missing!
        (gap_info,) = AnalyticsService(db, "u_adv").find_data_gaps(day, day, ["sleep"])
        assert gap_info["gaps"] == [{"start_date": day, "end_date": day, "days": 1}]

        # Normal gaps_only repair MUST retry day and save the repaired night!
        repaired = True
        retried = await svc.sync_many(["sleep"], day, day, gaps_only=True)
        assert retried["status"] == "ok" and retried["records_added"] == 1
        assert db.count("sleep", "u_adv", day, day) == 2

        # Second gaps_only repair is now a no-op!
        again = await svc.sync_many(["sleep"], day, day, gaps_only=True)
        assert again["status"] == "ok" and again["results"][0]["chunks"] == []


# ------------------------------------------------------------------ 3. Out-of-range corrupt records in padded window MUST NOT poison current range


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_row",
    [
        _sleep_row(time_field=_ts("2026-12-20T07:30:00+08:00"), extra={"duration": 420}),  # missing bedtime on next day
        _sleep_row(bedtime=0, wake_up_time=_ts("2026-12-20T07:30:00+08:00")),  # invalid bedtime on next day
        _sleep_row(bedtime=_ts("2026-12-20T09:00:00+08:00"), wake_up_time=_ts("2026-12-20T07:00:00+08:00")),  # inverted on next day
        _sleep_row(bedtime=1766185200000, wake_up_time=1766214000000, time_field=_ts("2026-12-20T07:30:00+08:00")),  # ms overflow on next day
        _sleep_row(time_field=_ts("2026-12-20T07:30:00+08:00"), raw_value='{"corrupt_json":'),  # corrupt JSON on next day
        _sleep_row(bedtime=_ts("2026-12-19T23:30:00+08:00"), wake_up_time=_ts("2026-12-20T07:30:00+08:00"), extra={"is_nap": 2}),  # bad field type on next day
        _sleep_row(time_field=_ts("2026-12-18T07:30:00+08:00"), extra={"duration": 420}),  # missing bedtime on previous day
        _sleep_row(time_field=_ts("2026-12-21T07:30:00+08:00"), raw_value='{"future_corrupt":'),  # future/day+2 corrupt JSON
    ],
)
async def test_padded_sleep_fetch_ignores_out_of_range_corrupt_records_but_catches_in_range(tmp_path, monkeypatch, bad_row):
    """Syncing Dec 19 MUST succeed even when padded Dec 18 / Dec 20 / Dec 21 has corrupt sleep records."""
    good_bed = _ts("2026-12-18T23:30:00+08:00")
    good_wake = _ts("2026-12-19T07:10:00+08:00")
    good_row = _sleep_row(bedtime=good_bed, wake_up_time=good_wake, extra={"duration": 460})
    rows = [good_row, bad_row]

    async def request(_base, _path, payload):
        return {
            "data_list": [r for r in rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    with closing(Database(tmp_path / "pad_iso.db")) as db:
        adapter = _wired_adapter(monkeypatch, request)
        svc = SyncService(adapter, db, chunk_days=1)

        # Dec 19 itself is healthy -> MUST succeed cleanly!
        res_19 = await svc.sync_data_type("sleep", "2026-12-19", "2026-12-19")
        assert res_19["status"] == "ok" and res_19["added"] == 1
        assert res_19["diagnostics"]["skipped_records"] == 0
        assert res_19["diagnostics"]["reason_counts"].get("out_of_range", 0) >= 1

        # Syncing the bad record's own day MUST still catch and report it as incomplete!
        bad_day = datetime.fromtimestamp(bad_row["time"], CST).date().isoformat()
        res_bad = await svc.sync_data_type("sleep", bad_day, bad_day)
        assert res_bad["status"] == "incomplete"


@pytest.mark.asyncio
async def test_sleep_cross_month_cross_year_chunk_invariance_timezone_travel_and_late_upload(tmp_path, monkeypatch):
    """Verify cross-month, cross-year, chunk_days=1 vs 7 invariance, TZ travel (+8 -> -8), and +2d late upload."""
    # 1. Cross-year: 2025-12-31 23:30+08:00 -> 2026-01-01 07:45+08:00 (indexed by bedtime on 2025-12-31!)
    ny_bed = _ts("2025-12-31T23:30:00+08:00")
    ny_wake = _ts("2026-01-01T07:45:00+08:00")
    # 2. Cross-month: 2026-01-31 23:40+08:00 -> 2026-02-01 07:20+08:00 (uploaded 2 days late on 2026-02-03!)
    cm_bed = _ts("2026-01-31T23:40:00+08:00")
    cm_wake = _ts("2026-02-01T07:20:00+08:00")
    cm_upload = _ts("2026-02-03T10:00:00+08:00")
    # 3. Cross-timezone travel: user flies to PST (-08:00) on 2026-02-02
    tz_bed = _ts("2026-02-01T23:15:00-08:00")
    tz_wake = _ts("2026-02-02T07:05:00-08:00")

    rows = [
        _sleep_row(bedtime=ny_bed, wake_up_time=ny_wake, time_field=ny_bed, sid="band", extra={"duration": 495}),
        _sleep_row(bedtime=cm_bed, wake_up_time=cm_wake, time_field=cm_upload, sid="band", extra={"duration": 460}),
        _sleep_row(
            bedtime=tz_bed, wake_up_time=tz_wake, time_field=tz_wake,
            zone_offset=-28800, zone_name="America/Los_Angeles", sid="band", extra={"duration": 470},
        ),
    ]

    async def request(_base, _path, payload):
        return {
            "data_list": [r for r in rows if payload["start_time"] <= r["time"] <= payload["end_time"]],
            "has_more": False,
        }

    snapshots = []
    for chunk_days in (1, 7):
        with closing(Database(tmp_path / f"inv_{chunk_days}.db")) as db:
            adapter = _wired_adapter(monkeypatch, request, region="cn")
            svc = SyncService(adapter, db, chunk_days=chunk_days)
            assert (await svc.sync_data_type("sleep", "2026-01-01", "2026-01-01"))["status"] == "ok"
            assert (await svc.sync_data_type("sleep", "2026-01-31", "2026-02-02"))["status"] == "ok"
            stored = db.query("sleep", "u_adv", "2025-12-31", "2026-02-05", columns=("end_at", "duration_minutes", "timezone"))
            snapshots.append(stored)

    assert snapshots[0] == snapshots[1]
    assert [r["end_at"][:10] for r in snapshots[0]] == ["2026-01-01", "2026-02-01", "2026-02-02"]
    assert snapshots[0][2]["timezone"] == "America/Los_Angeles"


# ------------------------------------------------------------------ 4. sync_recent MUST separate window vs historical data_through


@pytest.mark.asyncio
async def test_sync_recent_separates_window_history_synced_at_and_cloud_verified(tmp_path, monkeypatch):
    """sync_recent MUST NOT backfill empty recent window with older historical DB data."""
    with closing(Database(tmp_path / "recent_sep.db")) as db:
        # Historical activity exists on 2026-03-01, NOTHING in 2026-04-08..2026-04-10.
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id="hist_1", user_id="u_recent", provider="mi_fitness", source_type="cloud_session",
                    date="2026-03-01", steps=8000, distance_m=5600, active_kcal=300,
                )
            ],
        )

        async def ok_empty_sync(query, types, start, end):
            return True

        monkeypatch.setattr(server, "db", db)
        monkeypatch.setattr(server, "query_service", AnalyticsService(db, "u_recent"))
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "agent_mode", True)
        monkeypatch.setattr(server, "recent_sync_enabled", True)
        monkeypatch.setattr(server, "_recent_cloud_sync", ok_empty_sync)
        monkeypatch.setattr(server, "local_today_str", lambda: "2026-04-10")

        with reporting_time("Asia/Shanghai"):
            result = await server._handle_sync_recent({"days": 3, "data_types": ["daily_activity"]})

        assert result["status"] == "ok"
        assert result["source"] == "cloud_sync"
        data = result["data"]
        assert data["added_days"] == 0
        # Window has ZERO records -> MUST remain None (never backfilled with 2026-03-01!)
        assert data["data_through"] is None
        assert data["window_data_through"] is None
        # Historical latest is reported in its own separate field!
        assert data["local_data_through"] == "2026-03-01"
        assert data["window"] == {"start_date": "2026-04-08", "end_date": "2026-04-10"}
        assert data["cloud_verified"] is True
        assert datetime.fromisoformat(data["synced_at"]).utcoffset() is not None

        text = server._agent_text("sync_recent", result)
        assert "无记录" in text and "2026-03-01" in text and "cloud_verified=True" in text


# ------------------------------------------------------------------ 5. doctor --offline --diagnose truly read-only & zero credential access


def test_doctor_offline_diagnose_never_reads_credentials_or_mutates_v9_or_v10_db(tmp_path, monkeypatch, capsys):
    """Offline doctor --diagnose must not touch keyring/vault, must not migrate v9, and must not write a single byte."""
    # Case A: v9 database stays byte-identical (no migration, no WAL/SHM creation)
    v9_path = tmp_path / "v9.db"
    with closing(sqlite3.connect(v9_path)) as conn:
        conn.execute("PRAGMA user_version = 9")
        conn.commit()
    v9_before = v9_path.read_bytes()

    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    config_mod.save_config(config_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai", database_path=v9_path))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda **_: pytest.fail("offline diagnose must not touch credential store"))

    cli_module.main(["doctor", "--offline", "--diagnose", "sleep", "--days", "7", "--json"])
    out_v9 = json.loads(capsys.readouterr().out)
    assert out_v9["local"]["schema_version"] == 9
    assert out_v9["local"]["readable"] is False
    assert out_v9["local"]["db_mutated"] is False
    assert out_v9["cloud"]["checked"] is False
    assert out_v9["cloud"]["cache_used"] is False
    assert out_v9["cloud"]["auth_side_effects"] == "none"
    assert v9_path.read_bytes() == v9_before
    assert not (tmp_path / "v9.db-wal").exists()

    # Case B: current-schema database with single user works offline with ZERO credential access!
    v11_path = tmp_path / "v11.db"
    with closing(Database(v11_path)) as db:
        db.upsert(
            "daily_activity",
            [
                DailyActivity(
                    id="a1", user_id="private_uid_offline", provider="mi_fitness", source_type="cloud_session",
                    date="2026-12-20", steps=1000, distance_m=700, active_kcal=40,
                )
            ],
        )
    v11_before = v11_path.read_bytes()
    config_mod.save_config(config_mod.Config(mode="mi_fitness_cloud", region="cn", timezone="Asia/Shanghai", database_path=v11_path))

    cli_module.main(["doctor", "--offline", "--diagnose", "sleep", "--start-date", "2026-12-20", "--end-date", "2026-12-20", "--json"])
    raw_v11 = capsys.readouterr().out
    out_v11 = json.loads(raw_v11)
    assert out_v11["local"]["readable"] is True
    assert out_v11["local"]["db_mutated"] is False
    assert "private_uid_offline" not in raw_v11
    assert v11_path.read_bytes() == v11_before


def test_backup_restore_preserves_sync_failures_and_multi_account_isolation(tmp_path):
    """database backup/restore preserves pending sync_failures alongside multi-account rows without api_keys."""
    from mi_fitness_mcp.storage.maintenance import maintain

    src = tmp_path / "src.db"
    dst = tmp_path / "backup.db"
    with closing(Database(src)) as db:
        db.upsert_with_cursor(
            "daily_activity",
            [DailyActivity(id="a1", user_id="acct_a", provider="mi_fitness", source_type="cloud_session", date="2026-12-18", steps=5000, distance_m=3500, active_kcal=200)],
            "acct_a", "2026-12-18", completed=("2026-12-18", "2026-12-18"),
        )
        db.upsert_with_cursor(
            "daily_activity",
            [DailyActivity(id="b1", user_id="acct_b", provider="mi_fitness", source_type="cloud_session", date="2026-12-18", steps=3000, distance_m=2100, active_kcal=120)],
            "acct_b", "2026-12-18", completed=("2026-12-18", "2026-12-18"),
        )
        db.record_sync_failure("acct_a", "sleep", "2026-12-20", "2026-12-20", "missing_timestamp")

    copied = maintain(src, dst)
    assert copied["rows"]["sync_failures"] == 1
    with closing(Database(dst)) as restored:
        assert restored.count("daily_activity", "acct_a", "2026-12-01", "2026-12-31") == 1
        assert restored.count("daily_activity", "acct_b", "2026-12-01", "2026-12-31") == 1
        assert restored.failed_sync_days("acct_a", "sleep", "2026-12-19", "2026-12-21") == ["2026-12-20"]
        assert restored.failed_sync_days("acct_b", "sleep", "2026-12-19", "2026-12-21") == []


# ------------------------------------------------------------------ 6. Single-transaction atomicity, crash recovery & v10 -> v11 migration


@pytest.mark.asyncio
async def test_atomic_partial_write_and_failure_marker_rollback_together(tmp_path, monkeypatch):
    """If persisting sync_failures fails, valid partial rows in the same chunk MUST roll back too."""
    nap = _sleep_row(bedtime=_ts("2026-12-20T13:00:00+08:00"), wake_up_time=_ts("2026-12-20T13:40:00+08:00"))
    bad = _sleep_row(time_field=_ts("2026-12-20T07:00:00+08:00"), extra={"duration": 420})

    async def request(_method, _path, _payload):
        return {"data_list": [nap, bad], "has_more": False}

    db_path = tmp_path / "atomic_fail.db"
    with closing(Database(db_path)) as db:
        with db._write_connection() as conn:
            conn.execute(
                "CREATE TRIGGER fail_sync_failure BEFORE INSERT ON sync_failures "
                "BEGIN SELECT RAISE(ABORT, 'injected_sync_failure_abort'); END"
            )
            conn.commit()
        token_before = db.cache_token()
        adapter = _wired_adapter(monkeypatch, request)
        svc = SyncService(adapter, db, chunk_days=1)

        res = await svc.sync_data_type("sleep", "2026-12-20", "2026-12-20")
        assert res["status"] == "error"
        assert res["error_code"] == "IntegrityError"
        assert "injected_sync_failure_abort" in res["error"]
        assert res["added"] == 0
        # Zero orphaned valid nap without its failure marker!
        assert db.count("sleep", "u_adv", "2026-12-01", "2026-12-31") == 0
        assert db.failed_sync_days("u_adv", "sleep", "2026-12-19", "2026-12-21") == []
        assert db.cache_token() == token_before

        # Non-sleep _upsert path rolls back atomically too.
        with pytest.raises(sqlite3.IntegrityError, match="injected_sync_failure_abort"):
            db.upsert_with_failure(
                "daily_activity",
                [DailyActivity(id="a_partial", user_id="u_adv", provider="mi_fitness", source_type="cloud_session", date="2026-12-20", steps=1200, distance_m=800, active_kcal=50)],
                "u_adv", "2026-12-20", "2026-12-20", "invalid_field",
            )
        assert db.count("daily_activity", "u_adv", "2026-12-01", "2026-12-31") == 0
        assert db.cache_token() == token_before

        # Remove injected fault -> both valid nap AND sync_failures commit atomically.
        with db._write_connection() as conn:
            conn.execute("DROP TRIGGER fail_sync_failure")
            conn.commit()
        res2 = await svc.sync_data_type("sleep", "2026-12-20", "2026-12-20")
        assert res2["status"] == "incomplete"
        assert res2["added"] == 1
        assert db.count("sleep", "u_adv", "2026-12-01", "2026-12-31") == 1
        assert db.failed_sync_days("u_adv", "sleep", "2026-12-19", "2026-12-21") == ["2026-12-20"]


@pytest.mark.asyncio
async def test_atomic_gaps_only_repair_and_clear_failures_rollback_together(tmp_path, monkeypatch):
    """If clearing sync_failures fails during gaps_only repair, repaired rows MUST roll back too."""
    nap = _sleep_row(bedtime=_ts("2026-12-20T13:00:00+08:00"), wake_up_time=_ts("2026-12-20T13:40:00+08:00"))
    bad = _sleep_row(time_field=_ts("2026-12-20T07:00:00+08:00"), extra={"duration": 420})
    repaired_main = _sleep_row(bedtime=_ts("2026-12-19T23:20:00+08:00"), wake_up_time=_ts("2026-12-20T07:10:00+08:00"))
    phase = {"repaired": False}

    async def request(_method, _path, _payload):
        return {"data_list": [nap, repaired_main] if phase["repaired"] else [nap, bad], "has_more": False}

    db_path = tmp_path / "atomic_clear.db"
    with closing(Database(db_path)) as db:
        adapter = _wired_adapter(monkeypatch, request)
        svc = SyncService(adapter, db, chunk_days=1)
        assert (await svc.sync_data_type("sleep", "2026-12-20", "2026-12-20"))["status"] == "incomplete"
        assert db.count("sleep", "u_adv", "2026-12-01", "2026-12-31") == 1
        assert db.failed_sync_days("u_adv", "sleep", "2026-12-19", "2026-12-21") == ["2026-12-20"]

        phase["repaired"] = True
        with db._write_connection() as conn:
            conn.execute(
                "CREATE TRIGGER fail_clear_failure BEFORE DELETE ON sync_failures "
                "BEGIN SELECT RAISE(ABORT, 'injected_clear_failure_abort'); END"
            )
            conn.commit()
        res_fail = (await svc.sync_many(["sleep"], "2026-12-20", "2026-12-20", gaps_only=True))["results"][0]
        assert res_fail["status"] == "error"
        assert res_fail["error_code"] == "IntegrityError"
        assert "injected_clear_failure_abort" in res_fail["error"]
        assert db.count("sleep", "u_adv", "2026-12-01", "2026-12-31") == 1
        assert db.failed_sync_days("u_adv", "sleep", "2026-12-19", "2026-12-21") == ["2026-12-20"]

        with db._write_connection() as conn:
            conn.execute("DROP TRIGGER fail_clear_failure")
            conn.commit()
        res_ok = (await svc.sync_many(["sleep"], "2026-12-20", "2026-12-20", gaps_only=True))["results"][0]
        assert res_ok["status"] == "ok"
        assert db.count("sleep", "u_adv", "2026-12-01", "2026-12-31") == 2
        assert db.failed_sync_days("u_adv", "sleep", "2026-12-19", "2026-12-21") == []


def test_process_crash_mid_transaction_recovers_cleanly_without_partial_state(tmp_path):
    """Hard process termination (os._exit) mid-write transaction rolls back WAL cleanly on reopen."""
    import subprocess
    import sys

    db_path = tmp_path / "crash_recovery.db"
    with closing(Database(db_path)) as db:
        db.upsert_with_cursor(
            "daily_activity",
            [DailyActivity(id="base_1", user_id="u_crash", provider="mi_fitness", source_type="cloud_session", date="2026-12-19", steps=6400, distance_m=4500, active_kcal=250)],
            "u_crash", "2026-12-19", completed=("2026-12-19", "2026-12-19"),
        )

    crash_script = """
import os, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from mi_fitness_mcp.models import SleepSession
from mi_fitness_mcp.storage import Database
from mi_fitness_mcp.storage.sleep import write_sleep_sessions

CST = timezone(timedelta(hours=8))
db = Database(Path(sys.argv[1]))
with db._write_connection() as conn:
    write_sleep_sessions(conn, [
        SleepSession(
            id="uncommitted_nap", sleep_id="uncommitted_nap", user_id="u_crash",
            provider="mi_fitness", source_type="cloud_session",
            start_at=datetime(2026, 12, 20, 13, 0, tzinfo=CST),
            end_at=datetime(2026, 12, 20, 13, 45, tzinfo=CST),
            duration_minutes=45, time_asleep_minutes=45, time_awake_minutes=0, is_nap=True,
        )
    ])
    db._write_sync_failure(conn, "u_crash", "sleep", "2026-12-20", "2026-12-20", "missing_timestamp")
    # Simulate sudden SIGKILL / power loss before commit!
    os._exit(137)
"""
    proc = subprocess.run([sys.executable, "-c", crash_script, str(db_path)], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 137

    # Parent reopens cleanly: WAL recovers, integrity_check passes, zero partial uncommitted state.
    with closing(Database(db_path)) as db:
        with db._get_connection() as conn:
            assert tuple(conn.execute("PRAGMA integrity_check").fetchone()) == ("ok",)
        assert db.count("daily_activity", "u_crash", "2026-12-01", "2026-12-31") == 1
        assert db.count("sleep", "u_crash", "2026-12-01", "2026-12-31") == 0
        assert db.failed_sync_days("u_crash", "sleep", "2026-12-19", "2026-12-21") == []

        # Subsequent atomic writes succeed normally after crash recovery.
        from mi_fitness_mcp.models import SleepSession

        stats = db.upsert_with_failure(
            "sleep",
            [
                SleepSession(
                    id="committed_nap", sleep_id="committed_nap", user_id="u_crash",
                    provider="mi_fitness", source_type="cloud_session",
                    start_at=datetime(2026, 12, 20, 13, 0, tzinfo=CST),
                    end_at=datetime(2026, 12, 20, 13, 45, tzinfo=CST),
                    duration_minutes=45, time_asleep_minutes=45, time_awake_minutes=0, is_nap=True,
                )
            ],
            "u_crash", "2026-12-20", "2026-12-20", "missing_timestamp",
        )
        assert stats["added"] == 1
        assert db.count("sleep", "u_crash", "2026-12-01", "2026-12-31") == 1
        assert db.failed_sync_days("u_crash", "sleep", "2026-12-19", "2026-12-21") == ["2026-12-20"]


def test_v10_to_v11_upgrade_preserves_multi_account_data_and_creates_sync_failures(tmp_path):
    """Upgrading a v10 database (without sync_failures) to v11 preserves all accounts, cursors, and keys."""
    from mi_fitness_mcp.security import api_key_id
    from mi_fitness_mcp.storage import SCHEMA_VERSION
    from mi_fitness_mcp.storage.maintenance import maintain

    db_path = tmp_path / "upgrade_v10.db"
    with closing(Database(db_path)) as db:
        db.upsert_with_cursor(
            "daily_activity",
            [DailyActivity(id="a1", user_id="acct_a", provider="mi_fitness", source_type="cloud_session", date="2026-12-18", steps=8100, distance_m=5700, active_kcal=310)],
            "acct_a", "2026-12-18", completed=("2026-12-18", "2026-12-18"),
        )
        db.upsert_with_cursor(
            "daily_activity",
            [DailyActivity(id="b1", user_id="acct_b", provider="mi_fitness", source_type="cloud_session", date="2026-12-18", steps=3300, distance_m=2200, active_kcal=130)],
            "acct_b", "2026-12-18", completed=("2026-12-18", "2026-12-18"),
        )
    # Simulate an existing v1.0.3 (schema v10) database: no sync_failures table, user_version=10, migrated sha256 api_key.
    raw_key = "mif_sk_v10upgradeverifykey1234567890"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DROP TABLE sync_failures")
        conn.execute(
            "INSERT INTO api_keys (key, label, user_id, pass_token, region, created_at, revoked) VALUES (?, ?, ?, '', 'cn', '2026-12-01', 0)",
            (api_key_id(raw_key), "acct-a", "acct_a"),
        )
        conn.execute("PRAGMA user_version = 10")

    # Offline maintenance check works on v10 BEFORE upgrade.
    check_v10 = maintain(db_path)
    assert check_v10["integrity"] == "ok" and check_v10["rows"]["sync_failures"] == 0

    # Open with v11 Database -> upgrades cleanly to SCHEMA_VERSION=11, even with an active WAL reader open!
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM daily_activity").fetchone()[0] == 2
        with closing(Database(db_path)) as db:
            with db._get_connection() as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 12
                assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_failures'").fetchone()
            assert db.count("daily_activity", "acct_a", "2026-12-01", "2026-12-31") == 1
            assert db.count("daily_activity", "acct_b", "2026-12-01", "2026-12-31") == 1
            assert db.api_key_row(raw_key)["user_id"] == "acct_a"
            db.record_sync_failure("acct_a", "sleep", "2026-12-20", "2026-12-20", "missing_timestamp")
            assert db.failed_sync_days("acct_a", "sleep", "2026-12-19", "2026-12-21") == ["2026-12-20"]
            assert db.failed_sync_days("acct_b", "sleep", "2026-12-19", "2026-12-21") == []
        reader.rollback()

    # Backup after upgrade verifies sync_failures count as well.
    backup_v11 = tmp_path / "backup_v11.db"
    res = maintain(db_path, backup_v11)
    assert res["rows"]["sync_failures"] == 1


