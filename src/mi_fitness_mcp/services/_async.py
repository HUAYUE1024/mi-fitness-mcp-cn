"""Small asyncio helpers shared without pulling sync/adapter modules at import time."""

from __future__ import annotations

import asyncio
from typing import TypeVar

_T = TypeVar("_T")


async def _finish_worker_on_cancel(work: asyncio.Future[_T]) -> _T:
    """Drain a non-preemptible worker before the caller relinquishes its resources."""
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue  # A second cancellation must not release ownership early.
            except Exception:
                break
        if not work.cancelled():
            work.exception()
        raise
