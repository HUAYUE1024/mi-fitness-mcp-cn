"""CLI smoke tests on demo data: every read-only command runs end to end and prints sensible output."""

import json
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from mi_fitness_mcp import demo as demo_module
from mi_fitness_mcp import main as cli_module
from mi_fitness_mcp.main import build_parser, main
from mi_fitness_mcp.services.analytics import AnalyticsService
from mi_fitness_mcp.services.export import EXPORT_SOURCES, _to_csv
from mi_fitness_mcp.storage import Database


@pytest.fixture(autouse=True)
def demo_db(tmp_path, monkeypatch):
    path = tmp_path / "cli.db"
    monkeypatch.setattr(demo_module, "demo_database", lambda: _fresh(path))


def _fresh(path, end=None):
    db = Database(path)
    demo_module.generate_demo_data(db, days=60, end=end)
    return db


def run(capsys, *argv):
    main(list(argv))
    return capsys.readouterr().out


def test_status_lists_every_data_type(capsys):
    out = run(capsys, "status", "--demo")
    for name in ("daily_activity", "heart_rate", "sleep", "spo2", "stress"):
        assert name in out


def test_overview_text_and_json(capsys):
    assert "健康快照" in run(capsys, "overview", "--demo")
    data = json.loads(run(capsys, "overview", "--demo", "--json"))
    assert data["last_7_days"]["days_with_data"] > 0


@pytest.fixture
def brief_demo(tmp_path, monkeypatch):
    # Demo wear gaps and the latest recorded night depend on the weekday and wake time.
    from mi_fitness_mcp.services import analytics, query_service

    end = date(2026, 12, 20)
    monkeypatch.setattr(demo_module, "demo_database", lambda: _fresh(tmp_path / "brief.db", end))
    monkeypatch.setattr(analytics, "local_today_str", end.isoformat)
    monkeypatch.setattr(query_service, "local_today_str", end.isoformat)
    monkeypatch.setattr(cli_module, "_today", end.isoformat)


@pytest.mark.parametrize("old_version", [None, 10])
def test_local_brief_never_creates_or_upgrades_database(tmp_path, monkeypatch, capsys, old_version):
    import sqlite3

    path = tmp_path / "private.db"
    if old_version:
        with sqlite3.connect(path) as conn:
            conn.execute(f"PRAGMA user_version={old_version}")
        conn.close()
    before = path.read_bytes() if path.exists() else None

    def account(*, local_only):
        assert local_only
        return SimpleNamespace(timezone="UTC", database_path=path), "private-account", None

    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", account)
    with pytest.raises(SystemExit) as exc:
        main(["brief", "--days", "7"])
    out = capsys.readouterr().out
    assert exc.value.code == 1 and "doctor --offline" in out
    assert "private" not in out
    assert (path.read_bytes() if path.exists() else None) == before


def test_agent_brief_limits_fields_and_has_no_identifiers(capsys, brief_demo):
    brief = json.loads(run(capsys, "brief", "--demo", "--days", "14", "--metrics", "steps"))
    assert set(brief) == {"schema", "source", "period", "metrics", "generated_at", "timezone"}
    assert datetime.fromisoformat(brief["generated_at"]).utcoffset() is not None
    assert brief["source"] == "demo" and brief["period"]["days"] == 14
    assert set(brief["metrics"]) == {"avg_daily_steps"}
    metric = brief["metrics"]["avg_daily_steps"]
    assert set(metric) == {"value", "unit", "observed_days", "missing_days", "quality", "data_through",
                           "complete_days", "denominator_days", "in_progress_days", "future_days", "stale", "staleness_days"}
    assert metric["quality"] == "in_progress" and metric["denominator_days"] == 13
    assert metric["observed_days"] + metric["missing_days"] == 14
    empty = json.loads(run(capsys, "brief", "--demo", "--end-date", "2000-01-01", "--metrics", "workouts"))
    assert empty["metrics"]["workout_count"]["value"] is None
    assert empty["metrics"]["workout_count"]["quality"] == "empty"
    recent = json.loads(run(capsys, "brief", "--demo", "--days", "3", "--metrics", "workouts"))
    assert recent["metrics"]["workout_count"]["grace_days"] == 2
    with pytest.raises(SystemExit) as exc:
        run(capsys, "brief", "--demo", "--days", "0")
    assert exc.value.code == 1


