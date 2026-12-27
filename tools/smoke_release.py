"""Release gate: use only the installed wheel and an isolated demo home."""

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from mcp.client import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

import mi_fitness_mcp
from mi_fitness_mcp.storage import SCHEMA_VERSION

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


def smoke_cli_entrypoints(home: Path, env: dict[str, str], installed: str) -> None:
    mod_res = subprocess.run(
        [sys.executable, "-I", "-m", "mi_fitness_mcp", "--version"],
        env=env, cwd=home, capture_output=True, text=True, check=True, timeout=15,
    )
    assert installed in mod_res.stdout, mod_res.stdout

    bin_dir = Path(sys.executable).parent
    script = bin_dir / ("mi-fitness-mcp.exe" if os.name == "nt" else "mi-fitness-mcp")
    assert script.is_file(), f"Installed console script missing: {script}"
    cli_res = subprocess.run(
        [str(script), "--version"],
        env=env, cwd=home, capture_output=True, text=True, check=True, timeout=15,
    )
    assert installed in cli_res.stdout, cli_res.stdout
    doctor = subprocess.run(
        [sys.executable, "-I", "-c", _DEMO_MAIN, "doctor", "--offline"],
        env=env, cwd=home, capture_output=True, encoding="utf-8", check=True, timeout=15,
    )
    assert mi_fitness_mcp.build_commit() in doctor.stdout and f"目标数据库版本：v{SCHEMA_VERSION}" in doctor.stdout
    brief = subprocess.run(
        [sys.executable, "-I", "-c", _DEMO_MAIN, "brief", "--demo", "--metrics", "steps"],
        env=env, cwd=home, capture_output=True, text=True, check=True, timeout=15,
    )
    assert set(json.loads(brief.stdout)["metrics"]) == {"avg_daily_steps"}
    print("PASS CLI: module, console script, doctor --offline, brief --demo", flush=True)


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
            match = re.search(r"/static/v/([a-f0-9]{12})/js/app\.js", html.text)
            assert html.headers["Content-Type"].startswith("text/html") and match is not None
            assert html.headers.get("Cache-Control") == "no-store"
            ver = match.group(1)
            ver_app = client.get(match.group(0), headers={"Accept-Encoding": "gzip"}).raise_for_status()
            assert ver_app.headers.get("Cache-Control") == "public, max-age=31536000, immutable"
            assert ver_app.headers.get("X-Asset-Version") == ver
            assert "script-src 'self'" in html.headers.get("Content-Security-Policy", "")
            for asset in (
                "/logo.svg",
                "/js/theme-init.js",
                "/css/tokens.css",
                "/css/base.css",
                "/css/layout.css",
                "/css/components.css",
                "/css/charts.css",
                "/js/views/overview.js",
                "/js/views/trends.js",
                "/js/views/sleep.js",
                "/js/views/insights.js",
                "/js/views/data.js",
                "/js/views/sync.js",
                "/js/views/access.js",
                "/js/views/report.js",
            ):
                r = client.get(f"/static/v/{ver}{asset}").raise_for_status()
                assert r.headers.get("Cache-Control") == "public, max-age=31536000, immutable"
                assert r.headers.get("X-Asset-Version") == ver
            stale = "0" * 12 if ver != "0" * 12 else "1" * 12
            assert client.get(f"/static/v/{stale}/js/app.js").status_code == 410
            assert client.head(f"/static/v/{ver}/js/app.js").status_code == 200
            app_js = client.get("/static/js/app.js", headers={"Accept-Encoding": "gzip"}).raise_for_status()
            assert app_js.headers.get("Content-Encoding") == "gzip"
            assert app_js.headers.get("Cache-Control") == "public, max-age=0, must-revalidate"
            vendor_js = client.get("/static/vendor/chart.umd.min.js", headers={"Accept-Encoding": "gzip"}).raise_for_status()
            assert vendor_js.headers.get("Content-Encoding") == "gzip"
            assert vendor_js.headers.get("Cache-Control") == "public, max-age=86400, immutable"
            info = client.get("/api/info").raise_for_status().json()
            assert info["version"] == installed and info["timezone"] == "UTC"
            assert info["schema_version"] == info["target_schema_version"] == SCHEMA_VERSION
            assert info["build_commit"] == mi_fitness_mcp.build_commit()
            assert client.get("/api/status").raise_for_status().json()["mode"] == "demo"
            overview = client.get("/api/overview", params={"date": window["end_date"]}).raise_for_status().json()
            assert overview["data"]["last_7_days"]["days_with_data"] > 0
            report = client.get("/api/report", params=window).raise_for_status().json()["data"]
            assert report["evidence"]["avg_daily_steps"]["coverage"]["observed_days"] > 0
            client.get("/static/js/views/report.js").raise_for_status()
            charts = client.get("/api/report", params={**window, "chart_metric": "all"}).raise_for_status().json()["data"]
            assert set(charts.pop("daily")) == {"steps", "workout_minutes", "avg_heart_rate", "sleep_minutes"}
            previous = charts.pop("previous_evidence")
            assert previous["avg_daily_steps"]["end_date"] == report["previous_period"]["end_date"]
            assert charts == report
            subset = client.get("/api/report", params={**window, "chart_metric": "all",
                                                       "metrics": "sleep,steps"}).raise_for_status().json()["data"]
            assert set(subset["previous_evidence"]) == set(subset["evidence"]) == {
                "avg_sleep_minutes", "avg_daily_steps", "total_steps", "days_with_activity",
            }
            fields = client.get("/api/coverage?include_fields=true&data_types=daily_activity").raise_for_status()
            assert fields.json()["data"][0]["field_counts"]["steps"] > 0
            dashboard = client.get("/api/dashboard", params=window).raise_for_status().json()["data"]
            assert dashboard["overview"] == overview["data"] and dashboard["report"] == report
            assert dashboard["series"]["steps"] and dashboard["evidence"]["steps"]["data_through"]
            params = {**window, "compact": "true"}
            compact = client.get("/api/dashboard", params=params).raise_for_status().json()["data"]
            assert compact["series"] == dashboard["series"] and compact["evidence"] == dashboard["evidence"]
            assert compact["report"]["metrics"] == {
                k: report["metrics"][k] for k in ("avg_daily_steps", "min_spo2", "avg_stress")
            }
            assert compact["personal"]["baseline"]["steps"] == dashboard["personal"]["baseline"]["steps"]
            sleep_sum = client.get("/api/sleep-summary", params={**window, "include_daily": "true"}).raise_for_status().json()["data"]
            assert isinstance(sleep_sum.get("daily"), list) and "stage_nights" in sleep_sum
            csv_export = client.get(
                "/api/export",
                params={**window, "data_type": "daily_activity", "format": "csv"},
            ).raise_for_status()
            assert csv_export.content.startswith(b"\xef\xbb\xbf") and b"steps" in csv_export.content
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    print("PASS demo Web/REST: HTML, gzip/cache headers, health, status, overview, report, full and compact bundles", flush=True)


