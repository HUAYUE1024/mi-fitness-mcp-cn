"""Hatchling build & metadata hooks: stamp commit revision and rewrite PyPI README links."""

import os
import re
import runpy
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from hatchling.metadata.plugin.interface import MetadataHookInterface

_REPO = "HUAYUE1024/mi-fitness-mcp-cn"
_IMG_PREFIX = "docs/images/"


def _rewrite_readme_for_pypi(text: str, *, ref: str = "main") -> str:
    """Convert repo-relative image and file links to absolute GitHub URLs for PyPI rendering."""
    raw_base = f"https://raw.githubusercontent.com/{_REPO}/{ref}/"
    blob_base = f"https://github.com/{_REPO}/blob/{ref}/"

    def _absolutize(target: str) -> str:
        if not target or target.startswith(("http://", "https://", "mailto:", "#")):
            return target
        clean = target.lstrip("./")
        base = raw_base if clean.startswith(_IMG_PREFIX) else blob_base
        return base + clean

    def _html_attr(match: re.Match[str]) -> str:
        attr, target = match.group(1), match.group(2)
        return f'{attr}="{_absolutize(target)}"'

    def _md_link(match: re.Match[str]) -> str:
        prefix, target, suffix = match.group(1), match.group(2), match.group(3)
        return f"{prefix}{_absolutize(target)}{suffix}"

    rewritten = re.sub(r'\b(src|href)="([^"]+)"', _html_attr, text)
    return re.sub(r"(\]\()([^)\s]+)(\))", _md_link, rewritten)


class PyPiReadmeMetadataHook(MetadataHookInterface):
    def update(self, metadata):
        readme_path = Path(self.root) / "README.md"
        if not readme_path.is_file():
            return
        release_tag = os.getenv("RELEASE_TAG", "").strip()
        ref = release_tag if re.fullmatch(r"v\d+(?:\.\d+)+", release_tag) else "main"
        content = readme_path.read_text(encoding="utf-8")
        metadata["readme"] = {
            "content-type": "text/markdown",
            "text": _rewrite_readme_for_pypi(content, ref=ref),
        }


class RevisionHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return
        package = Path(self.root) / "src" / "mi_fitness_mcp"
        prefix = "src/" if self.target_name == "sdist" else ""
        existing = package / "_revision.txt"
        if existing.is_file():
            # Preserve stamped sdist revision even when .gitignore ignores _revision.txt.
            build_data["force_include"][str(existing)] = prefix + "mi_fitness_mcp/_revision.txt"
            return
        revision = os.getenv("MI_FITNESS_BUILD_COMMIT")
        if revision:
            if not re.fullmatch(r"[0-9a-f]{40}", revision):
                raise ValueError("MI_FITNESS_BUILD_COMMIT must be a full Git commit SHA")
        else:
            revision = runpy.run_path(str(package / "__init__.py"))["build_commit"]()
        self.temp = tempfile.TemporaryDirectory()
        stamp = Path(self.temp.name) / "_revision.txt"
        stamp.write_text(revision + "\n", encoding="ascii")
        build_data["force_include"][str(stamp)] = prefix + "mi_fitness_mcp/_revision.txt"

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "temp"):
            self.temp.cleanup()
