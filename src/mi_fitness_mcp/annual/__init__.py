"""Annual Health Report facade: real-data mining, persona derivation, narrative, and HTML export."""

from __future__ import annotations

import contextlib
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from mi_fitness_mcp import __version__
from mi_fitness_mcp.cache import readonly_cache_reads
from mi_fitness_mcp.reporting import timezone_name
from mi_fitness_mcp.security import _replace_with_retry

from .metrics import (
    MAX_STEP_GOAL,
    extract_annual_metrics,
    resolve_target_year,
    validate_step_goal,
    validate_year,
)
from .models import ANNUAL_REPORT_SCHEMA, compact_report_for_mcp
from .narrative import compose_chapters, format_annual_terminal
from .persona import PERSONA_ARCHETYPES, derive_annual_persona

DEFAULT_THEME = "moonlight"
_THEME_IDS = ("moonlight", "paper")
_WIN_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService

    from .renderer import THEMES as THEMES
    from .renderer import list_themes as list_themes
    from .renderer import render_annual_html as render_annual_html
    from .renderer import resolve_theme as resolve_theme


def list_themes() -> tuple[str, ...]:
    """Return available annual HTML theme IDs without importing the full renderer."""
    return _THEME_IDS


def resolve_theme(theme: str | None = None):
    from .renderer import resolve_theme as _resolve_theme

    return _resolve_theme(theme)


def render_annual_html(
    report: dict[str, Any], *, theme: str | None = None, csp_nonce: str | None = None
) -> str:
    from .renderer import render_annual_html as _render_annual_html

    return _render_annual_html(report, theme=theme, csp_nonce=csp_nonce)