def test_local_account_lookup_only_requests_user_id(tmp_path, monkeypatch):
    from mi_fitness_mcp import auth, config

    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(config, "load_config", lambda **kw: config.Config(mode="mi_fitness_cloud"))
    keys = []
    monkeypatch.setattr(auth, "load_secret", lambda key: keys.append(key) or "fixture")
    _, uid, token = auth.load_default_account(local_only=True)
    assert keys == [auth._USER_KEY] and uid == "fixture" and token is None


def test_report_week_and_month(capsys):
    assert "总步数" in run(capsys, "report", "--demo")
    month = json.loads(run(capsys, "report", "--demo", "--period", "month", "--json"))
    assert month["period"]["days"] == 30


def test_records_and_gaps(capsys):
    assert "个人纪录" in run(capsys, "records", "--demo", "--step-goal", "5000")
    assert "数据缺口" in run(capsys, "gaps", "--demo", "--type", "sleep")


def test_export_csv_to_file(tmp_path, capsys):
    target = tmp_path / "out.csv"
    main(["export", "--demo", "--type", "daily_activity", "-o", str(target)])
    text = target.read_text(encoding="utf-8")
    assert text.startswith("﻿") and "steps" in text.splitlines()[0]


@pytest.mark.parametrize("format", ["csv", "json"])
@pytest.mark.parametrize("empty", [False, True])
def test_sample_export_matches_previous_format(tmp_path, monkeypatch, capsys, format, empty):
    db = demo_module.demo_database()
    service = AnalyticsService(db, demo_module.DEMO_USER_ID)
    try:
        start, end = ("2000-01-01", "2000-01-01") if empty else ("2000-01-01", "2100-01-01")
        rows = service.get_heart_rate_samples(start, end)
        assert len(rows) == 0 if empty else len(rows) > 1024
        expected = _to_csv(rows) if format == "csv" else json.dumps(
            rows, ensure_ascii=False, indent=2, default=str,
        )
        # The raw export must use the snapshot, not the materializing query.
        monkeypatch.setattr(cli_module, "_open_service", lambda _: (service, "fixture"))
        monkeypatch.setitem(EXPORT_SOURCES, "heart_rate", lambda *_: pytest.fail("materialized raw samples"))
        monkeypatch.setitem(sys.modules, "mi_fitness_mcp.api", None)
        target = tmp_path / f"out.{format}"
        main(["export", "--demo", "--type", "heart_rate", "--format", format,
              "--start-date", start, "--end-date", end, "-o", str(target)])
        assert target.read_bytes() == expected.encode()
        assert f"已导出 {len(rows)} 条" in capsys.readouterr().err
    finally:
        db.close()


def test_interrupted_export_keeps_existing_file(tmp_path, monkeypatch):
    class BrokenCursor:
        def __init__(self):
            self.calls = 0

        def fetchmany(self, _):
            self.calls += 1
            if self.calls == 1:
                return [("2026-01-01", 60, "resting")]
            raise OSError("fixture read stopped")

    closed = []

    @contextmanager
    def snapshot(*_, **__):
        try:
            yield 2, BrokenCursor()
        finally:
            closed.append(True)

    service = SimpleNamespace(db=SimpleNamespace(export_rows=snapshot), user_id="fixture")
    monkeypatch.setattr(cli_module, "_open_service", lambda _: (service, None))
    target = tmp_path / "out.csv"
    target.write_bytes(b"previous export")
    with pytest.raises(OSError, match="fixture read stopped"):
        main(["export", "--type", "heart_rate", "-o", str(target)])
    assert target.read_bytes() == b"previous export"
    assert list(tmp_path.iterdir()) == [target]
    assert closed == [True]


def test_bad_date_exits_with_message_not_traceback(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["report", "--demo", "--start-date", "tomorrow", "--end-date", "2025-01-01"])
    assert exc.value.code == 1
    assert "YYYY-MM-DD" in capsys.readouterr().out


def test_cli_report_underflow_is_a_user_error(capsys, monkeypatch):
    monkeypatch.setattr(cli_module, "_open_service", lambda _: (None, "fixture"))
    with pytest.raises(SystemExit) as exc:
        main(["report", "--end-date", "0001-01-01"])
    assert exc.value.code == 1
    assert "报告日期" in capsys.readouterr().out