async def smoke_mcp(home: Path, env: dict[str, str], installed: str, window: dict[str, str]) -> None:
    params = StdioServerParameters(command=sys.executable, args=["-I", "-c", _DEMO_MAIN, "serve", "--demo"], env=env, cwd=home)
    evidence_tools = {
        "get_health_overview": ({"date": window["end_date"]}, "avg_steps"),
        "get_period_report": ({**window, "chart_metric": "steps"}, "avg_daily_steps"),
        "query_metric_series": ({**window, "metric": "steps"}, "steps"),
    }
    extra_structured = {
        "get_personal_insights": {"end_date": window["end_date"]},
        "get_health_context": {"days": 7, "end_date": window["end_date"], "detail": "compact"},
        "query_workouts": {**window, "detail": "summary"},
        "get_sleep_summary": window,
        "get_heart_rate_summary": window,
        "get_personal_records": {"step_goal": 8000},
        "find_data_gaps": window,
    }
    async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
        assert (await client.initialize()).server_info.version == installed
        all_tools = (await client.list_tools()).tools
        assert all(t.annotations is not None for t in all_tools), "Every MCP tool must declare ToolAnnotations"
        schemas = {t.name: t.output_schema for t in all_tools}
        prompts = (await client.list_prompts()).prompts
        prompt_names = {p.name for p in prompts}
        assert {"morning_brief", "weekly_review", "sleep_audit", "training_load_check"}.issubset(prompt_names)
        got_prompt = await client.get_prompt("morning_brief", {"date": "2024-03-01"})
        assert got_prompt.messages and "get_health_context" in got_prompt.messages[0].content.text
        assert 'end_date="2024-02-29"' in got_prompt.messages[0].content.text
        for name, (args, metric) in evidence_tools.items():
            assert schemas.get(name), f"Missing output_schema for {name}"
            result = await client.call_tool(name, args)
            data = result.structured_content
            assert not result.is_error and data == json.loads(result.content[0].text)
            evidence = data["data"]["evidence"][metric]
            assert evidence["start_date"] == window["start_date"] and evidence["end_date"] == window["end_date"]
            assert evidence["coverage"]["observed_days"] > 0 and evidence["data_through"] and evidence["unit"]
            if name == "get_period_report":
                steps = data["data"]["daily"]["steps"]
                assert len(steps["current"]) == len(steps["previous"]) == 7
                assert sum(v is not None for v in steps["current"]) == evidence["coverage"]["observed_days"]
        for name, args in extra_structured.items():
            assert schemas.get(name), f"Missing output_schema for {name}"
            result = await client.call_tool(name, args)
            assert not result.is_error, f"{name} returned error: {result.content}"
            assert result.structured_content == json.loads(result.content[0].text)
        empty = await client.call_tool("query_metric_series", {
            "metric": "steps", "start_date": "2000-01-01", "end_date": "2000-01-02",
        })
        assert not empty.is_error and empty.structured_content == json.loads(empty.content[0].text)
        assert empty.structured_content["data"]["series"] == []

        # Strict parameter validation + unified isError=True.
        bad = await client.call_tool("query_heart_rate", {**window, "limit": 1.9})
        bad_payload = json.loads(bad.content[0].text)
        assert bad.is_error and bad_payload["status"] == "error" and bad_payload["error_code"] == "invalid_argument"

        # Cursor pagination + universal truncation signals.
        p1 = await client.call_tool("query_heart_rate", {**window, "limit": 2})
        d1 = json.loads(p1.content[0].text)["data"]
        assert not p1.is_error and d1["count"] == 2 and d1["truncated"] and d1["has_more"] and d1["next_cursor"]
        p2 = await client.call_tool("query_heart_rate", {**window, "limit": 2, "cursor": d1["next_cursor"]})
        d2 = json.loads(p2.content[0].text)["data"]
        assert not p2.is_error and d2["count"] == 2 and d2["samples"][0]["timestamp"] != d1["samples"][0]["timestamp"]
    print("PASS real stdio MCP: validation isError, cursor pagination, valid empty result", flush=True)

    agent = StdioServerParameters(command=sys.executable, args=[*params.args, "--agent"], env=env, cwd=home)
    async with asyncio.timeout(30), stdio_client(agent) as streams, ClientSession(*streams) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        assert len(tools) == 6 and all(t.annotations.read_only_hint and t.output_schema for t in tools)
        prompt = await client.get_prompt("annual_review", {"year": window["end_date"][:4]})
        annual = prompt.messages[0].content.text
        assert "get_period_report(" in annual and "get_annual_report" not in annual and "save_html" not in annual
        report_tool = next(t for t in tools if t.name == "get_period_report")
        hint = report_tool.input_schema["properties"]["chart_metric"]["description"]
        assert "31" in hint and "366" not in hint and "query_metric_series" in hint
        for name, args in (
            ("get_data_coverage", {"include_fields": True}),
            ("get_anomalies", {"days": 7, "metrics": ["sleep"]}),
            ("get_health_context", {**window, "metrics": ["steps"], "compare": "none"}),
            ("get_personal_insights", {"end_date": window["end_date"]}),
            ("get_period_report", {**window, "chart_metric": "sleep_minutes"}),
            ("query_metric_series", {**window, "metric": "steps"}),
        ):
            response = await client.call_tool(name, args)
            assert not response.is_error and response.content[0].text.startswith("demo ")
            if name == "query_metric_series":
                text = response.content[0].text
                assert all(f"{day}=" in text for day in window.values()) and " steps" in text
            if name == "get_data_coverage":
                runtime = response.structured_content["data"]["runtime"]
                assert runtime == {"version": installed, "build_commit": mi_fitness_mcp.build_commit()}
            if name == "get_health_context":
                data = response.structured_content["data"]
                assert set(data["metrics"]) == {"steps"} and "baseline_period" not in data
                assert "quality=" in response.content[0].text and "data_through=" in response.content[0].text
            if name == "get_anomalies":
                assert "stale" in response.structured_content["data"]["evidence"]["sleep"]
            if name == "get_period_report":
                assert set(response.structured_content["data"]["metrics"]) == {"avg_sleep_minutes"}
            assert response.structured_content["data_mode"] == "demo"
        empty = await client.call_tool("get_data_coverage", {
            "data_types": ["heart_rate"], "start_date": "1900-01-01", "end_date": "1900-01-07",
        })
        assert not empty.is_error and empty.structured_content["data"]["coverage"][0]["record_count"] == 0
        assert empty.structured_content["data"]["evidence"]["heart_rate"]["sync"]["status"] == "unknown"
        bundle = await client.call_tool("get_health_context", {
            **window, "metrics": ["workouts", "heart_rate"], "compare": "none",
        })
        evidence = bundle.structured_content["data"]["evidence"]
        assert not bundle.is_error and "按有效日" in bundle.content[0].text
        assert "field_coverage" in evidence["workouts"]["fields"]["workout_kcal"]
        assert evidence["heart_rate"]["weighting"] == "day"
        trend = await client.call_tool("query_metric_series", {
            **window, "metric": "resting_heart_rate", "granularity": "week",
        })
        assert trend.structured_content["data"]["evidence"]["resting_heart_rate"]["weighting"] == "day"
        assert not trend.is_error and "按有效日等权" in trend.content[0].text
        assert (await client.call_tool("query_workouts", window)).is_error
        assert (await client.call_tool("sync_data", {})).is_error
        assert (await client.call_tool("sync_recent", {})).is_error
    print("PASS agent stdio: 6 read-only tools, structured results + short text, direct sync blocked; CLI brief", flush=True)


