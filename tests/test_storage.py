import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from mi_fitness_mcp.models import DailyActivity, HeartRateSample
from mi_fitness_mcp.storage import Database, validate_date
from mi_fitness_mcp.storage.schema import TABLES

TZ = timezone(timedelta(hours=8))
BASE = datetime(2025, 4, 1, tzinfo=TZ)


def hr(uid: str, i: int, bpm: int = 60) -> HeartRateSample:
    return HeartRateSample(
        id=f"hr_{i}",
        provider="mi_fitness",
        source_type="cloud_session",
        user_id=uid,
        timestamp=BASE + timedelta(minutes=i),
        bpm=bpm,
        sample_type="passive",
    )


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "t.db")


def test_upsert_reports_added_updated_skipped(db):
    assert db.upsert("heart_rate", [hr("u1", i) for i in range(100)]) == {
        "added": 100,
        "updated": 0,
        "skipped": 0,
    }
    # 内容完全相同：全部 skipped，不再误报 updated
    assert db.upsert("heart_rate", [hr("u1", i) for i in range(100)])["skipped"] == 100
    edited = [hr("u1", i, 99) for i in range(10)] + [hr("u1", i) for i in range(10, 100)]
    assert db.upsert("heart_rate", edited) == {"added": 0, "updated": 10, "skipped": 90}
    # 批内重复只算一条
    assert db.upsert("heart_rate", [hr("u1", 5, 99)] * 3) == {"added": 0, "updated": 0, "skipped": 3}


def test_upsert_spans_multiple_chunks(db):
    stats = db.upsert("heart_rate", [hr("u1", i) for i in range(1440)])
    assert stats["added"] == 1440
    assert db.count("heart_rate", "u1", "2025-04-01", "2025-04-01") == 1440


def test_accounts_do_not_overwrite_each_other(db):
    db.upsert("heart_rate", [hr("u1", 0, 60)])
    db.upsert("heart_rate", [hr("u2", 0, 90)])
    assert db.query("heart_rate", "u1", "2025-04-01", "2025-04-01")[0]["bpm"] == 60
    assert db.query("heart_rate", "u2", "2025-04-01", "2025-04-01")[0]["bpm"] == 90


def test_query_range_is_inclusive_limit_and_order(db):
    db.upsert("heart_rate", [hr("u1", i) for i in (0, 1440, 2880)])  # 4/1, 4/2, 4/3
    days = [r["timestamp"][:10] for r in db.query("heart_rate", "u1", "2025-04-01", "2025-04-02")]
    assert days == ["2025-04-01", "2025-04-02"]
    newest = db.query("heart_rate", "u1", "2025-04-01", "2025-04-03", limit=1, descending=True)
    assert newest[0]["timestamp"].startswith("2025-04-03")
    assert db.query("heart_rate", "u1", "2025-04-01", "2025-04-03", limit=0) == []
    with pytest.raises(ValueError):
        db.query("heart_rate", "u1", "2025-04-01", "2025-04-03", where={"nope": 1})


def test_cursor_is_per_user_and_never_moves_backwards(db):
    db.update_sync_state("u1", "spo2", datetime(2025, 4, 10, tzinfo=TZ))
    db.update_sync_state("u1", "spo2", datetime(2025, 3, 1, tzinfo=TZ))
    assert db.get_sync_state("u1", "spo2")["last_record_timestamp"].startswith("2025-04-10")
    assert db.get_sync_state("u2", "spo2") is None


def test_coverage_counts_records_and_days(db):
    db.upsert("heart_rate", [hr("u1", i) for i in (0, 1, 1440)])
    (row,) = db.get_data_coverage("u1")
    assert row["data_type"] == "heart_rate"
    assert (row["first_date"], row["last_date"]) == ("2025-04-01", "2025-04-02")
    assert (row["days_with_data"], row["record_count"]) == (2, 3)


