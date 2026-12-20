import asyncio
import json
from types import SimpleNamespace

import pytest

from mi_fitness_mcp import server


@pytest.mark.asyncio
async def test_background_sync_can_be_polled(monkeypatch):
    server.sync_tasks.clear()

    async def fake_run(arguments, sync_id=None):
        await asyncio.sleep(0)
        return {"status": "ok", "sync_id": sync_id, "records_added": 1}

    monkeypatch.setattr(server, "_run_sync_data", fake_run)
    accepted = await server._handle_sync_data({"background": True})
    assert accepted["status"] == "accepted"
    await asyncio.sleep(0.01)
    state = server._handle_get_sync_status({"sync_id": accepted["sync_id"]})
    assert state["status"] == "ok"
    assert state["records_added"] == 1
    assert "task" not in state


def test_unknown_background_sync_id():
    assert server._handle_get_sync_status({"sync_id": "missing"})["status"] == "error"


async def test_sync_tool_marks_incomplete_or_partial_result_as_error_but_keeps_evidence(monkeypatch):
    monkeypatch.setattr(server, "demo_mode", False)
    monkeypatch.setattr(server, "sync_tasks", {})
    monkeypatch.setattr(server, "sync_active", False)
    for status in ("incomplete", "partial", "ok"):
        payload = {"status": status, "results": []} if status == "ok" else {
            "status": status, "results": [{"error_code": "incomplete_page"}],
        }

        async def finish(_arguments, result=payload):
            return result

        monkeypatch.setattr(server, "_run_sync_data", finish)
        server.sync_tasks["fixture"] = payload
        for name, arguments in (("sync_data", {}), ("get_sync_status", {"sync_id": "fixture"})):
            result = await server._on_call_tool(None, SimpleNamespace(name=name, arguments=arguments))
            assert result.is_error == (status != "ok")
            assert json.loads(result.content[0].text) == payload


@pytest.mark.asyncio
async def test_second_background_sync_is_rejected_while_queued(monkeypatch):
    server.sync_tasks.clear()
    gate = asyncio.Event()

    async def fake_run(arguments, sync_id=None):
        await gate.wait()
        return {"status": "ok", "sync_id": sync_id}

    monkeypatch.setattr(server, "_run_sync_data", fake_run)
    first = await server._handle_sync_data({"background": True})
    task = server.sync_tasks[first["sync_id"]]["task"]
    second = await server._handle_sync_data({"background": True})
    assert first["status"] == "accepted"
    assert second["status"] == "error"
    gate.set()
    await task


@pytest.mark.parametrize("queued", [False, True])
async def test_connection_status_skips_health_check_during_sync(monkeypatch, queued):
    class Adapter:
        last_error = None
        last_health_check_at = None

        def is_connected(self):
            return True

        def get_available_data_types(self):
            return []

        async def health_check(self):
            raise AssertionError("health check must not run while syncing")

    class Service:
        sync_in_progress = not queued

    class Config:
        mode = "mi_fitness_cloud"
        region = "cn"
        health_check_timeout_seconds = 1

    monkeypatch.setattr(server, "adapter", Adapter())
    monkeypatch.setattr(server, "sync_service", Service())
    monkeypatch.setattr(server, "config", Config())
    monkeypatch.setattr(server, "db", None)
    monkeypatch.setattr(server, "sync_active", queued)
    result = await server._handle_get_connection_status()
    assert result["connected"] is True and result["sync_in_progress"] is True


async def test_sync_connect_failure_uses_message_when_last_error_is_none(monkeypatch):
    class Adapter:
        last_error = None

        def is_connected(self):
            return False

        async def connect(self):
            return False

    monkeypatch.setattr(server, "adapter", Adapter())
    monkeypatch.setattr(server, "sync_service", object())
    assert await server._run_sync_data({}) == {
        "status": "error",
        "error": "Not connected",
        "error_code": "connection_failed",
        "retryable": True,
    }


@pytest.mark.parametrize(("credentials_fail", "materialize_cloud"), [(False, False), (False, True), (True, False)])
async def test_non_demo_startup_resets_stale_state_and_closes_db_after_failure(
    monkeypatch, credentials_fail, materialize_cloud
):
    from contextlib import asynccontextmanager

    import mcp.server.stdio

    from mi_fitness_mcp import auth, config, storage
    from mi_fitness_mcp.adapters import mi_fitness_cloud

    closed = []

    class Database:
        def __init__(self, path):
            assert server.demo_mode is False and server.adapter is None and server.sync_service is None

        def close(self):
            closed.append("db")

    class Adapter:
        def __init__(self, **kwargs):
            pass

        def get_user_id(self):
            return "fixture"

        async def close(self):
            closed.append("adapter")
            raise RuntimeError("adapter cleanup failed")

    def load_default():
        if credentials_fail:
            raise RuntimeError("credential lookup failed")
        return config.Config(mode="mi_fitness_cloud"), "fixture", "sample"

    @asynccontextmanager
    async def stdio_server():
        if materialize_cloud:
            server._ensure_cloud_services()
        raise RuntimeError("stdio setup failed")
        yield

    for name, stale in {
        "demo_mode": True, "adapter": object(), "sync_service": object(), "db": None,
        "query_service": None, "config": None, "_query_pool": None, "sync_tasks": {},
    }.items():
        monkeypatch.setattr(server, name, stale)
    monkeypatch.setattr(storage, "Database", Database)
    monkeypatch.setattr(auth, "load_default_account", load_default)
    monkeypatch.setattr(mi_fitness_cloud, "MiFitnessCloudAdapter", Adapter)
    monkeypatch.setattr(mcp.server.stdio, "stdio_server", stdio_server)
    with pytest.raises(RuntimeError, match="credential lookup failed" if credentials_fail else "stdio setup failed"):
        await server.main()
    expected = [] if credentials_fail else (["adapter", "db"] if materialize_cloud else ["db"])
    assert closed == expected


@pytest.mark.asyncio
async def test_cancel_sync_stops_active_background_job(monkeypatch):
    server.sync_tasks.clear()
    server.sync_active = False
    started, gate = asyncio.Event(), asyncio.Event()

    async def fake_run(arguments, sync_id=None):
        started.set()
        await gate.wait()
        return {"status": "ok", "sync_id": sync_id}

    monkeypatch.setattr(server, "_run_sync_data", fake_run)
    accepted = await server._handle_sync_data({"background": True})
    await asyncio.wait_for(started.wait(), 3)
    cancelled = await server._handle_cancel_sync({"sync_id": accepted["sync_id"]})
    assert cancelled["status"] == "ok" and cancelled["cancelled"] is True
    assert server.sync_tasks[accepted["sync_id"]]["status"] == "cancelled"
    assert server.sync_active is False
