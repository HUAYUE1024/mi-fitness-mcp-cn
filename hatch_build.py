"""Stamp a source build once and preserve its origin when rebuilding from sdist."""

import os
import re
import runpy
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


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