def __getattr__(name: str) -> Any:
    if name == "THEMES":
        from .renderer import THEMES

        return THEMES
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def build_annual_report(
    service: AnalyticsService,
    *,
    year: int | None = None,
    step_goal: int = 8000,
    theme: str = DEFAULT_THEME,
    source: str = "local",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Build the complete structured annual health report (with AnalyticsService TTL/singleflight cache)."""
    spec = resolve_theme(theme)
    validate_year(year)
    step_goal = validate_step_goal(step_goal)

    tz = timezone_name()
    end_hint = f"{year}-12-31" if year is not None else None
    cache_params = {
        "y": year,
        "g": step_goal,
        "s": source,
        "tz": tz,
    }

    def _compute() -> dict[str, Any]:
        pin_fn = getattr(service, "_pin_cache_version", None)
        pin_ctx = pin_fn() if callable(pin_fn) else contextlib.nullcontext()
        with pin_ctx, readonly_cache_reads():
            metrics = extract_annual_metrics(
                service, year=year, step_goal=step_goal, force_refresh=force_refresh
            )
        persona = derive_annual_persona(metrics)
        chapters = compose_chapters(metrics, persona)
        notes = [
            "基于本机 SQLite 记录生成，缺测日期不补零、不虚构维度",
            "睡眠按设备本地醒来日归属，静息心率与压力按有效日等权统计",
            "仅供个人岁末回顾与节奏觉察，不构成任何医学建议或诊断",
        ]
        if source == "demo":
            notes.insert(0, "当前为合成演示数据，用于离线预览年度报告视觉与交互")
        return {
            "schema": ANNUAL_REPORT_SCHEMA,
            "version": __version__,
            "source": source,
            "available_themes": list(list_themes()),
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "timezone": tz,
            **metrics,
            "persona": persona,
            "chapters": chapters,
            "notes": notes,
        }

    cached_fn = getattr(service, "_cached", None)
    if callable(cached_fn):
        report = cached_fn("annual_report", cache_params, end_hint, _compute, force_refresh=force_refresh)
    else:
        report = _compute()
    # Theme affects only presentation. Never mutate the cached report on a theme switch.
    return {**report, "theme": spec.id}


def _default_reports_dir(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "reports"
    from platformdirs import user_data_dir

    return Path(user_data_dir("mi-fitness-mcp")) / "reports"


def default_annual_html_path(
    year: int, *, source: str = "local", data_dir: Path | None = None
) -> Path:
    suffix = "-demo" if source == "demo" else ""
    reports_dir = _default_reports_dir(data_dir)
    raw = reports_dir / f"mi-fitness-annual-{year}{suffix}.html"
    return _validate_html_output_path(raw, allowed_root=reports_dir)


def _reject_unc_or_device_path(raw_str: str, raw: Path) -> None:
    if not raw_str or not raw_str.strip() or "\x00" in raw_str:
        raise ValueError("output_path must be a valid .html file path")
    if raw_str.startswith(("\\\\", "//")):
        raise ValueError("Refusing network or device path for output_path")
    if raw.drive.startswith(("\\\\", "//")):
        raise ValueError("Refusing network or device path for output_path")
    for part in raw.parts:
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WIN_RESERVED_STEMS:
            raise ValueError(f"Refusing reserved device name in output_path: {part!r}")


def _validate_html_output_path(
    output_path: Path | str, *, allowed_root: Path | None = None
) -> Path:
    raw_str = str(output_path)
    raw = Path(output_path)
    _reject_unc_or_device_path(raw_str, raw)
    if raw.suffix.lower() != ".html":
        raise ValueError("output_path must end with .html")

    if allowed_root is not None:
        root_raw = Path(allowed_root)
        _reject_unc_or_device_path(str(root_raw), root_raw)
        if root_raw.is_symlink():
            raise ValueError("Refusing to write through a symlinked reports directory")
        root_resolved = root_raw.resolve()
        if ".." in raw.parts:
            raise ValueError("output_path must stay inside the local reports directory")
        if raw.is_absolute():
            rel: Path | None = None
            for base_candidate in (root_raw, root_resolved):
                try:
                    rel = raw.relative_to(base_candidate)
                    break
                except ValueError:
                    continue
            if rel is None or not rel.parts:
                raise ValueError("output_path must stay inside the local reports directory")
        else:
            if raw.drive or raw.root or not raw.parts:
                raise ValueError("output_path must stay inside the local reports directory")
            rel = raw
        cur = root_resolved
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError("Refusing to overwrite or traverse a symlink target")
        resolved = cur.resolve()
        if not resolved.is_relative_to(root_resolved):
            raise ValueError("output_path must stay inside the local reports directory")
    else:
        if raw.is_symlink():
            raise ValueError("Refusing to overwrite a symlink target")
        if not raw.is_absolute():
            cur = Path.cwd()
            for part in raw.parts:
                if part == "..":
                    cur = cur.parent
                    continue
                cur = cur / part
                if cur.is_symlink():
                    raise ValueError("Refusing to overwrite or traverse a symlink target")
        elif raw.parent.is_symlink():
            raise ValueError("Refusing to write through a symlinked directory")
        resolved = raw.resolve()

    if resolved.suffix.lower() != ".html":
        raise ValueError("output_path must end with .html")
    if resolved.exists() and resolved.is_dir():
        raise ValueError("output_path must be a file path, not a directory")
    return resolved


def export_annual_html(
    report: dict[str, Any],
    output_path: Path | str | None = None,
    *,
    theme: str | None = None,
    data_dir: Path | None = None,
    allowed_root: Path | None = None,
) -> Path:
    """Atomically write a standalone single-file HTML annual report to disk."""
    reports_dir = Path(allowed_root) if allowed_root is not None else _default_reports_dir(data_dir)
    if output_path is not None:
        target = _validate_html_output_path(output_path, allowed_root=allowed_root)
    else:
        suffix = "-demo" if str(report.get("source") or "local") == "demo" else ""
        raw_default = reports_dir / f"mi-fitness-annual-{int(report['year'])}{suffix}.html"
        target = _validate_html_output_path(raw_default, allowed_root=reports_dir)

    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        root_res = reports_dir.resolve()
        if target.parent == root_res or target.parent.is_relative_to(root_res):
            cur = target.parent
            while True:
                with contextlib.suppress(OSError):
                    os.chmod(cur, 0o700)
                if cur == root_res or cur.parent == cur:
                    break
                cur = cur.parent

    document = render_annual_html(report, theme=theme)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            dir=target.parent,
            prefix=".mi-fitness-annual-",
            suffix=".tmp",
            delete=False,
            mode="w",
            encoding="utf-8",
            newline="\n",
        ) as stream:
            temporary = Path(stream.name)
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_with_retry(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


__all__ = [
    "ANNUAL_REPORT_SCHEMA",
    "DEFAULT_THEME",
    "MAX_STEP_GOAL",
    "PERSONA_ARCHETYPES",
    "THEMES",
    "build_annual_report",
    "compact_report_for_mcp",
    "default_annual_html_path",
    "export_annual_html",
    "format_annual_terminal",
    "list_themes",
    "render_annual_html",
    "resolve_target_year",
    "resolve_theme",
    "validate_step_goal",
    "validate_year",
]
