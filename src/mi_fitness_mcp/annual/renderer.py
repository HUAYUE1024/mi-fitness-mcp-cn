"""Extensible theme registry and Apple Liquid Glass offline HTML renderer for the Annual Health Report.

Design & performance architecture:
- Apple-inspired Liquid Glass optical material: refractive frosted surfaces, specular edge bevels,
  chapter-adaptive ambient aurora orbs, and a floating glass capsule navigation dock.
- Dual live-switchable themes: Moonlight Glass (`moonlight`) and Dawn Paper Glass (`paper`).
- Rich real-data visuals: 24h Circadian Sleep Dial SVG, keyboard-accessible monthly bars, weekday rhythm,
  compact calendar heatmap with delegated events and a date slider,
  Four Seasons Glass Quadrant, Resting Pulse curve, Stress & HR Zone ribbons, and 1080x1920 Retina PNG poster.
- 100% offline, zero external URLs, strict XSS escaping, and per-response CSP nonce compatible.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import re
from typing import Any

from .models import ThemeSpec

THEMES: dict[str, ThemeSpec] = {
    "moonlight": ThemeSpec(
        id="moonlight",
        name="月色液态玻璃",
        subtitle="深海暮蓝、流光折影与微暖鎏金",
        color_scheme="dark",
        poster_bg_top="#070b17",
        poster_bg_bottom="#131c36",
        poster_accent="#ebd09e",
        poster_ink="#f7f5ef",
        poster_muted="#aeb7ce",
        poster_line="rgba(255,255,255,0.22)",
    ),
    "paper": ThemeSpec(
        id="paper",
        name="晨雾素笺玻璃",
        subtitle="暖白透霜、松烟墨韵与朱砂微光",
        color_scheme="light",
        poster_bg_top="#f7f3eb",
        poster_bg_bottom="#e9e0d0",
        poster_accent="#9c3e29",
        poster_ink="#1c212c",
        poster_muted="#535d70",
        poster_line="rgba(28,33,44,0.16)",
    ),
}

DEFAULT_THEME = "moonlight"

_CHAPTER_SHORT_LABELS = {
    "opening": "序章",
    "activity": "步履",
    "sleep": "夜色",
    "workouts": "炽热",
    "vitals": "脉搏",
    "milestones": "四季",
    "persona": "人格",
}


def list_themes() -> tuple[str, ...]:
    return tuple(THEMES.keys())


def resolve_theme(theme: str | None) -> ThemeSpec:
    key = (theme or DEFAULT_THEME).strip().lower()
    if key not in THEMES:
        raise ValueError(f"theme must be one of {list(THEMES)}")
    return THEMES[key]


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _safe_json_for_script(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_date_dots(iso: str | None) -> str:
    if not isinstance(iso, str) or len(iso) < 10:
        return "—"
    return f"{iso[:4]} · {iso[5:7]} · {iso[8:10]}"


def _fmt_hm(minutes: int | None) -> str:
    if minutes is None:
        return "—"
    h, m = divmod(int(minutes), 60)
    return f"{h}h {m:02d}m"


def _clock_to_mins(clock_str: str | None) -> int | None:
    if not isinstance(clock_str, str) or len(clock_str) != 5 or clock_str[2] != ":":
        return None
    try:
        return int(clock_str[:2]) * 60 + int(clock_str[3:])
    except ValueError:
        return None


def _persona_emblem_svg(emblem: str) -> str:
    inner = {
        "crescent": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.22" stroke-dasharray="2 5"/>'
            '<circle cx="60" cy="60" r="37" fill="none" stroke="currentColor" stroke-opacity="0.12"/>'
            '<path d="M72 32a28 28 0 1 0 14 52 22 22 0 1 1-14-52z" fill="currentColor" fill-opacity="0.9"/>'
            '<circle cx="81" cy="35" r="2.5" fill="var(--accent-2)"/>'
            '<circle cx="90" cy="49" r="1.5" fill="var(--accent-2)" fill-opacity="0.8"/>'
            '<circle cx="71" cy="23" r="1.5" fill="currentColor" fill-opacity="0.7"/>'
        ),
        "sunrise": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.2"/>'
            '<path d="M20 72h80" stroke="currentColor" stroke-width="1.3" stroke-opacity="0.55"/>'
            '<path d="M32 82h56" stroke="currentColor" stroke-width="1" stroke-opacity="0.3"/>'
            '<path d="M38 72a22 22 0 0 1 44 0" fill="currentColor" fill-opacity="0.86"/>'
            '<path d="M60 22v12M34 34l8 8M86 34l-8 8" stroke="var(--accent-2)" stroke-width="1.5" stroke-linecap="round"/>'
        ),
        "wind": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.2"/>'
            '<path d="M22 47c14-12 30-12 44 0s20 12 30-2" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/>'
            '<path d="M26 62c16-10 32-10 46 2s16 10 24-2" fill="none" stroke="var(--accent-2)" stroke-width="1.8" stroke-linecap="round" stroke-opacity="0.92"/>'
            '<path d="M32 77c14-8 26-8 38 2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-opacity="0.55"/>'
        ),
        "compass": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.24"/>'
            '<circle cx="60" cy="60" r="35" fill="none" stroke="currentColor" stroke-opacity="0.14" stroke-dasharray="2 4"/>'
            '<polygon points="60,18 67,55 60,60 53,55" fill="currentColor"/>'
            '<polygon points="60,102 67,65 60,60 53,65" fill="var(--accent-2)" fill-opacity="0.76"/>'
            '<circle cx="60" cy="60" r="3.5" fill="var(--bg)"/>'
        ),
        "tide": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.2"/>'
            '<path d="M20 52q10-9 20 0t20 0 20 0 20 0" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>'
            '<path d="M20 65q10-9 20 0t20 0 20 0 20 0" fill="none" stroke="var(--accent-2)" stroke-width="1.6" stroke-linecap="round" stroke-opacity="0.88"/>'
            '<path d="M26 78q10-7 20 0t20 0 28 0" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-opacity="0.45"/>'
            '<circle cx="76" cy="33" r="6" fill="currentColor" fill-opacity="0.8"/>'
        ),
        "ripple": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.16"/>'
            '<circle cx="60" cy="60" r="35" fill="none" stroke="currentColor" stroke-opacity="0.32"/>'
            '<circle cx="60" cy="60" r="22" fill="none" stroke="var(--accent-2)" stroke-opacity="0.72"/>'
            '<circle cx="60" cy="60" r="9" fill="currentColor" fill-opacity="0.9"/>'
        ),
        "seasons": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.22"/>'
            '<path d="M60 22v76M22 60h76" stroke="currentColor" stroke-opacity="0.2" stroke-width="1"/>'
            '<path d="M60 25a35 35 0 0 1 35 35" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round"/>'
            '<path d="M95 60a35 35 0 0 1-35 35" fill="none" stroke="var(--accent-2)" stroke-width="2.3" stroke-linecap="round"/>'
            '<path d="M60 95a35 35 0 0 1-35-35" fill="none" stroke="currentColor" stroke-width="1.5" stroke-opacity="0.55" stroke-linecap="round"/>'
            '<circle cx="60" cy="60" r="5" fill="currentColor"/>'
        ),
        "seed": (
            '<circle cx="60" cy="60" r="48" fill="none" stroke="currentColor" stroke-opacity="0.2" stroke-dasharray="2 5"/>'
            '<path d="M60 88V48" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>'
            '<path d="M60 54c-14-2-22-12-20-22 12-1 22 7 20 22z" fill="currentColor" fill-opacity="0.85"/>'
            '<path d="M60 62c13-2 20-10 19-19-11-1-19 6-19 19z" fill="var(--accent-2)" fill-opacity="0.8"/>'
        ),
    }.get(emblem, '<circle cx="60" cy="60" r="32" fill="none" stroke="currentColor"/>')
    return (
        f'<svg class="persona-emblem" viewBox="0 0 120 120" width="116" height="116" aria-hidden="true">'
        f"{inner}</svg>"
    )


def _render_circadian_dial_svg(avg_bed: str | None, avg_wake: str | None, avg_mins: int | None) -> str:
    """Apple-Watch-inspired 24-hour luminous circadian sleep dial (00:00 at top)."""
    b_min = _clock_to_mins(avg_bed)
    w_min = _clock_to_mins(avg_wake)
    if b_min is None or w_min is None:
        return ""

    cx, cy, r = 100.0, 100.0, 74.0

    def polar(mins: int) -> tuple[float, float]:
        # 00:00 at 12 o'clock (-pi/2), clockwise 360 deg per 1440 mins
        angle = (mins / 1440.0) * 2.0 * math.pi - math.pi / 2.0
        return cx + r * math.cos(angle), cy + r * math.sin(angle)

    span = (w_min - b_min) % 1440
    if not span:
        return ""  # Equal clock readings do not define a sleep arc.
    large_arc = int(span > 720)
    sx, sy = polar(b_min)
    ex, ey = polar(w_min)
    dur_text = _fmt_hm(avg_mins)
    return (
        '<div class="glass-card dial-card">'
        '<div class="viz-head"><span>作息钟</span><span class="viz-sub">24 小时 · 设备当地时间</span></div>'
        f'<svg class="dial-svg" viewBox="0 0 200 200" role="img" aria-label="平均入睡 {_e(avg_bed)}，醒来 {_e(avg_wake)}，主睡眠 {_e(dur_text)}">'
        '<defs><linearGradient id="sleepArcGrad" x1="0%" y1="0%" x2="100%" y2="100%">'
        '<stop offset="0%" stop-color="var(--c-rem)"/>'
        '<stop offset="100%" stop-color="var(--accent)"/>'
        "</linearGradient></defs>"
        f'<circle cx="{cx:.0f}" cy="{cy:.0f}" r="{r:.0f}" fill="none" stroke="var(--line)" stroke-width="11"/>'
        '<g fill="none" stroke="var(--ink-3)" transform="rotate(-90 100 100)">'
        '<circle cx="100" cy="100" r="62" pathLength="24" stroke-dasharray=".07 .93" stroke-width="3"/>'
        '<circle cx="100" cy="100" r="60" pathLength="4" stroke-dasharray=".015 .985" stroke-width="7"/></g>'
        f'<path class="trace" pathLength="1" d="M {sx:.2f} {sy:.2f} A {r:.0f} {r:.0f} 0 {large_arc} 1 {ex:.2f} {ey:.2f}" '
        'fill="none" stroke="url(#sleepArcGrad)" stroke-width="11" stroke-linecap="round"/>'
        f'<circle cx="{sx:.2f}" cy="{sy:.2f}" r="4.5" fill="var(--bg)" stroke="var(--c-rem)" stroke-width="2.4"/>'
        f'<circle cx="{ex:.2f}" cy="{ey:.2f}" r="4.5" fill="var(--bg)" stroke="var(--accent)" stroke-width="2.4"/>'
        '<text class="dial-mark" x="100" y="16" text-anchor="middle">00</text>'
        '<text class="dial-mark" x="188" y="104" text-anchor="middle">06</text>'
        '<text class="dial-mark" x="100" y="194" text-anchor="middle">12</text>'
        '<text class="dial-mark" x="12" y="104" text-anchor="middle">18</text>'
        f'<text class="dial-center-num" x="100" y="96" text-anchor="middle">{_e(dur_text)}</text>'
        '<text class="dial-center-sub" x="100" y="116" text-anchor="middle">平均主睡眠</text>'
        "</svg></div>"
    )


def _render_monthly_steps(activity: dict[str, Any], end_date: str) -> str:
    # Native radios: one tab stop, arrow-key navigation and a full-height touch target.
    peak = activity["peak_month"]
    if not peak:
        return ""
    bars = []
    for month in activity["monthly"]:
        number, total = month["month"], month["total_steps"]
        selected = " checked" if number == peak["month"] else ""
        if total is None:
            detail = "尚未到来" if number > int(end_date[5:7]) else "未记录"
            bar = "<i></i>"
        else:
            detail = f'{total:,} 步 · {month["observed_days"]} 天有记录'
            height = total * 100 / (peak["total_steps"] or 1)
            bar = f'<i style="height:{height:.3f}%"></i>' if total else '<i class="zero" aria-hidden="true">0</i>'
        bars.append(
            f'<label><input class="sr-only" type="radio" name="step-month" value="{number}"{selected}>'
            f'<span>{number} 月 · {detail}</span>{bar}<small aria-hidden="true">{number}</small></label>'
        )
    return (
        '<div class="glass-card viz-card monthly" role="radiogroup" aria-label="月度累计步数">'
        '<div class="viz-head">月度步数<span class="viz-sub">点选月份</span></div>'
        f'<div class="month-plot">{"".join(bars)}</div></div>'
    )


def _bar_column(label: str, value: str, height: float, accent: bool, title: str) -> str:
    cls = ' class="peak"' if accent else ''
    return (
        f'<div{cls} title="{_e(title)}"><b>{_e(value)}</b><i style="height:{height:.2f}%"></i>'
        f'<small>{_e(label)}</small></div>'
    )


def _render_weekday_strip(profile: list[dict[str, Any]], most_active: dict[str, Any] | None) -> str:
    if not most_active:
        return ""
    cols = []
    for day in profile:
        v = day["avg_steps"]
        label = "—" if v is None else (f"{v / 1000:.1f}k" if v >= 1000 else str(v))
        height = (v or 0) * 100 / (most_active["avg_steps"] or 1)
        detail = "未记录" if v is None else f'日均 {v:,} 步 · {day["observed_days"]} 天有记录'
        cols.append(_bar_column(day["label"], label, height, day["weekday"] == most_active["weekday"], detail))
    return (
        '<div class="glass-card viz-card"><div class="viz-head">星期节律'
        f'<span class="viz-sub">日均 · {_e(most_active["label"])} {most_active["avg_steps"]:,} 步</span></div>'
        f'<div class="rhythm">{"".join(cols)}</div></div>'
    )


def _render_heatmap_shell(heatmap: list[dict[str, Any]], year: int) -> str:
    """Compact shell hydrated by single-pass JS from compact array (saves ~60 KB & 365 DOM listeners)."""
    if not heatmap or not any(cell["level"] is not None for cell in heatmap):
        return ""
    recorded_cnt = sum(1 for c in heatmap if c["steps"] is not None)
    return (
        '<div class="glass-card viz-card">'
        f'<div class="viz-head"><span>{year} 每日步数</span>'
        '<span class="viz-sub" id="hm-readout">选择日期查看步数</span></div>'
        f'<div class="hm-scroll" id="hm-mount" data-year="{year}">'
        f'<noscript><p class="viz-sub">本年共留存 {recorded_cnt} 天步数记录。</p></noscript>'
        "</div>"
        '<label class="hm-picker" hidden>日期游标'
        '<input id="hm-index" type="range" min="0" value="0" aria-describedby="hm-readout">'
        '</label>'
        '<div class="hm-legend"><span id="hm-future" hidden>未到</span><span>未记录</span>'
        '<i class="hm-swatch hm-empty"></i><span>0 步</span><i class="hm-swatch hm-l0"></i><span>少</span><i class="hm-swatch hm-l1"></i><i class="hm-swatch hm-l2"></i>'
        '<i class="hm-swatch hm-l3"></i><i class="hm-swatch hm-l4"></i><span>多</span></div>'
        "</div>"
    )


def _render_bedtime(distribution: list[dict[str, Any]]) -> str:
    peak = max((b["nights"] for b in distribution), default=0)
    if not peak:
        return ""
    columns = []
    for idx, bucket in enumerate(distribution):
        n = bucket["nights"]
        label = bucket["label"].replace(":00", "").replace(" ", "")
        detail = f'{bucket["label"]} · {n} 晚（{bucket["pct"]}%）'
        columns.append(_bar_column(label, f"{n}晚", n * 100 / peak, idx >= 3, detail))
    return (
        '<div class="glass-card viz-card"><div class="viz-head">入睡时段'
        '<span class="viz-sub">当地 18:00–06:59 · 主睡眠</span></div>'
        f'<div class="rhythm bedtime">{"".join(columns)}</div></div>'
    )


def _render_ribbon_card(title: str, sub: str, items: list[tuple[str, float, str]]) -> str:
    segs = []
    legend = []
    for label, val, color in items:
        if not val:
            continue
        segs.append(f'<i style="width:{val}%;background:{color}" title="{_e(label)} {val}%"></i>')
        legend.append(f'<span><em style="background:{color}"></em>{_e(label)} <b>{val}%</b></span>')
    if not segs:
        return ""
    return (
        '<div class="glass-card viz-card">'
        f'<div class="viz-head"><span>{_e(title)}</span><span class="viz-sub">{_e(sub)}</span></div>'
        f'<div class="stage-ribbon">{"".join(segs)}</div>'
        f'<div class="stage-legend">{"".join(legend)}</div>'
        "</div>"
    )


def _render_workouts_viz(workouts: dict[str, Any]) -> str:
    by_type = workouts.get("by_type") or []
    if not by_type:
        return ""
    max_s = max(item["sessions"] for item in by_type)
    rows_html = []
    for item in by_type[:5]:
        pct = max(5.0, item["sessions"] / max_s * 100.0)
        extra = f" · {item['distance_km']} km" if item.get("distance_km") is not None else ""
        rows_html.append(
            '<div class="sport-row">'
            f'<div class="sport-meta"><b>{_e(item["label"])}</b>'
            f'<span>{item["sessions"]} 次 · {_fmt_hm(item["minutes"])}{_e(extra)}</span></div>'
            f'<div class="sport-track"><i style="width:{pct:.1f}%"></i></div>'
            "</div>"
        )
    monthly = workouts.get("monthly") or []
    max_m = max((m["sessions"] or 0 for m in monthly), default=0)
    dots = []
    if max_m:
        for m in monthly:
            s = m["sessions"]
            label = "记录未确认" if s is None else f'{s} 次 · {m["minutes"]} 分钟'
            scale = 0.25 if not s else 0.45 + 0.55 * (s / max_m)
            active_cls = " wk-dot-on" if s else ""
            dots.append(
                f'<div class="wk-m" title="{_e(m["label"])}：{label}">'
                f'<span class="wk-dot{active_cls}" style="transform:scale({scale:.2f})"></span>'
                f'<small>{m["month"]}月</small></div>'
            )
    month_block = f'<div class="wk-months">{"".join(dots)}</div>' if dots else ""
    return (
        '<div class="glass-card viz-card">'
        '<div class="viz-head"><span>专项运动偏好与月度脉动</span><span class="viz-sub">按全年记录次数排序</span></div>'
        f'<div class="sport-list">{"".join(rows_html)}</div>'
        f"{month_block}</div>"
    )


def _render_resting_hr_svg(monthly_rhr: list[dict[str, Any]]) -> str:
    valid = [(i, m["avg_bpm"], m["label"]) for i, m in enumerate(monthly_rhr) if m.get("avg_bpm") is not None]
    if len(valid) < 2:
        return ""
    width, height = 640, 152
    pad_x, top_y, bot_y = 36, 26, 114
    span_x = width - pad_x * 2
    vals = [v for _, v, _ in valid]
    lo = min(vals) - 2.0
    hi = max(vals) + 2.0
    if hi - lo < 4.0:
        hi = lo + 4.0

    def pt(idx: int, val: float) -> tuple[float, float]:
        x = pad_x + (idx / 11.0) * span_x
        y = bot_y - ((val - lo) / (hi - lo)) * (bot_y - top_y)
        return x, y

    segments: list[str] = []
    cur_seg: list[str] = []
    dots: list[str] = []
    prev_idx = -2
    for idx, val, label in valid:
        x, y = pt(idx, val)
        if idx == prev_idx + 1:
            cur_seg.append(f"L{x:.1f} {y:.1f}")
        else:
            if len(cur_seg) >= 2:
                segments.append(f'<path class="pulse-line trace" pathLength="1" d="{" ".join(cur_seg)}"/>')
            cur_seg = [f"M{x:.1f} {y:.1f}"]
        prev_idx = idx
        dots.append(
            f'<circle class="pulse-dot" cx="{x:.1f}" cy="{y:.1f}" r="3.8">'
            f"<title>{_e(label)} 静息均值：{val} bpm</title></circle>"
            f'<text class="chart-val" x="{x:.1f}" y="{y - 10:.1f}" text-anchor="middle">{val:.0f}</text>'
        )
    if len(cur_seg) >= 2:
        segments.append(f'<path class="pulse-line trace" pathLength="1" d="{" ".join(cur_seg)}"/>')

    axes = [
        f'<text class="chart-axis" x="{pad_x + (i / 11.0) * span_x:.1f}" y="{bot_y + 22:.1f}" text-anchor="middle">{i + 1}月</text>'
        for i in range(12)
    ]
    return (
        '<div class="glass-card viz-card">'
        '<div class="viz-head"><span>月度静息脉搏</span><span class="viz-sub">按有效日等权均值（bpm）· 缺测月断开不插值</span></div>'
        f'<svg class="viz-svg" viewBox="0 0 {width} {height}" role="img" aria-label="月度静息心率曲线">'
        f'<line x1="{pad_x}" y1="{bot_y}" x2="{width - pad_x}" y2="{bot_y}" stroke="var(--line)" stroke-width="1"/>'
        f"{''.join(segments)}{''.join(dots)}{''.join(axes)}</svg></div>"
    )


def _render_seasons_quadrant(seasons: list[dict[str, Any]]) -> str:
    active = [s for s in seasons if s.get("has_data")]
    if len(active) < 2:
        return ""
    cards = []
    for s in seasons:
        lines = []
        if s.get("avg_steps") is not None:
            lines.append(f'<span>日均步履 <b>{s["avg_steps"]:,}</b></span>')
        if s.get("avg_sleep_minutes") is not None:
            lines.append(f'<span>日均安眠 <b>{_fmt_hm(s["avg_sleep_minutes"])}</b></span>')
        if s.get("workout_sessions"):
            lines.append(f'<span>专项奔赴 <b>{s["workout_sessions"]} 次</b></span>')
        if s.get("avg_resting_bpm") is not None:
            lines.append(f'<span>静息心率 <b>{s["avg_resting_bpm"]} bpm</b></span>')
        body = "".join(lines) if lines else '<span class="season-empty">本季留白</span>'
        cards.append(
            f'<article class="glass-card season-card season-{_e(s["id"])}">'
            f'<div class="season-top"><strong>{_e(s["label"])}</strong><small>{_e(s["poetic"])}</small></div>'
            f'<div class="season-metrics">{body}</div>'
            "</article>"
        )
    return f'<div class="season-grid">{"".join(cards)}</div>'


def _stat_tile(label: str, value: str, sub: str = "") -> str:
    sub_html = f'<small class="tile-sub">{_e(sub)}</small>' if sub else ""
    return (
        '<div class="stat-tile">'
        f'<span class="tile-label">{_e(label)}</span>'
        f'<strong class="tile-val">{_e(value)}</strong>'
        f"{sub_html}</div>"
    )


def _render_cover(report: dict[str, Any], chapter: dict[str, Any]) -> str:
    """Editorial cover: the ring measures days with any record, not a health score."""
    overview, period = report["overview"], report["period"]
    recorded, elapsed = overview["companion_days"], overview["days_elapsed"]
    percent = min(100, max(0, recorded / elapsed * 100)) if elapsed else 0
    source = "演示档案" if report["source"] == "demo" else "本地离线档案"
    span = f'{period["start_date"]} 至 {period["end_date"]}'
    status = "尚未开始" if period["is_future_year"] else "年度进行中" if period["is_partial_year"] else "年度回顾"
    prose = "".join(f"<p>{_e(p)}</p>" for p in chapter.get("prose") or [])
    next_id = report["chapters"][1]["id"] if len(report["chapters"]) > 1 else "opening"
    orbit_fill = (
        f'<circle class="orbit-fill" cx="160" cy="160" r="119" fill="none" stroke-width="13" '
        f'pathLength="100" stroke-dasharray="{percent:.3f} 100" style="--cover-p:{percent:.3f}px" '
        'transform="rotate(-90 160 160)"/>' if percent else ""
    )
    return (
        '<div class="cover-grid">'
        '<div class="cover-copy">'
        f'<p class="cover-eyebrow"><span class="brand-dot" aria-hidden="true"></span>{_e(status)} · {_e(source)}</p>'
        f'<h1 class="chapter-title">{_e(chapter["title"])}</h1>'
        f'<p class="cover-year">{report["year"]}<span>年度健康手记</span></p>'
        f'<div class="prose">{prose}</div>'
        f'<div class="cover-meta">{_e(span)}</div>'
        f'<a class="cta-btn cover-next" href="#chapter-{_e(next_id)}">翻开这一年 <span aria-hidden="true">→</span></a>'
        '</div>'
        '<figure class="cover-figure">'
        '<div class="cover-orbit" aria-hidden="true">'
        '<svg viewBox="0 0 320 320" focusable="false">'
        '<defs><linearGradient id="cover-arc" x1="0" y1="0" x2="1" y2="1">'
        '<stop stop-color="var(--accent-2)"/><stop offset="1" stop-color="var(--accent)"/>'
        '</linearGradient></defs>'
        '<circle class="orbit-ticks" cx="160" cy="160" r="143" fill="none" stroke-width="4" '
        'pathLength="120" stroke-dasharray="0.25 1.75"/>'
        '<circle class="orbit-ticks" cx="160" cy="160" r="149" fill="none" stroke-width="5" '
        'pathLength="12" stroke-dasharray="0.035 0.965"/>'
        '<circle class="orbit-track" cx="160" cy="160" r="119" fill="none" stroke-width="13"/>'
        f"{orbit_fill}"
        '<circle class="orbit-guide" cx="160" cy="160" r="105" fill="none" stroke-dasharray="1 4"/>'
        '</svg>'
        f'<div class="orbit-value"><strong>{recorded:,}</strong><span>记录日</span></div>'
        '</div>'
        f'<figcaption><strong>记录覆盖 · {recorded:,} / {elapsed:,} 天</strong>'
        '<span>任一健康维度有记录的日期；不代表每项指标均有记录。</span></figcaption>'
        '</figure></div>'
    )


def _render_chapter_visuals(chapter_id: str, report: dict[str, Any]) -> str:
    if chapter_id == "activity":
        act = report["activity"]
        tiles = [_stat_tile("日均步数", f"{act['avg_daily_steps']:,} 步", f"有效记录 {act['recorded_days']} 天")]
        if act["total_distance_km"] is not None:
            tiles.append(_stat_tile("累计距离", f"{act['total_distance_km']:,.1f} km", "活动距离记录"))
        if act["peak_day"]:
            tiles.append(_stat_tile("单日最高", f"{act['peak_day']['steps']:,} 步", _fmt_date_dots(act["peak_day"]["date"])))
        if act["longest_streak_days"] >= 2:
            tiles.append(_stat_tile("连续达标", f"{act['longest_streak_days']} 天", f"目标 {act['step_goal']:,} 步"))
        return (
            f'<div class="glass-card tile-grid">{"".join(tiles)}</div>'
            + '<div class="step-plots">'
            + _render_monthly_steps(act, report["period"]["end_date"])
            + _render_weekday_strip(act.get("weekday_profile") or [], act.get("most_active_weekday"))
            + "</div>"
            + _render_heatmap_shell(act["heatmap"], report["year"])
        )

    if chapter_id == "sleep":
        slp = report["sleep"]
        tiles = []
        if slp.get("avg_bedtime") and slp.get("avg_wake_time"):
            tiles.append(_stat_tile("平均作息", f"{slp['avg_bedtime']} → {slp['avg_wake_time']}", "设备当地时间"))
        if slp.get("latest_bedtime_night"):
            ln = slp["latest_bedtime_night"]
            tiles.append(_stat_tile("最晚合眼", ln["bed_clock"], _fmt_date_dots(ln["bed_date"])))
        if slp.get("earliest_wake_day"):
            ew = slp["earliest_wake_day"]
            tiles.append(_stat_tile("最早迎晨", ew["wake_clock"], _fmt_date_dots(ew["wake_date"])))
        if slp.get("longest_sleep_night"):
            ls = slp["longest_sleep_night"]
            tiles.append(_stat_tile("最长一夜", _fmt_hm(ls["asleep_minutes"]), _fmt_date_dots(ls["wake_date"])))
        dial = _render_circadian_dial_svg(
            slp.get("avg_bedtime"), slp.get("avg_wake_time"), slp.get("avg_main_sleep_minutes")
        )
        bedtime = _render_bedtime(slp["bedtime_distribution"])
        stats = f'<div class="glass-card tile-grid">{"".join(tiles)}</div>' if tiles else ""
        top_bento = f'<div class="sleep-bento">{dial}<div>{stats}{bedtime}</div></div>' if dial else stats + bedtime
        stage_pct = slp.get("stage_share_pct") or {}
        stage_days = slp.get("total_stage_days") or 0
        coverage = slp.get("stage_coverage_ratio")
        stage_card = (
            _render_ribbon_card(
                "睡眠分期结构",
                f"有分期 {stage_days} 天" + (f" · 覆盖记录时长 {coverage:.1%}" if coverage is not None else ""),
                [
                    ("深睡", stage_pct.get("deep", 0), "var(--c-deep)"),
                    ("REM", stage_pct.get("rem", 0), "var(--c-rem)"),
                    ("浅睡", stage_pct.get("light", 0), "var(--c-light)"),
                    ("清醒", stage_pct.get("awake", 0), "var(--c-awake)"),
                ],
            )
            if stage_days and stage_pct
            else ""
        )
        return top_bento + stage_card

    if chapter_id == "workouts":
        wk = report["workouts"]
        tiles = [_stat_tile("累计时长", f"{wk['total_hours']:.1f} 小时", f"活跃 {wk['active_days']} 天")]
        if wk.get("favorite_sport"):
            fav = wk["favorite_sport"]
            tiles.append(_stat_tile("最爱项目", fav["label"], f"{fav['sessions']} 次奔赴"))
        if wk.get("total_distance_km") is not None:
            tiles.append(_stat_tile("专项里程", f"{wk['total_distance_km']:,} km", "含记录距离项目"))
        if wk.get("preferred_time_label"):
            tiles.append(_stat_tile("常出发于", wk["preferred_time_label"], "最偏爱的运动时段"))
        return f'<div class="glass-card tile-grid">{"".join(tiles)}</div>' + _render_workouts_viz(wk)

    if chapter_id == "vitals":
        vt = report["vitals"]
        hr, st, sp, bd = vt["heart_rate"], vt["stress"], vt["spo2"], vt["body"]
        tiles = []
        if hr.get("avg_resting_bpm") is not None:
            sub = f"最低 {hr['lowest_resting_day']['bpm']} bpm" if hr.get("lowest_resting_day") else f"{hr['resting_days']} 天"
            tiles.append(_stat_tile("静息心率", f"{hr['avg_resting_bpm']} bpm", sub))
        if hr.get("highest_bpm_moment"):
            hm = hr["highest_bpm_moment"]
            tiles.append(_stat_tile("最高心跳", f"{hm['bpm']} bpm", _fmt_date_dots(hm["date"])))
        if st.get("avg_stress") is not None:
            sub = f"最松弛 {_fmt_date_dots(st['calmest_day']['date'])}" if st.get("calmest_day") else f"{st['observed_days']} 天"
            tiles.append(_stat_tile("日均压力", f"{st['avg_stress']} 分", sub))
        if sp.get("avg_spo2") is not None:
            sub = f"区间最低 {sp['min_spo2']}%" if sp.get("min_spo2") is not None else f"{sp['observed_days']} 天"
            tiles.append(_stat_tile("平均血氧", f"{sp['avg_spo2']}%", sub))
        if bd.get("end_weight_kg") is not None:
            delta_s = (
                f"年内变化 {bd['weight_delta_kg']:+.2f} kg"
                if bd.get("weight_delta_kg") is not None
                else f"记录 {bd['measurement_count']} 次"
            )
            tiles.append(_stat_tile("体征印记", f"{bd['end_weight_kg']} kg", delta_s))
        z = hr.get("zone_pct") or {}
        hr_ribbon = _render_ribbon_card(
            "心率强度织带",
            "全年心率样本区间占比",
            [
                ("低于 60", z.get("rest", 0), "var(--c-oxygen)"),
                ("轻度 60–99", z.get("light", 0), "var(--c-mint)"),
                ("中等 100–139", z.get("moderate", 0), "var(--c-amber)"),
                ("高强 ≥140", z.get("vigorous", 0), "var(--c-rose)"),
            ],
        )
        sl = st.get("level_pct") or {}
        stress_ribbon = _render_ribbon_card(
            "心境张弛分布",
            f"覆盖 {st.get('observed_days', 0)} 天压力采样",
            [
                ("松弛低压力", sl.get("low", 0), "var(--c-mint)"),
                ("平稳中等", sl.get("medium", 0), "var(--c-amber)"),
                ("紧绷高压力", sl.get("high", 0), "var(--c-rose)"),
            ],
        )
        return (
            f'<div class="glass-card tile-grid">{"".join(tiles)}</div>'
            + _render_resting_hr_svg(vt["monthly_resting_hr"])
            + hr_ribbon
            + stress_ribbon
        )

    if chapter_id == "milestones":
        seasons_html = _render_seasons_quadrant(report.get("seasons") or [])
        cards = []
        for idx, m in enumerate(report["milestones"], 1):
            cards.append(
                '<article class="glass-card ticket-card">'
                f'<div class="ticket-top"><span>0{idx} · {_e(m["tag"])}</span><time>{_e(_fmt_date_dots(m["date"]))}</time></div>'
                f'<strong class="ticket-val">{_e(m["headline"])}</strong>'
                f'<p class="ticket-detail">{_e(m["detail"])}</p>'
                "</article>"
            )
        tickets_html = f'<div class="ticket-grid">{"".join(cards)}</div>' if cards else ""
        return seasons_html + tickets_html

    if chapter_id == "persona":
        p = report["persona"]
        emblem = _persona_emblem_svg(p["emblem"])
        traits = "".join(f'<span class="glass-pill trait-tag">{_e(t)}</span>' for t in p["traits"])
        reasons = "".join(f"<li>{_e(r)}</li>" for r in p["evidence_reasons"])
        return (
            '<div class="glass-card persona-shell" '
            f'style="--p-accent:{_e(p["accent_hex"])};--p-accent-2:{_e(p["secondary_hex"])}">'
            f'<div class="persona-emblem-wrap">{emblem}</div>'
            f'<p class="persona-en">{_e(p["english_title"])}</p>'
            f'<h2 class="persona-title">{_e(p["title"])}</h2>'
            f'<p class="persona-sub">{_e(p["subtitle"])}</p>'
            '<blockquote class="persona-poem">'
            f'<p>{_e(p["poem"][0])}</p><p>{_e(p["poem"][1])}</p>'
            "</blockquote>"
            f'<p class="persona-reflect">{_e(p["reflection"])}</p>'
            f'<div class="trait-row">{traits}</div>'
            '<div class="persona-basis">'
            "<span>真实数据依据</span>"
            f"<ul>{reasons}</ul>"
            "</div>"
            '<div class="keepsake-actions">'
            '<button type="button" class="cta-btn" id="btn-save-poster">保存纪念海报 (PNG)</button>'
            '<button type="button" class="ghost-btn" id="btn-print-report">打印 / 存为 PDF</button>'
            "</div>"
            '<p class="poster-status" id="poster-status" aria-live="polite"></p>'
            "</div>"
        )

    return ""


def _build_embedded_payload(report: dict[str, Any]) -> dict[str, Any]:
    """Compact payload powering heatmap hydration + 1080x1920 Retina PNG poster."""
    act = report["activity"]
    slp = report["sleep"]
    wk = report["workouts"]
    vt = report["vitals"]
    p = report["persona"]

    metrics: list[dict[str, str]] = [
        {"label": "陪伴日夜", "value": f"{report['overview']['companion_days']} 天"},
    ]
    if act["has_data"] and act["total_steps"] is not None:
        metrics.append({"label": "累计步数", "value": f"{act['total_steps']:,} 步"})
    if slp["has_data"] and slp["total_sleep_hours"] is not None:
        metrics.append({"label": "累计安眠", "value": f"{slp['total_sleep_hours']:,.0f} 小时"})
    if wk["has_data"]:
        metrics.append({"label": "专项运动", "value": f"{wk['total_sessions']} 次"})
    elif vt["heart_rate"].get("avg_resting_bpm") is not None:
        metrics.append({"label": "静息心率", "value": f"{vt['heart_rate']['avg_resting_bpm']} bpm"})
    elif slp.get("latest_bedtime_night"):
        metrics.append({"label": "最晚合眼", "value": slp["latest_bedtime_night"]["bed_clock"]})
    if len(metrics) < 4 and vt["heart_rate"].get("avg_resting_bpm") is not None and not any(m["label"] == "静息心率" for m in metrics):
        metrics.append({"label": "静息心率", "value": f"{vt['heart_rate']['avg_resting_bpm']} bpm"})
    if len(metrics) < 4 and vt["heart_rate"].get("avg_all_bpm") is not None and not any(m["label"] in ("静息心率", "平均心率") for m in metrics):
        metrics.append({"label": "平均心率", "value": f"{vt['heart_rate']['avg_all_bpm']} bpm"})
    if len(metrics) < 4 and vt["stress"].get("avg_stress") is not None:
        metrics.append({"label": "日均压力", "value": f"{vt['stress']['avg_stress']} 分"})
    if len(metrics) < 4 and vt["spo2"].get("avg_spo2") is not None:
        metrics.append({"label": "平均血氧", "value": f"{vt['spo2']['avg_spo2']}%"})
    if len(metrics) < 4 and vt["body"].get("end_weight_kg") is not None:
        metrics.append({"label": "最近体重", "value": f"{vt['body']['end_weight_kg']} kg"})

    hm_rows = act.get("heatmap") or []
    hm_compact = None
    if hm_rows and any(c["level"] is not None for c in hm_rows):
        hm_compact = {
            "year": report["year"],
            "firstWd": hm_rows[0]["weekday"],
            "elapsed": report["overview"]["days_elapsed"],
            "steps": [c["steps"] for c in hm_rows],
            # One character per day; '-' is missing, while '0' is a recorded zero.
            "levels": "".join("-" if c["level"] is None else str(c["level"]) for c in hm_rows),
        }

    return {
        "year": report["year"],
        "version": report["version"],
        "source": "演示数据" if report["source"] == "demo" else "本地离线档案",
        "timezone": report["timezone"],
        "span": f"{report['period']['start_date']} — {report['period']['end_date']}",
        "heatmap": hm_compact,
        "persona": {
            "id": p["id"],
            "title": p["title"],
            "english_title": p["english_title"],
            "subtitle": p["subtitle"],
            "poem": p["poem"],
            "emblem": p["emblem"],
            "accent_hex": p["accent_hex"],
            "secondary_hex": p["secondary_hex"],
            "traits": p["traits"],
            "evidence_reasons": p["evidence_reasons"][:2],
        },
        "metrics": metrics[:4],
        "themes": {
            tid: {
                "bgTop": spec.poster_bg_top,
                "bgBottom": spec.poster_bg_bottom,
                "accent": spec.poster_accent,
                "ink": spec.poster_ink,
                "muted": spec.poster_muted,
                "line": spec.poster_line,
            }
            for tid, spec in THEMES.items()
        },
    }


_CSS = r"""
:root {
  --font-serif: "Songti SC", "STSong", "Noto Serif CJK SC", "Source Han Serif SC", "PingFang SC", Georgia, serif;
  --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Segoe UI Variable Text",
    "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", sans-serif;
  --font-mono: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, monospace;
  --ease: cubic-bezier(0.2, 0.76, 0.19, 1);
  --c-deep: #6b80ff;
  --c-rem: #ba96ff;
  --c-light: #6ecbe0;
  --c-awake: #ebb07a;
  --c-oxygen: #5cd5df;
  --c-mint: #62d4a2;
  --c-amber: #f0b865;
  --c-rose: #f27292;
}

