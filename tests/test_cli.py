"""CLI smoke tests on demo data: every read-only command runs end to end and prints sensible output."""

import json
import sys
from contextlib import contextmanager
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


def _fresh(path):
    db = Database(path)
    demo_module.generate_demo_data(db, days=60)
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


def test_doctor_expands_database_home_path(tmp_path, monkeypatch):
    from pathlib import Path

    from mi_fitness_mcp import config

    db_path = tmp_path / "fixture.db"
    db_path.touch()
    opened = []

    def database(path):
        opened.append(path)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(config, "get_config_path", lambda: db_path)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(database_path=Path("~/fixture.db")))
    monkeypatch.setattr("mi_fitness_mcp.auth.load_mi_fitness_token", lambda: (None, None))
    monkeypatch.setattr("mi_fitness_mcp.storage.Database", database)
    cli_module.cmd_doctor(SimpleNamespace())
    assert opened == [db_path]


def test_parser_covers_every_command_and_version():
    parser = build_parser()
    names = set(parser._subparsers._group_actions[0].choices)
    assert {"serve", "setup", "doctor", "sync", "status", "overview", "report", "records",
            "gaps", "export", "api", "web", "dashboard"} <= names