def test_write_export_supports_stdout_without_reconfigure(monkeypatch):
    import io

    stream = io.StringIO()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", stream)
        cli_module._write_export(iter(["[", "]"]), None)
    assert stream.getvalue() == "[]"


def test_dashboard_prints_bracketed_ipv6_url(capsys, monkeypatch):
    monkeypatch.setattr("uvicorn.run", lambda *_, **__: None)
    monkeypatch.setattr(cli_module, "_ensure_allowed_hosts_for_bind", lambda _: None)
    cli_module.cmd_dashboard(SimpleNamespace(host="::1", port=8321, no_browser=True))
    assert "http://[::1]:8321/" in capsys.readouterr().out


def test_doctor_expands_database_home_path(tmp_path, monkeypatch, capsys):
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from mi_fitness_mcp import build_commit, config
    from mi_fitness_mcp.storage import SCHEMA_VERSION

    db_path = tmp_path / "fixture.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA user_version = 9")
    before = db_path.read_bytes()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.json")
    config.save_config(config.Config(database_path=Path("~/fixture.db")))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda: pytest.fail("credentials read"))
    out = run(capsys, "doctor", "--offline")
    assert str(db_path) in out and f"构建提交：{build_commit()}" in out
    assert "当前数据库版本：v9" in out and f"目标数据库版本：v{SCHEMA_VERSION}" in out
    assert db_path.read_bytes() == before


def test_parser_covers_every_command_and_version():
    parser = build_parser()
    names = set(parser._subparsers._group_actions[0].choices)
    assert {"serve", "login", "setup", "doctor", "sync", "status", "overview", "report", "records",
            "gaps", "export", "api", "web", "dashboard"} <= names


def test_cli_login_and_setup_username_password_flows(tmp_path, monkeypatch, capsys):
    from mi_fitness_mcp import config as config_mod
    from mi_fitness_mcp.auth import password_login as pw_mod

    monkeypatch.setattr(config_mod, "get_config_path", lambda: tmp_path / "config.json")
    saved = {}
    monkeypatch.setattr("mi_fitness_mcp.auth.load_mi_fitness_token", lambda **_: (None, None))
    monkeypatch.setattr("mi_fitness_mcp.auth.save_mi_fitness_token", lambda u, t: saved.update(user_id=u, pass_token=t))
    monkeypatch.setattr("getpass.getpass", lambda _: "cli-secret-pw")

    async def session(adapter, uid, token):
        assert uid == "u-cli-9" and token == "pt-cli-9"
        adapter.pass_token = "verified"

    monkeypatch.setattr("mi_fitness_mcp.adapters.mi_fitness_cloud.MiFitnessCloudAdapter._login_with_token", session)

    async def fake_ok(username, password, **_):
        assert username == "alice@example.com" and password == "cli-secret-pw"
        return pw_mod.PasswordLoginResult(status="ok", user_id="u-cli-9", pass_token="pt-cli-9")

    monkeypatch.setattr(pw_mod, "login_with_password", fake_ok)
    main(["login", "--username", "alice@example.com", "--region", "sg"])
    out = capsys.readouterr().out
    assert "已连接" in out and "cli-secret-pw" not in out and "u-cli-9" not in out
    assert saved == {"user_id": "u-cli-9", "pass_token": "verified"}
    assert config_mod.load_config().region == "sg"

    # A non-interactive agent must not receive a one-time verification URL.
    async def fake_2fa(*_, **__):
        return pw_mod.PasswordLoginResult(
            status="verification_required",
            verification_url="https://account.xiaomi.com/pass/verify",
            message="需要二次验证",
        )

    monkeypatch.setattr(pw_mod, "login_with_password", fake_2fa)
    with pytest.raises(SystemExit) as exc:
        main(["setup", "--username", "alice@example.com", "--region", "cn"])
    assert exc.value.code == 1
    out2 = capsys.readouterr().out
    assert "二次验证" in out2 and "https://" not in out2 and "cli-secret-pw" not in out2

    # Only an interactive terminal opens the allowlisted URL. A fresh input is required.
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    opened, passwords = [], iter(["first-input", "second-input"])
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: opened.append(url) or True)
    monkeypatch.setattr("getpass.getpass", lambda _: next(passwords))

    import httpx

    jar = httpx.Cookies({"challenge": "fixture"})

    async def verify(username, password, **kwargs):
        if password == "first-input":
            return pw_mod.PasswordLoginResult(status="verification_required", continuation=jar,
                                              verification_url="https://account.xiaomi.com/pass/verify")
        assert password == "second-input" and kwargs.get("continuation") is jar
        return pw_mod.PasswordLoginResult(status="ok", user_id="u-cli-9", pass_token="pt-cli-9")

    monkeypatch.setattr(pw_mod, "login_with_password", verify)
    main(["login", "--username", "alice@example.com", "--region", "cn"])
    assert opened == ["https://account.xiaomi.com/pass/verify"]
    assert "https://" not in capsys.readouterr().out
    assert config_mod.load_config().region == "cn"

    async def fail_session(*_):
        raise RuntimeError("fixture")

    monkeypatch.setattr("mi_fitness_mcp.adapters.mi_fitness_cloud.MiFitnessCloudAdapter._login_with_token", fail_session)
    monkeypatch.setattr(pw_mod, "login_with_password", fake_ok)
    monkeypatch.setattr("getpass.getpass", lambda _: "cli-secret-pw")
    saved.clear()
    with pytest.raises(SystemExit, match="1"):
        main(["login", "--username", "alice@example.com", "--region", "sg"])
    assert not saved and config_mod.load_config().region == "cn"

    monkeypatch.setattr(pw_mod, "login_with_password", fake_2fa)
    monkeypatch.setattr("getpass.getpass", lambda _: "first-input")
    with pytest.raises(SystemExit, match="1"):
        main(["login", "--username", "alice@example.com", "--region", "cn", "--no-browser"])
    assert len(opened) == 1 and "https://account.xiaomi.com/pass/verify" in capsys.readouterr().out
    assert not saved


