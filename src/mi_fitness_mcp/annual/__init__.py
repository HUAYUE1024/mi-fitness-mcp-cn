"""Annual Health Report facade: real-data mining, persona derivation, narrative, and HTML export."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from platformdirs import user_data_dir

from mi_fitness_mcp import __version__
from mi_fitness_mcp.reporting import timezone_name

from .metrics import extract_annual_metrics, resolve_target_year, validate_year
from .models import ANNUAL_REPORT_SCHEMA, compact_report_for_mcp
from .narrative import compose_chapters, format_annual_terminal
from .persona import PERSONA_ARCHETYPES, derive_annual_persona
from .renderer import DEFAULT_THEME, THEMES, list_themes, render_annual_html, resolve_theme

if TYPE_CHECKING:
    from mi_fitness_mcp.services.analytics import AnalyticsService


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
    if isinstance(step_goal, bool) or not isinstance(step_goal, int) or step_goal < 1:
        raise ValueError("step_goal must be a positive integer >= 1")

    tz = timezone_name()
    end_hint = f"{year}-12-31" if year is not None else None
    cache_params = {
        "y": year,
        "g": step_goal,
        "s": source,
        "tz": tz,
    }

    def _compute() -> dict[str, Any]:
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


def default_annual_html_path(
    year: int, *, source: str = "local", data_dir: Path | None = None
) -> Path:
    base = Path(data_dir) if data_dir is not None else Path(user_data_dir("mi-fitness-mcp"))
    suffix = "-demo" if source == "demo" else ""
    return (base / "reports" / f"mi-fitness-annual-{year}{suffix}.html").resolve()


def _validate_html_output_path(output_path: Path | str) -> Path:
    raw = Path(output_path)
    if raw.suffix.lower() != ".html":
        raise ValueError("output_path must end with .html")
    if raw.exists() and raw.is_symlink():
        raise ValueError("Refusing to overwrite a symlink target")
    resolved = raw.resolve()
    if resolved.exists() and resolved.is_dir():
        raise ValueError("output_path must be a file path, not a directory")
    return resolved


def export_annual_html(
    report: dict[str, Any],
    output_path: Path | str | None = None,
    *,
    theme: str | None = None,
    data_dir: Path | None = None,
) -> Path:
    """Atomically write a standalone single-file HTML annual report to disk."""
    target = (
        _validate_html_output_path(output_path)
        if output_path is not None
        else default_annual_html_path(
            int(report["year"]), source=str(report.get("source") or "local"), data_dir=data_dir
        )
    )
    target.parent.mkdir(parents=True, exist_ok=True)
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
        temporary.replace(target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


__all__ = [
    "ANNUAL_REPORT_SCHEMA",
    "DEFAULT_THEME",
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
    "validate_year",
]
