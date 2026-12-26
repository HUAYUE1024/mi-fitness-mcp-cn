"""Extensible theme registry and Apple Liquid Glass offline HTML renderer for the Annual Health Report.

Design & performance architecture:
- Apple-inspired Liquid Glass optical material: refractive frosted surfaces, specular edge bevels,
  chapter-adaptive ambient aurora orbs, and a floating glass capsule navigation dock.
- Dual live-switchable themes: Moonlight Glass (`moonlight`) and Dawn Paper Glass (`paper`).
- Rich real-data visuals: 24h Circadian Sleep Dial SVG, 12-Month Silk Bars, Weekday Rhythm strip,
  lazy-hydrated compact 53x7 Year Rhythm Tapestry (single delegated event listener -> ~55% smaller HTML),
  Four Seasons Glass Quadrant, Resting Pulse curve, Stress & HR Zone ribbons, and 1080x1920 Retina PNG poster.
- 100% offline, zero external URLs, strict XSS escaping, and per-response CSP nonce compatible.
"""

from __future__ import annotations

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
        poster_accent="#b64d36",
        poster_ink="#1c212c",
        poster_muted="#616777",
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
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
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
    if span <= 0:
        span = 420
    large_arc = 1 if span > 720 else 0
    sx, sy = polar(b_min)
    ex, ey = polar(w_min)

    ticks = []
    for hour in range(24):
        ang = (hour / 24.0) * 2.0 * math.pi - math.pi / 2.0
        inner_r = r - (8.0 if hour % 6 == 0 else 4.0)
        x1, y1 = cx + inner_r * math.cos(ang), cy + inner_r * math.sin(ang)
        x2, y2 = cx + (r - 1.5) * math.cos(ang), cy + (r - 1.5) * math.sin(ang)
        op = "0.45" if hour % 6 == 0 else "0.18"
        ticks.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="var(--ink)" stroke-opacity="{op}" stroke-width="1.2"/>')

    dur_text = _fmt_hm(avg_mins) if avg_mins else f"{span // 60}h {span % 60:02d}m"
    return (
        '<div class="glass-card dial-card">'
        '<div class="viz-head"><span>子夜星盘</span><span class="viz-sub">24 小时平均入梦弧线</span></div>'
        '<svg class="dial-svg" viewBox="0 0 200 200" role="img" aria-label="24小时平均入睡与醒来弧线">'
        '<defs><linearGradient id="sleepArcGrad" x1="0%" y1="0%" x2="100%" y2="100%">'
        '<stop offset="0%" stop-color="var(--c-rem)"/>'
        '<stop offset="100%" stop-color="var(--accent)"/>'
        "</linearGradient></defs>"
        f'<circle cx="{cx:.0f}" cy="{cy:.0f}" r="{r:.0f}" fill="none" stroke="var(--line)" stroke-width="11"/>'
        f"{''.join(ticks)}"
        f'<path d="M {sx:.2f} {sy:.2f} A {r:.0f} {r:.0f} 0 {large_arc} 1 {ex:.2f} {ey:.2f}" '
        'fill="none" stroke="url(#sleepArcGrad)" stroke-width="11" stroke-linecap="round"/>'
        f'<circle cx="{sx:.2f}" cy="{sy:.2f}" r="4.5" fill="var(--bg)" stroke="var(--c-rem)" stroke-width="2.4"/>'
        f'<circle cx="{ex:.2f}" cy="{ey:.2f}" r="4.5" fill="var(--bg)" stroke="var(--accent)" stroke-width="2.4"/>'
        '<text class="dial-mark" x="100" y="16" text-anchor="middle">00</text>'
        '<text class="dial-mark" x="188" y="104" text-anchor="middle">06</text>'
        '<text class="dial-mark" x="100" y="194" text-anchor="middle">12</text>'
        '<text class="dial-mark" x="12" y="104" text-anchor="middle">18</text>'
        f'<text class="dial-center-num" x="100" y="96" text-anchor="middle">{_e(dur_text)}</text>'
        f'<text class="dial-center-sub" x="100" y="116" text-anchor="middle">{_e(avg_bed)} → {_e(avg_wake)}</text>'
        "</svg></div>"
    )


def _render_monthly_steps_svg(monthly: list[dict[str, Any]], peak_month: dict[str, Any] | None) -> str:
    vals = [m["total_steps"] for m in monthly if m.get("total_steps")]
    if not vals:
        return ""
    max_val = max(vals)
    peak_num = peak_month["month"] if peak_month else None
    bars: list[str] = []
    width, height = 660, 178
    pad_x, top_y, base_y = 28, 24, 146
    span = width - pad_x * 2
    step_x = span / 12.0
    bar_w = 22.0
    for idx, m in enumerate(monthly):
        cx = pad_x + step_x * idx + step_x / 2.0
        bx = cx - bar_w / 2.0
        total = m.get("total_steps")
        is_peak = m["month"] == peak_num
        if total is None:
            bars.append(f'<circle cx="{cx:.1f}" cy="{base_y - 4:.1f}" r="2.2" fill="var(--line-strong)"/>')
        else:
            bh = max(7.0, (total / max_val) * (base_y - top_y))
            by = base_y - bh
            cls = "bar-peak" if is_peak else "bar-fill"
            label_k = f"{total / 10000:.1f}万" if total >= 10000 else f"{total:,}"
            bars.append(
                f'<rect class="{cls}" x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="7">'
                f"<title>{_e(m['label'])}：{total:,} 步（有效 {m['observed_days']} 天）</title></rect>"
            )
            if is_peak:
                bars.append(
                    f'<text class="chart-val-peak" x="{cx:.1f}" y="{by - 8:.1f}" text-anchor="middle">{_e(label_k)}</text>'
                )
        bars.append(
            f'<text class="chart-axis" x="{cx:.1f}" y="{base_y + 20:.1f}" text-anchor="middle">{m["month"]}月</text>'
        )
    return (
        '<div class="glass-card viz-card">'
        '<div class="viz-head"><span>月度步履起伏</span><span class="viz-sub">按月累计步数 · 无记录月份留白</span></div>'
        f'<svg class="viz-svg" viewBox="0 0 {width} {height}" role="img" aria-label="年度各月步数分布">'
        f'<line x1="{pad_x}" y1="{base_y}" x2="{width - pad_x}" y2="{base_y}" stroke="var(--line)" stroke-width="1"/>'
        f"{''.join(bars)}</svg></div>"
    )


