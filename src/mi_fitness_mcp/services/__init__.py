"""Lazy service exports to avoid pulling cloud/HTTP dependencies on read-only paths."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mi_fitness_mcp.services.query_service import QueryService
    from mi_fitness_mcp.services.sync_service import SyncService

__all__ = ["QueryService", "SyncService"]


def __getattr__(name: str) -> Any:
    if name == "QueryService":
        from mi_fitness_mcp.services.query_service import QueryService

        return QueryService
    if name == "SyncService":
        from mi_fitness_mcp.services.sync_service import SyncService

        return SyncService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