:root, :root[data-theme="moonlight"] {
  color-scheme: dark;
  --bg: #08111f;
  --bg-2: #101b2e;
  --ink: #f7f4ec;
  --ink-2: #c8d0e2;
  --ink-3: #abbad0;
  --accent: #ffda98;
  --accent-2: #75e6d6;
  --glass-hi: rgba(220, 241, 255, 0.087);
  --glass-lo: rgba(255, 255, 255, 0.032);
  --glass-strong: rgba(20, 28, 52, 0.78);
  --glass-edge: rgba(230, 243, 255, 0.14);
  --glass-edge-hi: rgba(255, 255, 255, 0.30);
  --specular-top: rgba(255, 255, 255, 0.19);
  --specular-bot: rgba(255, 255, 255, 0.05);
  --sheen: rgba(255, 255, 255, 0.14);
  --line: rgba(255, 255, 255, 0.11);
  --line-strong: rgba(255, 255, 255, 0.24);
  --orb-1: rgba(80, 125, 210, 0.34);
  --orb-2: rgba(58, 190, 181, 0.26);
  --orb-3: rgba(205, 142, 84, 0.16);
  --hm-0: rgba(255, 255, 255, 0.055);
  --hm-1: rgba(236, 208, 153, 0.24);
  --hm-2: rgba(236, 208, 153, 0.46);
  --hm-3: rgba(236, 208, 153, 0.72);
  --hm-4: #f4d28c;
  --btn-bg: linear-gradient(135deg, #f3dca8, #d8aa65);
  --btn-ink: #171209;
  --glass-shadow: 0 18px 46px -24px rgba(0, 4, 18, 0.48);
}

:root[data-theme="paper"] {
  color-scheme: light;
  --bg: #fbf9f4;
  --bg-2: #e8edf0;
  --ink: #1b202b;
  --ink-2: #484f60;
  --ink-3: #535d70;
  --accent: #9c3e29;
  --accent-2: #166e68;
  --glass-hi: rgba(255, 255, 255, 0.76);
  --glass-lo: rgba(255, 253, 248, 0.44);
  --glass-strong: rgba(255, 253, 249, 0.88);
  --glass-edge: rgba(255, 255, 255, 0.82);
  --glass-edge-hi: rgba(181, 76, 53, 0.36);
  --specular-top: rgba(255, 255, 255, 0.96);
  --specular-bot: rgba(45, 36, 22, 0.06);
  --sheen: rgba(255, 255, 255, 0.55);
  --line: rgba(27, 32, 43, 0.10);
  --line-strong: rgba(27, 32, 43, 0.22);
  --orb-1: rgba(226, 152, 114, 0.28);
  --orb-2: rgba(74, 162, 150, 0.20);
  --orb-3: rgba(196, 168, 122, 0.22);
  --hm-0: rgba(27, 32, 43, 0.055);
  --hm-1: rgba(181, 76, 53, 0.20);
  --hm-2: rgba(181, 76, 53, 0.42);
  --hm-3: rgba(181, 76, 53, 0.68);
  --hm-4: #b54c35;
  --btn-bg: linear-gradient(135deg, #2b3142, #181c26);
  --btn-ink: #f8f5ee;
  --glass-shadow: 0 22px 54px -26px rgba(45, 36, 22, 0.20), 0 2px 10px -2px rgba(45, 36, 22, 0.08);
}

/* Chapter-adaptive atmospheric mood tinting */
body[data-mood="activity"] { --orb-1: rgba(84, 206, 152, 0.30); --orb-2: rgba(242, 186, 102, 0.24); --orb-3: rgba(88, 180, 228, 0.18); }
body[data-mood="sleep"] { --orb-1: rgba(154, 124, 255, 0.34); --orb-2: rgba(124, 164, 255, 0.22); --orb-3: rgba(236, 208, 153, 0.16); }
body[data-mood="workouts"] { --orb-1: rgba(255, 124, 78, 0.30); --orb-2: rgba(245, 198, 112, 0.24); --orb-3: rgba(238, 106, 142, 0.18); }
body[data-mood="vitals"] { --orb-1: rgba(86, 208, 220, 0.30); --orb-2: rgba(238, 112, 146, 0.22); --orb-3: rgba(114, 150, 245, 0.20); }
body[data-mood="milestones"] { --orb-1: rgba(236, 186, 118, 0.28); --orb-2: rgba(98, 202, 178, 0.22); --orb-3: rgba(176, 154, 255, 0.20); }
body[data-mood="persona"] {
  --orb-1: var(--persona-orb-1, rgba(96, 118, 245, 0.34));
  --orb-2: var(--persona-orb-2, rgba(236, 200, 134, 0.22));
}

*, *::before, *::after { box-sizing: border-box; }
html {
  scroll-behavior: smooth;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--font-sans);
  -webkit-font-smoothing: antialiased;
}
body {
  margin: 0;
  min-height: 100vh;
  background: linear-gradient(165deg, var(--bg), var(--bg-2));
  overflow-x: hidden;
  position: relative;
}

/* The soft focus follows the chapter, without continuously moving a blurred layer. */
.atmos { position: fixed; inset: 0; overflow: hidden; pointer-events: none; }
.orb {
  position: absolute; width: 86vmax; aspect-ratio: 1;
  background: radial-gradient(closest-side, currentColor, transparent); transition: color 850ms var(--ease);
}
.orb-a { left: -42vmax; top: -37vmax; color: var(--orb-1); }
.orb-b { right: -24vmax; top: -24vmax; color: var(--orb-2); }
.orb-c { left: 8vw; bottom: -61vmax; color: var(--orb-3); }

/* Apple Liquid Glass primitives */
.glass-card, .glass-pill, .glass-dock {
  background: linear-gradient(150deg, var(--glass-hi), var(--glass-lo));
  backdrop-filter: blur(28px) saturate(185%);
  -webkit-backdrop-filter: blur(28px) saturate(185%);
  border: 1px solid var(--glass-edge);
  box-shadow: inset 0 1px 0.5px var(--specular-top), inset 0 -1px 0 var(--specular-bot), var(--glass-shadow);
}
.glass-card {
  border-radius: 24px;
  position: relative;
  overflow: hidden;
  -webkit-backdrop-filter: blur(18px) saturate(150%);
  backdrop-filter: blur(18px) saturate(150%);
  transition: border-color 260ms var(--ease), transform 260ms var(--ease);
}
.glass-card::after {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: radial-gradient(320px circle at var(--gx, 50%) var(--gy, 0%), var(--sheen), transparent 68%);
  opacity: 0;
  transition: opacity 280ms var(--ease);
}
.glass-card:hover::after { opacity: 1; }
.glass-card:hover { border-color: var(--glass-edge-hi); }

.progress-line {
  position: fixed;
  top: 0;
  left: 0;
  height: 2.5px;
  width: 100%;
  background: linear-gradient(90deg, var(--accent-2), var(--accent));
  z-index: 65;
  transform-origin: left;
  transform: scaleX(0);
}

.top-chrome {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  padding: max(12px, env(safe-area-inset-top)) clamp(16px, 4vw, 40px) 14px;
  background: linear-gradient(180deg, var(--bg), transparent);
  display: flex;
  justify-content: space-between;
  align-items: center;
  pointer-events: none;
  z-index: 55;
}
.chrome-actions {
  display: flex; pointer-events: auto; padding: 3px; border-radius: 30px; gap: 2px;
}
.brand-mark {
  display: inline-flex; align-items: center; gap: 10px; color: var(--ink);
  font-size: 12px; font-weight: 650; letter-spacing: .1em;
}
.brand-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); }
.theme-toggle {
  display: inline-flex; align-items: center; justify-content: center; gap: 7px;
  min-height: 44px; border: 0; border-radius: 24px; padding: 0 14px;
  font: 500 13px var(--font-sans); color: var(--ink); background: none; cursor: pointer;
  transition: transform 180ms var(--ease), background 180ms;
}
.theme-toggle[hidden], .chrome-actions:not(:has(button:not([hidden]))) { display: none; }
.theme-toggle:disabled { color: var(--ink-3); cursor: default; }
.theme-toggle::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--accent-2); }
.theme-toggle[aria-pressed="false"]::before { background: var(--ink-3); }
#theme-toggle::before { width: 14px; height: 14px; border: 1px solid; background: linear-gradient(110deg, currentColor 50%, transparent 50%); }
#theme-toggle, .theme-toggle:enabled:hover { background-color: var(--glass-strong); }