def test_v6_step_migration_preserves_legacy_rows_and_requires_evidence_for_zero(tmp_path):
    path = tmp_path / "v6.db"
    conn = sqlite3.connect(path)
    try:
        # v6 has the same composite key and stored values but no provenance column.
        conn.execute(TABLES["daily_activity"].ddl().replace(", steps_recorded BOOLEAN", ""))
        conn.executemany(
            "INSERT INTO daily_activity (id, provider, source_type, user_id, date, steps, active_kcal) "
            "VALUES (?, 'mi_fitness', 'cloud_session', 'u', ?, ?, ?)",
            [("zero", "2026-04-06", 0, 90), ("positive", "2026-04-07", 6000, 250)],
        )
        conn.execute("PRAGMA user_version=6")
        conn.commit()
        before = conn.execute("SELECT id, steps, active_kcal, created_at, updated_at FROM daily_activity").fetchall()
    finally:
        conn.close()

    db = Database(path)
    try:
        with db._get_connection() as conn:
            after = [tuple(r) for r in conn.execute(
                "SELECT id, steps, active_kcal, created_at, updated_at FROM daily_activity"
            )]
            assert before == after
            assert all(r[0] is None for r in conn.execute("SELECT steps_recorded FROM daily_activity"))
        assert db.daily_max_steps("u") == [("2026-04-07", 6000)]

        def update(id, date, steps, kcal, recorded):
            return DailyActivity(id=id, date=date, steps=steps, steps_recorded=recorded,
                                 provider="mi_fitness", source_type="cloud_session", user_id="u",
                                 distance_m=0, active_kcal=kcal)

        db.upsert("daily_activity", [update("positive", "2026-04-07", 0, 280, False)])
        db.upsert("daily_activity", [update("zero", "2026-04-06", 0, 90, True)])
        assert db.daily_max_steps("u") == [("2026-04-06", 0), ("2026-04-07", 6000)]
        assert db.daily_activity_days("u", "2026-04-07", "2026-04-07")[0]["active_kcal"] == 280
    finally:
        db.close()


