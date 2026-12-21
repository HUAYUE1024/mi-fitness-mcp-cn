"""Unified FastAPI web dashboard launcher (replaces the legacy Flask reverse proxy).

The web dashboard and REST API now run in the same FastAPI process on a single port
(default 8321), eliminating Flask as a dependency and removing the extra reverse-proxy hop.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI

from mi_fitness_mcp.api import PACKAGE_DIR, WEB_ASSETS_DIR, app

DEFAULT_ASSETS_DIR = WEB_ASSETS_DIR


def create_app(
    *,
    demo: bool | None = None,
    api_key: str | None = None,
    admin_key: str | None = None,
    assets_dir: Path | str | None = None,
) -> FastAPI:
    """Return the unified FastAPI application serving both the dashboard and REST API."""
    if demo is not None:
        os.environ["MI_FITNESS_DEMO"] = "1" if demo else "0"
    if api_key is not None:
        os.environ["MI_FITNESS_API_KEY"] = api_key
    if admin_key is not None:
        os.environ["MI_FITNESS_ADMIN_KEY"] = admin_key
    _ = assets_dir  # Static assets live under WEB_ASSETS_DIR and are mounted on `app`.
    return app


def run_server(
    host: str = "127.0.0.1",
    port: int = 8321,
    *,
    demo: bool = False,
) -> None:
    """Start the unified FastAPI dashboard + REST API server."""
    import uvicorn

    from .main import _ensure_allowed_hosts_for_bind

    if demo:
        os.environ["MI_FITNESS_DEMO"] = "1"
    _ensure_allowed_hosts_for_bind(host)
    uvicorn.run("mi_fitness_mcp.api:app", host=host, port=port, access_log=False, proxy_headers=False)


__all__ = ["DEFAULT_ASSETS_DIR", "PACKAGE_DIR", "app", "create_app", "run_server"]
