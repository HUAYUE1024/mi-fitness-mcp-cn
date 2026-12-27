"""Offline packaging, Docker, and CI/CD configuration invariants."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import mi_fitness_mcp

ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_modern_packaging_and_sdist_exclusions():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]

    assert "version" in project.get("dynamic", [])
    assert "readme" in project.get("dynamic", [])
    assert "version" not in project
    assert "readme" not in project
    assert project["license"] == "MIT"
    assert "LICENSE" in project["license-files"]
    assert "src/mi_fitness_mcp/web_assets/static/vendor/CHARTJS-LICENSE.md" in project["license-files"]
    assert "License :: OSI Approved :: MIT License" not in project.get("classifiers", [])
    assert project["scripts"]["mi-fitness-mcp"] == "mi_fitness_mcp.main:main"

    extras = project["optional-dependencies"]
    assert extras["web"] == ["mi-fitness-mcp[api]"]
    assert extras["all"] == ["mi-fitness-mcp[api]"]

    hatch = data["tool"]["hatch"]
    assert hatch["version"]["path"] == "src/mi_fitness_mcp/__init__.py"
    assert hatch["metadata"]["hooks"]["custom"]["path"] == "hatch_build.py"
    assert hatch["build"]["targets"]["wheel"]["core-metadata-version"] == "2.4"
    assert hatch["build"]["targets"]["sdist"]["core-metadata-version"] == "2.4"
    sdist_exclude = set(hatch["build"]["targets"]["sdist"]["exclude"])
    assert {"/.github", "/docs/images", "/Dockerfile", "/docker-compose.yml"} <= sdist_exclude


def test_package_structure_and_python_m_entrypoint():
    assert (ROOT / "src" / "mi_fitness_mcp" / "__main__.py").is_file()
    assert (ROOT / "src" / "mi_fitness_mcp" / "adapters" / "__init__.py").is_file()

    proc = subprocess.run(
        [sys.executable, "-m", "mi_fitness_mcp", "--version"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert mi_fitness_mcp.__version__ in proc.stdout


def test_docker_and_compose_hardening_and_layer_caching():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.startswith("# syntax=docker/dockerfile:1")
    assert "python:3.12-slim-bookworm" in dockerfile
    assert "python -m venv --without-pip /opt/venv" in dockerfile
    assert "python -m pip --python /opt/venv/bin/python install" in dockerfile
    assert "pip install --python" not in dockerfile
    assert "compileall" in dockerfile
    assert "chmod 0700 /data" in dockerfile
    assert "http.client" in dockerfile and "r.status == 200" in dockerfile

    smoke = (ROOT / "tools" / "smoke_release.py").read_text(encoding="utf-8")
    assert "Path(sys.executable).resolve()" not in smoke
    assert "Path(sys.executable).parent" in smoke
    assert "Path(sys.prefix).resolve()" in smoke

    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    non_comment = [line.strip() for line in dockerignore if line.strip() and not line.strip().startswith("#")]
    assert non_comment[0] == "*"
    assert "!src/**" in non_comment

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for required in ("init: true", "read_only: true", "cap_drop:", "no-new-privileges:true"):
        assert required in compose


def test_github_workflows_and_dependabot_modernization():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    pub = (ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    dep = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")

    for text in (ci, pub):
        assert "permissions:" in text
        assert "twine check --strict" in text
        assert "SOURCE_DATE_EPOCH" in text
        assert 'test "${#sdist_dirs[@]}" -eq 1' in text
        for legacy in (
            "actions/upload-artifact@v4",
            "actions/download-artifact@v4",
            "docker/setup-qemu-action@v3",
            "docker/setup-buildx-action@v3",
            "docker/login-action@v3",
            "docker/metadata-action@v5",
            "docker/build-push-action@v6",
        ):
            assert legacy not in text

    assert "RELEASE_TAG" in pub
    assert "sbom: true" in pub
    assert "provenance: mode=max" in pub
    assert "github-actions" in dep and "docker" in dep and "pip" in dep


def test_pypi_readme_hook_absolutizes_relative_assets_and_links(monkeypatch):
    import runpy
    from types import ModuleType

    for mod_name, attr in (
        ("hatchling", None),
        ("hatchling.builders", None),
        ("hatchling.builders.hooks", None),
        ("hatchling.builders.hooks.plugin", None),
        ("hatchling.builders.hooks.plugin.interface", "BuildHookInterface"),
        ("hatchling.metadata", None),
        ("hatchling.metadata.plugin", None),
        ("hatchling.metadata.plugin.interface", "MetadataHookInterface"),
    ):
        if mod_name not in sys.modules:
            stub = ModuleType(mod_name)
            if attr:
                setattr(stub, attr, object)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    hook_ns = runpy.run_path(str(ROOT / "hatch_build.py"))
    rewritten = hook_ns["_rewrite_readme_for_pypi"](
        (ROOT / "README.md").read_text(encoding="utf-8"), ref="v1.0.26"
    )
    assert 'src="https://raw.githubusercontent.com/HUAYUE1024/mi-fitness-mcp-cn/v1.0.26/docs/images/logo.svg"' in rewritten
    assert 'src="https://raw.githubusercontent.com/HUAYUE1024/mi-fitness-mcp-cn/v1.0.26/docs/images/demo.gif"' in rewritten
    assert 'src="docs/images/' not in rewritten
    assert 'href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/blob/v1.0.26/README.en.md"' in rewritten
    assert "(https://github.com/HUAYUE1024/mi-fitness-mcp-cn/blob/v1.0.26/CHANGELOG.md)" in rewritten
    assert "(https://github.com/HUAYUE1024/mi-fitness-mcp-cn/blob/v1.0.26/docs/PRIVACY.md)" in rewritten
    # Internal heading anchors remain relative.
    assert 'href="#30-秒零配置体验"' in rewritten
