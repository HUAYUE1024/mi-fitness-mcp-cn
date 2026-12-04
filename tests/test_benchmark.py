"""Negative control for the real benchmark comparison entry point."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_extended_comparison_exits_nonzero_on_contract_mismatches(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import benchmark
    import benchmark_extended

    baseline = tmp_path / "baseline.json"
    before = {
        "mcp_stdio": {"schema_sha256": "schema-before"},
        "http": {"all_export_hashes": {"heart_rate_csv": "csv-before"}},
    }
    baseline.write_text(json.dumps({"cold_start": {}, "extended": before}), encoding="utf-8")
    after = {
        "mcp_stdio": {"schema_sha256": "schema-after"},
        "http": {"all_export_hashes": {"heart_rate_csv": "csv-after"}},
    }

    async def mocked(*_a, **_kw):
        return {}

    monkeypatch.setattr(sys, "argv", ["benchmark.py", "--extended", "--compare", str(baseline)])
    monkeypatch.setattr(benchmark, "measure_cold_start", lambda **_: {})
    monkeypatch.setattr(benchmark, "_seed_realistic_db", lambda *_a, **_kw: (
        SimpleNamespace(close=lambda: None), "2025-01-01", "2025-02-01",
    ))
    monkeypatch.setattr(benchmark, "_benchmark_mcp_tools", mocked)
    monkeypatch.setattr(benchmark, "_benchmark_cloud_mock", mocked)
    monkeypatch.setattr(benchmark_extended, "measure_extended", lambda *_: after)
    with pytest.raises(SystemExit, match="MCP schema SHA-256.*HTTP export SHA-256") as exc:
        benchmark.main()
    assert exc.value.code
    benchmark_extended.verify_extended_compatibility(before, before)