/* Floating Liquid Glass Capsule Dock */
.glass-dock {
  position: fixed;
  left: 50%;
  bottom: max(16px, env(safe-area-inset-bottom));
  transform: translateX(-50%);
  border-radius: 999px;
  padding: 5px;
  display: inline-flex;
  align-items: center;
  gap: 2px;
  background: var(--glass-strong);
  z-index: 55;
  max-width: calc(100vw - 24px);
  overflow-x: auto;
  scrollbar-width: none;
}
.glass-dock::-webkit-scrollbar { display: none; }
@media screen and (min-width: 960px) {
  .glass-dock { top: max(10px, env(safe-area-inset-top)); bottom: auto; }
}
.dock-indicator {
  display: none; position: absolute; left: 0; top: 5px; bottom: 5px; pointer-events: none;
  border-radius: 999px; background: var(--glass-hi); border: 1px solid var(--glass-edge);
  box-shadow: inset 0 1px 0 var(--specular-top), 0 2px 8px rgba(0, 0, 0, 0.14);
  transition: transform 380ms var(--ease), width 380ms var(--ease);
}
.glass-dock.has-indicator .dock-indicator { display: block; }
.dock-item {
  position: relative; z-index: 1;
  border: none;
  background: transparent;
  color: var(--ink-3);
  font-family: inherit;
  font-size: 12px;
  letter-spacing: 0.06em;
  padding: 7px 16px;
  border-radius: 999px;
  cursor: pointer;
  white-space: nowrap;
  transition: color 220ms var(--ease), transform 180ms var(--ease);
}
.dock-item:hover { color: var(--ink); }
.dock-item[aria-current="location"] {
  background: var(--glass-strong);
  color: var(--accent);
  box-shadow: inset 0 1px 0 var(--specular-top), 0 2px 8px rgba(0, 0, 0, 0.14);
}
.has-indicator .dock-item[aria-current="location"] { background: transparent; box-shadow: none; }

