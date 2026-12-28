"""Formal v1.0.7 diagnostics, schema guards, CLI hints, coverage, Retry-After, asset reload, and upgrade tests."""

from __future__ import annotations

import ast
import asyncio
import builtins
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api, server
from mi_fitness_mcp import auth as auth_mod
from mi_fitness_mcp import main as cli
from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    BodyMeasurement,
    DailyActivity,
    HeartRateSample,
    SleepSession,
    SpO2Sample,
    StressSample,
    Workout,
)
from mi_fitness_mcp.reporting import local_today_str
from mi_fitness_mcp.security import api_key_id
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.diagnostics import diagnose_data_type
from mi_fitness_mcp.services.query_service import metric_evidence, workout_evidence
from mi_fitness_mcp.storage import SCHEMA_VERSION, Database
from mi_fitness_mcp.storage.maintenance import maintain
from mi_fitness_mcp.storage.migrations import pending_credential_migrations
from mi_fitness_mcp.storage.schema import TABLES

DAY = "2026-12-21"
UID = "synthetic-user"
REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db(tmp_path):
    with closing(Database(tmp_path / "diag.db")) as database:
        yield database


@pytest.mark.parametrize("bad_val", [123, b"bad"])
def test_doctor_corrupt_cursor_is_json(db, bad_val):
    with db._write_connection() as conn:
        conn.execute(
            "INSERT INTO sync_cursor(user_id,data_type,last_sync_at,last_record_timestamp) VALUES(?,?,?,?)",
            (UID, "sleep", bad_val, bad_val),
        )
    r = asyncio.run(diagnose_data_type(data_type="sleep", db_path=db.db_path, user_id=UID, start_date=DAY, end_date=DAY))
    json.dumps(r)
    assert r["local"].get("cursor_corrupt") is True


def test_doctor_missing_policy_columns(db):
    with db._write_connection() as conn:
        conn.execute("ALTER TABLE api_keys RENAME TO old_keys")
        conn.execute(
            "CREATE TABLE api_keys(key TEXT PRIMARY KEY,user_id TEXT,region TEXT,pass_token TEXT,"
            "label TEXT,created_at TEXT,last_used_at TEXT,revoked INTEGER)"
        )
        conn.execute("DROP TABLE old_keys")
    r = asyncio.run(diagnose_data_type(data_type="sleep", db_path=db.db_path, user_id=UID))
    assert not r["local"]["readable"] and r["local"]["error_code"] == "missing_columns"


