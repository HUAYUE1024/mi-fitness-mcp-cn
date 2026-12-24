"""Formal TDD regression tests for all remaining v1.0.8 stability review findings.

Every test uses isolated temp SQLite DBs, synthetic data, and mocked credentials/transports.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from mi_fitness_mcp import api, server
from mi_fitness_mcp.adapters import mi_fitness_cloud as cloud
from mi_fitness_mcp.api import _auth, _context
from mi_fitness_mcp.reporting import local_today_str
from mi_fitness_mcp.security import FileLockBusyError, file_lock
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.query_service import workout_evidence
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days
from mi_fitness_mcp.storage import Database

UID = "v108-synthetic"
DAY = "2026-12-21"
REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("MI_FITNESS_") or name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    async def deny_cloud(*args, **kwargs):
        raise AssertionError("Real upstream login forbidden in this test suite")

    monkeypatch.setattr(cloud.MiFitnessCloudAdapter, "_login_with_token", deny_cloud)


def _sleep_row(
    sid: str = "a",
    start_at: str = "2026-12-20T23:00:00+08:00",
    end_at: str = "2026-12-21T07:00:00+08:00",
    net: int = 420,
    awake: int = 60,
    duration: int | None = None,
    stages: list[dict] | None = None,
    is_nap: object = False,
    score: int | None = 80,
) -> dict:
    return {
        "sleep_id": sid,
        "start_at": start_at,
        "end_at": end_at,
        "duration_minutes": duration if duration is not None else net + awake,
        "time_asleep_minutes": net,
        "time_awake_minutes": awake,
        "stages": json.dumps(stages or []),
        "is_nap": is_nap,
        "sleep_score": score,
    }


def _insert_raw_sleep(db: Database, row_id: str, end_at: object, *, start_at: str = "2026-12-20T23:00:00+00:00") -> None:
    with db._write_connection() as conn:
        conn.execute(
            """INSERT INTO sleep_sessions (
                user_id,id,provider,source_type,timezone,collected_at,sleep_id,start_at,end_at,
                duration_minutes,time_asleep_minutes,time_awake_minutes,sleep_score,is_nap,stages
            ) VALUES (?,?,'mi_fitness','cloud_session','UTC',?,?,?,?,480,420,60,80,0,'[]')""",
            (UID, row_id, "2026-12-21T08:00:00+00:00", row_id, start_at, end_at),
        )
        conn.commit()


# ---------------------------------------------------------------- Item 1: mixed-tz dedup cliff


def test_mixed_tz_60m_vs_61m_shift_has_no_silent_cliff():
    """60m and 61m shifts between different-ID naive and aware 480m records must not jump
    from uncertain merged (<=540m) to silent unwarned double-count (960m)."""
    aware = _sleep_row("aware", "2026-12-20T23:00:00+08:00", "2026-12-21T07:00:00+08:00", net=480, awake=0)
    naive_60 = _sleep_row("naive60", "2026-12-21T00:00:00", "2026-12-21T08:00:00", net=480, awake=0)
    naive_61 = _sleep_row("naive61", "2026-12-21T00:01:00", "2026-12-21T08:01:00", net=480, awake=0)

    d60 = aggregate_sleep_days([aware, naive_60])
    d61 = aggregate_sleep_days([aware, naive_61])
    assert sum(d["total_sleep_minutes"] or 0 for d in d60) == 540
    assert any(d["overlap_uncertain"] for d in d60)
    # 61m shift is NOT force-merged blindly (avoids deleting independent sleeps),
    # yet MUST flag overlap_uncertain + suspected duplicate instead of silent 960m.
    assert sum(d["total_sleep_minutes"] or 0 for d in d61) == 960
    assert any(d["overlap_uncertain"] and d["mixed_timezone_detected"] for d in d61)
    assert any(
        s.get("suspected_mixed_tz_duplicate") for d in d61 for s in d["sessions"]
    )


def test_mixed_tz_naive_utc_wall_truncated_and_same_id_near_dup():
    aware = _sleep_row("a", "2026-12-20T23:00:00+08:00", "2026-12-21T07:00:00+08:00", net=480, awake=0)
    # Naive-UTC export of exact same instant (15:00Z -> 23:00Z) merges cleanly.
    naive_utc = _sleep_row("u", "2026-12-20T15:00:00", "2026-12-20T23:00:00", net=480, awake=0)
    r_utc = aggregate_sleep_days([aware, naive_utc])
    assert sum(d["total_sleep_minutes"] or 0 for d in r_utc) == 480

    # Naive-wall export shifted by 0m merges cleanly.
    naive_wall = _sleep_row("w", "2026-12-20T23:00:00", "2026-12-21T07:00:00", net=480, awake=0)
    r_wall = aggregate_sleep_days([aware, naive_wall])
    assert sum(d["total_sleep_minutes"] or 0 for d in r_wall) == 480

    # Truncated naive-wall record (shares bedtime 23:00, ends 04:00 = 5h/8h >= 50%) merges conservatively.
    truncated = _sleep_row("t", "2026-12-20T23:00:00", "2026-12-21T04:00:00", net=300, awake=0)
    r_trunc = aggregate_sleep_days([aware, truncated])
    assert sum(d["total_sleep_minutes"] or 0 for d in r_trunc) == 480
    assert any(d["overlap_uncertain"] for d in r_trunc)

    # Same-ID near-duplicate (shifted 2h) reconciles safely.
    same_id = _sleep_row("a", "2026-12-21T01:00:00", "2026-12-21T09:00:00", net=480, awake=0)
    r_same = aggregate_sleep_days([aware, same_id])
    assert sum(d["total_sleep_minutes"] or 0 for d in r_same) == 600
    assert any(d["overlap_uncertain"] for d in r_same)

    # Truly non-overlapping naive afternoon nap stays independent with NO false uncertainty.
    nap = _sleep_row("nap1", "2026-12-21T13:00:00", "2026-12-21T13:45:00", net=45, awake=0, is_nap=True)
    r_nap = aggregate_sleep_days([aware, nap])
    assert sum(d["total_sleep_minutes"] or 0 for d in r_nap) == 525
    assert not any(d["overlap_uncertain"] for d in r_nap)


# ---------------------------------------------------------------- Item 2: stage rounding permutations & conservation


def test_stage_rounding_conservation_permutations_and_dst():
    stages_awake_end = [{"stage": "light", "minutes": 299}, {"stage": "deep", "minutes": 119}, {"stage": "awake", "minutes": 60}]
    stages_deep_end = [{"stage": "awake", "minutes": 60}, {"stage": "light", "minutes": 299}, {"stage": "deep", "minutes": 119}]
    for stages in (stages_awake_end, stages_deep_end):
        pair = [
            _sleep_row("a", stages=stages),
            _sleep_row("b", stages=stages),
        ]
        results = [aggregate_sleep_days(list(perm), include_stages=True)[0] for perm in itertools.permutations(pair)]
        for d in results:
            assert d["total_sleep_minutes"] + d["total_awake_minutes"] == d["total_duration_minutes"] == 480
            assert d["total_sleep_minutes"] == 420 and d["total_awake_minutes"] == 60
            assert d["stage_minutes"] == {"light": 299, "deep": 119, "awake": 60}

    # Conflicting stage overlap marks uncertain and preserves conservation without inventing stages.
    c1 = _sleep_row("c1", stages=[{"stage": "deep", "minutes": 240}, {"stage": "light", "minutes": 180}, {"stage": "awake", "minutes": 60}])
    c2 = _sleep_row("c2", net=240, awake=240, stages=[{"stage": "awake", "minutes": 240}, {"stage": "light", "minutes": 180}, {"stage": "deep", "minutes": 60}])
    dc = aggregate_sleep_days([c1, c2], include_stages=True)[0]
    assert dc["overlap_uncertain"] is True and dc["stage_conflict_minutes"] > 0
    assert dc["total_sleep_minutes"] + dc["total_awake_minutes"] == dc["total_duration_minutes"]

    # DST fall-back does not stretch naive record stages or invent awake minutes.
    dst_a = _sleep_row("da", "2026-11-01T00:00:00-04:00", "2026-11-01T08:00:00-05:00", net=540, awake=0)
    dst_b = _sleep_row("db", "2026-11-01T00:00:00", "2026-11-01T08:00:00", net=480, awake=0, stages=[{"stage": "deep", "minutes": 480}])
    dd = aggregate_sleep_days([dst_a, dst_b], include_stages=True)[0]
    assert dd["total_sleep_minutes"] + dd["total_awake_minutes"] == dd["total_duration_minutes"] == 540
    assert dd["total_awake_minutes"] == 0 and dd["overlap_uncertain"] is True


# ---------------------------------------------------------------- Item 3: segmented main score & conflict


def test_segmented_main_sleep_score_is_permutation_invariant():
    seg1 = _sleep_row("seg1", "2026-12-20T22:00:00+08:00", "2026-12-21T02:00:00+08:00", net=240, awake=0, score=99)
    seg2 = _sleep_row("seg2", "2026-12-21T03:00:00+08:00", "2026-12-21T07:00:00+08:00", net=240, awake=0, score=30)
    d1 = aggregate_sleep_days([seg1, seg2])[0]
    d2 = aggregate_sleep_days([seg2, seg1])[0]
    assert d1["main_sleep_score"] == d2["main_sleep_score"]
    assert d1["main_sleep_mean_minutes"] == d2["main_sleep_mean_minutes"] == 240
    assert d1["main_sleep_total_minutes"] == d2["main_sleep_total_minutes"] == 480
    assert d1["main_sleep_count"] == d2["main_sleep_count"] == 2


def test_main_nap_overlap_conflict_explicit_flag_and_consistent_note():
    main = _sleep_row("m", net=420, awake=60, stages=[])
    nap = _sleep_row(
        "n",
        net=420,
        awake=60,
        stages=[{"stage": "light", "minutes": 300}, {"stage": "deep", "minutes": 120}, {"stage": "awake", "minutes": 60}],
        is_nap=True,
    )
    d = aggregate_sleep_days([main, nap])[0]
    assert d["overlap_uncertain"] is True
    assert d["main_sleep_conflict"] is True
    assert d["overlap_note"] and "冲突" in d["overlap_note"]


# ---------------------------------------------------------------- Item 4: doctor invalid calendar dates & real ID dedup


def test_doctor_catches_2026_02_30_bad_types_and_never_double_counts(tmp_path):
    with closing(Database(tmp_path / "diag.db")) as db:
        # 1) Calendar-invalid date that SQLite julianday() silently normalizes to 2026-03-02!
        _insert_raw_sleep(db, "cal_bad", "2026-02-30T07:00:00+00:00")
        # 2) In-range bad time string (must NOT be double-counted between summary & global scan!).
        _insert_raw_sleep(db, "in_range_bad_time", f"{DAY}T99:00:00+00:00")
        # 3) Out-of-range invalid string, integer, and BLOB.
        _insert_raw_sleep(db, "out_bad_str", "not-a-timestamp")
        _insert_raw_sleep(db, "bad_int", 12345)
        _insert_raw_sleep(db, "bad_blob", b"\x00\x01")
        # 4) Valid control row in range.
        _insert_raw_sleep(db, "good", f"{DAY}T07:00:00+00:00")

        diag = asyncio.run(diagnose_data_type(data_type="sleep", db=db, user_id=UID, start_date=DAY, end_date=DAY))
        json.dumps(diag)
        assert diag["local"]["invalid_session_count"] == 5, diag["local"]
        assert diag["local"]["invalid_reason_counts"]["invalid_datetime"] == 5, diag["local"]
        assert diag["local"]["sleep_stat_status"] == "invalid_records"


# ---------------------------------------------------------------- Item 5: v11 missing required tables


@pytest.mark.parametrize("missing_table", ["sleep_sessions", "daily_activity", "sync_failures", "sync_cursor"])
def test_v11_missing_required_table_refuses_silent_upgrade(tmp_path, missing_table):
    p = tmp_path / f"v11_missing_{missing_table}.db"
    with closing(Database(p)):
        pass
    with closing(sqlite3.connect(p)) as conn, conn:
        conn.execute(f"DROP TABLE {missing_table}")
        conn.execute("PRAGMA user_version = 11")
    with pytest.raises(sqlite3.DatabaseError, match=missing_table):
        Database(p)
    with closing(sqlite3.connect(p)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 11


def test_v10_missing_agent_sync_limits_refuses_silent_upgrade(tmp_path):
    p = tmp_path / "v10_missing_limits.db"
    with closing(Database(p)):
        pass
    with closing(sqlite3.connect(p)) as conn, conn:
        conn.execute("DROP TABLE sync_failures")
        conn.execute("DROP TABLE agent_sync_limits")
        conn.execute("PRAGMA user_version = 10")
    with pytest.raises(sqlite3.DatabaseError, match="agent_sync_limits"):
        Database(p)
    with closing(sqlite3.connect(p)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10


# ---------------------------------------------------------------- Item 6: workout upload grace / future / today


def test_workout_grace_today_and_future_evidence_semantics(tmp_path):
    today = date.fromisoformat(local_today_str())
    yest = (today - timedelta(days=1)).isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()

    # Yesterday empty + today in upload grace: NOT confirmed empty & fresh.
    ev_grace = workout_evidence(yest, today.isoformat(), "min", set(), set(), set(), total=0, measured=0, grace_synced=True)
    assert ev_grace["source"] == "upload_grace"
    assert ev_grace["quality"] == "in_progress"
    assert ev_grace["completeness"] == "in_progress"
    assert ev_grace["freshness"] == "unknown"
    assert ev_grace["stale"] is False

    # Pure future query stays future (not stale, not empty).
    ev_future = workout_evidence(tomorrow, tomorrow, "min", set(), set(), set(), total=0, measured=0)
    assert ev_future["quality"] == "future"
    assert ev_future["completeness"] == "future"
    assert ev_future["freshness"] == "future"
    assert ev_future["stale"] is False

    # Dashboard / report / MCP query_metric_series agree when only grace window synced empty.
    with closing(Database(tmp_path / "wk.db")) as db:
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO sync_days(user_id, data_type, day, closed) VALUES (?, 'workouts', ?, 0)",
                (UID, today.isoformat()),
            )
            conn.commit()
        svc = AnalyticsService(db, UID)
        rep = svc.get_period_report(yest, today.isoformat(), metrics=["workouts"], compare=False)
        _, series_ev = svc.get_metric_series_with_evidence("workout_minutes", yest, today.isoformat(), granularity="day")
        assert rep["evidence"]["workout_minutes"]["source"] == "upload_grace"
        assert series_ev["source"] == "upload_grace"
        assert rep["evidence"]["workout_minutes"]["quality"] == series_ev["quality"] == "in_progress"
        assert rep["evidence"]["workout_minutes"]["completeness"] == series_ev["completeness"] == "in_progress"
        assert rep["evidence"]["workout_minutes"]["freshness"] == series_ev["freshness"] == "unknown"


# ---------------------------------------------------------------- Item 7: Retry-After truncation surfaced in MCP/API


def test_mcp_sync_recent_surfaces_retry_after_truncation_without_overflow(monkeypatch, tmp_path):
    with closing(Database(tmp_path / "rt.db")) as db:
        monkeypatch.setattr(cloud, "time", SimpleNamespace(time=cloud.time.time, monotonic=lambda: 1000.0))
        monkeypatch.setattr(cloud, "_LONG_COOLDOWNS", cloud.TTLCache("rt"))
        adapter = cloud.MiFitnessCloudAdapter(user_id=UID, pass_token="fake", region="cn")
        adapter._record_cooldown(1e308)
        assert adapter.retry_after_truncated is True

        monkeypatch.setattr(server, "agent_mode", True)
        monkeypatch.setattr(server, "recent_sync_enabled", True)
        monkeypatch.setattr(server, "demo_mode", False)
        monkeypatch.setattr(server, "_need_query", lambda: AnalyticsService(db, UID))
        monkeypatch.setattr(server, "adapter", adapter)

        async def fake_run_sync(_args):
            return {"status": "error", "error": "rate limited"}

        from mi_fitness_mcp import auth as auth_mod
        from mi_fitness_mcp.config import Config

        cfg = Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "rt.db")
        monkeypatch.setattr(server, "config", cfg)
        monkeypatch.setattr(auth_mod, "load_default_account", lambda: (cfg, UID, "fake"))
        monkeypatch.setattr(server, "_run_sync_data", fake_run_sync)

        res = asyncio.run(server._handle_sync_recent({"days": 1, "data_types": ["daily_activity"]}))
        assert res["status"] == "error"
        assert res["retry_after_seconds"] == 30 * 86400
        assert res.get("retry_after_truncated") is True
        assert "30 天" in res["error"] or "2592000" in res["error"]
        # Across restart (fresh DB handle), cooldown remains 30 days.
    with closing(Database(tmp_path / "rt.db")) as db2:
        wait = db2.recent_sync_wait(UID)
        assert 30 * 86400 - 5 <= wait <= 30 * 86400


# ---------------------------------------------------------------- Item 8: dangling symlink in static dir


def test_dangling_symlink_does_not_freeze_static_asset_version(tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    asset = static / "app.js"
    asset.write_text("console.log('v1');", encoding="utf-8")
    link = static / "broken.js"
    try:
        link.symlink_to(tmp_path / "does_not_exist.js")
    except OSError:
        pytest.skip("OS does not permit creating symlinks in this test environment")

    monkeypatch.setattr(api, "WEB_ASSETS_DIR", tmp_path)
    monkeypatch.setattr(api, "_STATIC_VERSION_CACHE", None)
    v1 = api._static_version_and_sig()
    asset.write_text("console.log('v2-changed-content');", encoding="utf-8")
    v2 = api._static_version_and_sig()
    assert v1 != v2


# ---------------------------------------------------------------- Item 9: bounded POSIX/Win lock + ADMIN_KEY-only guidance


def test_file_lock_timeout_raises_busy_error(tmp_path):
    lock_file = tmp_path / "busy.lock"
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with file_lock(lock_file, wait=True, timeout=2.0):
            entered.set()
            release.wait(2.0)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert entered.wait(2.0)
        t0 = time.monotonic()
        with pytest.raises(FileLockBusyError), file_lock(lock_file, wait=True, timeout=0.15):
            pass
        assert time.monotonic() - t0 < 1.5
    finally:
        release.set()
        t.join(2.0)


def test_access_js_guides_admin_key_only_deployment():
    js = (REPO_ROOT / "src/mi_fitness_mcp/web_assets/static/js/views/access.js").read_text(encoding="utf-8")
    assert "adminOnlyHeadless" in js or ("env_admin_key" in js and "env_api_key" in js)
    assert "仅设置 MI_FITNESS_ADMIN_KEY" in js


def test_revoke_key_busy_lock_returns_503(tmp_path, monkeypatch):
    with closing(Database(tmp_path / "auth.db")) as db:
        def busy_lock(*a, **kw):
            raise FileLockBusyError("busy")

        monkeypatch.setattr(_context, "file_lock", busy_lock)
        state = SimpleNamespace(db=db, demo=False, context_lock=threading.Lock(), contexts={})
        req = SimpleNamespace(app=SimpleNamespace(state=state), headers={}, cookies={}, state=SimpleNamespace())
        with pytest.raises(HTTPException) as exc:
            asyncio.run(_auth.revoke_key("mif_sk_1234567890", req))
        assert exc.value.status_code == 503
