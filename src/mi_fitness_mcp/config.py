"""Configuration management for Mi Fitness MCP."""

import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from platformdirs import user_config_dir, user_data_dir, user_log_dir
from pydantic import BaseModel, ConfigDict, Field

from mi_fitness_mcp.security import file_lock

_CONFIG_LOCK = threading.Lock()


def _default_database_path() -> Path:
    return Path(user_data_dir("mi-fitness-mcp")) / "mi_fitness.db"


def _default_logs_path() -> Path:
    return Path(user_log_dir("mi-fitness-mcp")) / "mi_fitness.log"


class Config(BaseModel):
    mode: Literal["mi_fitness_cloud", "not_configured"] = "not_configured"
    region: str = "ru"
    login_device_id: str | None = Field(default=None, pattern=r"^[0-9A-F]{16}$")
    timezone: str = Field(default="UTC")
    database_path: Path = Field(default_factory=_default_database_path)
    logs_path: Path = Field(default_factory=_default_logs_path)
    auto_sync_on_start: bool = True
    stale_after_minutes: int = 60
    # Deprecated compatibility key: raw upstream payloads are never persisted to SQLite
    # (structured intraday samples are stored in deduplicated activity_samples instead).
    store_raw_payloads: bool = Field(default=False, exclude=True)
    default_lookback_days: int = Field(default=30, ge=1, le=3650)
    sync_chunk_days: int = Field(default=7, ge=1, le=90)
    http_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    request_retries: int = Field(default=3, ge=1, le=10)
    health_check_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    sync_type_timeout_seconds: float = Field(default=180.0, gt=0, le=3600)
    max_pages: int = Field(default=200, ge=1, le=5000)

    model_config = ConfigDict(arbitrary_types_allowed=True)


def get_config_dir() -> Path:
    config_dir = Path(user_config_dir("mi-fitness-mcp"))
    with suppress(OSError):
        config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


@contextmanager
def config_lock(*, read_only_fallback: bool = False) -> Iterator[None]:
    """Serialize default-account changes. Acquire before accessing the credential vault."""
    with _CONFIG_LOCK, file_lock(
        get_config_path().with_name("config.json.lock"), read_only_fallback=read_only_fallback
    ):
        yield


def load_config(*, initialize: bool = True) -> Config:
    """Use initialize=False for reads while already holding config_lock()."""
    config_path = get_config_path()
    if not config_path.exists():
        config = Config()
        if not initialize:
            return config
        with suppress(OSError), config_lock():
            if not config_path.exists():
                save_config(config)
                return config
        if not config_path.exists():
            return config

    with open(config_path, encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("配置文件内容必须是 JSON 对象")

    if "database_path" in data and isinstance(data["database_path"], str):
        data["database_path"] = Path(data["database_path"])
    if "logs_path" in data and isinstance(data["logs_path"], str):
        data["logs_path"] = Path(data["logs_path"])

    return Config(**data)


def save_config(config: Config) -> None:
    config_path = get_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)

    data = config.model_dump()
    data["database_path"] = str(data["database_path"])
    data["logs_path"] = str(data["logs_path"])

    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=config_path.parent, prefix=".config-", suffix=".tmp",
            encoding="utf-8", delete=False,
        ) as f:
            temporary = Path(f.name)
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(temporary, config_path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
