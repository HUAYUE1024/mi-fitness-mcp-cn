"""Adversarial release-candidate regression tests for v1.0.5."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp import auth as auth_mod
from mi_fitness_mcp import config as config_mod
from mi_fitness_mcp import security as security_mod
from mi_fitness_mcp import server as server_mod
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.api import _context as api_context
from mi_fitness_mcp.models import DailyActivity, SleepSession
from mi_fitness_mcp.reporting import reporting_time
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.sleep_metrics import aggregate_sleep_days
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database, DatabaseNotReadyError
from mi_fitness_mcp.storage import maintenance as maintenance_mod
from mi_fitness_mcp.storage import migrations as migrations_mod
from mi_fitness_mcp.storage import queries as queries_mod
from mi_fitness_mcp.storage.sleep import select_main_sleep

UID = "u_rc105"


def _srow(
    sid: str,
    start_at: str,
    end_at: str,
    asleep: int,
    *,
    awake: int = 0,
    duration: int | None = None,
    is_nap: bool = False,
    score: int | None = None,
    stages: list[dict] | None = None,
) -> dict:
    return {
        "sleep_id": sid,
        "start_at": start_at,
        "end_at": end_at,
        "time_asleep_minutes": asleep,
        "time_awake_minutes": awake,
        "duration_minutes": asleep + awake if duration is None else duration,
        "is_nap": is_nap,
        "sleep_score": score,
        "stages": stages or [],
    }


def _memory_secrets(monkeypatch) -> dict[str, str]:
    store: dict[str, str] = {}

    def _put(items: dict[str, str]) -> bool:
        store.update(items)
        return True

    def _get(account: str, *, strict: bool = False):
        return store.get(account)

    def _get_many(accounts, *, strict: bool = False):
        return {a: store.get(a) for a in accounts}

    def _del(accounts) -> None:
        for a in accounts:
            store.pop(a, None)

    for mod in (security_mod, auth_mod):
        monkeypatch.setattr(mod, "store_secrets", _put)
        monkeypatch.setattr(mod, "load_secret", _get)
        monkeypatch.setattr(mod, "load_secrets", _get_many)
        monkeypatch.setattr(mod, "delete_secrets", _del)
    monkeypatch.setattr(api_context, "store_api_key_secret", lambda k, v: _put({f"apikey:{k}": v}))
    monkeypatch.setattr(api_context, "load_api_key_secret", lambda k: store.get(f"apikey:{k}"))
    monkeypatch.setattr(api_context, "delete_api_key_secret", lambda k: store.pop(f"apikey:{k}", None))
    return store


def _login_body(uid: str, token: str) -> str:
    return "&&&START&&&" + json.dumps(
        {
            "userId": uid,
            "passToken": token,
            "ssecurity": "AQIDBAUGBwgJCgsMDQ4PEA==",
            "location": "https://sts.api.io.mi.com/sts?ticket=ok",
        }
    )


def _mock_login_client(tokens: list[str]) -> httpx.AsyncClient:
    idx = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if "serviceLogin" in str(req.url):
            tok = tokens[min(idx["n"], len(tokens) - 1)]
            idx["n"] += 1
            return httpx.Response(200, text=_login_body(UID, tok))
        if "sts" in str(req.url):
            return httpx.Response(200, text="ok", headers={"Set-Cookie": "serviceToken=st; Path=/"})
        return httpx.Response(200, json={"code": 0, "result": {"data_list": []}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------ 1. Mixed-TZ sleep dedup


def test_exact_utc_match_beats_wall_clock_overlap_for_same_id():
    # 9h +08:00 and 8h +02:00 have |offset| < duration; exact UTC equality must win over wall shift.
    cases = [
        (
            _srow("same_9h", "2026-12-19T14:00:00", "2026-12-19T23:00:00", 540),
            _srow("same_9h", "2026-12-19T22:00:00+08:00", "2026-12-20T07:00:00+08:00", 540),
            540,
        ),
        (
            _srow("same_2h", "2026-12-19T21:00:00", "2026-12-20T05:00:00", 480),
            _srow("same_2h", "2026-12-19T23:00:00+02:00", "2026-12-20T07:00:00+02:00", 480),
            480,
        ),
    ]
    for naive, aware, expected in cases:
        days = aggregate_sleep_days([naive, aware])
        assert sum(d["total_sleep_minutes"] for d in days if d["has_sleep"]) == expected
        assert [s["sleep_id"] for s in select_main_sleep([naive, aware])] == [aware["sleep_id"]]


def test_mixed_tz_short_nap_does_not_swallow_independent_night_sleep():
    night = _srow("night_cst", "2026-12-19T23:00:00", "2026-12-20T07:00:00", 480)
    nap_est = _srow("nap_est", "2026-12-20T05:00:00-05:00", "2026-12-20T06:30:00-05:00", 90, is_nap=True)
    days = aggregate_sleep_days([night, nap_est])
    d = days[0]
    assert d["total_sleep_minutes"] == 570
    assert d["nap_count"] == 1
    assert d["overlap_excluded"] == 0


def test_mixed_tz_alignment_is_order_independent_and_preserves_naive_siblings():
    # Naive sibling propagation prevents tearing apart overlapping naive rows.
    n1 = _srow("n1", "2026-12-20T01:00:00", "2026-12-20T07:00:00", 360)
    n2 = _srow("n2", "2026-12-20T00:00:00", "2026-12-20T06:00:00", 360)
    a_nap = _srow("aA", "2026-12-20T00:00:00+08:00", "2026-12-20T00:30:00+08:00", 30, is_nap=True)
    res_1 = aggregate_sleep_days([n1, n2, a_nap])
    res_2 = aggregate_sleep_days([a_nap, n2, n1])
    assert res_1 == res_2
    assert res_1[0]["total_sleep_minutes"] == 450

    # Multi-offset aware records must yield identical output regardless of input order.
    ae = _srow(
        "ae", "2026-12-19T23:00:00+08:00", "2026-12-20T01:00:00+08:00", 120,
        is_nap=True, stages=[{"stage": "deep", "minutes": 60}, {"stage": "light", "minutes": 60}],
    )
    aw = _srow("aw", "2026-12-20T05:00:00-05:00", "2026-12-20T07:00:00-05:00", 120, is_nap=True)
    nn = _srow("nn", "2026-12-19T23:00:00", "2026-12-20T07:00:00", 480)
    assert aggregate_sleep_days([ae, aw, nn]) == aggregate_sleep_days([aw, ae, nn])


def test_mixed_tz_dst_spring_forward_no_phantom_tail():
    a_dst = _srow("a_dst", "2026-03-08T01:00:00-05:00", "2026-03-08T09:00:00-04:00", 420)
    n_dst = _srow("n_dst", "2026-03-08T01:00:00", "2026-03-08T09:00:00", 420)
    days = aggregate_sleep_days([a_dst, n_dst])
    assert len(days) == 1
    assert days[0]["total_sleep_minutes"] == 420
    assert days[0]["total_duration_minutes"] == 420
    assert days[0]["overlap_uncertain"] is True


def test_recycled_sleep_id_and_cross_day_excluded_uncertainty_and_bad_end_at():
    # Recycled ID "0" 24h apart must NOT collapse into one mixed-tz cluster.
    old_n = _srow("0", "2026-12-19T23:00:00", "2026-12-20T07:00:00", 480)
    new_a = _srow("0", "2026-12-20T23:00:00+08:00", "2026-12-21T07:00:00+08:00", 480)
    days = aggregate_sleep_days([old_n, new_a])
    assert len(days) == 2
    assert all(not d["mixed_timezone_detected"] for d in days)

    # Cross-day excluded naive row retains uncertainty + note on its wake date.
    n_prev = _srow("x_id", "2026-12-19T15:00:00", "2026-12-19T23:00:00", 480)
    a_next = _srow("x_id", "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00", 480)
    cross_days = {d["date"]: d for d in aggregate_sleep_days([n_prev, a_next])}
    assert cross_days["2026-12-19"]["mixed_timezone_detected"] is True
    assert cross_days["2026-12-19"]["overlap_uncertain"] is True
    assert cross_days["2026-12-19"]["overlap_note"] is not None
    assert cross_days["2026-12-20"]["dedup_method"] == "mixed_timezone_conservative"

    # Invalid end_at must not generate a fake "not-a-date" bucket.
    bad = _srow("bad", "2026-12-19T23:00:00+08:00", "not-a-date", 480)
    assert aggregate_sleep_days([bad]) == []

    # select_main_sleep shares duration & score validation with _validate_sleep_row.
    too_long_dur = _srow("long_dur", "2026-12-19T23:00:00+08:00", "2026-12-20T07:00:00+08:00", 480, duration=2000)
    assert select_main_sleep([too_long_dur]) == []


def test_sleep_padded_bounds_not_capped_at_today(tmp_path):
    with closing(Database(tmp_path / "pad.db")) as db:
        svc = AnalyticsService(db, UID)
        with reporting_time("UTC"):
            # Even when end_date is today, pad_end reaches +2d so +14:00 duplicates are visible.
            pad_start, pad_end = svc._sleep_padded_bounds("2026-12-20", "2026-12-20")
            assert pad_start == "2026-12-18"
            assert pad_end == "2026-12-22"


# ------------------------------------------------------------------ 2. SQLite v11 -> v12 migration & maintenance


def _build_realistic_v11_db(db_path: Path) -> None:
    with closing(Database(db_path)) as db:
        db.upsert(
            "daily_activity",
            [DailyActivity(id="a1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-19", steps=6500, distance_m=4200, active_kcal=210)],
        )
        db.upsert(
            "sleep",
            [SleepSession(id="s1", user_id=UID, provider="mi_fitness", source_type="cloud_session", sleep_id="s1", start_at=datetime(2026, 12, 18, 23, 0, tzinfo=UTC), end_at=datetime(2026, 12, 19, 7, 0, tzinfo=UTC), duration_minutes=480, time_asleep_minutes=450, time_awake_minutes=30, is_nap=False)],
        )
        with db._write_connection() as conn:
            conn.execute(
                "INSERT INTO sync_cursor (user_id, data_type, last_sync_at, last_record_timestamp) VALUES (?, 'sleep', '2026-12-19T08:00:00', '2026-12-19T07:00:00')",
                (UID,),
            )
            conn.execute(
                "INSERT INTO sync_failures (user_id, data_type, day, reason) VALUES (?, 'sleep', '2026-12-18', 'invalid_timestamp')",
                (UID,),
            )
            conn.execute("DROP TABLE api_keys")
            conn.execute(
                """CREATE TABLE api_keys (
                    key TEXT PRIMARY KEY, label TEXT, user_id TEXT NOT NULL, pass_token TEXT NOT NULL,
                    region TEXT NOT NULL DEFAULT 'cn', created_at TEXT NOT NULL,
                    last_used_at TEXT, revoked INTEGER NOT NULL DEFAULT 0
                )"""
            )
            conn.execute(
                "INSERT INTO api_keys VALUES ('mif_sk_v11:sha256:111', 'old-app', ?, '', 'cn', '2026-12-01', NULL, 0)",
                (UID,),
            )
            conn.execute("PRAGMA user_version = 11")
            conn.commit()


def test_v11_maintenance_backup_migration_and_rollback(tmp_path, monkeypatch):
    v11_db = tmp_path / "v11.db"
    _build_realistic_v11_db(v11_db)

    # Pre-upgrade check & health-only backup must work on v11 DBs.
    chk_v11 = maintenance_mod.maintain(v11_db)
    assert chk_v11["integrity"] == "ok"
    assert chk_v11["rows"]["daily_activity"] == 1
    assert chk_v11["rows"]["sleep_sessions"] == 1
    assert chk_v11["rows"]["sync_failures"] == 1
    backup_path = tmp_path / "v11_backup.db"
    shutil.copy2(v11_db, backup_path)
    out_copy = tmp_path / "health_copy.db"
    maintenance_mod.maintain(v11_db, out_copy)
    assert out_copy.exists()

    # Mid-upgrade rollback leaves v11 intact with original columns & rows.
    with closing(sqlite3.connect(v11_db)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE api_keys ADD COLUMN scopes TEXT NOT NULL DEFAULT '[\"read\"]'")
        conn.execute("ALTER TABLE api_keys ADD COLUMN expires_at TEXT")
        conn.rollback()
    with closing(sqlite3.connect(v11_db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
        cols = {r[1] for r in conn.execute("PRAGMA table_info(api_keys)")}
        assert "scopes" not in cols and "expires_at" not in cols

    # Upgrade v11 -> v12 preserves every table, cursor, sync_failures, and defaults api_keys to ["read"].
    with closing(Database(v11_db)) as db, db._get_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 12
        assert conn.execute("SELECT COUNT(*) FROM daily_activity").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sleep_sessions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sync_cursor").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sync_failures").fetchone()[0] == 1
        krow = conn.execute("SELECT scopes, expires_at, rate_limit_rpm FROM api_keys").fetchone()
        assert json.loads(krow["scopes"]) == ["read"]
        assert krow["expires_at"] is None and krow["rate_limit_rpm"] is None

    # Simulated older v11 binary refuses v12 DB on open, read_only, and export_rows.
    monkeypatch.setattr(migrations_mod, "SCHEMA_VERSION", 11)
    monkeypatch.setattr("mi_fitness_mcp.storage.SCHEMA_VERSION", 11)
    monkeypatch.setattr(queries_mod, "SCHEMA_VERSION", 11, raising=False)
    with pytest.raises(ValueError, match="高于当前支持"):
        Database(v11_db)
    with (
        closing(Database(v11_db, read_only=True)) as ro,
        pytest.raises(DatabaseNotReadyError),
        ro.export_rows("daily_activity", UID, "2026-12-01", "2026-12-31", ("date", "steps")),
    ):
        pass

    # Pre-upgrade snapshot restores cleanly back to v11.
    restored = tmp_path / "restored.db"
    shutil.copy2(backup_path, restored)
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 11


def test_v12_init_rejects_missing_api_key_policy_columns(tmp_path):
    db_path = tmp_path / "bad_v12.db"
    with closing(Database(db_path)):
        pass
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE api_keys")
        conn.execute(
            """CREATE TABLE api_keys (
                key TEXT PRIMARY KEY, label TEXT, user_id TEXT NOT NULL, pass_token TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT 'cn', created_at TEXT NOT NULL,
                last_used_at TEXT, revoked INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.commit()
    with pytest.raises(sqlite3.DatabaseError, match="缺少必要列"):
        Database(db_path)


# ------------------------------------------------------------------ 3. passToken rotation CAS, errors & retry


@pytest.mark.asyncio
async def test_passtoken_rotation_cas_prevents_stale_overwrite_and_retries_after_error(tmp_path, monkeypatch):
    store = _memory_secrets(monkeypatch)
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "get_config_path", lambda: cfg_path)
    auth_mod.save_default_account(UID, "pt_1", "cn", first_setup=True)

    # Another process advances pt_1 -> pt_2; stale process with expected_old_token=pt_1 must NOT overwrite.
    assert auth_mod.persist_default_token_rotation(UID, "pt_2", expected_old_token="pt_1") is True
    assert auth_mod.persist_default_token_rotation(UID, "pt_stale", expected_old_token="pt_1") is False
    assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_2"

    # Config read OSError propagates to adapter.last_token_persist_error; next login retries same token.
    orig_load = config_mod.load_config

    def _boom(*a, **kw):
        raise OSError("disk busy")

    monkeypatch.setattr(config_mod, "load_config", _boom)
    adapter = MiFitnessCloudAdapter(
        user_id=UID,
        pass_token="pt_2",
        region="cn",
        on_token_rotated=auth_mod.persist_default_token_rotation,
    )
    adapter._client = _mock_login_client(["pt_3", "pt_3"])
    await adapter._login_with_token(UID, "pt_2")
    assert adapter.last_token_persist_error == "OSError"
    assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_2"

    monkeypatch.setattr(config_mod, "load_config", orig_load)
    await adapter._login_with_token(UID, "pt_3")
    assert adapter.last_token_persist_error is None
    assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_3"
    await adapter._close_client()


