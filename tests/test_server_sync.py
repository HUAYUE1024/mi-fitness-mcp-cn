import asyncio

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
    assert await server._run_sync_data({}) == {"status": "error", "error": "Not connected"}


@pytest.mark.parametrize("credentials_fail", [False, True])
async def test_non_demo_startup_resets_stale_state_and_closes_db_after_failure(monkeypatch, credentials_fail):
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

    def load_token():
        if credentials_fail:
            raise RuntimeError("credential lookup failed")
        return "fixture", "sample"

    @asynccontextmanager
    async def stdio_server():
        raise RuntimeError("stdio setup failed")
        yield

    for name, stale in {
        "demo_mode": True, "adapter": object(), "sync_service": object(), "db": None,
        "query_service": None, "config": None, "_query_pool": None, "sync_tasks": {},
    }.items():
        monkeypatch.setattr(server, name, stale)
    monkeypatch.setattr(config, "load_config", lambda: config.Config(mode="mi_fitness_cloud"))
    monkeypatch.setattr(storage, "Database", Database)
    monkeypatch.setattr(auth, "load_mi_fitness_token", load_token)
    monkeypatch.setattr(mi_fitness_cloud, "MiFitnessCloudAdapter", Adapter)
    monkeypatch.setattr(mcp.server.stdio, "stdio_server", stdio_server)
    with pytest.raises(RuntimeError, match="credential lookup failed" if credentials_fail else "stdio setup failed"):
        await server.main()
    assert closed == (["db"] if credentials_fail else ["adapter", "db"])