main { width: 100%; position: relative; z-index: 2; }
.chapter {
  min-height: 100svh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: clamp(82px, 10vh, 114px) clamp(18px, 5vw, 56px) clamp(96px, 12vh, 128px);
  position: relative;
  scroll-margin-top: 0;
}
.chapter:not([data-chapter="opening"]) {
  contain: layout style;
}
.chapter-inner {
  width: 100%;
  max-width: 1040px;
  font-variant-numeric: tabular-nums;
  margin: 0 auto;
  min-width: 0;
}
/* Animate only nodes as they arrive, and never replace a number with an intermediate value. */
.enter, .cover-copy { animation: rise 520ms var(--ease) backwards; }
.enter .hero-line, .cover-figure { animation: rise 640ms var(--ease) 80ms backwards; }
.enter .persona-emblem-wrap { animation: bloom 750ms var(--ease) 100ms backwards; }
@keyframes bloom { from { transform: scale(.76); opacity: .25; } }
.enter .trace { stroke-dasharray: 1; animation: draw 850ms var(--ease) 100ms backwards; }
.enter :is(.month-plot, .rhythm) i:not(.zero) {
  transform-origin: center bottom; animation: grow 540ms var(--ease) var(--lag, 0ms) backwards;
}
.enter :is(.sport-track i, .stage-ribbon) {
  transform-origin: left; animation: extend 650ms var(--ease) 80ms backwards;
}
@keyframes rise { from { opacity: .56; transform: translateY(14px); } }
@keyframes grow { from { transform: scaleY(.06); } }
@keyframes extend { from { transform: scaleX(.12); } }
@keyframes draw { from { stroke-dashoffset: 1; } }
.sr-only {
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0;
}