def test_old_default_rotation_handler_cannot_clobber_new_default_and_server_wires_handler(tmp_path, monkeypatch):
    store = _memory_secrets(monkeypatch)
    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    auth_mod.save_default_account(UID, "pt_new", "cn", first_setup=True)
    with closing(Database(tmp_path / "rot.db")) as db:
        old_ctx = api_context.UserContext(UID, "cn", adapter=None)
        new_ctx = api_context.UserContext(UID, "cn", adapter=None)
        state = SimpleNamespace(
            db=db,
            default_context=new_ctx,
            default_credentials=(UID, "pt_new", "cn"),
            context_lock=api_context.threading.RLock(),
            contexts={},
            secret_cache=api_context.TTLCache("sec"),
            retired_contexts=[],
        )
        old_handler = api_context._make_rotation_handler(state, db, old_ctx, is_default=True)
        # old_ctx is no longer state.default_context, so it must NOT overwrite pt_new.
        old_handler(UID, "pt_old_relogin", expected_old_token="pt_old")
        assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_new"
        assert state.default_credentials == (UID, "pt_new", "cn")

        # server._ensure_cloud_services attaches a working rotation handler.
        monkeypatch.setattr(server_mod, "demo_mode", False)
        monkeypatch.setattr(server_mod, "config", config_mod.Config(mode="mi_fitness_cloud", region="cn"))
        monkeypatch.setattr(server_mod, "db", db)
        monkeypatch.setattr(server_mod, "_lazy_credentials", (UID, "pt_new"))
        monkeypatch.setattr(server_mod, "adapter", None)
        monkeypatch.setattr(server_mod, "sync_service", None)
        server_mod._ensure_cloud_services()
        assert server_mod.adapter is not None and server_mod.adapter._on_token_rotated is not None
        assert server_mod.adapter._on_token_rotated(UID, "pt_srv", expected_old_token="pt_new") is True
        assert store[f"{auth_mod.ACCOUNT_NAME}_pass_token"] == "pt_srv"
        assert server_mod._lazy_credentials == (UID, "pt_srv")