def test_database_offline_copy_round_trip_without_credentials(tmp_path, capsys):
    import sqlite3
    from contextlib import closing

    source, backup, restored = [tmp_path / name for name in ("src.db", "backup.db", "new.db")]
    db = _fresh(source)
    db.close()
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("INSERT INTO api_keys(key,user_id,pass_token,created_at) VALUES ('test', 'u', 'secret', 'now')")
        conn.execute("UPDATE daily_activity SET steps = 0, steps_recorded = NULL")
        cursors = conn.execute("SELECT * FROM sync_cursor ORDER BY user_id, data_type").fetchall()
        assert cursors
        conn.execute("INSERT INTO workouts (id,user_id,provider,source_type,workout_id,activity_type,start_at,end_at,duration_minutes) "
                     "SELECT 'extra',user_id,provider,source_type,workout_id,activity_type,start_at,end_at,duration_minutes FROM workouts LIMIT 1")
    before = json.loads(run(capsys, "database", "check", "--source", str(source)))
    assert before["possible_duplicate_groups"]["workouts"] == 1
    for action, src, dest in (("backup", source, backup), ("restore", backup, restored)):
        args = ("database", action, "--source", str(src), "--output", str(dest))
        result = json.loads(run(capsys, *args))
        assert result == {**before, "action": action}
        with pytest.raises(SystemExit):
            main(list(args))
        capsys.readouterr()
        with closing(sqlite3.connect(dest)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert not conn.execute("SELECT * FROM api_keys").fetchall()
            assert conn.execute("SELECT DISTINCT steps_recorded FROM daily_activity").fetchall() == [(None,)]
            assert conn.execute("SELECT * FROM sync_cursor ORDER BY user_id, data_type").fetchall() == cursors
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not sqlite")
    with pytest.raises(SystemExit):
        main(["database", "restore", "--source", str(bad), "--output", str(tmp_path / "partial.db")])
    assert not (tmp_path / "partial.db").exists()



def test_morning_brief_wake_date_and_missing_night(capsys, brief_demo):
    brief = json.loads(run(capsys, "brief", "--demo", "--morning"))
    assert brief["schema"] == "mi-fitness.brief.v1" and brief["generated_at"]
    anchor = date.fromisoformat(brief["morning"]["date"])
    sleep = brief["metrics"]["avg_sleep_minutes"]
    steps = brief["metrics"]["avg_daily_steps"]
    hr = brief["metrics"]["avg_resting_heart_rate"]
    assert sleep["date"] == anchor.isoformat()
    assert steps["date"] == hr["date"] == (anchor - timedelta(days=1)).isoformat()
    assert steps["baseline_mean"] is not None and steps["deviation_pct"] is not None
    assert "baseline_delta" in sleep and "stale" in hr and "anomalies" in brief["morning"]
    missing = json.loads(run(capsys, "brief", "--demo", "--morning", "--end-date", "2000-01-01"))
    assert missing["morning"]["anomalies"] == []
    for entry in missing["metrics"].values():
        assert entry["value"] is None and entry["quality"] == "empty" and not entry["stale"]
        assert entry["staleness_days"] is None
        assert entry["missing_days"] == 1


def test_morning_brief_open_wake_day_is_not_missing(capsys, tmp_path, monkeypatch, brief_demo):
    monkeypatch.setattr(demo_module, "demo_database", lambda: Database(tmp_path / "empty.db"))
    result = json.loads(run(capsys, "brief", "--demo", "--morning"))
    sleep = result["metrics"]["avg_sleep_minutes"]
    assert sleep["value"] is None and sleep["observed_days"] == sleep["missing_days"] == 0
    assert sleep["in_progress_days"] == 1 and sleep["denominator_days"] == 0
    assert sleep["sleep_scope"] == "main" and not result["morning"]["anomalies"]
    assert result["metrics"]["avg_daily_steps"]["missing_days"] == 1


@pytest.mark.parametrize("extra", [("--sleep-scope", "total"), ("--end-date", "2026-12-21", "--metrics", "steps")])
def test_morning_brief_rejects_unsupported_scope_or_future_anchor(capsys, brief_demo, extra):
    with pytest.raises(SystemExit) as exc:
        run(capsys, "brief", "--demo", "--morning", *extra)
    assert exc.value.code == 1 and "晨报" in capsys.readouterr().out


def test_brief_unattended_does_not_prompt_for_credentials(capsys, tmp_path, monkeypatch):
    from mi_fitness_mcp.security import WEB_CREDENTIALS

    def account(*, local_only):
        assert local_only and WEB_CREDENTIALS.get()
        return SimpleNamespace(timezone="UTC", database_path=tmp_path / "absent.db"), "fixture", None

    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", account)
    monkeypatch.setattr(cli_module, "_interactive_terminal", lambda: False)
    with pytest.raises(SystemExit):
        run(capsys, "brief")
    assert not WEB_CREDENTIALS.get()


def test_brief_calendar_and_invalid_zone(capsys, monkeypatch):
    monkeypatch.setenv("MI_FITNESS_TIMEZONE", "America/Los_Angeles")
    brief = json.loads(run(capsys, "brief", "--demo", "--days", "1", "--metrics", "steps"))
    assert brief["timezone"] == "America/Los_Angeles"
    assert brief["generated_at"][:10] == brief["period"]["end_date"]
    assert brief["metrics"]["avg_daily_steps"]["in_progress_days"] == 1
    monkeypatch.setenv("MI_FITNESS_TIMEZONE", "Invalid/Zone")
    with pytest.raises(SystemExit) as exc:
        run(capsys, "brief", "--demo")
    assert exc.value.code == 1 and "IANA" in capsys.readouterr().out


@pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
def test_proxy_admin_bind_warns_about_private_upstream(monkeypatch, capsys, host):
    monkeypatch.setenv("MI_FITNESS_ADMIN_VIA_PROXY", "1")
    monkeypatch.setenv("MI_FITNESS_API_KEY", "test-only")
    cli_module._ensure_allowed_hosts_for_bind(host)
    warning = capsys.readouterr().err
    assert "Host" in warning and "X-Forwarded-Proto" in warning
    assert "TLS" in warning and "禁止公网" in warning and "test-only" not in warning


def test_public_origin_requires_explicit_proxy_opt_in(monkeypatch):
    monkeypatch.setenv("MI_FITNESS_PUBLIC_ORIGIN", "https://fitness.example.org")
    monkeypatch.delenv("MI_FITNESS_ADMIN_VIA_PROXY", raising=False)
    with pytest.raises(ValueError, match="MI_FITNESS_ADMIN_VIA_PROXY"):
        cli_module._ensure_allowed_hosts_for_bind("127.0.0.1")


def test_offline_doctor_reports_pending_secrets_without_reading_credentials(tmp_path, monkeypatch, capsys, caplog):
    from mi_fitness_mcp import config
    from mi_fitness_mcp.api import _context
    from mi_fitness_mcp.storage.migrations import mark_secret_cleanup

    path = tmp_path / "pending.db"
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.json")
    config.save_config(config.Config(database_path=path))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_default_account", lambda: pytest.fail("credential access"))
    monkeypatch.setattr(_context, "load_api_key_secret", lambda _: pytest.fail("vault read"))
    monkeypatch.setattr(_context, "store_api_key_secret", lambda *_: False)
    db = Database(path)
    try:
        with db._write_connection() as conn:
            conn.execute("INSERT INTO api_keys(key,user_id,pass_token,created_at) VALUES(?,?,?,?)",
                         ("fixture-api-key", "fixture-user", "fixture-secret", "now"))
        _context._migrate_key_secrets(db)
        assert "1 条" in caplog.text and "凭据库" in caplog.text
        with db._write_connection() as conn:
            mark_secret_cleanup(conn)
        out = run(capsys, "doctor", "--offline")
        assert "待迁移凭据：1" in out and "WAL 清理待重试" in out
        assert "fixture-" not in out + caplog.text
        assert db.api_key_row("fixture-api-key")["pass_token"]
        monkeypatch.setattr(_context, "store_api_key_secret", lambda *_: True)
        _context._migrate_key_secrets(db)
        out = run(capsys, "doctor", "--offline")
        assert "待迁移凭据：0" in out and "WAL 清理待重试" not in out
        assert not db.api_key_row("fixture-api-key")["pass_token"]
    finally:
        db.close()


@pytest.mark.parametrize("state", ["connected", "unreachable", "missing"])
def test_doctor_exit_matches_session_without_health_requests(tmp_path, monkeypatch, capsys, state):
    from mi_fitness_mcp import auth, config
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

    monkeypatch.setattr("urllib.request.getproxies", lambda: {"https": "http://private-proxy"})
    cfg = config.Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "absent.db")
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.json")
    config.save_config(cfg)
    creds = (None, None) if state == "missing" else ("fixture-user", "fixture-token")
    monkeypatch.setattr(auth, "load_default_account", lambda: (cfg, *creds))

    async def login(*_):
        if state == "unreachable":
            raise RuntimeError("do not echo fixture-token")
        assert state == "connected"

    monkeypatch.setattr(MiFitnessCloudAdapter, "_login_with_token", login)
    monkeypatch.setattr(MiFitnessCloudAdapter, "_fetch_key", lambda *_: pytest.fail("health data requested"))
    if state == "connected":
        main(["doctor"])
    else:
        with pytest.raises(SystemExit) as exc:
            main(["doctor"])
        assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "代理配置" in out and "VPN" in out and "private-proxy" not in out
    assert ("已连接" in out) == (state == "connected")
    assert "fixture-user" not in out and "fixture-token" not in out
    assert not cfg.database_path.exists()


