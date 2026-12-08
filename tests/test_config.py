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