def _render_weekday_strip(profile: list[dict[str, Any]], most_active: dict[str, Any] | None) -> str:
    vals = [w["avg_steps"] for w in profile if w.get("avg_steps") is not None]
    if len(vals) < 3:
        return ""
    max_v = max(vals) or 1
    top_wd = most_active["weekday"] if most_active else -1
    cols = []
    for w in profile:
        v = w["avg_steps"]
        pct = 0 if v is None else max(10, round((v / max_v) * 100))
        is_top = w["weekday"] == top_wd
        val_txt = "—" if v is None else (f"{v / 1000:.1f}k" if v >= 1000 else str(v))
        cols.append(
            f'<div class="wd-col{" wd-peak" if is_top else ""}">'
            f'<span class="wd-val">{_e(val_txt)}</span>'
            f'<div class="wd-bar-wrap"><i style="height:{pct}%"></i></div>'
            f'<span class="wd-lbl">{_e(w["label"])}</span>'
            "</div>"
        )
    wd_sub = (
        f"最轻快：{most_active['label']}（日均 {most_active['avg_steps']:,} 步）"
        if most_active
        else "按有效日均值"
    )
    return (
        '<div class="glass-card viz-card">'
        '<div class="viz-head"><span>周内七日步履节律</span>'
        f'<span class="viz-sub">{_e(wd_sub)}</span></div>'
        f'<div class="wd-grid">{"".join(cols)}</div>'
        "</div>"
    )


def _render_heatmap_shell(heatmap: list[dict[str, Any]], year: int) -> str:
    """Compact shell hydrated by single-pass JS from compact array (saves ~60 KB & 365 DOM listeners)."""
    if not heatmap or not any(cell["level"] is not None for cell in heatmap):
        return ""
    recorded_cnt = sum(1 for c in heatmap if c["steps"] is not None)
    return (
        '<div class="glass-card viz-card">'
        f'<div class="viz-head"><span>{year} 时光热力织锦</span>'
        '<span class="viz-sub" id="hm-readout">轻触或悬停方格查看每日步数</span></div>'
        f'<div class="hm-scroll" id="hm-mount" data-year="{year}">'
        f'<noscript><p class="viz-sub">本年共留存 {recorded_cnt} 天步数记录（启用脚本可浏览完整 53 周热力织锦）。</p></noscript>'
        "</div>"
        '<div class="hm-legend"><span>浅淡</span>'
        '<i class="hm-swatch hm-empty"></i><i class="hm-swatch hm-l1"></i><i class="hm-swatch hm-l2"></i>'
        '<i class="hm-swatch hm-l3"></i><i class="hm-swatch hm-l4"></i><span>炽热</span></div>'
        "</div>"
    )