def test_sync_empty_window_is_not_an_unchanged_reading(tmp_path, monkeypatch, capsys):
    from mi_fitness_mcp import auth, config
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

    cfg = config.Config(mode="mi_fitness_cloud", region="cn", database_path=tmp_path / "samples.db")
    monkeypatch.setattr(auth, "load_default_account", lambda: (cfg, "fixture-user", "fixture-token"))

    async def login(*_):
        pass

    day = "2026-04-02"
    start = int(datetime.fromisoformat(f"{day}T00:00:00+08:00").timestamp())

    async def page(self, base, path, params):
        rows = []
        if params["key"] == "spo2" and params["start_time"] == start:
            rows.append({"time": params["start_time"], "zone_offset": 28800, "value": {"spo2": 97}})
        return {"data_list": rows, "has_more": False}

    monkeypatch.setattr(MiFitnessCloudAdapter, "_login_with_token", login)
    monkeypatch.setattr(MiFitnessCloudAdapter, "_request", page)
    cmd = ("sync", "--type", "spo2", "--start-date", day, "--end-date", day)
    assert "新增 1" in run(capsys, *cmd)
    same = run(capsys, *cmd)
    assert "未变 1" in same and "无可用记录" not in same
    empty = run(capsys, "sync", "--type", "spo2", "--start-date", "2026-04-03", "--end-date", "2026-04-03")
    assert "无可用记录，不代表测量值为 0" in empty and "（ok）" in empty