.chapter-head {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center;
  column-gap: 42px; margin-bottom: 32px;
}
.kicker {
  display: flex; align-items: center; gap: 12px;
  font-size: 13px; font-weight: 550; letter-spacing: .15em; color: var(--accent); margin: 0 0 16px;
}
.kicker::before { content: ""; height: 1px; width: 26px; background: currentColor; }
.chapter-title {
  font-weight: 600; font-size: clamp(27px, 3.2vw, 40px);
  line-height: 1.28; text-wrap: balance; letter-spacing: -.01em; margin: 0;
}
.hero-line {
  grid-area: 1 / 2 / 4; display: flex; align-items: baseline; gap: 10px;
  color: var(--accent-2);
}
.hero-num { font-size: clamp(44px, 6.5vw, 78px); font-weight: 580; line-height: 1; letter-spacing: -.055em; }
.hero-unit { font-size: 15px; color: var(--ink-2); letter-spacing: .06em; }
.prose { display: grid; gap: 10px; max-width: 620px; }
.prose p { margin: 0; font-size: 15px; line-height: 1.84; text-wrap: pretty; color: var(--ink-2); }
.chapter-head .prose { margin-top: 14px; }
.chapter-head p, .cover-copy .prose p { text-wrap: balance; }
.chapter-foot { font-size: 13px; line-height: 1.7; color: var(--ink-3); margin: 18px 0 0; }
.chapter-notes {
  display: grid; grid-template-columns: 1fr 4fr; gap: 24px; padding: 24px 0;
  margin-top: 32px; border-block: 1px solid var(--line);
}
.chapter-notes h3 { margin: 3px 0; font-size: 14px; letter-spacing: .12em; color: var(--accent); }
.chapter-notes .prose { max-width: 45em; }

/* Cover opening */
.cover-grid {
  display: grid; grid-template-columns: 1.09fr 1fr; align-items: center;
  gap: clamp(32px, 6vw, 92px);
}
.cover-eyebrow {
  display: flex; align-items: center; gap: 10px;
  color: var(--accent); font-size: 13px; font-weight: 550; letter-spacing: .12em; margin: 0 0 24px;
}
.cover-copy .chapter-title { font-family: var(--font-serif); font-weight: 550; font-size: clamp(28px,3.5vw,45px); }
.cover-year {
  display: flex; align-items: baseline; flex-wrap: wrap; gap: 0 16px;
  margin: 6px 0 24px; font-size: clamp(68px,9vw,112px); font-weight: 600;
  line-height: 1.08; letter-spacing: -.07em; font-variant-numeric: tabular-nums;
}
.cover-year span { font-size: 16px; letter-spacing: .1em; color: var(--ink-2); font-weight: 450; }
.cover-meta { margin-top: 20px; color: var(--ink-3); font-size: 13px; font-variant-numeric: tabular-nums; }
.cover-next { display: inline-flex; align-items: center; gap: 22px; text-decoration: none; }
.cover-copy .cover-next { margin-top: 24px; }
.cover-next span { font-size: 18px; line-height: 1; transition: transform 270ms var(--ease); }
.cover-next:hover span { transform: translateX(4px); }
.cover-figure { margin: 0; min-width: 0; }
.cover-orbit {
  position: relative; width: min(100%, 392px); aspect-ratio: 1; margin: auto; border-radius: 50%;
  background: linear-gradient(145deg, var(--glass-hi), transparent 55%, var(--glass-lo));
  box-shadow: inset 0 1px 1px var(--specular-top), inset 0 -1px 2px var(--glass-edge), var(--glass-shadow);
}
.cover-orbit::before {
  content: ""; position: absolute; inset: 20%; border-radius: 50%;
  background: linear-gradient(155deg, var(--glass-hi), transparent);
  box-shadow: inset 0 1px 1px var(--specular-top);
}
.cover-orbit svg { display: block; width: 100%; height: 100%; }
.orbit-ticks { stroke: var(--ink-2); opacity: .6; }
.orbit-track, .orbit-guide { stroke: var(--line-strong); }
.orbit-fill { stroke: url(#cover-arc); stroke-linecap: round; animation: cover-draw 1100ms var(--ease) 100ms backwards; }
@keyframes cover-draw { from { stroke-dashoffset: var(--cover-p); } }
.orbit-value {
  position: absolute; inset: 0; display: grid; place-content: center; text-align: center; gap: 8px;
}
.orbit-value strong { font: 580 clamp(44px, 7vw, 86px)/1 var(--font-sans); letter-spacing: -.055em; }
.orbit-value span, .cover-figure figcaption span { color: var(--ink-3); font-size: 13px; }
.cover-figure figcaption { text-align: center; display: grid; gap: 4px; line-height: 1.65; margin-top: 24px; }
.cover-figure figcaption strong { color: var(--ink); font-size: 15px; font-weight: 600; }
.trait-row { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; }
.trait-tag {
  font-size: 12px;
  padding: 5px 13px;
  border-radius: 999px;
  color: var(--ink-2);
  letter-spacing: 0.06em;
  box-shadow: inset 0 1px 0 var(--specular-top);
}
.cta-btn, .ghost-btn {
  margin-top: 10px;
  border-radius: 999px;
  font-family: inherit;
  font-size: 14px;
  letter-spacing: 0.08em;
  padding: 12px 28px;
  cursor: pointer;
  min-height: 44px;
  transition: transform 220ms var(--ease), box-shadow 220ms var(--ease), border-color 220ms var(--ease);
}
.cta-btn {
  border: 1px solid rgba(255, 255, 255, 0.22);
  background: var(--btn-bg);
  color: var(--btn-ink);
  font-weight: 600;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.45), 0 14px 32px -12px rgba(232, 197, 137, 0.48);
}
.cta-btn:hover { transform: translateY(-2px); }
.ghost-btn {
  border: 1px solid var(--glass-edge-hi);
  background: var(--glass-lo);
  backdrop-filter: blur(16px);
  color: var(--ink);
}
.ghost-btn:hover { border-color: var(--accent); color: var(--accent); transform: translateY(-2px); }

/* A single stat strip leaves the heavier material for the charts. */
.tile-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(138px, 1fr));
  padding: 20px 0; margin-bottom: 16px; gap: 18px 0;
}
.tile-grid:empty { display: none; }
.stat-tile { padding: 0 clamp(14px,2vw,26px); display: grid; align-content: start; gap: 6px; }
.stat-tile + .stat-tile { border-left: 1px solid var(--line-strong); }
.tile-label, .tile-sub { font-size: 13px; color: var(--ink-2); }
.tile-sub { color: var(--ink-3); font-size: 12px; }
.tile-val { font-size: clamp(18px,2vw,24px); font-weight: 580; letter-spacing: -.02em; overflow-wrap: anywhere; }
.step-plots, .sleep-bento { display: grid; grid-template-columns: 1.52fr 1fr; gap: 16px; }
.step-plots > :only-child { grid-column: 1 / -1; }
.sleep-bento { grid-template-columns: .84fr 1.32fr; }
.sleep-bento .tile-grid { grid-template-columns: 1fr 1fr; }
.sleep-bento .stat-tile:nth-child(odd) { border: 0; }
.sleep-bento .stat-tile:last-child:nth-child(odd) { grid-column: 1 / -1; }
.dial-card { display: grid; grid-template-rows: auto 1fr; }
.dial-svg { width: 100%; max-width: 320px; align-self: center; margin: auto; }
.dial-mark { fill: var(--ink-3); font-size: 10px; }
.dial-center-num { fill: var(--ink); font-size: 21px; letter-spacing: -.04em; font-weight: 600; }
.dial-center-sub { fill: var(--ink-2); font-size: 9px; }
.dial-card, .viz-card { padding: 22px 24px; margin-bottom: 16px; min-width: 0; }
.viz-head {
  display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
  gap: 6px 12px; margin-bottom: 16px; font-size: 16px; font-weight: 600;
}
.viz-sub { font-size: 13px; font-weight: 400; color: var(--ink-3); }
.viz-svg { width: 100%; height: auto; display: block; overflow: visible; }
.chart-axis { fill: var(--ink-3); font-size: 10px; }
.chart-val { fill: var(--ink-2); font-size: 11px; }
.pulse-line { fill: none; stroke: var(--accent); stroke-width: 2.3; stroke-linecap: round; stroke-linejoin: round; }
.pulse-dot { fill: var(--bg); stroke: var(--accent); stroke-width: 2.1; }
.month-plot, .rhythm {
  position: relative; display: flex; height: 174px; padding: 36px 0 26px;
}
.month-plot label, .rhythm > div {
  flex: 1; display: flex; align-items: end; justify-content: center; min-width: 0;
}
.month-plot label { cursor: pointer; touch-action: manipulation; }
.month-plot i, .rhythm i {
  width: min(54%, 28px); background-color: var(--accent-2); opacity: .77;
  border-radius: 10px 10px 4px 4px; transition: opacity .2s, background-color .25s;
}
.month-plot i:not([style],.zero) { height: 2px; background: var(--ink-3); }
.month-plot .zero { background: none; color: var(--ink); font: 500 12px var(--font-sans); text-align: center; }
.month-plot span {
  position: absolute; left: 0; top: 0; color: var(--accent); font-size: 14px;
  pointer-events: none; opacity: 0; transform: translateY(3px); transition: transform 240ms var(--ease);
}
.month-plot :checked + span { opacity: 1; transform: none; }
.month-plot label:hover i { opacity: 1; }
.month-plot label:active i { transform: scaleX(.9); }
.month-plot i[style], .rhythm i {
  background-image: linear-gradient(180deg, rgba(255,255,255,.13), transparent 45%, rgba(0,0,0,.12));
}
.month-plot i[style] { min-height: 1px; }
.month-plot small, .rhythm small { position: absolute; bottom: 0; font-size: 12px; color: var(--ink-2); }
.month-plot :focus-visible ~ small { outline: 2px solid var(--accent); outline-offset: 3px; }
.month-plot :checked ~ small, .rhythm .peak b { color: var(--accent); font-weight: 650; }
.month-plot :checked ~ i:not(.zero), .rhythm .peak i { background-color: var(--accent); opacity: 1; }
.rhythm b { position: absolute; top: 2px; font-size: 12px; font-weight: 500; color: var(--ink-2); }
.bedtime { height: 138px; }
.bedtime i { background-color: var(--c-rem); }

/* Heatmap */
.hm-scroll { overflow-x: auto; padding-bottom: 4px; scrollbar-width: thin; scrollbar-color: var(--line-strong) transparent; }
.hm-svg { width: 100%; min-width: 560px; height: auto; display: block; }
.hm-month, .hm-wd { fill: var(--ink-3); font-size: 9.5px; }
.hm-cell { cursor: pointer; }
.hm-cell:hover { opacity: 0.78; stroke: var(--ink); stroke-width: 0.9; }
.hm-cell.is-selected { stroke: var(--ink); stroke-width: 1.5; }
.hm-picker:not([hidden]) {
  display: flex; align-items: center; gap: 12px; color: var(--ink-2); font-size: 13px; margin-top: 10px;
}
.hm-picker input { flex: 1; min-width: 0; min-height: 44px; accent-color: var(--accent); }
.hm-empty { fill: var(--hm-0); }
.hm-future { fill: transparent; stroke: var(--line-strong); stroke-width: .6; stroke-dasharray: 2; }
#hm-future::after { content: ""; display: inline-block; width: 10px; height: 10px; margin-left: 5px; border: 1px dashed var(--line-strong); }
.hm-l0 { fill: none; stroke: var(--ink-3); stroke-width: .8; }
.hm-l1 { fill: var(--hm-1); }
.hm-l2 { fill: var(--hm-2); }
.hm-l3 { fill: var(--hm-3); }
.hm-l4 { fill: var(--hm-4); }
.hm-legend { display: flex; align-items: center; justify-content: flex-end; gap: 5px; margin-top: 8px; font-size: 11px; color: var(--ink-3); }
.hm-swatch { width: 10px; height: 10px; border-radius: 2.5px; display: inline-block; }
.hm-swatch.hm-empty { background: var(--hm-0); }
.hm-swatch.hm-l0 { border: 1px solid var(--ink-3); }
.hm-swatch.hm-l1 { background: var(--hm-1); }
.hm-swatch.hm-l2 { background: var(--hm-2); }
.hm-swatch.hm-l3 { background: var(--hm-3); }
.hm-swatch.hm-l4 { background: var(--hm-4); }

/* Ribbons, workouts, seasons, tickets */
.stage-ribbon { display: flex; height: 13px; border-radius: 999px; overflow: hidden; gap: 2px; background: var(--line); }
.stage-ribbon i { display: block; height: 100%; }
.stage-legend { display: flex; flex-wrap: wrap; gap: 10px 18px; margin-top: 12px; font-size: 12.5px; color: var(--ink-2); }
.stage-legend em { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
.sport-list { display: flex; flex-direction: column; gap: 13px; }
.sport-meta { display: flex; justify-content: space-between; gap: 12px; font-size: 13.5px; margin-bottom: 6px; }
.sport-meta span { color: var(--ink-3); font-variant-numeric: tabular-nums; }
.sport-track { height: 8px; border-radius: 999px; background: var(--line); overflow: hidden; }
.sport-track i { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--accent-2), var(--accent)); }
.wk-months { display: grid; grid-template-columns: repeat(12, 1fr); gap: 4px; margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--line); }
.wk-m { display: flex; flex-direction: column; align-items: center; gap: 6px; }
.wk-dot { width: 12px; height: 12px; border-radius: 50%; background: var(--line-strong); display: block; }
.wk-dot-on { background: var(--accent); box-shadow: 0 0 10px var(--accent); }
.wk-m small { font-size: 10.5px; color: var(--ink-3); }