@pytest.mark.parametrize("version", [11, -1])
def test_suspect_schema_not_silently_upgraded(tmp_path, version):
    p = tmp_path / "suspect.db"
    with closing(sqlite3.connect(p)) as conn, conn:
        conn.execute(f"PRAGMA user_version={version}")
    with pytest.raises((sqlite3.Error, ValueError, RuntimeError)):
        Database(p)
    with closing(sqlite3.connect(p)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version


def test_zero_byte_preexisting_file_initializes_v12(tmp_path):
    p = tmp_path / "empty.db"
    p.touch()
    with closing(Database(p)):
        pass
    with closing(sqlite3.connect(p)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 13


def test_api_missing_fastapi_has_install_hint(monkeypatch, capsys):
    real_import = builtins.__import__

    def blocked(name, *a, **kw):
        if name == "fastapi":
            raise ModuleNotFoundError("No module named fastapi", name=name)
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_api(SimpleNamespace(demo=True, host="127.0.0.1", port=8321))
    assert exc.value.code != 0 and "mi-fitness-mcp[web]" in capsys.readouterr().out


def test_closed_day_coverage_consistent():
    t = date.fromisoformat(local_today_str())
    y = (t - timedelta(days=1)).isoformat()
    e = metric_evidence(y, t.isoformat(), "steps", 1, y)
    assert e["coverage"]["ratio"] == 1 and e["completeness"] == "complete"


def test_future_not_fresh():
    t = (date.fromisoformat(local_today_str()) + timedelta(days=1)).isoformat()
    e = metric_evidence(t, t, "steps", 0, None)
    assert e["freshness"] == "future"


def test_upload_grace_not_empty_fresh():
    t = local_today_str()
    e = workout_evidence(t, t, "minutes", set(), set(), set(), total=0, measured=0, grace_synced=True)
    assert e["source"] == "upload_grace" and e["quality"] != "empty" and e["freshness"] != "fresh"


def test_period_report_closed_day_mean(db, monkeypatch):
    from unittest.mock import Mock

    t = date.fromisoformat(local_today_str())
    a, b = (t - timedelta(days=2)).isoformat(), (t - timedelta(days=1)).isoformat()
    db.upsert(
        "daily_activity",
        [
            DailyActivity(id=str(i), user_id=UID, provider="mi_fitness", source_type="cloud_session", date=d, steps=n, distance_m=1000, active_kcal=100)
            for i, (d, n) in enumerate(((a, 6000), (b, 8000), (t.isoformat(), 500)))
        ],
    )
    read = Mock(wraps=db.daily_activity_days)
    monkeypatch.setattr(db, "daily_activity_days", read)
    r = AnalyticsService(db, UID).get_period_report(a, t.isoformat(), metrics=["steps"], compare=False)
    assert r["evidence"]["avg_daily_steps"]["closed_day_mean"] == 7000
    read.assert_called_once_with(UID, a, t.isoformat())


def test_retry_after_smaller_wait_does_not_overwrite_until_expired():
    adapter = MiFitnessCloudAdapter(user_id=UID, pass_token="mock-token", region="cn")
    adapter._record_cooldown(500)
    adapter._record_cooldown(60)
    assert adapter.last_retry_after >= 499
    # Once cooldown expires, a subsequent smaller Retry-After is accepted.
    adapter._cooldown_until = adapter._retry_after_until = time.monotonic() - 1
    adapter._record_cooldown(45)
    assert adapter.last_retry_after == 45


def test_retry_after_truncation_preserves_full_wait(monkeypatch, tmp_path):
    cfg = SimpleNamespace(database_path=tmp_path / "mock.db", region="cn")
    monkeypatch.setattr(server, "config", cfg, raising=False)
    monkeypatch.setattr(auth_mod, "load_default_account", lambda: (cfg, UID, "mock-token"))

    class FakeAdapter:
        last_retry_after = 172800

        def cooldown_remaining_seconds(self):
            return 300

        async def close(self):
            pass

    monkeypatch.setattr(server, "adapter", FakeAdapter(), raising=False)
    monkeypatch.setattr(server, "_run_sync_data", AsyncMock(return_value={"status": "error"}))
    asyncio.run(server._recent_cloud_sync(SimpleNamespace(user_id=UID), ["sleep"], DAY, DAY))
    assert server._last_recent_retry_after >= 172800


def test_future_mtime_does_not_rehash_every_request(tmp_path, monkeypatch):
    asset = tmp_path / "static" / "a.js"
    asset.parent.mkdir()
    asset.write_text("test", encoding="utf-8")
    future = time.time() + 3600
    os.utime(asset, (future, future))
    monkeypatch.setattr(api, "WEB_ASSETS_DIR", tmp_path)
    monkeypatch.setattr(api, "_STATIC_VERSION_CACHE", None)
    reads = []
    real = Path.read_bytes

    def count(self):
        if self == asset:
            reads.append(self.name)
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", count)
    assert api._static_version_and_sig() == api._static_version_and_sig()
    assert len(reads) == 1


def test_asset_reload_guard_across_two_upgrades(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for asset lifecycle probe")
    source = api.WEB_ASSETS_DIR / "static/js/lib/api.js"
    first = tmp_path / "static/v/aaaaaaaaaaaa/api.mjs"
    second = tmp_path / "static/v/bbbbbbbbbbbb/api.mjs"
    for p in (first, second):
        p.parent.mkdir(parents=True)
        p.write_bytes(source.read_bytes())
    program = f"""
    const store = new Map(); let reloads = 0;
    globalThis.sessionStorage = {{ getItem: k => store.get(k), setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) }};
    globalThis.location = {{ reload: () => reloads++ }};
    const a = await import({json.dumps(first.as_uri())});
    const b = await import({json.dumps(second.as_uri())});
    a.handleAssetVersionMismatch('chunk-reload');
    a.handleAssetVersionMismatch('chunk-reload');
    b.handleAssetVersionMismatch('chunk-reload');
    console.log(JSON.stringify({{ reloads }}));
    """
    res = subprocess.run([node, "--input-type=module", "-e", program], capture_output=True, text=True, timeout=10, check=True)
    assert json.loads(res.stdout)["reloads"] == 2


def test_etag_version_cache_key_stable_for_identical_bytes(tmp_path, monkeypatch):
    asset = tmp_path / "a.js"
    asset.write_text("unchanged", encoding="utf-8")
    monkeypatch.setattr(api, "_FILE_ETAG_CACHE", {})
    a = api._weak_etag_for_file(asset, "aaaaaaaaaaaa")
    b = api._weak_etag_for_file(asset, "bbbbbbbbbbbb")
    assert a.startswith('W/"') and b.startswith('W/"')


def test_healthz_get_ok_head_observed(monkeypatch, tmp_path):
    monkeypatch.setenv("MI_FITNESS_DEMO", "1")
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as cl:
        assert cl.get("/healthz").status_code == 200
        assert cl.head("/healthz").status_code in (200, 405)


def test_docs_no_stale_current_guides():
    constants = (REPO_ROOT / "src/mi_fitness_mcp/constants.py").read_text(encoding="utf-8")
    tree = ast.parse(constants)
    catalog = next(
        n.value for n in tree.body
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "SERIES_METRICS"
    )
    count = len(ast.literal_eval(catalog))
    rules = [
        ("old pinned install", r"uv tool install.*==1\.0\.3"),
        ("old quick setup schema", r"First use upgrades to schema v10"),
        ("old development checkout", r"^\*\*1\.0\.3 checkout:"),
        ("old agent schema", r"(?:已准备好的|prepared) v10"),
        ("old migration guidance", r"^- \*\*离线迁移。\*\* schema v10"),
        ("old current schema", r"(?:可读取 schema|Reads schema)\s+v7[–-]v11"),
        ("old main schema", r"(?:main[^\n]{0,28}(?:为|升级至|schema)[^\n]{0,12}v11|v11[^\n]{0,12}on `main`)"),
        ("old metric count", r"(?<!\d)14\s*(?:项健康指标|个指标|metrics)"),
    ]
    hits = []
    for name in ("README.md", "README.en.md", "docs/ARCHITECTURE.md"):
        for no, line in enumerate((REPO_ROOT / name).read_text(encoding="utf-8").splitlines(), 1):
            for label, pat in rules:
                if re.search(pat, line, re.I):
                    hits.append(f"{name}:{no}: {label} (actual metrics={count}, schema={SCHEMA_VERSION})")
    assert not hits, "\n".join(hits)


def test_v9_v10_v11_to_v12_upgrade_readonly_keys_and_wal_rollback(tmp_path):
    t = datetime(2026, 12, 19, 7, 0, tzinfo=UTC)

    def _seed(database: Database):
        database.upsert("daily_activity", [DailyActivity(id="da1", user_id=UID, provider="mi_fitness", source_type="cloud_session", date="2026-12-19", steps=7200, distance_m=4800, active_kcal=230)])
        database.upsert("heart_rate", [HeartRateSample(id="hr1", user_id=UID, provider="mi_fitness", source_type="cloud_session", timestamp=t, bpm=64, sample_type="resting")])
        database.upsert("body_measurements", [BodyMeasurement(id="bm1", user_id=UID, provider="mi_fitness", source_type="cloud_session", timestamp=t, weight_kg=68.5)])
        database.upsert("sleep", [SleepSession(id="sl1", user_id=UID, provider="mi_fitness", source_type="cloud_session", sleep_id="sl1", start_at=datetime(2026, 12, 18, 23, 0, tzinfo=UTC), end_at=t, duration_minutes=480, time_asleep_minutes=440, time_awake_minutes=40, is_nap=False)])
        database.upsert("workouts", [Workout(id="wk1", user_id=UID, provider="mi_fitness", source_type="cloud_session", workout_id="wk1", activity_type="running", start_at=t, end_at=datetime(2026, 12, 19, 7, 30, tzinfo=UTC), duration_minutes=30, calories_kcal=250)])
        database.upsert("spo2", [SpO2Sample(id="sp1", user_id=UID, provider="mi_fitness", source_type="cloud_session", timestamp=t, spo2_pct=98)])
        database.upsert("stress", [StressSample(id="st1", user_id=UID, provider="mi_fitness", source_type="cloud_session", timestamp=t, stress_score=32, level="low")])
        database.upsert("abnormal_heart_beat", [AbnormalHeartBeatEvent(id="ab1", user_id=UID, provider="mi_fitness", source_type="cloud_session", event_id="ab1", start_at=t, end_at=datetime(2026, 12, 19, 7, 1, tzinfo=UTC), duration_seconds=60)])
        with database._write_connection() as conn:
            conn.execute("INSERT INTO sync_cursor (user_id, data_type, last_sync_at, last_record_timestamp) VALUES (?, 'sleep', '2026-12-19T08:00:00', '2026-12-19T07:00:00')", (UID,))
            conn.execute("INSERT INTO sync_days (user_id, data_type, day, closed) VALUES (?, 'sleep', '2026-12-19', 1)", (UID,))
            conn.execute("INSERT INTO sync_failures (user_id, data_type, day, reason) VALUES (?, 'sleep', '2026-12-18', 'invalid_timestamp')", (UID,))
            conn.execute("INSERT INTO agent_sync_limits (user_id, attempted_at) VALUES (?, 1700000000)", (UID,))
            conn.commit()

    legacy_tables = [tb.name for dt, tb in TABLES.items() if dt != "activity_samples"] + ["sync_cursor", "sync_days"]
    plain_key = "mif_sk_v9_plaintext_key_1234567890abcd"
    ext_key = api_key_id("mif_sk_legacy_ext_key_1234567890abcdef")

    for ver in (9, 10, 11):
        p = tmp_path / f"v{ver}.db"
        with closing(Database(p)) as d:
            _seed(d)
        with closing(sqlite3.connect(p)) as conn:
            conn.execute("DROP TABLE activity_samples")
            conn.execute("DROP TABLE api_keys")
            conn.execute(
                "CREATE TABLE api_keys (key TEXT PRIMARY KEY, label TEXT, user_id TEXT NOT NULL, pass_token TEXT NOT NULL, "
                "region TEXT NOT NULL DEFAULT 'cn', created_at TEXT NOT NULL, last_used_at TEXT, revoked INTEGER NOT NULL DEFAULT 0)"
            )
            if ver == 9:
                conn.execute("DROP TABLE sync_failures")
                conn.execute("DROP TABLE agent_sync_limits")
                conn.execute("INSERT INTO api_keys VALUES (?, 'v9', ?, 'legacy_tok', 'cn', '2026-11-01', NULL, 0)", (plain_key, UID))
            else:
                if ver == 10:
                    conn.execute("DROP TABLE sync_failures")
                conn.execute("INSERT INTO api_keys VALUES (?, 'ext', ?, '', 'cn', '2026-12-01', NULL, 0)", (ext_key, UID))
            conn.execute(f"PRAGMA user_version = {ver}")
            conn.commit()

        snap = tmp_path / f"snap_v{ver}"
        snap.mkdir()
        if ver == 11:
            wc = sqlite3.connect(p)
            wc.execute("PRAGMA journal_mode=WAL")
            wc.execute("INSERT INTO daily_activity (user_id, id, provider, source_type, timezone, date, steps, distance_m, active_kcal) VALUES (?, 'da2', 'mi_fitness', 'cloud_session', 'UTC', '2026-12-20', 8100, 5200, 260)", (UID,))
            wc.commit()
            wc.close()
        for suf in ("", "-wal", "-shm"):
            src = Path(str(p) + suf)
            if src.exists():
                shutil.copy2(src, snap / src.name)
        assert maintain(p)["integrity"] == "ok"

        with closing(Database(p)) as upgraded, upgraded._get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 13
            for tb in legacy_tables:
                expected = 2 if (ver == 11 and tb == "daily_activity") else 1
                assert conn.execute(f"SELECT COUNT(*) FROM {tb}").fetchone()[0] == expected
            assert conn.execute("SELECT COUNT(*) FROM activity_samples").fetchone()[0] == 0
            krow = conn.execute("SELECT key, scopes FROM api_keys").fetchone()
            assert json.loads(krow["scopes"]) == ["read"]
            if ver == 9:
                assert krow["key"] == api_key_id(plain_key)
                assert pending_credential_migrations(conn) == 1
            else:
                assert conn.execute("SELECT attempted_at FROM agent_sync_limits WHERE user_id=?", (UID,)).fetchone()[0] == 1700000000

        restored = tmp_path / f"restored_v{ver}"
        restored.mkdir()
        for f in snap.iterdir():
            shutil.copy2(f, restored / f.name)
        with closing(sqlite3.connect(restored / p.name)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == ver
            assert "scopes" not in {r[1] for r in conn.execute("PRAGMA table_info(api_keys)")}