# ------------------------------------------------------------------ 4. Full REST API Key permission matrix


def test_rest_api_key_permission_matrix_and_rate_limit_headers(tmp_path, monkeypatch):
    _memory_secrets(monkeypatch)
    monkeypatch.setenv("MI_FITNESS_ADMIN_KEY", "adm-rc105")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "0")
    monkeypatch.setattr(api_module.app.state, "demo", False, raising=False)

    db_path = tmp_path / "matrix.db"
    with closing(Database(db_path)) as db:
        db.upsert(
            "daily_activity",
            [DailyActivity(id="a1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-20", steps=5000, distance_m=3000, active_kcal=180)],
        )
        db.upsert(
            "sleep",
            [SleepSession(id="s1", user_id=UID, provider="mi_fitness", source_type="cloud_session", sleep_id="s1", start_at=datetime(2026, 12, 19, 23, 0, tzinfo=UTC), end_at=datetime(2026, 12, 20, 7, 0, tzinfo=UTC), duration_minutes=480, time_asleep_minutes=450, time_awake_minutes=30, is_nap=False)],
        )
        from mi_fitness_mcp.api._auth import _create_key_record

        k_read = _create_key_record(db, UID, "pt_m", "cn", "read-all", scopes=["read"])
        k_sleep = _create_key_record(db, UID, "pt_m", "cn", "sleep-only", scopes=["read:sleep"])
        k_sync = _create_key_record(db, UID, "pt_m", "cn", "sync-only", scopes=["sync"])
        k_exp = _create_key_record(
            db, UID, "pt_m", "cn", "expired", scopes=["read"],
            expires_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        )
        k_rl = _create_key_record(db, UID, "pt_m", "cn", "rl-1", scopes=["read"], rate_limit_rpm=1)
        k_bad = _create_key_record(db, UID, "pt_m", "cn", "bad-scopes", scopes=["read"])
        with db._write_connection() as conn:
            conn.execute("UPDATE api_keys SET scopes = '{corrupt' WHERE key = ?", (security_mod.api_key_id(k_bad),))
            conn.commit()

        class _NoCloudAdapter:
            normalize_region = staticmethod(lambda r: (r or "cn").strip().lower())

            def __init__(self, *a, **kw):
                self.last_error = None
                self.last_token_persist_error = "OSError"

            def is_connected(self):
                return False

            def get_available_data_types(self):
                return []

            async def health_check(self):
                raise AssertionError("narrow key must not trigger outbound cloud health_check")

            async def close(self):
                pass

        monkeypatch.setattr(api_context, "MiFitnessCloudAdapter", _NoCloudAdapter)
        with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
            client.app.state.db = db
            client.app.state.default_context = None
            client.app.state.contexts.clear()
            client.app.state.secret_cache.clear()
            client.app.state.key_rate_buckets = {}

            # Empty expires_at string rejected with 400.
            assert client.post(
                "/api/auth/keys",
                headers={"X-API-Key": k_read, "X-Admin-Key": "adm-rc105"},
                json={"user_id": UID, "pass_token": "pt", "expires_at": "   "},
            ).status_code == 400

            params = {"start_date": "2026-12-20", "end_date": "2026-12-20"}

            # 1) read-all key: reads OK (incl. status exposing persist error); sync & admin 403.
            hr = {"X-API-Key": k_read}
            st = client.get("/api/status?deep=false", headers=hr)
            assert st.status_code == 200 and st.json()["last_token_persist_error"] == "OSError"
            assert client.get("/api/summary", params=params, headers=hr).status_code == 200
            assert client.get("/api/report", params={**params, "chart_metric": "all"}, headers=hr).status_code == 200
            assert client.get("/api/coverage", headers=hr).status_code == 200
            assert client.get("/api/gaps", params=params, headers=hr).status_code == 200
            assert client.get("/api/export", params={"data_type": "sleep", **params}, headers=hr).status_code == 200
            assert client.post("/api/sync", json={"data_types": ["sleep"]}, headers=hr).status_code == 403
            assert client.get("/api/auth/keys", headers=hr).status_code == 401
            assert client.get("/api/auth/keys/from-session", headers=hr).status_code in (401, 405)

            # 2) sleep-only key: sleep OK, redacted status?deep=false OK; deep=true, steps, report-all, overview, sync 403.
            hs = {"X-API-Key": k_sleep}
            s_redacted = client.get("/api/status?deep=false", headers=hs)
            assert s_redacted.status_code == 200 and "user_id" not in s_redacted.json()
            assert client.get("/api/status?deep=true", headers=hs).status_code == 403
            assert client.get("/api/sleep", params=params, headers=hs).status_code == 200
            assert client.get("/api/summary", params=params, headers=hs).status_code == 403
            assert client.get("/api/report", params={**params, "chart_metric": "all"}, headers=hs).status_code == 403
            assert client.get("/api/report", params={**params, "metrics": ""}, headers=hs).status_code == 403
            assert client.get("/api/overview", params={"date": "2026-12-20"}, headers=hs).status_code == 403
            assert client.post("/api/sync", json={"data_types": ["sleep"]}, headers=hs).status_code == 403

            # 3) sync-only key: health reads 403, status?deep=false 200.
            hy = {"X-API-Key": k_sync}
            assert client.get("/api/status?deep=false", headers=hy).status_code == 200
            assert client.get("/api/summary", params=params, headers=hy).status_code == 403
            assert client.get("/api/sleep", params=params, headers=hy).status_code == 403

            # 4) expired -> 401; corrupt scopes -> fail-closed 403.
            assert client.get("/api/sleep", params=params, headers={"X-API-Key": k_exp}).status_code == 401
            assert client.get("/api/sleep", params=params, headers={"X-API-Key": k_bad}).status_code == 403

            # 5) Rate limit preserves Retry-After on both /api/* and /docs.
            hl = {"X-API-Key": k_rl}
            assert client.get("/api/sleep", params=params, headers=hl).status_code == 200
            r429 = client.get("/api/sleep", params=params, headers=hl)
            assert r429.status_code == 429 and int(r429.headers["retry-after"]) >= 1
            d429 = client.get("/docs", headers=hl)
            assert d429.status_code == 429 and int(d429.headers["retry-after"]) >= 1