def test_legacy_database_is_migrated_without_data_loss(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE spo2_samples (id TEXT PRIMARY KEY, provider TEXT NOT NULL,
        source_type TEXT NOT NULL, source_record_id TEXT, user_id TEXT NOT NULL, device_id TEXT,
        timezone TEXT DEFAULT 'UTC', collected_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        timestamp TIMESTAMP NOT NULL, spo2_pct INTEGER NOT NULL, UNIQUE(user_id, timestamp))"""
    )
    conn.execute(
        "INSERT INTO spo2_samples (id, provider, source_type, user_id, timestamp, spo2_pct) "
        "VALUES ('x', 'mi_fitness', 'cloud_session', 'u9', '2025-04-01T01:00:00+08:00', 97)"
    )
    conn.execute(
        "CREATE TABLE sync_state (id INTEGER PRIMARY KEY AUTOINCREMENT, data_type TEXT NOT NULL "
        "UNIQUE, last_sync_at TIMESTAMP, last_record_timestamp TIMESTAMP, records_count INTEGER)"
    )
    conn.execute(
        "INSERT INTO sync_state (data_type, last_sync_at, last_record_timestamp) "
        "VALUES ('spo2', '2025-04-02 00:00:00', '2025-04-01T01:00:00+08:00')"
    )
    conn.commit()
    conn.close()

    migrated = Database(path)
    assert migrated.query("spo2", "u9", "2025-04-01", "2025-04-01")[0]["spo2_pct"] == 97
    assert migrated.get_sync_state("u9", "spo2")["last_record_timestamp"].startswith("2025-04-01")
    names = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}
    assert "sync_state" not in names
    Database(path)  # 再次打开是幂等的


def test_validate_date():
    assert validate_date("2025-04-01") == "2025-04-01"
    for bad in ("2025-4-1x", "", None, "2025-13-01"):
        with pytest.raises(ValueError):
            validate_date(bad)


def legacy_spo2_sql(name):
    from mi_fitness_mcp.storage import TABLES

    return TABLES["spo2"].ddl(name).replace("PRIMARY KEY (user_id, id)", "PRIMARY KEY (id)")


def add_spo2(conn, table, ident, user, value):
    conn.execute(
        f"INSERT INTO {table} (id,provider,source_type,user_id,timestamp,spo2_pct) "
        "VALUES (?, 'mi_fitness', 'cloud_session', ?, ?, ?)",
        (ident, user, "2025-04-01T01:00:00+08:00", value),
    )


def test_legacy_copy_failure_rolls_back_schema_and_version(tmp_path, monkeypatch):
    from contextlib import closing

    from mi_fitness_mcp.storage import SCHEMA_VERSION

    path = tmp_path / "interrupted.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(legacy_spo2_sql("spo2_samples"))
        add_spo2(conn, "spo2_samples", "original", "u", 96)
        conn.execute("PRAGMA user_version = 2")
        conn.commit()

    migrate = Database._migrate_legacy_table

    def interrupt(conn, table):
        def authorizer(action, name, *_):
            if action == sqlite3.SQLITE_INSERT and name == "spo2_samples":
                return sqlite3.SQLITE_DENY  # ordinary copy failure, after the DDL
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorizer)
        try:
            migrate(conn, table)
        finally:
            conn.set_authorizer(None)

    with monkeypatch.context() as patch:
        patch.setattr(Database, "_migrate_legacy_table", staticmethod(interrupt))
        with pytest.raises(sqlite3.DatabaseError):
            Database(path)

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT id, spo2_pct FROM spo2_samples").fetchall() == [("original", 96)]
        assert conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%_legacy_v2'").fetchall() == []

    migrated = Database(path)
    with migrated._get_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert migrated.count("spo2", "u", "2025-04-01", "2025-04-01") == 1
    migrated.close()


@pytest.mark.parametrize("already_created", [False, True])
def test_recovers_stranded_v4_legacy_rows_without_overwriting_new_data(tmp_path, already_created):
    from contextlib import closing

    from mi_fitness_mcp.storage import SCHEMA_VERSION, TABLES

    path = tmp_path / "orphaned.db"
    backup = "spo2_samples_legacy_v2"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(legacy_spo2_sql(backup))
        add_spo2(conn, backup, "shared", "u", 96)
        add_spo2(conn, backup, "recovered", "u", 98)
        if already_created:
            conn.execute(TABLES["spo2"].ddl())
            add_spo2(conn, "spo2_samples", "shared", "u", 99)
            add_spo2(conn, "spo2_samples", "shared", "other", 95)
        # Earlier releases could mark a DB complete even with a stranded table.
        conn.execute("PRAGMA user_version = 4")
        conn.commit()

    for _ in range(2):
        db = Database(path)
        with db._get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            rows = [tuple(r) for r in conn.execute(
                "SELECT user_id, id, spo2_pct FROM spo2_samples ORDER BY user_id, id"
            )]
            expected = [("u", "recovered", 98), ("u", "shared", 96)]
            if already_created:
                expected = [("other", "shared", 95), ("u", "recovered", 98), ("u", "shared", 99)]
            assert rows == expected
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (backup,)).fetchone() is None
        db.close()


def test_two_openers_serialize_one_legacy_migration(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    path = tmp_path / "two-openers.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(legacy_spo2_sql("spo2_samples"))
        add_spo2(conn, "spo2_samples", "original", "u", 96)
        conn.commit()

    wait = threading.Barrier(2)

    def open_db():
        wait.wait(timeout=4)
        db = Database(path)
        try:
            return db.count("spo2", "u", "2025-04-01", "2025-04-01")
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        opened = [pool.submit(open_db) for _ in range(2)]
        assert [f.result(timeout=6) for f in opened] == [1, 1]



def test_api_key_upgrade_keeps_keyring_address_and_revoked_flag(tmp_path):
    from mi_fitness_mcp.security import _account_for

    path = tmp_path / "upgrade.db"
    key = "mif_sk_" + "a" * 40
    db = Database(path)
    with db._get_connection() as conn:
        conn.execute("INSERT INTO api_keys(key,user_id,pass_token,created_at,revoked) VALUES (?, 'u', '', 'now', 1)", (key,))
        conn.execute("PRAGMA user_version=7")
        conn.commit()
    db.close()
    db = Database(path)
    try:
        row = db.api_key_row(key)
        assert row["revoked"] and key not in row["key"]
        assert _account_for(key) == _account_for(row["key"])
        assert db.api_key_row(row["key"]) is None
    finally:
        db.close()


def test_key_upgrade_truncates_wal_and_preserves_access(tmp_path):
    import sqlite3

    path = tmp_path / "old-key.db"
    Database(path).close()
    key = "mif_sk_" + "a" * 40
    legacy = sqlite3.connect(path)
    try:
        legacy.execute("PRAGMA user_version=8")
        legacy.execute("INSERT INTO api_keys(key,user_id,pass_token,created_at) VALUES(?,?,?,?)",
                       (key, "synthetic", "", "2025-01-01"))
        legacy.commit()
        wal = tmp_path / "old-key.db-wal"
        assert key.encode() in wal.read_bytes()
        for _ in range(2):
            db = Database(path)
            assert db.api_key_row(key)["user_id"] == "synthetic"
            assert key.encode() not in path.read_bytes()
            assert not wal.exists() or key.encode() not in wal.read_bytes()
            db.close()
    finally:
        legacy.close()


def test_busy_secret_checkpoint_retried_after_v10_commit(tmp_path, monkeypatch):
    from contextlib import closing

    from mi_fitness_mcp.api import _context

    path = tmp_path / "pending.db"
    key = "mif_sk_" + "z" * 40
    token = "synthetic-old-pass-token-" + "x" * 42
    Database(path).close()
    original = Database._open_thread_connection

    def no_wait(db):
        conn = original(db)
        conn.execute("PRAGMA busy_timeout=10")
        conn.execute("PRAGMA secure_delete=OFF")
        return conn

    monkeypatch.setattr(Database, "_open_thread_connection", no_wait)
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("PRAGMA user_version=9")
        reader.execute("INSERT INTO api_keys(key,user_id,pass_token,created_at) VALUES(?,?,?,?)",
                       (key, "u", token, "2025-01-01"))
        reader.commit()
        reader.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        reader.execute("BEGIN")
        assert reader.execute("SELECT key FROM api_keys").fetchone()[0] == key
        with pytest.raises(RuntimeError, match="WAL"):
            Database(path)
        reader.rollback()
        from mi_fitness_mcp.storage import SCHEMA_VERSION

        assert reader.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert reader.execute("SELECT COUNT(*) FROM secret_cleanup").fetchone()[0] == 1
        db = Database(path)
        try:
            assert db.api_key_row(key)["user_id"] == "u"
            assert reader.execute("SELECT COUNT(*) FROM secret_cleanup").fetchone()[0] == 0
            reader.execute("BEGIN")
            assert reader.execute("SELECT pass_token FROM api_keys").fetchone()[0] == token
            monkeypatch.setattr(_context, "store_api_key_secret", lambda _, t: t == token)
            with pytest.raises(RuntimeError, match="WAL"):
                _context._migrate_key_secrets(db)
            reader.rollback()
        finally:
            db.close()
        Database(path).close()
        assert reader.execute("SELECT pass_token FROM api_keys").fetchone()[0] == ""
        assert reader.execute("SELECT COUNT(*) FROM secret_cleanup").fetchone()[0] == 0
        for f in (path, tmp_path / "pending.db-wal"):
            if f.exists():
                blob = f.read_bytes()
                assert key.encode() not in blob and token.encode() not in blob


def test_newer_schema_blocks_open_and_live_writers(tmp_path):
    from contextlib import closing

    from mi_fitness_mcp.storage import SCHEMA_VERSION

    path = tmp_path / "future.db"
    db = Database(path)
    future = SCHEMA_VERSION + 1
    try:
        with closing(sqlite3.connect(path)) as other:
            other.execute(f"PRAGMA user_version={future}")
            # Already running processes must check again after reserving the writer.
            for write in (
                lambda: db.upsert("heart_rate", [hr("u", 0)]),
                lambda: db.upsert_with_failure("heart_rate", [hr("u", 0)], "u", "2026-01-01", "2026-01-01", "test"),
                lambda: db.record_sync_failure("u", "sleep", "2026-01-01", "2026-01-01", "test"),
                lambda: db.update_sync_state("u", "heart_rate"),
                lambda: db.recent_sync_wait("u"),
            ):
                with pytest.raises(ValueError, match=f"v{future}.*v{SCHEMA_VERSION}"):
                    write()
            assert other.execute("SELECT COUNT(*) FROM heart_rate_samples").fetchone()[0] == 0
            assert other.execute("SELECT COUNT(*) FROM sync_cursor").fetchone()[0] == 0
            assert other.execute("SELECT COUNT(*) FROM sync_failures").fetchone()[0] == 0
            assert not other.execute("SELECT 1 FROM sqlite_schema WHERE name='agent_sync_failures'").fetchone()
    finally:
        db.close()
    before = path.read_bytes()
    with pytest.raises(ValueError, match="doctor --offline"):
        Database(path)
    assert path.read_bytes() == before


def test_newer_schema_after_writer_wait_blocks_migration(tmp_path, monkeypatch):
    from mi_fitness_mcp.storage import SCHEMA_VERSION

    path = tmp_path / "upgrade-race.db"
    enable = Database._enable_wal

    def upgrade_before_lock(conn):
        enable(conn)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")

    monkeypatch.setattr(Database, "_enable_wal", staticmethod(upgrade_before_lock))
    with pytest.raises(ValueError, match="doctor --offline"):
        Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert conn.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()[0] == 0


def test_v13_activity_migration_and_offline_backup_preserve_evidence(tmp_path):
    from contextlib import closing

    from mi_fitness_mcp.storage import DatabaseNotReadyError
    from mi_fitness_mcp.storage.maintenance import maintain

    src, backup = tmp_path / "v13.db", tmp_path / "copy.db"
    with closing(Database(src)) as db:
        db.upsert_with_cursor("daily_activity", [], "u", completed=("2025-05-01", "2025-05-02"))
        db.record_sync_failure("u", "workouts", "2025-05-01", "2025-05-01", "incomplete")
    with closing(sqlite3.connect(src)) as conn:
        for name in ("daily_activity", "activity_samples"):
            conn.execute(f"DROP TABLE {name}")
            ddl = TABLES[name].ddl().replace(", calories_sid TEXT", "")
            for c in ("distance_m", "active_kcal"):
                ddl = ddl.replace(f"{c} REAL", f"{c} REAL NOT NULL DEFAULT 0")
            conn.execute(ddl)
        conn.executemany(
            "INSERT INTO daily_activity(id,user_id,provider,source_type,date,steps,steps_recorded,distance_m,active_kcal)"
            " VALUES (?,?,'mi_fitness','cloud_session','2025-05-01',0,1,?,?)",
            [("a", "u", 0, 55), ("a", "v", 100, 0)],
        )
        conn.execute(
            "INSERT INTO activity_samples(id,user_id,provider,source_type,date,timestamp,bucket_start,steps,distance_m,active_kcal)"
            " VALUES ('a','u','mi_fitness','cloud_session','2025-05-01','2025-05-01T01:00:00+00:00',"
            "'2025-05-01T01:00:00+00:00',0,0,55)"
        )
        conn.execute("PRAGMA user_version=13")
        conn.commit()
    with closing(Database(src, read_only=True)) as ro, pytest.raises(DatabaseNotReadyError):
        ro.cache_token()
    maintain(src, backup)
    with closing(sqlite3.connect(src)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        # Fail after the first activity table is copied: both table rewrites must roll back.
        conn.execute("ALTER TABLE activity_samples ADD COLUMN unrecognized TEXT")
        conn.commit()
        with pytest.raises(sqlite3.DatabaseError, match="lossy migration"):
            Database(src)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        assert conn.execute("SELECT distance_m FROM daily_activity WHERE user_id='u'").fetchone()[0] == 0
        conn.execute("ALTER TABLE activity_samples DROP COLUMN unrecognized")
        conn.commit()
    for path in (src, backup):
        with closing(Database(path)) as db, db._get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 14
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert [tuple(r) for r in conn.execute(
                "SELECT user_id, steps, steps_recorded, distance_m, active_kcal FROM daily_activity ORDER BY user_id"
            )] == [("u", 0, 1, None, 55), ("v", 0, 1, 100, None)]
            assert tuple(conn.execute("SELECT steps,distance_m,active_kcal,calories_sid FROM activity_samples").fetchone()) == (
                0, None, 55, None,
            )
            assert db.get_sync_state("u", "daily_activity")["completed_through"] == "2025-05-02"
            assert db.failed_sync_days("u", "workouts", "2025-05-01", "2025-05-02") == ["2025-05-01"]