.season-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
.season-card { padding: 16px 17px; border-radius: 20px; display: flex; flex-direction: column; gap: 10px; }
.season-top { display: flex; align-items: baseline; justify-content: space-between; border-bottom: 1px solid var(--line); padding-bottom: 8px; }
.season-top strong { font-family: var(--font-serif); font-size: 24px; font-weight: 500; color: var(--ink); }
.season-top small { font-size: 11.5px; color: var(--accent); letter-spacing: 0.08em; }
.season-metrics { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--ink-2); font-variant-numeric: tabular-nums; }
.season-metrics span { display: flex; justify-content: space-between; gap: 6px; }
.season-metrics b { color: var(--ink); font-weight: 600; }
.season-empty { color: var(--ink-3); }

.ticket-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(225px, 1fr)); gap: 13px; }
.ticket-card { padding: 18px 20px; border-radius: 20px; display: flex; flex-direction: column; gap: 8px; }
.ticket-top { display: flex; justify-content: space-between; align-items: center; font-size: 11.5px; letter-spacing: 0.08em; color: var(--accent); }
.ticket-top time { font-family: var(--font-mono); color: var(--ink-3); }
.ticket-val { font-family: var(--font-serif); font-size: 26px; font-weight: 500; color: var(--ink); font-variant-numeric: tabular-nums; }
.ticket-detail { margin: 0; font-size: 13px; color: var(--ink-2); line-height: 1.65; }