# ------------------------------------------------------------------ 5. Static asset versioning & anti-skew


def test_versioned_assets_etag_head_410_and_same_size_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        page = client.get("/", headers={"Accept": "text/html"})
        assert page.status_code == 200
        ver = page.headers["x-asset-version"]
        assert client.get("/api/info").json()["asset_version"] == ver

        head = client.head(f"/static/v/{ver}/js/app.js")
        assert head.status_code == 200
        assert head.headers["x-asset-version"] == ver
        etag = head.headers["etag"]
        assert etag.startswith('W/"')
        assert "Accept-Encoding" in head.headers["vary"]

        r304 = client.get(f"/static/v/{ver}/js/app.js", headers={"If-None-Match": etag})
        assert r304.status_code == 304

        stale = "0" * 12 if ver != "0" * 12 else "1" * 12
        r410 = client.get(f"/static/v/{stale}/js/app.js")
        assert r410.status_code == 410
        assert r410.headers["cache-control"] == "no-store"
        assert r410.headers["x-asset-version"] == ver

    # Same-length edit changes hash.
    fake_root = tmp_path / "web_assets"
    (fake_root / "static").mkdir(parents=True)
    f = fake_root / "static" / "x.js"
    f.write_text("export const a = 1;", encoding="utf-8")
    monkeypatch.setattr(api_module, "WEB_ASSETS_DIR", fake_root)
    monkeypatch.setattr(api_module, "_STATIC_VERSION_CACHE", None)
    v1 = api_module._static_version_and_sig()
    f.write_text("export const a = 2;", encoding="utf-8")
    v2 = api_module._static_version_and_sig()
    assert v1 != v2


def test_frontend_asset_reload_once_loop_guard():
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    api_js = (Path(__file__).resolve().parents[1] / "src" / "mi_fitness_mcp" / "web_assets" / "static" / "js" / "lib" / "api.js").as_posix()
    script = f"""
        import assert from 'node:assert/strict';
        const store = new Map();
        globalThis.sessionStorage = {{
          getItem: (k) => store.get(k) ?? null,
          setItem: (k, v) => store.set(k, v),
          removeItem: (k) => store.delete(k),
        }};
        let reloads = 0;
        globalThis.location = {{ reload: () => {{ reloads += 1; }} }};
        const {{ handleAssetVersionMismatch, clearAssetReloadGuard }} = await import('file:///{api_js}');
        assert.equal(handleAssetVersionMismatch('aaaaaaaaaaaa'), true);
        assert.equal(handleAssetVersionMismatch('aaaaaaaaaaaa'), false);
        assert.equal(reloads, 1);
        clearAssetReloadGuard();
        assert.equal(handleAssetVersionMismatch('bbbbbbbbbbbb'), true);
        assert.equal(reloads, 2);
    """
    res = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