def smoke_qr(home: Path, env: dict[str, str]) -> None:
    # Exercise the installed HTTPX SOCKS transport constructor, intercepting every
    # request before any network I/O. No configured account or OS keyring needed.
    check = """
import httpx
import asyncio
from types import SimpleNamespace
from unittest.mock import patch
from mi_fitness_mcp.api import _auth

async def fake(self, request, **kwargs):
    assert request.url.host == "account.xiaomi.com" and "deviceId=" in request.headers["cookie"]
    if request.url.path == "/qr":
        return httpx.Response(200, request=request, content=b"demo")
    if request.url.path == "/poll":
        return httpx.Response(200, request=request, json={"code": 1})
    return httpx.Response(200, request=request, json={
        "dc": "cn", "qr": "https://account.xiaomi.com/qr", "lp": "https://account.xiaomi.com/poll",
    })

async def run():
    state = SimpleNamespace(demo=False, qr_sessions={})
    req = SimpleNamespace(app=SimpleNamespace(state=state))
    with patch.object(httpx.AsyncClient, "send", fake), patch.object(_auth, "_login_device_id", return_value="demo"):
        ticket = await _auth.qr_start(req)
        token = ticket["qr_token"]
        assert (await _auth.qr_poll(token, req))["status"] == "waiting"
        await _auth._close_qr(state.qr_sessions[token])

asyncio.run(run())
"""
    isolated = {k: v for k, v in env.items() if not k.lower().endswith("_proxy")}
    isolated["ALL_PROXY"] = "socks5://127.0.0.1:1"
    isolated["MI_FITNESS_SECRET_KEY"] = "offline-smoke-fixture"
    subprocess.run([sys.executable, "-I", "-c", check], env=isolated, cwd=home, check=True, timeout=15)
    print("PASS installed SOCKS QR start/poll (mock, offline)", flush=True)


def main() -> None:
    assert sys.prefix != sys.base_prefix and Path(mi_fitness_mcp.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), (
        "Install the release wheel (not an editable source checkout) in a clean venv"
    )
    installed = version("mi-fitness-mcp")
    assert installed == mi_fitness_mcp.__version__
    if os.environ.get("GITHUB_SHA"):
        assert mi_fitness_mcp.build_commit() == os.environ["GITHUB_SHA"]
    end = datetime.now(UTC).date()
    window = {"start_date": (end - timedelta(days=6)).isoformat(), "end_date": end.isoformat()}
    with TemporaryDirectory(prefix="mi-fitness-wheel-", ignore_cleanup_errors=True) as tmp:
        home = Path(tmp).resolve()
        env = demo_env(home)
        smoke_cli_entrypoints(home, env, installed)
        smoke_web(home, env, installed, window)
        smoke_qr(home, env)
        asyncio.run(smoke_mcp(home, env, installed, window))
    print(f"PASS installed wheel {installed}")


if __name__ == "__main__":
    main()