/* Persona Finale */
.chapter[data-chapter="persona"] .chapter-inner { max-width: 820px; }
.persona-shell {
  --accent: var(--p-accent, #ecd099);
  --accent-2: var(--p-accent-2, #8fb0ff);
  border-radius: 32px;
  padding: clamp(30px, 5vw, 52px);
  text-align: center;
}
html[data-theme="paper"] .persona-shell {
  --accent: color-mix(in srgb, var(--p-accent, #b64d36) 54%, #1b202b);
  --accent-2: color-mix(in srgb, var(--p-accent-2, #3264a8) 54%, #1b202b);
}
@media print {
  .persona-shell {
    --accent: #3d352e;
    --accent-2: #2d4c7c;
  }
}
.persona-shell::before {
  content: "";
  position: absolute;
  inset: 12px;
  border: 1px solid var(--line);
  border-radius: 22px;
  pointer-events: none;
}
.persona-emblem-wrap { display: inline-flex; align-items: center; justify-content: center; color: var(--accent); margin-bottom: 8px; }
.persona-en { margin: 0; font-size: 12px; letter-spacing: 0.24em; text-transform: uppercase; color: var(--ink-3); }
.persona-title { font-family: var(--font-serif); font-size: clamp(36px, 6.2vw, 56px); font-weight: 500; letter-spacing: 0.08em; margin: 10px 0 8px; color: var(--ink); }
.persona-sub { margin: 0 auto 22px; max-width: 480px; font-size: 15px; color: var(--ink-2); line-height: 1.75; }
.persona-poem {
  margin: 0 auto 22px;
  padding: 16px 20px;
  max-width: 530px;
  border-top: 1px solid var(--line);
  border-bottom: 1px solid var(--line);
  font-family: var(--font-serif);
  font-size: clamp(16px, 2.2vw, 19.5px);
  line-height: 1.98;
  color: var(--ink);
}
.persona-poem p { margin: 0; }
.persona-reflect { margin: 0 auto 22px; max-width: 560px; font-size: 14.5px; line-height: 1.92; color: var(--ink-2); }
.persona-basis {
  margin: 22px auto 0;
  max-width: 520px;
  text-align: left;
  padding: 15px 18px;
  border-radius: 16px;
  background: var(--glass-lo);
  border: 1px solid var(--line);
}
.persona-basis span { display: block; font-size: 11.5px; letter-spacing: 0.14em; color: var(--ink-3); margin-bottom: 8px; }
.persona-basis ul { margin: 0; padding-left: 18px; font-size: 13px; line-height: 1.82; color: var(--ink-2); }
.keepsake-actions { display: flex; flex-wrap: wrap; justify-content: center; gap: 12px; margin-top: 24px; }
.poster-status { margin: 12px 0 0; min-height: 20px; font-size: 12.5px; color: var(--ink-3); }

.colophon { text-align: center; padding: 18px 20px 88px; font-size: 12px; line-height: 1.9; color: var(--ink-3); position: relative; z-index: 2; }

.dock-item { display: inline-flex; align-items: center; justify-content: center; min-height: 44px; text-decoration: none; }
:where(a, button, input):focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
.theme-toggle:focus-visible { outline: 2px solid var(--accent); }
.dock-item:active, .theme-toggle:active, .cta-btn:active, .ghost-btn:active { transform: scale(0.96); }
@supports not (backdrop-filter: blur(1px)) {
  .glass-card, .glass-pill, .glass-dock { background: var(--glass-strong); }
}
@media screen and (max-width: 800px) {
  .top-chrome { background: linear-gradient(180deg, var(--bg) 40%, transparent); }
  body::after {
    content: ""; position: fixed; inset: auto 0 0; height: calc(94px + env(safe-area-inset-bottom));
    z-index: 50; background: linear-gradient(transparent, var(--bg)); pointer-events: none;
  }
  .theme-toggle { padding-inline: 11px; font-size: 12px; }
  .chapter { padding: max(86px, calc(env(safe-area-inset-top) + 74px)) 16px max(96px, calc(env(safe-area-inset-bottom) + 80px)); }
  .chapter-inner { max-width: 580px; }
  .chapter-head, .chapter-notes, .step-plots, .sleep-bento { display: block; }
  .chapter-head { margin-bottom: 20px; }
  .kicker { margin-bottom: 10px; font-size: 12px; }
  .chapter-title { font-size: clamp(24px, 6vw, 34px); }
  .hero-line { flex-wrap: wrap; gap: 8px; margin-top: 14px; }
  .hero-num { font-size: clamp(38px, 11.6vw, 58px); }
  .hero-unit { font-size: 14px; }
  .prose p { font-size: 14px; line-height: 1.75; }
  .chapter-notes { margin-top: 24px; padding: 20px 0; }
  .chapter-notes h3 { margin-bottom: 12px; }
  .cover-grid { grid-template-columns: 1fr; gap: 24px; }
  .cover-eyebrow, .cover-year { margin-bottom: 14px; }
  .cover-meta, .cover-copy .cover-next { margin-top: 16px; }
  .cover-figure { display: grid; grid-template-columns: min(44%, 205px) 1fr; align-items: center; gap: 18px; }
  .cover-figure figcaption { text-align: left; margin-top: 0; }
  .orbit-value { gap: 3px; }
  .orbit-value strong { font-size: clamp(30px, 9vw, 44px); }
  .glass-card { -webkit-backdrop-filter: none; backdrop-filter: none; }
  .glass-dock, .glass-pill { -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px); }
  .dock-item { padding: 7px 10px; }
  .season-grid, .tile-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .season-card { padding: 14px; }
  .tile-grid { padding: 16px 0; }
  .stat-tile { padding: 0 14px; }
  .stat-tile:nth-child(odd) { border: 0; }
  .stat-tile:last-child:nth-child(odd) { grid-column: 1 / -1; }
  .tile-val { font-size: clamp(16px, 4.5vw, 21px); }
  .viz-card, .dial-card { padding: 16px; }
  .viz-head { margin-bottom: 12px; }
  .dial-svg { max-width: 232px; }
  .month-plot, .rhythm { height: 148px; }
  .bedtime { height: 126px; }
  .hm-legend { flex-wrap: wrap; }
  .chart-axis, .chart-val { font-size: 19px; }
}
@media screen and (max-width: 480px) {
  .wk-months { grid-template-columns: repeat(6, 1fr); row-gap: 12px; }
  .rhythm small, .rhythm b { font-size: 11px; }
  .cover-figure figcaption strong { font-size: 14px; }
  .persona-poem { padding-inline: 0; }
  .persona-shell { padding: 28px 22px; }
}
@media screen and (max-width: 380px) {
  .top-chrome { padding-inline: 12px; }
  .dock-item { padding-inline: 6px; min-width: min(44px, 12vw); letter-spacing: 0; }
  .brand-mark { letter-spacing: 0; gap: 6px; }
  .brand-mark, .theme-toggle { font-size: 11px; }
  .theme-toggle { padding-inline: 8px; }
  .cover-figure { gap: 12px; }
  .cover-figure figcaption span, .viz-sub { font-size: 12px; }
  .stat-tile, .season-card, .viz-card { padding-inline: 10px; }
  .rhythm b { font-size: 10px; }
}
@media (prefers-reduced-transparency: reduce) {
  .glass-card, .glass-pill, .glass-dock, .cover-orbit {
    background: var(--bg-2); -webkit-backdrop-filter: none; backdrop-filter: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto !important; }
  *, *::before, *::after { animation: none !important; transition: none !important; }
}
html[data-motion="off"] { scroll-behavior: auto !important; }
html[data-motion="off"] *, html[data-motion="off"] *::before, html[data-motion="off"] *::after {
  animation: none !important; transition: none !important;
}

@media (forced-colors: active) {
  .month-plot i[style], .rhythm i { background: CanvasText; forced-color-adjust: none; }
  .month-plot :checked ~ i:not(.zero) { background: Highlight; forced-color-adjust: none; }
  .hero-num { color: CanvasText; }
  .orbit-fill, .hm-cell.is-selected { stroke: Highlight; }
  .dock-item[aria-current="location"] { outline: 2px solid Highlight; outline-offset: -2px; }
}
@media print {
  :root, :root[data-theme] {
    color-scheme: light; background: #fff; --ink: #181b24; --ink-2: #343946; --ink-3: #505667;
    --bg: white; --accent: #88351f; --accent-2: #306d70; --line: #d6d9e2; --line-strong: #a2a8b4;
    --hm-0: #eff0f2; --hm-1: #eed6c3; --hm-2: #dea785; --hm-3: #cb7652; --hm-4: #963d22;
  }
  body { background: #ffffff !important; color: #181b24 !important; }
  .atmos, .progress-line, .top-chrome, .glass-dock, .keepsake-actions, .cta-btn, .poster-status { display: none !important; }
  .chapter { min-height: auto; padding: 20px 10px; display: block; }
  .chapter-head { break-after: avoid; }
  .month-plot, .rhythm, .stage-ribbon, .sport-track, .hm-svg { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  .glass-card, .cover-figure, .stat-tile { break-inside: avoid; }
  .hero-num { color: var(--ink); -webkit-text-fill-color: var(--ink); background: none; }
  .hm-picker { display: none !important; }
  .glass-card, .glass-pill, .cover-orbit { background: #ffffff !important; box-shadow: none !important; backdrop-filter: none !important; border-color: #d6d9e2 !important; }
  *, *::before, *::after { animation: none !important; transition: none !important; }
}
"""


_JS = r"""
(() => {
  const docEl = document.documentElement;
  const dataNode = document.getElementById('annual-report-data');
  const payload = dataNode ? JSON.parse(dataNode.textContent || '{}') : {};
  const chapters = Array.from(document.querySelectorAll('.chapter'));
  const dockBtns = Array.from(document.querySelectorAll('.dock-item'));
  const progress = document.getElementById('progress-line');
  const motionQuery = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  const motionBtn = document.getElementById('motion-toggle');
  let motionOff = false;
  const motionAllowed = () => !motionOff && !motionQuery?.matches;
  function syncMotion() {
    docEl.dataset.motion = motionAllowed() ? 'on' : 'off';
    if (!motionAllowed()) document.querySelectorAll('.enter').forEach(node => node.classList.remove('enter'));
    if (!motionBtn) return;
    motionBtn.hidden = false;
    motionBtn.textContent = motionAllowed() ? '动效开' : '动效关';
    motionBtn.disabled = !!motionQuery?.matches;
    motionBtn.setAttribute('aria-pressed', String(motionAllowed()));
    motionBtn.title = motionQuery?.matches ? '已遵循系统的减弱动态设置' : '切换动态效果';
  }
  syncMotion();
  motionQuery?.addEventListener?.('change', syncMotion);
  motionBtn?.addEventListener('click', () => { motionOff = !motionOff; syncMotion(); });

  // Bind persona aura colors for Finale atmospheric mood
  if (payload.persona && payload.persona.accent_hex) {
    document.body.style.setProperty('--persona-orb-1', payload.persona.accent_hex + '4d');
    document.body.style.setProperty('--persona-orb-2', (payload.persona.secondary_hex || payload.persona.accent_hex) + '38');
  }

  function hydrateHeatmap() {
    const mount = document.getElementById('hm-mount');
    const hm = payload.heatmap;
    if (!mount || !hm || !Array.isArray(hm.steps)) return;
    const cell = 9, pitch = 12, padL = 22, padT = 18;
    const total = hm.steps.length;
    const weeks = Math.ceil((hm.firstWd + total) / 7);
    const svgW = padL + weeks * pitch + 8;
    const svgH = padT + 7 * pitch + 10;
    const startUtc = Date.UTC(hm.year, 0, 1);
    const parts = [];
    const seenM = new Set();
    const tips = new Array(total);
    const number = new Intl.NumberFormat('en-US');
    for (let i = 0; i < total; i++) {
      const slot = hm.firstWd + i;
      const col = (slot / 7) | 0;
      const row = slot % 7;
      const x = padL + col * pitch;
      const y = padT + row * pitch;
      const d = new Date(startUtc + i * 86400000);
      const mm = d.getUTCMonth() + 1;
      const dd = d.getUTCDate();
      if (!seenM.has(mm) && dd <= 7) {
        seenM.add(mm);
        parts.push('<text class="hm-month" x="' + x + '" y="11">' + mm + '月</text>');
      }
      const st = hm.steps[i];
      const lv = hm.levels[i] === '-' ? null : Number(hm.levels[i]);
      const iso = hm.year + '-' + String(mm).padStart(2, '0') + '-' + String(dd).padStart(2, '0');
      tips[i] = iso + ' · ' + (i >= hm.elapsed ? '尚未到来' : st === null ? '未记录' : number.format(st) + ' 步');
      const cls = i >= hm.elapsed ? 'hm-future' : lv === null ? 'hm-empty' : ('hm-l' + lv);
      parts.push('<rect class="hm-cell ' + cls + '" x="' + x + '" y="' + y + '" width="' + cell + '" height="' + cell + '" rx="2.3" data-i="' + i + '"/>');
    }
    const wds = [[0, '一'], [2, '三'], [4, '五'], [6, '日']].map(
      ([r, t]) => '<text class="hm-wd" x="14" y="' + (padT + r * pitch + 7) + '" text-anchor="end">' + t + '</text>'
    ).join('');
    mount.innerHTML = '<svg class="hm-svg" viewBox="0 0 ' + svgW + ' ' + svgH + '" role="img" aria-label="' + hm.year + ' 年每日步数热力图">' + wds + parts.join('') + '</svg>';
    const readout = document.getElementById('hm-readout');
    const svgEl = mount.firstElementChild;
    const picker = document.getElementById('hm-index');
    if (!svgEl || !picker || !total) return;
    const cells = svgEl.querySelectorAll('.hm-cell');
    let selected = null;
    function selectDay(i, reveal) {
      if (!Number.isInteger(i) || i < 0 || i >= total) return;
      selected?.classList.remove('is-selected');
      selected = cells[i];
      selected?.classList.add('is-selected');
      picker.value = String(i);
      picker.setAttribute('aria-valuetext', tips[i]);
      if (readout) readout.textContent = tips[i];
      if (reveal && selected) {
        const cell = selected.getBoundingClientRect(), view = mount.getBoundingClientRect();
        if (cell.left < view.left || cell.right > view.right) {
          mount.scrollLeft += cell.left - view.left - view.width / 2;
        }
      }
    }
    document.getElementById('hm-future').hidden = hm.elapsed >= total;
    picker.max = String(total - 1);
    picker.parentElement.hidden = false;
    picker.addEventListener('input', () => selectDay(Number(picker.value), true));
    svgEl.addEventListener('pointerover', (ev) => {
      if (ev.pointerType === 'mouse' && ev.target.dataset?.i != null) selectDay(Number(ev.target.dataset.i), false);
    }, { passive: true });
    svgEl.addEventListener('click', (ev) => {
      if (ev.target.dataset?.i != null) selectDay(Number(ev.target.dataset.i), false);
    });
    let lastRecorded = total - 1;
    while (lastRecorded >= 0 && hm.steps[lastRecorded] === null) lastRecorded--;
    selectDay(lastRecorded < 0 ? 0 : lastRecorded, true);
    if ('ResizeObserver' in window) {
      let lastW = mount.clientWidth;
      new ResizeObserver(() => {
        if (Math.abs(mount.clientWidth - lastW) > 1) {
          lastW = mount.clientWidth;
          selectDay(Number(picker.value), true);
        }
      }).observe(mount);
    }
  }
  hydrateHeatmap();

  let activeIdx = -1;
  const indicator = document.querySelector('.dock-indicator');
  function placeIndicator(index) {
    const link = dockBtns[index];
    if (!indicator || !link) return;
    indicator.style.width = link.offsetWidth + 'px';
    indicator.style.transform = 'translate3d(' + link.offsetLeft + 'px,0,0)';
    link.parentElement.classList.add('has-indicator');
  }
  function setActive(index) {
    if (index === activeIdx || !chapters[index]) return;
    activeIdx = index;
    placeIndicator(index);
    dockBtns.forEach((btn, i) => btn.setAttribute('aria-current', i === index ? 'location' : 'false'));
    const mood = chapters[index]?.dataset?.chapter;
    if (mood) document.body.dataset.mood = mood;
    const link = dockBtns[index], dock = link?.parentElement;
    if (dock && link && dock.scrollWidth > dock.clientWidth) {
      const a = link.getBoundingClientRect(), b = dock.getBoundingClientRect();
      if (a.left < b.left || a.right > b.right) {
        dock.scrollTo({ left: dock.scrollLeft + a.left - b.left - (b.width - a.width) / 2,
          behavior: motionAllowed() ? 'smooth' : 'auto' });
      }
    }
  }

  if ('IntersectionObserver' in window) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          if (motionAllowed()) entry.target.classList.add('enter');
          io.unobserve(entry.target);
        }
      });
    }, { threshold: 0, rootMargin: '0px 0px -64px' });
    document.querySelectorAll('.month-plot,.rhythm').forEach(plot => {
      Array.from(plot.children).forEach((col, i) => col.style.setProperty('--lag', (24 * i) + 'ms'));
    });
    document.querySelectorAll('.chapter-head,.glass-card,.chapter-notes').forEach(node => io.observe(node));
  }

  let scrollRaf = 0;
  function updateProgress() {
    scrollRaf = 0;
    const max = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    if (progress) progress.style.transform = 'scaleX(' + Math.min(1, Math.max(0, window.scrollY / max)) + ')';
    // A viewport anchor works even when a chapter is many screens tall.
    const line = Math.max(90, window.innerHeight * 0.35);
    let index = 0;
    chapters.forEach((ch, i) => { if (ch.getBoundingClientRect().top <= line) index = i; });
    setActive(index);
  }
  function scheduleProgress() {
    if (!scrollRaf) scrollRaf = requestAnimationFrame(updateProgress);
  }
  window.addEventListener('scroll', scheduleProgress, { passive: true });
  window.addEventListener('resize', () => { placeIndicator(activeIdx); scheduleProgress(); }, { passive: true });
  document.fonts?.ready.then(() => placeIndicator(activeIdx));
  window.addEventListener('hashchange', scheduleProgress);
  updateProgress();

  // Delegated Liquid Glass cursor specular sheen (desktop only, rAF-throttled)
  if (window.matchMedia && window.matchMedia('(pointer: fine)').matches) {
    let sheenRaf = 0, lastEv = null;
    document.addEventListener('pointermove', (ev) => {
      if (!motionAllowed()) return;
      lastEv = ev;
      if (sheenRaf) return;
      sheenRaf = requestAnimationFrame(() => {
        sheenRaf = 0;
        const card = lastEv?.target?.closest?.('.glass-card');
        if (!card || card.querySelector('.hm-svg')) return;
        const r = card.getBoundingClientRect();
        card.style.setProperty('--gx', (lastEv.clientX - r.left).toFixed(0) + 'px');
        card.style.setProperty('--gy', (lastEv.clientY - r.top).toFixed(0) + 'px');
      });
    }, { passive: true });
  }

  const themeBtn = document.getElementById('theme-toggle');
  function syncThemeLabel() {
    if (!themeBtn) return;
    themeBtn.hidden = false;
    const cur = docEl.dataset.theme || 'moonlight';
    themeBtn.textContent = cur === 'moonlight' ? '晨雾' : '月色';
    themeBtn.setAttribute('aria-label', cur === 'moonlight' ? '切换晨雾素笺' : '切换月色玻璃');
  }
  syncThemeLabel();
  function switchTheme() {
    docEl.dataset.theme = (docEl.dataset.theme === 'paper') ? 'moonlight' : 'paper';
    syncThemeLabel();
  }
  themeBtn?.addEventListener('click', () => {
    if (motionAllowed() && document.startViewTransition) document.startViewTransition(switchTheme);
    else switchTheme();
  });

  document.getElementById('btn-print-report')?.addEventListener('click', () => window.print());

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function drawEmblem(ctx, kind, cx, cy, r, accent, accent2) {
    ctx.save();
    ctx.strokeStyle = accent;
    ctx.fillStyle = accent;
    ctx.lineWidth = 2.6;
    ctx.lineCap = 'round';
    ctx.globalAlpha = 0.26;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.stroke();
    ctx.globalAlpha = 0.92;
    if (kind === 'crescent') {
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.56, 0.25 * Math.PI, 1.75 * Math.PI);
      ctx.arc(cx + r * 0.24, cy - r * 0.08, r * 0.44, 1.62 * Math.PI, 0.38 * Math.PI, true);
      ctx.closePath();
      ctx.fill();
      ctx.fillStyle = accent2;
      ctx.beginPath();
      ctx.arc(cx + r * 0.42, cy - r * 0.42, 5, 0, Math.PI * 2);
      ctx.fill();
    } else if (kind === 'sunrise') {
      ctx.beginPath();
      ctx.arc(cx, cy + r * 0.16, r * 0.42, Math.PI, 0);
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(cx - r * 0.72, cy + r * 0.16);
      ctx.lineTo(cx + r * 0.72, cy + r * 0.16);
      ctx.stroke();
      ctx.strokeStyle = accent2;
      [[0, -0.74, 0, -0.52], [-0.52, -0.52, -0.36, -0.36], [0.52, -0.52, 0.36, -0.36]].forEach(([x1, y1, x2, y2]) => {
        ctx.beginPath();
        ctx.moveTo(cx + r * x1, cy + r * y1);
        ctx.lineTo(cx + r * x2, cy + r * y2);
        ctx.stroke();
      });
    } else if (kind === 'wind') {
      [-0.24, 0.04, 0.32].forEach((dy, idx) => {
        ctx.strokeStyle = idx === 1 ? accent2 : accent;
        ctx.lineWidth = idx === 1 ? 3.2 : 2.6;
        ctx.beginPath();
        ctx.moveTo(cx - r * 0.62, cy + r * dy);
        ctx.bezierCurveTo(cx - r * 0.2, cy + r * (dy - 0.24), cx + r * 0.2, cy + r * (dy + 0.24), cx + r * 0.62, cy + r * (dy - 0.04));
        ctx.stroke();
      });
    } else if (kind === 'compass') {
      ctx.beginPath();
      ctx.moveTo(cx, cy - r * 0.66);
      ctx.lineTo(cx + r * 0.22, cy);
      ctx.lineTo(cx, cy + r * 0.66);
      ctx.lineTo(cx - r * 0.22, cy);
      ctx.closePath();
      ctx.fill();
      ctx.fillStyle = accent2;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.12, 0, Math.PI * 2);
      ctx.fill();
    } else if (kind === 'tide') {
      [-0.18, 0.16].forEach((dy, idx) => {
        ctx.strokeStyle = idx ? accent2 : accent;
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.moveTo(cx - r * 0.68, cy + r * dy);
        ctx.quadraticCurveTo(cx - r * 0.34, cy + r * (dy - 0.26), cx, cy + r * dy);
        ctx.quadraticCurveTo(cx + r * 0.34, cy + r * (dy + 0.26), cx + r * 0.68, cy + r * dy);
        ctx.stroke();
      });
    } else if (kind === 'ripple') {
      [0.72, 0.46].forEach((k, idx) => {
        ctx.strokeStyle = idx ? accent2 : accent;
        ctx.globalAlpha = idx ? 0.72 : 0.42;
        ctx.beginPath();
        ctx.arc(cx, cy, r * k, 0, Math.PI * 2);
        ctx.stroke();
      });
      ctx.globalAlpha = 0.92;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.18, 0, Math.PI * 2);
      ctx.fill();
    } else if (kind === 'seasons') {
      [[0, -0.34], [0.34, 0], [0, 0.34], [-0.34, 0]].forEach(([dx, dy], idx) => {
        ctx.strokeStyle = idx % 2 ? accent2 : accent;
        ctx.beginPath();
        ctx.arc(cx + r * dx, cy + r * dy, r * 0.24, 0, Math.PI * 2);
        ctx.stroke();
      });
    } else {
      ctx.beginPath();
      ctx.moveTo(cx, cy + r * 0.56);
      ctx.lineTo(cx, cy - r * 0.1);
      ctx.stroke();
      ctx.beginPath();
      ctx.ellipse(cx - r * 0.22, cy - r * 0.16, r * 0.24, r * 0.12, -0.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = accent2;
      ctx.beginPath();
      ctx.ellipse(cx + r * 0.22, cy - r * 0.26, r * 0.22, r * 0.11, 0.5, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  async function renderPosterPng() {
    const status = document.getElementById('poster-status');
    try {
      if (document.fonts?.ready) await document.fonts.ready;
      const themeId = docEl.dataset.theme || 'moonlight';
      const pal = (payload.themes && payload.themes[themeId]) || {
        bgTop: '#070b17', bgBottom: '#131c36', accent: '#ebd09e',
        ink: '#f7f5ef', muted: '#aeb7ce', line: 'rgba(255,255,255,0.22)'
      };
      const p = payload.persona || {};
      const emblemMain = themeId === 'paper' ? pal.accent : (p.accent_hex || pal.accent);
      const emblemSub = themeId === 'paper' ? pal.muted : (p.secondary_hex || pal.accent);
      const canvas = document.createElement('canvas');
      canvas.width = 1080;
      canvas.height = 1920;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('Canvas unavailable');

      const bg = ctx.createLinearGradient(0, 0, 1080, 1920);
      bg.addColorStop(0, pal.bgTop);
      bg.addColorStop(1, pal.bgBottom);
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, 1080, 1920);

      // Ambient Liquid Glass orbs (use same-hue zero alpha so light paper theme stays clean)
      const orb1 = p.accent_hex || pal.accent;
      const orb2 = p.secondary_hex || pal.accent;
      const g1 = ctx.createRadialGradient(260, 360, 40, 260, 360, 560);
      g1.addColorStop(0, orb1 + (themeId === 'paper' ? '2e' : '44'));
      g1.addColorStop(1, orb1 + '00');
      ctx.fillStyle = g1;
      ctx.fillRect(0, 0, 1080, 1920);

      const g2 = ctx.createRadialGradient(860, 1380, 40, 860, 1380, 520);
      g2.addColorStop(0, orb2 + (themeId === 'paper' ? '24' : '34'));
      g2.addColorStop(1, orb2 + '00');
      ctx.fillStyle = g2;
      ctx.fillRect(0, 0, 1080, 1920);

      // Frosted Liquid Glass outer shell
      roundRect(ctx, 64, 64, 952, 1792, 48);
      ctx.fillStyle = themeId === 'paper' ? 'rgba(255,253,249,0.74)' : 'rgba(255,255,255,0.06)';
      ctx.fill();
      ctx.strokeStyle = pal.line;
      ctx.lineWidth = 2;
      ctx.stroke();

      const serif = '"Songti SC","STSong","Noto Serif CJK SC","PingFang SC",Georgia,serif';
      const sans = '-apple-system,"SF Pro Display","PingFang SC","Microsoft YaHei UI",sans-serif';

      ctx.textAlign = 'center';
      ctx.fillStyle = pal.muted;
      ctx.font = '500 25px ' + sans;
      ctx.fillText('MI FITNESS · ' + (payload.year || '') + ' 年度健康报告', 540, 166, 860);

      drawEmblem(ctx, p.emblem || 'crescent', 540, 386, 118, emblemMain, emblemSub);

      ctx.fillStyle = pal.muted;
      ctx.font = '500 23px ' + sans;
      ctx.fillText((p.english_title || '').toUpperCase(), 540, 582, 860);

      ctx.fillStyle = pal.ink;
      ctx.font = '600 84px ' + serif;
      ctx.fillText(p.title || '年度旅人', 540, 692, 860);

      ctx.fillStyle = pal.muted;
      ctx.font = '400 31px ' + sans;
      ctx.fillText(p.subtitle || '', 540, 762, 860);

      ctx.strokeStyle = pal.line;
      ctx.beginPath();
      ctx.moveTo(230, 834);
      ctx.lineTo(850, 834);
      ctx.moveTo(230, 1014);
      ctx.lineTo(850, 1014);
      ctx.stroke();

      ctx.fillStyle = pal.ink;
      ctx.font = '400 36px ' + serif;
      const poem = Array.isArray(p.poem) ? p.poem : [];
      if (poem[0]) ctx.fillText(poem[0], 540, 908, 860);
      if (poem[1]) ctx.fillText(poem[1], 540, 968, 860);

      const traits = Array.isArray(p.traits) ? p.traits.join('  ·  ') : '';
      ctx.fillStyle = pal.accent;
      ctx.font = '500 28px ' + sans;
      ctx.fillText(traits, 540, 1098, 860);

      const metrics = Array.isArray(payload.metrics) ? payload.metrics : [];
      metrics.forEach((m, idx) => {
        const isLoneLast = idx === metrics.length - 1 && metrics.length % 2 === 1;
        const col = idx % 2;
        const row = Math.floor(idx / 2);
        const w = isLoneLast ? 808 : 384;
        const x = isLoneLast ? 136 : 136 + col * 424;
        const y = 1172 + row * 190;
        roundRect(ctx, x, y, w, 158, 26);
        ctx.fillStyle = themeId === 'paper' ? 'rgba(255,255,255,0.78)' : 'rgba(255,255,255,0.065)';
        ctx.fill();
        ctx.strokeStyle = pal.line;
        ctx.lineWidth = 1.5;
        ctx.stroke();
        ctx.textAlign = 'left';
        ctx.fillStyle = pal.muted;
        ctx.font = '400 24px ' + sans;
        ctx.fillText(m.label || '', x + 32, y + 54, w - 64);
        ctx.fillStyle = pal.ink;
        ctx.font = '600 44px ' + serif;
        ctx.fillText(m.value || '—', x + 32, y + 118, w - 64);
      });

      ctx.textAlign = 'center';
      const reasons = Array.isArray(p.evidence_reasons) ? p.evidence_reasons : [];
      ctx.fillStyle = pal.muted;
      ctx.font = '400 24px ' + sans;
      if (reasons[0]) ctx.fillText(reasons[0], 540, 1624, 860);
      if (reasons[1]) ctx.fillText(reasons[1], 540, 1664, 860);

      ctx.fillStyle = pal.muted;
      ctx.font = '400 22px ' + sans;
      ctx.fillText((payload.span || '') + '  ·  ' + (payload.source || ''), 540, 1756, 860);
      ctx.fillText('mi-fitness-mcp v' + (payload.version || '') + '  ·  数据留于本机，仅供个人回顾', 540, 1798, 860);

      const filename = 'mi-fitness-annual-' + (payload.year || 'report') + '-' + (p.id || 'card') + '.png';
      const triggerDownload = (href, revokeAfter) => {
        const link = document.createElement('a');
        link.download = filename;
        link.href = href;
        document.body.appendChild(link);
        link.click();
        link.remove();
        if (revokeAfter) setTimeout(() => URL.revokeObjectURL(href), 60000);
        if (status) status.textContent = '纪念海报已生成并开始下载（1080 × 1920 PNG，全程本地绘制，未上传任何数据）。';
      };
      if (typeof canvas.toBlob === 'function' && window.URL && typeof window.URL.createObjectURL === 'function') {
        const pngBlob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
        if (!pngBlob || !pngBlob.size) throw new Error('Empty poster blob');
        triggerDownload(URL.createObjectURL(pngBlob), true);
      } else {
        triggerDownload(canvas.toDataURL('image/png'), false);
      }
    } catch (err) {
      if (status) status.textContent = '当前环境无法导出图片，可使用「打印 / 存为 PDF」保存。';
    }
  }

  document.getElementById('btn-save-poster')?.addEventListener('click', renderPosterPng);
})();
"""


_CSS_MIN = re.sub(
    r"\s*([{};,])\s*",
    r"\1",
    re.sub(r":\s+", ":", re.sub(r"\s+", " ", re.sub(r"/\*.*?\*/", "", _CSS, flags=re.S))),
).replace(";}", "}").strip()

# Keep ASI-sensitive line breaks; explicit statement terminators can be joined.
_JS_MIN = re.sub(r";\n", ";", "\n".join(
    line.strip() for line in _JS.splitlines() if line.strip() and not line.lstrip().startswith("//")
))
# Only this immutable script may run inside an authenticated Blob preview.
ANNUAL_SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_JS_MIN.encode()).digest()).decode("ascii")


def render_annual_html(
    report: dict[str, Any],
    *,
    theme: str | None = None,
    csp_nonce: str | None = None,
) -> str:
    """Render a self-contained Apple Liquid Glass offline single-file HTML annual report."""
    spec = resolve_theme(theme or report.get("theme"))
    year = int(report["year"])
    chapters = report["chapters"]
    nonce_attr = f' nonce="{_e(csp_nonce)}"' if csp_nonce else ""
    embedded_json = _safe_json_for_script(_build_embedded_payload(report))

    dock_items = "".join(
        f'<a class="dock-item" href="#chapter-{_e(ch["id"])}" aria-label="{_e(ch["kicker"])}" '
        f'aria-current="{"location" if idx == 0 else "false"}">{_e(_CHAPTER_SHORT_LABELS.get(ch["id"], ch["kicker"]))}</a>'
        for idx, ch in enumerate(chapters)
    )

    sections: list[str] = []
    for ch in chapters:
        ch_id = ch["id"]
        if ch_id == "opening":
            sections.append(
                '<section class="chapter" id="chapter-opening" data-chapter="opening" '
                f'aria-label="{_e(ch["kicker"])}"><div class="chapter-inner">'
                f'{_render_cover(report, ch)}</div></section>'
            )
            continue
        visuals = _render_chapter_visuals(ch_id, report)
        heading = notes = ""
        if ch_id != "persona":
            prose = ch.get("prose") or []
            lead = f'<div class="prose"><p>{_e(prose[0])}</p></div>' if prose else ""
            heading = (
                '<header class="chapter-head">'
                f'<p class="kicker">{_e(ch["kicker"])}</p>'
                f'<h2 class="chapter-title">{_e(ch["title"])}</h2>'
                f'<div class="hero-line"><strong class="hero-num">{_e(ch["hero_value"])}</strong>'
                f'<span class="hero-unit">{_e(ch["hero_unit"])}</span></div>'
                f"{lead}</header>"
            )
            if len(prose) > 1:
                paragraphs = "".join(f"<p>{_e(p)}</p>" for p in prose[1:])
                notes = f'<aside class="chapter-notes"><h3>本章手记</h3><div class="prose">{paragraphs}</div></aside>'
            if ch.get("footnote"):
                notes += f'<p class="chapter-foot">{_e(ch["footnote"])}</p>'
        sections.append(
            f'<section class="chapter" id="chapter-{_e(ch_id)}" data-chapter="{_e(ch_id)}" aria-label="{_e(ch["kicker"])}">'
            f'<div class="chapter-inner">{heading}{visuals}{notes}</div></section>'
        )

    notes_text = " · ".join(report.get("notes") or [])
    return (
        "<!doctype html>\n"
        f'<html lang="zh-CN" data-theme="{_e(spec.id)}">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        '  <meta name="referrer" content="no-referrer">\n'
        '  <meta http-equiv="Content-Security-Policy" content="'
        f"default-src 'none'; script-src '{ANNUAL_SCRIPT_HASH}'; style-src 'unsafe-inline'; "
        "img-src data: blob:; base-uri 'none'; form-action 'none'\">\n"
        f"  <title>{year} · 年度健康报告 — Mi Fitness</title>\n"
        f"  <style>{_CSS_MIN}</style>\n"
        "</head>\n"
        '<body data-mood="opening">\n'
        '  <div class="atmos" aria-hidden="true"><i class="orb orb-a"></i><i class="orb orb-b"></i><i class="orb orb-c"></i></div>\n'
        '  <div class="progress-line" id="progress-line" aria-hidden="true"></div>\n'
        '  <header class="top-chrome">\n'
        f'    <div class="brand-mark"><i class="brand-dot" aria-hidden="true"></i><span>MI FITNESS · {year}</span></div>\n'
        '    <div class="glass-pill chrome-actions">'
        '    <button type="button" class="theme-toggle" id="motion-toggle" aria-label="动态效果" hidden>动态</button>'
        '    <button type="button" class="theme-toggle" id="theme-toggle" hidden>切换主题</button></div>\n'
        "  </header>\n"
        f'  <nav class="glass-dock" aria-label="章节导航"><span class="dock-indicator" aria-hidden="true"></span>{dock_items}</nav>\n'
        f'  <main>{"".join(sections)}</main>\n'
        '  <footer class="colophon">\n'
        f'    <div>Mi Fitness MCP v{_e(report["version"])} · 生成于 {_e(report["generated_at"])} · 时区 {_e(report["timezone"])}</div>\n'
        f"    <div>{_e(notes_text)}</div>\n"
        "  </footer>\n"
        f'  <script type="application/json" id="annual-report-data">{embedded_json}</script>\n'
        f"  <script{nonce_attr}>{_JS_MIN}</script>\n"
        "</body>\n"
        "</html>\n"
    )