def _render_bedtime_svg(distribution: list[dict[str, Any]]) -> str:
    if not distribution or not any(b["nights"] > 0 for b in distribution):
        return ""
    max_n = max(b["nights"] for b in distribution)
    width, height = 640, 174
    pad_x, top_y, base_y = 32, 24, 134
    col_w = (width - pad_x * 2) / len(distribution)
    bar_w = 40.0
    elems: list[str] = []
    mid_x = pad_x + col_w * 3
    elems.append(
        f'<line x1="{mid_x:.1f}" y1="{top_y - 8}" x2="{mid_x:.1f}" y2="{base_y + 4}" '
        'stroke="var(--accent)" stroke-dasharray="3 4" stroke-opacity="0.55"/>'
        f'<text class="chart-mid" x="{mid_x:.1f}" y="{top_y - 12}" text-anchor="middle">00:00 子夜</text>'
    )
    for idx, b in enumerate(distribution):
        cx = pad_x + col_w * idx + col_w / 2.0
        bx = cx - bar_w / 2.0
        n = b["nights"]
        after_mid = idx >= 3
        if n > 0:
            bh = max(7.0, (n / max_n) * (base_y - top_y - 6))
            by = base_y - bh
            cls = "sleep-bar-late" if after_mid else "sleep-bar"
            elems.append(
                f'<rect class="{cls}" x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="8">'
                f"<title>{_e(b['label'])}：{n} 晚（{b['pct']}%）</title></rect>"
                f'<text class="chart-val" x="{cx:.1f}" y="{by - 6:.1f}" text-anchor="middle">{n}晚</text>'
            )
        else:
            elems.append(f'<circle cx="{cx:.1f}" cy="{base_y - 4:.1f}" r="2.2" fill="var(--line-strong)"/>')
        elems.append(
            f'<text class="chart-axis" x="{cx:.1f}" y="{base_y + 20:.1f}" text-anchor="middle">{_e(b["label"])}</text>'
        )
    return (
        '<div class="glass-card viz-card">'
        '<div class="viz-head"><span>入睡时刻分布</span><span class="viz-sub">按设备当地时间统计主睡眠入睡钟点</span></div>'
        f'<svg class="viz-svg" viewBox="0 0 {width} {height}" role="img" aria-label="入睡时刻分布图">'
        f'<line x1="{pad_x}" y1="{base_y}" x2="{width - pad_x}" y2="{base_y}" stroke="var(--line)" stroke-width="1"/>'
        f"{''.join(elems)}</svg></div>"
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
        extra = f" · {item['distance_km']} km" if item.get("distance_km") else ""
        rows_html.append(
            '<div class="sport-row">'
            f'<div class="sport-meta"><b>{_e(item["label"])}</b>'
            f'<span>{item["sessions"]} 次 · {_fmt_hm(item["minutes"])}{_e(extra)}</span></div>'
            f'<div class="sport-track"><i style="width:{pct:.1f}%"></i></div>'
            "</div>"
        )
    monthly = workouts.get("monthly") or []
    max_m = max((m["sessions"] for m in monthly), default=0)
    dots = []
    if max_m:
        for m in monthly:
            s = m["sessions"]
            scale = 0.25 if s == 0 else 0.45 + 0.55 * (s / max_m)
            active_cls = " wk-dot-on" if s else ""
            dots.append(
                f'<div class="wk-m" title="{_e(m["label"])}：{s} 次 · {m["minutes"]} 分钟">'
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
                segments.append(f'<path class="pulse-line" d="{" ".join(cur_seg)}"/>')
            cur_seg = [f"M{x:.1f} {y:.1f}"]
        prev_idx = idx
        dots.append(
            f'<circle class="pulse-dot" cx="{x:.1f}" cy="{y:.1f}" r="3.8">'
            f"<title>{_e(label)} 静息均值：{val} bpm</title></circle>"
            f'<text class="chart-val" x="{x:.1f}" y="{y - 10:.1f}" text-anchor="middle">{val:.0f}</text>'
        )
    if len(cur_seg) >= 2:
        segments.append(f'<path class="pulse-line" d="{" ".join(cur_seg)}"/>')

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
        '<div class="glass-card stat-tile">'
        f'<span class="tile-label">{_e(label)}</span>'
        f'<strong class="tile-val">{_e(value)}</strong>'
        f"{sub_html}</div>"
    )


def _render_chapter_visuals(chapter_id: str, report: dict[str, Any]) -> str:
    if chapter_id == "opening":
        ov = report["overview"]
        period = report["period"]
        source_badge = "演示示例档案" if report["source"] == "demo" else "本地离线档案"
        dim_names = {
            "steps": "步履", "sleep": "睡眠", "workouts": "运动",
            "heart_rate": "心率", "stress": "压力", "spo2": "血氧", "body": "体重",
        }
        pills = "".join(
            f'<span class="glass-pill meta-pill">{dim_names.get(d, d)}</span>'
            for d in ov["available_dimensions"]
        )
        pill_block = f'<div class="pill-row">{pills}</div>' if pills else ""
        span_note = f"{_fmt_date_dots(period['start_date'])} — {_fmt_date_dots(period['end_date'])}"
        return (
            '<div class="opening-meta">'
            f'<div class="opening-badge">{_e(source_badge)} · {_e(report["timezone"])}</div>'
            f'<div class="opening-span">{_e(span_note)}</div>'
            f"{pill_block}"
            '<button type="button" class="cta-btn" data-scroll-next>翻开这一年</button>'
            "</div>"
        )

    if chapter_id == "activity":
        act = report["activity"]
        tiles = [_stat_tile("日均步数", f"{act['avg_daily_steps']:,} 步", f"有效记录 {act['recorded_days']} 天")]
        if act["total_distance_km"] is not None:
            tiles.append(_stat_tile("累计距离", f"{act['total_distance_km']:,.1f} km", "步履总里程"))
        if act["peak_day"]:
            tiles.append(_stat_tile("最远一日", f"{act['peak_day']['steps']:,} 步", _fmt_date_dots(act["peak_day"]["date"])))
        if act["longest_streak_days"] >= 2:
            tiles.append(_stat_tile("最长连步", f"{act['longest_streak_days']} 天", f"连续达标 {act['step_goal']:,} 步"))
        return (
            f'<div class="tile-grid">{"".join(tiles)}</div>'
            + _render_monthly_steps_svg(act["monthly"], act["peak_month"])
            + _render_weekday_strip(act.get("weekday_profile") or [], act.get("most_active_weekday"))
            + _render_heatmap_shell(act["heatmap"], report["year"])
        )

    if chapter_id == "sleep":
        slp = report["sleep"]
        tiles = []
        if slp.get("avg_bedtime") and slp.get("avg_wake_time"):
            tiles.append(_stat_tile("平均作息", f"{slp['avg_bedtime']} — {slp['avg_wake_time']}", "设备当地时间"))
        if slp.get("latest_bedtime_night"):
            ln = slp["latest_bedtime_night"]
            tiles.append(_stat_tile("最晚合眼", ln["bed_clock"], _fmt_date_dots(ln["wake_date"])))
        if slp.get("earliest_wake_day"):
            ew = slp["earliest_wake_day"]
            tiles.append(_stat_tile("最早迎晨", ew["wake_clock"], _fmt_date_dots(ew["wake_date"])))
        if slp.get("longest_sleep_night"):
            ls = slp["longest_sleep_night"]
            tiles.append(_stat_tile("最沉一夜", _fmt_hm(ls["asleep_minutes"]), _fmt_date_dots(ls["wake_date"])))
        dial = _render_circadian_dial_svg(
            slp.get("avg_bedtime"), slp.get("avg_wake_time"), slp.get("avg_main_sleep_minutes") or slp.get("avg_total_sleep_minutes")
        )
        top_bento = (
            f'<div class="sleep-bento">{dial}<div class="tile-grid tile-grid-2">{"".join(tiles)}</div></div>'
            if dial
            else f'<div class="tile-grid">{"".join(tiles)}</div>'
        )
        stage_pct = slp.get("stage_share_pct") or {}
        stage_days = slp.get("total_stage_days") or slp.get("stage_nights") or 0
        stage_card = (
            _render_ribbon_card(
                "睡眠分期结构",
                f"仅统计有完整分期的 {stage_days} 天",
                [
                    ("深睡", stage_pct.get("deep", 0), "var(--c-deep)"),
                    ("REM", stage_pct.get("rem", 0), "var(--c-rem)"),
                    ("浅睡", stage_pct.get("light", 0), "var(--c-light)"),
                    ("清醒", stage_pct.get("awake", 0), "var(--c-awake)"),
                ],
            )
            if stage_days
            else ""
        )
        return top_bento + _render_bedtime_svg(slp["bedtime_distribution"]) + stage_card

    if chapter_id == "workouts":
        wk = report["workouts"]
        tiles = [_stat_tile("累计时长", f"{wk['total_hours']:.1f} 小时", f"活跃 {wk['active_days']} 天")]
        if wk.get("favorite_sport"):
            fav = wk["favorite_sport"]
            tiles.append(_stat_tile("最爱项目", fav["label"], f"{fav['sessions']} 次奔赴"))
        if wk.get("total_distance_km") is not None:
            tiles.append(_stat_tile("专项里程", f"{wk['total_distance_km']:,.1f} km", "含记录距离项目"))
        if wk.get("preferred_time_label"):
            tiles.append(_stat_tile("常出发于", wk["preferred_time_label"], "最偏爱的运动时段"))
        return f'<div class="tile-grid">{"".join(tiles)}</div>' + _render_workouts_viz(wk)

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
                f"年内变化 {bd['weight_delta_kg']:+.1f} kg"
                if bd.get("weight_delta_kg") is not None
                else f"记录 {bd['measurement_count']} 次"
            )
            tiles.append(_stat_tile("体征印记", f"{bd['end_weight_kg']} kg", delta_s))
        z = hr.get("zone_pct") or {}
        hr_ribbon = _render_ribbon_card(
            "心率强度织带",
            "全年心率样本区间占比",
            [
                ("静息 <60", z.get("rest", 0), "var(--c-oxygen)"),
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
            f'<div class="tile-grid">{"".join(tiles)}</div>'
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

    hm_rows = act.get("heatmap") or []
    hm_compact = None
    if hm_rows and any(c["level"] is not None for c in hm_rows):
        hm_compact = {
            "year": report["year"],
            "firstWd": hm_rows[0]["weekday"],
            "steps": [c["steps"] for c in hm_rows],
            "levels": [c["level"] for c in hm_rows],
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
  --ease: cubic-bezier(0.22, 0.82, 0.28, 1);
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
  --bg: #060914;
  --bg-2: #0e1529;
  --ink: #f7f4ec;
  --ink-2: #c8d0e2;
  --ink-3: #8c97b3;
  --accent: #ecd099;
  --accent-2: #8fb0ff;
  --glass-hi: rgba(255, 255, 255, 0.105);
  --glass-lo: rgba(255, 255, 255, 0.032);
  --glass-strong: rgba(20, 28, 52, 0.78);
  --glass-edge: rgba(255, 255, 255, 0.16);
  --glass-edge-hi: rgba(255, 255, 255, 0.30);
  --specular-top: rgba(255, 255, 255, 0.34);
  --specular-bot: rgba(255, 255, 255, 0.05);
  --sheen: rgba(255, 255, 255, 0.14);
  --line: rgba(255, 255, 255, 0.11);
  --line-strong: rgba(255, 255, 255, 0.24);
  --orb-1: rgba(96, 118, 245, 0.34);
  --orb-2: rgba(236, 200, 134, 0.22);
  --orb-3: rgba(74, 204, 218, 0.20);
  --hm-0: rgba(255, 255, 255, 0.055);
  --hm-1: rgba(236, 208, 153, 0.24);
  --hm-2: rgba(236, 208, 153, 0.46);
  --hm-3: rgba(236, 208, 153, 0.72);
  --hm-4: #f4d28c;
  --btn-bg: linear-gradient(135deg, #f3dca8, #d8aa65);
  --btn-ink: #171209;
  --glass-shadow: 0 24px 64px -26px rgba(0, 0, 0, 0.72), 0 4px 16px -4px rgba(0, 0, 0, 0.35);
}

:root[data-theme="paper"] {
  color-scheme: light;
  --bg: #f5f0e6;
  --bg-2: #e9e0cf;
  --ink: #1b202b;
  --ink-2: #484f60;
  --ink-3: #717889;
  --accent: #b54c35;
  --accent-2: #2c7c74;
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
body[data-mood="persona"] { --orb-1: var(--persona-orb-1, var(--orb-1)); --orb-2: var(--persona-orb-2, var(--orb-2)); }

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
  background: linear-gradient(180deg, var(--bg) 0%, var(--bg-2) 100%);
  overflow-x: hidden;
  position: relative;
}

/* Living GPU-composited atmospheric aurora */
.atmos {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 0;
  overflow: hidden;
}
.orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(88px);
  opacity: 0.92;
  transition: background 1100ms var(--ease);
  transform: translate3d(0, 0, 0);
}
.orb-a {
  width: min(62vw, 680px);
  height: min(62vw, 680px);
  left: -12vw;
  top: -10vh;
  background: radial-gradient(circle, var(--orb-1) 0%, transparent 70%);
  animation: driftA 22s ease-in-out infinite alternate;
}
.orb-b {
  width: min(56vw, 620px);
  height: min(56vw, 620px);
  right: -12vw;
  top: 12vh;
  background: radial-gradient(circle, var(--orb-2) 0%, transparent 70%);
  animation: driftB 26s ease-in-out infinite alternate;
}
.orb-c {
  width: min(64vw, 720px);
  height: min(52vw, 560px);
  left: 22vw;
  bottom: -18vh;
  background: radial-gradient(circle, var(--orb-3) 0%, transparent 72%);
  animation: driftC 30s ease-in-out infinite alternate;
}
@keyframes driftA { from { transform: translate3d(0, 0, 0) scale(1); } to { transform: translate3d(4vw, 5vh, 0) scale(1.08); } }
@keyframes driftB { from { transform: translate3d(0, 0, 0) scale(1); } to { transform: translate3d(-5vw, 4vh, 0) scale(1.06); } }
@keyframes driftC { from { transform: translate3d(0, 0, 0) scale(1); } to { transform: translate3d(3vw, -5vh, 0) scale(1.07); } }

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
  width: 0%;
  background: linear-gradient(90deg, var(--accent-2), var(--accent));
  z-index: 65;
  transform-origin: left;
}

.top-chrome {
  position: fixed;
  top: max(14px, env(safe-area-inset-top));
  left: 0;
  right: 0;
  padding: 0 clamp(16px, 4vw, 40px);
  display: flex;
  justify-content: space-between;
  align-items: center;
  pointer-events: none;
  z-index: 55;
}
.brand-mark, .theme-toggle {
  pointer-events: auto;
  border-radius: 999px;
  font-size: 12.5px;
  letter-spacing: 0.08em;
  padding: 8px 15px;
}
.brand-mark { display: inline-flex; align-items: center; gap: 8px; color: var(--ink-2); }
.brand-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 12px var(--accent); }
.theme-toggle {
  cursor: pointer;
  font-family: inherit;
  color: var(--ink);
  background: var(--glass-strong);
  transition: border-color 180ms var(--ease), transform 180ms var(--ease);
}
.theme-toggle:hover, .theme-toggle:focus-visible {
  border-color: var(--accent);
  color: var(--ink);
  background: var(--glass-strong);
  transform: translateY(-1px);
  outline: none;
}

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
  z-index: 55;
  max-width: calc(100vw - 24px);
  overflow-x: auto;
  scrollbar-width: none;
}
.glass-dock::-webkit-scrollbar { display: none; }
.dock-item {
  border: none;
  background: transparent;
  color: var(--ink-3);
  font-family: inherit;
  font-size: 12px;
  letter-spacing: 0.06em;
  padding: 7px 13px;
  border-radius: 999px;
  cursor: pointer;
  white-space: nowrap;
  transition: background 220ms var(--ease), color 220ms var(--ease);
}
.dock-item:hover { color: var(--ink); }
.dock-item[aria-current="true"] {
  background: var(--glass-strong);
  color: var(--ink);
  box-shadow: inset 0 1px 0 var(--specular-top), 0 2px 8px rgba(0, 0, 0, 0.14);
}

