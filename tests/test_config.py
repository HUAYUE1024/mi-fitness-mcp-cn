import os
import stat
import subprocess
import sys
from contextlib import contextmanager

import pytest

from mi_fitness_mcp import config
from mi_fitness_mcp.config import Config, load_config, save_config


def test_config_roundtrip(tmp_path, monkeypatch):
    config_file = tmp_path / "config.json"
    monkeypatch.setattr("mi_fitness_mcp.config.get_config_path", lambda: config_file)

    config = Config(mode="mi_fitness_cloud", region="ru")
    save_config(config)
    loaded = load_config()

    assert loaded.mode == "mi_fitness_cloud"
    assert loaded.region == "ru"
    assert loaded.database_path.name == "mi_fitness.db"


def test_save_config_fsyncs_and_leaves_old_file_if_replace_fails(tmp_path, monkeypatch):
    config_file = tmp_path / "config.json"
    monkeypatch.setattr(config, "get_config_path", lambda: config_file)
    save_config(Config(region="cn"))
    before = config_file.read_bytes()
    events = []
    monkeypatch.setattr(config.os, "fsync", lambda _fd: events.append("fsync"))

    def fail(_, destination):
        assert destination == config_file
        events.append("replace")
        raise OSError("fixture replace failed")

    monkeypatch.setattr(config.os, "replace", fail)
    with pytest.raises(OSError, match="fixture replace failed"):
        save_config(Config(region="sg"))
    assert events == ["fsync", "replace"]
    assert config_file.read_bytes() == before and list(tmp_path.iterdir()) == [config_file]


def test_config_lock_excludes_other_processes(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "get_config_path", lambda: path)
    lock_path = path.with_name("config.json.lock")
    script = """
import os
import sys
with open(sys.argv[1], "r+b") as handle:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("busy")
    else:
        print("acquired")
"""

    def probe():
        return subprocess.run(
            [sys.executable, "-c", script, str(lock_path)],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()

    with config.config_lock():
        assert probe() == "busy"
        if os.name != "nt":
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    assert probe() == "acquired"


def test_load_config_does_not_overwrite_setup_completed_while_waiting(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "get_config_path", lambda: path)

    @contextmanager
    def external_setup():
        save_config(Config(mode="mi_fitness_cloud", region="de"))
        yield

    monkeypatch.setattr(config, "config_lock", external_setup)
    assert load_config(initialize=False).mode == "not_configured" and not path.exists()
    assert load_config().region == "de"
    assert load_config().mode == "mi_fitness_cloud"
