"""Mi Fitness MCP server."""

from functools import cache

__version__ = "1.0.4.5"


@cache
def build_commit() -> str:
    """Installed wheels use their immutable stamp, never the caller's checkout."""
    from pathlib import Path

    stamp = Path(__file__).with_name("_revision.txt")
    if stamp.is_file():
        return stamp.read_text("ascii").strip()
    root = stamp.parents[2]
    if stamp.parent.parent.name != "src" or not (root / ".git").exists():
        return "unknown"

    import subprocess

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", *args], cwd=root, stderr=subprocess.DEVNULL, timeout=3,
        ).strip()

    try:
        head = git("rev-parse", "--verify", "HEAD").decode("ascii")
        return head + ("-dirty" if git("status", "--porcelain") else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"