main { width: 100%; position: relative; z-index: 2; }
.chapter {
  min-height: 100svh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: clamp(82px, 10vh, 114px) clamp(18px, 5vw, 56px) clamp(96px, 12vh, 128px);
  position: relative;
}
.chapter:not([data-chapter="opening"]) {
  contain: layout style;
}
.chapter-inner {
  width: 100%;
  max-width: 820px;
  margin: 0 auto;
  transition: opacity 720ms var(--ease), transform 720ms var(--ease);
}
.js-ready .chapter-inner { opacity: 0.14; transform: translateY(24px); }
.js-ready .chapter.is-visible .chapter-inner { opacity: 1; transform: translateY(0); }

.kicker {
  font-size: 12px;
  letter-spacing: 0.24em;
  text-transform: uppercase;
  color: var(--accent);
  margin: 0 0 12px;
}
.chapter-title {
  font-family: var(--font-serif);
  font-weight: 500;
  font-size: clamp(28px, 4.6vw, 46px);
  line-height: 1.26;
  letter-spacing: 0.03em;
  margin: 0 0 16px;
}
.hero-line {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 10px 14px;
  margin: 18px 0 22px;
}
.hero-num {
  font-family: var(--font-serif);
  font-size: clamp(46px, 8vw, 78px);
  line-height: 1.02;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.03em;
  background: linear-gradient(125deg, var(--ink) 22%, var(--accent) 100%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.hero-unit { font-size: clamp(14px, 2vw, 18px); color: var(--ink-2); letter-spacing: 0.08em; }
.prose { display: flex; flex-direction: column; gap: 12px; margin: 0 0 26px; max-width: 660px; }
.prose p { margin: 0; font-size: clamp(15px, 1.85vw, 16.5px); line-height: 1.92; color: var(--ink-2); letter-spacing: 0.02em; }
.chapter-foot {
  margin: 22px 0 0;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-3);
  border-top: 1px solid var(--line);
  padding-top: 14px;
}

/* Cover opening */
.chapter[data-chapter="opening"] .chapter-inner { text-align: center; max-width: 680px; }
.chapter[data-chapter="opening"] .prose { margin-left: auto; margin-right: auto; }
.chapter[data-chapter="opening"] .hero-line { justify-content: center; }
.opening-halo {
  position: absolute;
  width: min(76vw, 540px);
  height: min(76vw, 540px);
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  pointer-events: none;
  opacity: 0.34;
  z-index: -1;
}
.opening-meta { display: flex; flex-direction: column; align-items: center; gap: 14px; margin-top: 10px; }
.opening-badge { font-size: 12px; letter-spacing: 0.14em; color: var(--ink-3); }
.opening-span { font-family: var(--font-mono); font-size: 13px; color: var(--ink-2); letter-spacing: 0.08em; }
.pill-row, .trait-row { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; }
.meta-pill, .trait-tag {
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

/* Bento Tiles & Viz */
.tile-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(168px, 1fr)); gap: 12px; margin-bottom: 16px; }
.tile-grid-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); margin-bottom: 0; }
.stat-tile { padding: 17px 19px; display: flex; flex-direction: column; gap: 6px; border-radius: 20px; }
.tile-label { font-size: 12px; color: var(--ink-3); letter-spacing: 0.08em; }
.tile-val { font-size: 20px; font-weight: 600; font-variant-numeric: tabular-nums; color: var(--ink); }
.tile-sub { font-size: 12px; color: var(--ink-3); font-variant-numeric: tabular-nums; }

