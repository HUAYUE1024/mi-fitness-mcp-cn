"""Release gate: use only the installed wheel and an isolated demo home."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from datetime import date, timedelta
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from mcp.client import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

import mi_fitness_mcp

# Check the actual demo paths before the installed CLI can open any files.
_DEMO_MAIN = """
import os
from pathlib import Path
from platformdirs import user_config_dir, user_data_dir, user_log_dir

home = Path(os.environ['MIFITNESS_SMOKE_HOME']).resolve()
for directory in (user_config_dir, user_data_dir, user_log_dir):
    if not Path(directory('mi-fitness-mcp')).resolve().is_relative_to(home):
        raise SystemExit('Demo paths did not resolve inside the smoke directory')
from mi_fitness_mcp.main import main
main()
"""


def demo_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("MI_FITNESS_")}
    env.update(
        HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
        XDG_CONFIG_HOME=str(home / "config"), XDG_DATA_HOME=str(home / "data"),
        XDG_STATE_HOME=str(home / "state"), MIFITNESS_SMOKE_HOME=str(home),
    )
    return env


def smoke_web(home: Path, env: dict[str, str], installed: str, window: dict[str, str]) -> None:
    # ponytail: reserve a loopback port, then let the actual CLI bind it; use an inherited
    # socket if competing local processes ever make this startup check flaky.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = [sys.executable, "-I", "-c", _DEMO_MAIN, "dashboard", "--demo", "--no-browser",
               "--host", "127.0.0.1", "--port", str(port)]
    with (
        subprocess.Popen(command, env=env, cwd=home, stdout=subprocess.DEVNULL) as proc,
        httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False) as client,
    ):
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"Demo dashboard exited with {proc.returncode}")
                try:
                    if client.get("/healthz").raise_for_status().json() == {"status": "ok"}:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("Demo dashboard did not start")
            html = client.get("/", headers={"Accept": "text/html"}).raise_for_status()
            assert html.headers["Content-Type"].startswith("text/html") and "/static/js/app.js" in html.text
            client.get("/static/js/app.js").raise_for_status()
            assert client.get("/api/info").raise_for_status().json()["version"] == installed
            assert client.get("/api/status").raise_for_status().json()["mode"] == "demo"
            overview = client.get("/api/overview", params={"date": window["end_date"]}).raise_for_status().json()
            assert overview["data"]["last_7_days"]["days_with_data"] > 0
            report = client.get("/api/report", params=window).raise_for_status().json()["data"]
            assert report["evidence"]["avg_daily_steps"]["coverage"]["observed_days"] > 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    print("PASS demo Web/REST: dashboard HTML and asset, health, status, overview and report", flush=True)


async def smoke_mcp(home: Path, env: dict[str, str], installed: str, window: dict[str, str]) -> None:
    params = StdioServerParameters(command=sys.executable, args=["-I", "-c", _DEMO_MAIN, "serve", "--demo"], env=env, cwd=home)
    tools = {
        "get_health_overview": ({"date": window["end_date"]}, "avg_steps"),
        "get_period_report": (window, "avg_daily_steps"),
        "query_metric_series": ({**window, "metric": "steps"}, "steps"),
    }
    async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
        assert (await client.initialize()).server_info.version == installed
        schemas = {t.name: t.output_schema for t in (await client.list_tools()).tools}
        for name, (args, metric) in tools.items():
            assert schemas.get(name)
            result = await client.call_tool(name, args)
            data = result.structured_content
            assert not result.is_error and data == json.loads(result.content[0].text)
            evidence = data["data"]["evidence"][metric]
            assert evidence["start_date"] == window["start_date"] and evidence["end_date"] == window["end_date"]
            assert evidence["coverage"]["observed_days"] > 0 and evidence["data_through"] and evidence["unit"]
        empty = await client.call_tool("query_metric_series", {
            "metric": "steps", "start_date": "2000-01-01", "end_date": "2000-01-02",
        })
        assert not empty.is_error and empty.structured_content == json.loads(empty.content[0].text)
        assert empty.structured_content["data"]["series"] == []
    print("PASS real stdio MCP: 3 structured tools match compatible text; valid empty result", flush=True)


def main() -> None:
    assert sys.prefix != sys.base_prefix and Path(mi_fitness_mcp.__file__).resolve().is_relative_to(sys.prefix), (
        "Install the release wheel (not an editable source checkout) in a clean venv"
    )
    installed = version("mi-fitness-mcp")
    assert installed == mi_fitness_mcp.__version__
    end = date.today()
    window = {"start_date": (end - timedelta(days=6)).isoformat(), "end_date": end.isoformat()}
    with TemporaryDirectory(prefix="mi-fitness-wheel-", ignore_cleanup_errors=True) as tmp:
        home = Path(tmp).resolve()
        env = demo_env(home)
        smoke_web(home, env, installed, window)
        asyncio.run(smoke_mcp(home, env, installed, window))
    print(f"PASS installed wheel {installed}")


if __name__ == "__main__":
    main()