.sleep-bento {
  display: grid;
  grid-template-columns: minmax(210px, 240px) 1fr;
  gap: 14px;
  margin-bottom: 16px;
  align-items: stretch;
}
.dial-card { padding: 16px; display: flex; flex-direction: column; justify-content: space-between; }
.dial-svg { width: 100%; max-width: 196px; margin: 4px auto 0; display: block; }
.dial-mark { fill: var(--ink-3); font-size: 10px; font-family: var(--font-mono); }
.dial-center-num { fill: var(--ink); font-family: var(--font-serif); font-size: 22px; font-weight: 500; }
.dial-center-sub { fill: var(--ink-3); font-size: 10.5px; font-family: var(--font-mono); }

.viz-card { padding: 18px 20px; margin-bottom: 16px; }
.viz-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px 12px;
  margin-bottom: 14px;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--ink);
}
.viz-sub { font-size: 12px; font-weight: 400; color: var(--ink-3); }
.viz-svg { width: 100%; height: auto; display: block; overflow: visible; }
.bar-fill { fill: var(--accent-2); fill-opacity: 0.64; transition: fill-opacity 180ms; }
.bar-fill:hover { fill-opacity: 0.94; }
.bar-peak { fill: var(--accent); }
.sleep-bar { fill: var(--c-rem); fill-opacity: 0.72; }
.sleep-bar-late { fill: var(--accent); fill-opacity: 0.90; }
.chart-axis { fill: var(--ink-3); font-size: 11px; }
.chart-val { fill: var(--ink-2); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.chart-val-peak { fill: var(--accent); font-size: 11px; font-weight: 600; font-variant-numeric: tabular-nums; }
.chart-mid { fill: var(--accent); font-size: 10.5px; letter-spacing: 0.06em; }
.pulse-line { fill: none; stroke: var(--accent); stroke-width: 2.3; stroke-linecap: round; stroke-linejoin: round; }
.pulse-dot { fill: var(--bg); stroke: var(--accent); stroke-width: 2.1; }

/* Weekday strip */
.wd-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 8px; align-items: end; padding-top: 6px; }
.wd-col { display: flex; flex-direction: column; align-items: center; gap: 6px; }
.wd-val { font-size: 11px; color: var(--ink-3); font-variant-numeric: tabular-nums; }
.wd-bar-wrap { height: 58px; width: 100%; max-width: 28px; display: flex; align-items: flex-end; background: var(--hm-0); border-radius: 999px; padding: 3px; }
.wd-bar-wrap i { display: block; width: 100%; border-radius: 999px; background: var(--accent-2); opacity: 0.72; }
.wd-peak .wd-bar-wrap i { background: var(--accent); opacity: 1; }
.wd-peak .wd-val, .wd-peak .wd-lbl { color: var(--accent); font-weight: 600; }
.wd-lbl { font-size: 11.5px; color: var(--ink-2); }

/* Heatmap */
.hm-scroll { overflow-x: auto; padding-bottom: 4px; }
.hm-svg { width: 100%; min-width: 560px; height: auto; display: block; }
.hm-month, .hm-wd { fill: var(--ink-3); font-size: 9.5px; }
.hm-cell { cursor: default; }
.hm-cell:hover { opacity: 0.78; stroke: var(--ink); stroke-width: 0.9; }
.hm-empty { fill: var(--hm-0); }
.hm-l0 { fill: var(--hm-0); stroke: var(--line); stroke-width: 0.6; }
.hm-l1 { fill: var(--hm-1); }
.hm-l2 { fill: var(--hm-2); }
.hm-l3 { fill: var(--hm-3); }
.hm-l4 { fill: var(--hm-4); }
.hm-legend { display: flex; align-items: center; justify-content: flex-end; gap: 5px; margin-top: 8px; font-size: 11px; color: var(--ink-3); }
.hm-swatch { width: 10px; height: 10px; border-radius: 2.5px; display: inline-block; }
.hm-swatch.hm-empty { background: var(--hm-0); }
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
.chapter[data-chapter="persona"] .chapter-head-default { display: none; }
.persona-shell {
  --accent: var(--p-accent, var(--accent));
  --accent-2: var(--p-accent-2, var(--accent-2));
  border-radius: 32px;
  padding: clamp(30px, 5vw, 52px);
  text-align: center;
}
.persona-shell::before {
  content: "";
  position: absolute;
  inset: 12px;
  border: 1px solid var(--line);
  border-radius: 22px;
  pointer-events: none;
}
.persona-emblem-wrap { display: inline-flex; align-items: center; justify-content: center; color: var(--p-accent); margin-bottom: 8px; }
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

@media (max-width: 760px) {
  .top-chrome {
    top: 0;
    padding-top: max(12px, env(safe-area-inset-top));
    padding-bottom: 14px;
    background: linear-gradient(180deg, var(--bg) 42%, transparent 100%);
  }
  .chapter { padding-left: 16px; padding-right: 16px; padding-bottom: 96px; }
  .viz-card { padding: 14px 14px; }
  .sleep-bento { grid-template-columns: 1fr; }
  .season-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .tile-grid, .tile-grid-2 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dock-item { padding: 7px 10px; font-size: 11.5px; }
}

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  .orb { animation: none !important; transition: none !important; }
  .js-ready .chapter-inner { opacity: 1; transform: none; transition: none; }
}

@media print {
  body { background: #ffffff !important; color: #181b24 !important; }
  .atmos, .progress-line, .top-chrome, .glass-dock, .keepsake-actions, .cta-btn, .poster-status { display: none !important; }
  .chapter { min-height: auto; padding: 20px 10px; break-inside: avoid; content-visibility: visible !important; }
  .js-ready .chapter-inner { opacity: 1 !important; transform: none !important; }
  .glass-card, .glass-pill { background: #ffffff !important; box-shadow: none !important; backdrop-filter: none !important; border-color: #d6d9e2 !important; }
}
"""


_JS = r"""
(() => {
  const docEl = document.documentElement;
  docEl.classList.add('js-ready');

  const dataNode = document.getElementById('annual-report-data');
  const payload = dataNode ? JSON.parse(dataNode.textContent || '{}') : {};
  const chapters = Array.from(document.querySelectorAll('.chapter'));
  const dockBtns = Array.from(document.querySelectorAll('.dock-item'));
  const progress = document.getElementById('progress-line');
  const reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  // Bind persona aura colors for Finale atmospheric mood
  if (payload.persona && payload.persona.accent_hex) {
    document.body.style.setProperty('--persona-orb-1', payload.persona.accent_hex + '4d');
    document.body.style.setProperty('--persona-orb-2', (payload.persona.secondary_hex || payload.persona.accent_hex) + '38');
  }

  function hydrateHeatmap() {
    const mount = document.getElementById('hm-mount');
    const hm = payload.heatmap;
    if (!mount || !hm || !Array.isArray(hm.steps)) return;
    const cell = 9, gap = 3, pitch = 12, padL = 22, padT = 18;
    const total = hm.steps.length;
    const weeks = Math.ceil((hm.firstWd + total) / 7);
    const svgW = padL + weeks * pitch + 8;
    const svgH = padT + 7 * pitch + 10;
    const startUtc = Date.UTC(hm.year, 0, 1);
    const parts = [];
    const seenM = new Set();
    const tips = new Array(total);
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
      const lv = hm.levels[i];
      const iso = hm.year + '-' + String(mm).padStart(2, '0') + '-' + String(dd).padStart(2, '0');
      tips[i] = iso + ' · ' + (st === null ? '未记录' : st.toLocaleString('en-US') + ' 步');
      const cls = lv === null ? 'hm-empty' : ('hm-l' + lv);
      parts.push('<rect class="hm-cell ' + cls + '" x="' + x + '" y="' + y + '" width="' + cell + '" height="' + cell + '" rx="2.3" data-i="' + i + '"/>');
    }
    const wds = [[0, '一'], [2, '三'], [4, '五'], [6, '日']].map(
      ([r, t]) => '<text class="hm-wd" x="14" y="' + (padT + r * pitch + 7) + '" text-anchor="end">' + t + '</text>'
    ).join('');
    mount.innerHTML = '<svg class="hm-svg" viewBox="0 0 ' + svgW + ' ' + svgH + '" role="img" aria-label="' + hm.year + ' 年每日步数热力图">' + wds + parts.join('') + '</svg>';
    const readout = document.getElementById('hm-readout');
    const svgEl = mount.firstElementChild;
    const showTip = (ev) => {
      const t = ev.target;
      if (!t || !t.dataset || t.dataset.i == null) return;
      if (readout) readout.textContent = tips[Number(t.dataset.i)] || '';
    };
    svgEl?.addEventListener('pointerover', showTip, { passive: true });
    svgEl?.addEventListener('click', showTip);
  }
  hydrateHeatmap();

  function animateHeroNum(section) {
    if (reducedMotion || section.dataset.counted || section.dataset.chapter === 'opening') return;
    section.dataset.counted = '1';
    const el = section.querySelector('.hero-num[data-val]');
    if (!el) return;
    const raw = el.getAttribute('data-val') || '';
    const cleaned = raw.replace(/,/g, '').replace(/%$/, '');
    const target = Number(cleaned);
    if (!Number.isFinite(target) || target <= 0) return;
    const hasComma = raw.includes(',');
    const hasPct = raw.endsWith('%');
    const dec = cleaned.includes('.') ? cleaned.split('.')[1].length : 0;
    let t0 = null;
    const dur = 640;
    const tick = (now) => {
      if (t0 === null) t0 = now;
      const p = Math.min(1, Math.max(0, (now - t0) / dur));
      const eased = 1 - Math.pow(1 - p, 3);
      const cur = target * eased;
      let txt = dec ? cur.toFixed(dec) : String(Math.round(cur));
      if (hasComma) {
        const segs = txt.split('.');
        segs[0] = Number(segs[0]).toLocaleString('en-US');
        txt = segs.join('.');
      }
      el.textContent = hasPct ? txt + '%' : txt;
      if (p < 1) requestAnimationFrame(tick);
      else el.textContent = raw;
    };
    requestAnimationFrame(tick);
  }

  let activeIdx = 0;
  function setActive(index) {
    activeIdx = index;
    dockBtns.forEach((btn, i) => btn.setAttribute('aria-current', i === index ? 'true' : 'false'));
    const mood = chapters[index]?.dataset?.chapter;
    if (mood) document.body.dataset.mood = mood;
  }

  if ('IntersectionObserver' in window) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          animateHeroNum(entry.target);
          const idx = chapters.indexOf(entry.target);
          if (idx >= 0) setActive(idx);
        }
      });
    }, { threshold: 0.28 });
    chapters.forEach((ch) => io.observe(ch));
  } else {
    chapters.forEach((ch) => ch.classList.add('is-visible'));
  }
  const hashTarget = location.hash ? document.getElementById(location.hash.slice(1)) : null;
  const startIdx = hashTarget ? chapters.indexOf(hashTarget) : 0;
  const initIdx = startIdx >= 0 ? startIdx : 0;
  if (chapters[initIdx]) {
    chapters[initIdx].classList.add('is-visible');
    setActive(initIdx);
    if (initIdx > 0) chapters[initIdx].scrollIntoView({ behavior: 'instant' });
  }

  let scrollRaf = 0;
  function updateProgress() {
    scrollRaf = 0;
    if (!progress) return;
    const max = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    progress.style.width = Math.min(100, Math.max(0, (window.scrollY / max) * 100)).toFixed(1) + '%';
  }
  window.addEventListener('scroll', () => {
    if (!scrollRaf) scrollRaf = requestAnimationFrame(updateProgress);
  }, { passive: true });
  updateProgress();

  // Delegated Liquid Glass cursor specular sheen (desktop only, rAF-throttled)
  if (!reducedMotion && window.matchMedia && window.matchMedia('(pointer: fine)').matches) {
    let sheenRaf = 0, lastEv = null;
    document.addEventListener('pointermove', (ev) => {
      lastEv = ev;
      if (sheenRaf) return;
      sheenRaf = requestAnimationFrame(() => {
        sheenRaf = 0;
        const card = lastEv?.target?.closest?.('.glass-card');
        if (!card) return;
        const r = card.getBoundingClientRect();
        card.style.setProperty('--gx', (lastEv.clientX - r.left).toFixed(0) + 'px');
        card.style.setProperty('--gy', (lastEv.clientY - r.top).toFixed(0) + 'px');
      });
    }, { passive: true });
  }

  dockBtns.forEach((btn, i) => {
    btn.addEventListener('click', () => chapters[i]?.scrollIntoView({ behavior: 'smooth' }));
  });
  document.querySelector('[data-scroll-next]')?.addEventListener('click', () => {
    chapters[1]?.scrollIntoView({ behavior: 'smooth' });
  });

  document.addEventListener('keydown', (ev) => {
    if (ev.target && /INPUT|TEXTAREA|SELECT|BUTTON/.test(ev.target.tagName)) return;
    if (ev.key !== 'ArrowDown' && ev.key !== 'ArrowUp' && ev.key !== 'PageDown' && ev.key !== 'PageUp') return;
    const dir = (ev.key === 'ArrowDown' || ev.key === 'PageDown') ? 1 : -1;
    const next = Math.min(chapters.length - 1, Math.max(0, activeIdx + dir));
    if (next !== activeIdx) {
      ev.preventDefault();
      chapters[next]?.scrollIntoView({ behavior: 'smooth' });
    }
  });

  const themeBtn = document.getElementById('theme-toggle');
  function syncThemeLabel() {
    if (!themeBtn) return;
    const cur = docEl.dataset.theme || 'moonlight';
    themeBtn.textContent = cur === 'moonlight' ? '切换晨雾素笺' : '切换月色玻璃';
  }
  syncThemeLabel();
  themeBtn?.addEventListener('click', () => {
    docEl.dataset.theme = (docEl.dataset.theme === 'paper') ? 'moonlight' : 'paper';
    syncThemeLabel();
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
    ctx.lineWidth = 2.4;
    ctx.globalAlpha = 0.28;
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
      ctx.arc(cx, cy + r * 0.14, r * 0.42, Math.PI, 0);
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(cx - r * 0.72, cy + r * 0.14);
      ctx.lineTo(cx + r * 0.72, cy + r * 0.14);
      ctx.stroke();
    } else if (kind === 'ripple') {
      [0.72, 0.46].forEach((k, idx) => {
        ctx.strokeStyle = idx ? accent2 : accent;
        ctx.globalAlpha = idx ? 0.7 : 0.4;
        ctx.beginPath();
        ctx.arc(cx, cy, r * k, 0, Math.PI * 2);
        ctx.stroke();
      });
      ctx.globalAlpha = 0.92;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.18, 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.62, -Math.PI * 0.5, Math.PI * 0.45);
      ctx.stroke();
      ctx.strokeStyle = accent2;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.62, Math.PI * 0.55, Math.PI * 1.45);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.14, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  function renderPosterPng() {
    const status = document.getElementById('poster-status');
    try {
      const themeId = docEl.dataset.theme || 'moonlight';
      const pal = (payload.themes && payload.themes[themeId]) || {
        bgTop: '#070b17', bgBottom: '#131c36', accent: '#ebd09e',
        ink: '#f7f5ef', muted: '#aeb7ce', line: 'rgba(255,255,255,0.22)'
      };
      const p = payload.persona || {};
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

      // Ambient Liquid Glass orbs
      const g1 = ctx.createRadialGradient(260, 360, 40, 260, 360, 560);
      g1.addColorStop(0, (p.accent_hex || pal.accent) + '44');
      g1.addColorStop(1, 'transparent');
      ctx.fillStyle = g1;
      ctx.fillRect(0, 0, 1080, 1920);

      const g2 = ctx.createRadialGradient(860, 1380, 40, 860, 1380, 520);
      g2.addColorStop(0, (p.secondary_hex || pal.accent) + '34');
      g2.addColorStop(1, 'transparent');
      ctx.fillStyle = g2;
      ctx.fillRect(0, 0, 1080, 1920);

      // Frosted Liquid Glass outer shell
      roundRect(ctx, 64, 64, 952, 1792, 48);
      ctx.fillStyle = themeId === 'paper' ? 'rgba(255,253,249,0.68)' : 'rgba(255,255,255,0.06)';
      ctx.fill();
      ctx.strokeStyle = pal.line;
      ctx.lineWidth = 2;
      ctx.stroke();

      const serif = '"Songti SC","STSong","Noto Serif CJK SC","PingFang SC",Georgia,serif';
      const sans = '-apple-system,"SF Pro Display","PingFang SC","Microsoft YaHei UI",sans-serif';

      ctx.textAlign = 'center';
      ctx.fillStyle = pal.muted;
      ctx.font = '500 25px ' + sans;
      ctx.fillText('MI FITNESS · ' + (payload.year || '') + ' 年度健康报告', 540, 166);

      drawEmblem(ctx, p.emblem || 'crescent', 540, 386, 118, p.accent_hex || pal.accent, p.secondary_hex || pal.accent);

      ctx.fillStyle = pal.muted;
      ctx.font = '500 23px ' + sans;
      ctx.fillText((p.english_title || '').toUpperCase(), 540, 582);

      ctx.fillStyle = pal.ink;
      ctx.font = '600 84px ' + serif;
      ctx.fillText(p.title || '年度旅人', 540, 692);

      ctx.fillStyle = pal.muted;
      ctx.font = '400 31px ' + sans;
      ctx.fillText(p.subtitle || '', 540, 762);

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
      if (poem[0]) ctx.fillText(poem[0], 540, 908);
      if (poem[1]) ctx.fillText(poem[1], 540, 968);

      const traits = Array.isArray(p.traits) ? p.traits.join('  ·  ') : '';
      ctx.fillStyle = pal.accent;
      ctx.font = '500 28px ' + sans;
      ctx.fillText(traits, 540, 1098);

      const metrics = Array.isArray(payload.metrics) ? payload.metrics : [];
      metrics.forEach((m, idx) => {
        const col = idx % 2;
        const row = Math.floor(idx / 2);
        const x = 136 + col * 424;
        const y = 1172 + row * 190;
        roundRect(ctx, x, y, 384, 158, 26);
        ctx.fillStyle = themeId === 'paper' ? 'rgba(255,255,255,0.72)' : 'rgba(255,255,255,0.065)';
        ctx.fill();
        ctx.strokeStyle = pal.line;
        ctx.lineWidth = 1.5;
        ctx.stroke();
        ctx.textAlign = 'left';
        ctx.fillStyle = pal.muted;
        ctx.font = '400 24px ' + sans;
        ctx.fillText(m.label || '', x + 32, y + 54);
        ctx.fillStyle = pal.ink;
        ctx.font = '600 44px ' + serif;
        ctx.fillText(m.value || '—', x + 32, y + 118);
      });

      ctx.textAlign = 'center';
      const reasons = Array.isArray(p.evidence_reasons) ? p.evidence_reasons : [];
      ctx.fillStyle = pal.muted;
      ctx.font = '400 24px ' + sans;
      if (reasons[0]) ctx.fillText(reasons[0], 540, 1624);
      if (reasons[1]) ctx.fillText(reasons[1], 540, 1664);

      ctx.fillStyle = pal.muted;
      ctx.font = '400 22px ' + sans;
      ctx.fillText((payload.span || '') + '  ·  ' + (payload.source || ''), 540, 1756);
      ctx.fillText('mi-fitness-mcp v' + (payload.version || '') + '  ·  数据留于本机，仅供个人回顾', 540, 1798);

      const link = document.createElement('a');
      link.download = 'mi-fitness-annual-' + (payload.year || 'report') + '-' + (p.id || 'card') + '.png';
      link.href = canvas.toDataURL('image/png');
      document.body.appendChild(link);
      link.click();
      link.remove();
      if (status) status.textContent = '纪念海报已生成并开始下载（1080 × 1920 PNG，全程本地绘制，未上传任何数据）。';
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
).strip()


def render_annual_html(
    report: dict[str, Any],
    *,
    theme: str | None = None,
    csp_nonce: str | None = None,
) -> str:
    """Render a self-contained Apple Liquid Glass offline single-file HTML annual report."""
    spec = resolve_theme(theme or report.get("theme"))
    year = report["year"]
    chapters = report["chapters"]
    nonce_attr = f' nonce="{_e(csp_nonce)}"' if csp_nonce else ""
    embedded_json = _safe_json_for_script(_build_embedded_payload(report))

    dock_items = "".join(
        f'<button type="button" class="dock-item" aria-label="{_e(ch["kicker"])}" '
        f'aria-current="{"true" if idx == 0 else "false"}">{_e(_CHAPTER_SHORT_LABELS.get(ch["id"], ch["kicker"]))}</button>'
        for idx, ch in enumerate(chapters)
    )

    opening_halo = (
        '<svg class="opening-halo" viewBox="0 0 400 400" aria-hidden="true">'
        '<circle cx="200" cy="200" r="176" fill="none" stroke="var(--line)" stroke-width="1"/>'
        '<circle cx="200" cy="200" r="140" fill="none" stroke="var(--accent)" stroke-opacity="0.28" stroke-dasharray="2 7"/>'
        '<circle cx="200" cy="200" r="102" fill="none" stroke="var(--line)" stroke-width="0.8"/>'
        "</svg>"
    )

    sections: list[str] = []
    for ch in chapters:
        ch_id = ch["id"]
        prose_html = "".join(f"<p>{_e(p)}</p>" for p in ch.get("prose") or [])
        foot_html = f'<p class="chapter-foot">{_e(ch["footnote"])}</p>' if ch.get("footnote") else ""
        visuals = _render_chapter_visuals(ch_id, report)
        head_cls = "chapter-head-default" if ch_id == "persona" else ""
        hero_html = ""
        if ch_id != "persona":
            hero_html = (
                '<div class="hero-line">'
                f'<span class="hero-num" data-val="{_e(ch["hero_value"])}">{_e(ch["hero_value"])}</span>'
                f'<span class="hero-unit">{_e(ch["hero_unit"])}</span>'
                "</div>"
            )
        halo_html = opening_halo if ch_id == "opening" else ""
        sections.append(
            f'<section class="chapter" id="chapter-{_e(ch_id)}" data-chapter="{_e(ch_id)}" aria-label="{_e(ch["kicker"])}">'
            f"{halo_html}"
            '<div class="chapter-inner">'
            f'<div class="{head_cls}">'
            f'<p class="kicker">{_e(ch["kicker"])}</p>'
            f'<h1 class="chapter-title">{_e(ch["title"])}</h1>'
            f"{hero_html}"
            f'<div class="prose">{prose_html}</div>'
            "</div>"
            f"{visuals}"
            f"{foot_html if ch_id != 'persona' else ''}"
            "</div></section>"
        )

    notes_text = " · ".join(report.get("notes") or [])
    return (
        "<!doctype html>\n"
        f'<html lang="zh-CN" data-theme="{_e(spec.id)}">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        '  <meta name="referrer" content="no-referrer">\n'
        f"  <title>{year} · 年度健康报告 — Mi Fitness</title>\n"
        f"  <style>{_CSS_MIN}</style>\n"
        "</head>\n"
        '<body data-mood="opening">\n'
        '  <div class="atmos" aria-hidden="true"><i class="orb orb-a"></i><i class="orb orb-b"></i><i class="orb orb-c"></i></div>\n'
        '  <div class="progress-line" id="progress-line" aria-hidden="true"></div>\n'
        '  <header class="top-chrome">\n'
        f'    <div class="glass-pill brand-mark"><i class="brand-dot" aria-hidden="true"></i><span>MI FITNESS · {year}</span></div>\n'
        '    <button type="button" class="glass-pill theme-toggle" id="theme-toggle">切换主题</button>\n'
        "  </header>\n"
        f'  <nav class="glass-dock" aria-label="章节导航">{dock_items}</nav>\n'
        f'  <main>{"".join(sections)}</main>\n'
        '  <footer class="colophon">\n'
        f'    <div>Mi Fitness MCP v{_e(report["version"])} · 生成于 {_e(report["generated_at"])} · 时区 {_e(report["timezone"])}</div>\n'
        f"    <div>{_e(notes_text)}</div>\n"
        "  </footer>\n"
        f'  <script type="application/json" id="annual-report-data">{embedded_json}</script>\n'
        f"  <script{nonce_attr}>{_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )
