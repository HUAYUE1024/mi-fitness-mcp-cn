"""Extensible theme registry and self-contained offline HTML renderer for the Annual Health Report.

Produces a single, zero-dependency HTML document with:
- Editorial literary aesthetics inspired by year-end interactive stories (NetEase Cloud Music / Kinfolk).
- Dual built-in live-switchable themes: Moonlight Ink (`moonlight`) and Dawn Paper (`paper`).
- Handcrafted inline SVG data art (year heatmap tapestry, monthly silk bars, circadian night chart,
  resting heart-rate pulse line, and bespoke geometric persona emblems).
- 100% offline client-side Canvas PNG poster exporter (1080x1920 vertical keepsake card) & print PDF CSS.
- Strict XSS escaping and optional CSP nonce support with zero external network requests.
"""

from __future__ import annotations

import html
import json
from typing import Any

from .models import ThemeSpec

THEMES: dict[str, ThemeSpec] = {
    "moonlight": ThemeSpec(
        id="moonlight",
        name="月色暮蓝",
        subtitle="深靛夜色与微暖鎏金",
        color_scheme="dark",
        poster_bg_top="#090d1a",
        poster_bg_bottom="#151d36",
        poster_accent="#e8c589",
        poster_ink="#f5f2ea",
        poster_muted="#a9b2c9",
        poster_line="rgba(232,197,137,0.28)",
    ),
    "paper": ThemeSpec(
        id="paper",
        name="素笺晨雾",
        subtitle="暖宣纸色与松烟墨韵",
        color_scheme="light",
        poster_bg_top="#f7f2e8",
        poster_bg_bottom="#ebe2d2",
        poster_accent="#b44c34",
        poster_ink="#1d222d",
        poster_muted="#636877",
        poster_line="rgba(29,34,45,0.18)",
    ),
}

DEFAULT_THEME = "moonlight"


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


def _persona_emblem_svg(emblem: str) -> str:
    """Crisp geometric literary emblem SVG (no external assets, uses currentColor / CSS vars)."""
    inner = {
        "crescent": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.22" stroke-dasharray="2 5"/>'
            '<path d="M72 32a28 28 0 1 0 14 52 22 22 0 1 1-14-52z" fill="currentColor" fill-opacity="0.88"/>'
            '<circle cx="80" cy="36" r="2.2" fill="var(--accent-2)"/>'
            '<circle cx="89" cy="49" r="1.4" fill="var(--accent-2)" fill-opacity="0.8"/>'
            '<circle cx="71" cy="24" r="1.4" fill="currentColor" fill-opacity="0.7"/>'
        ),
        "sunrise": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.2"/>'
            '<path d="M22 72h76" stroke="currentColor" stroke-width="1.2" stroke-opacity="0.55"/>'
            '<path d="M32 82h56" stroke="currentColor" stroke-width="1" stroke-opacity="0.3"/>'
            '<path d="M38 72a22 22 0 0 1 44 0" fill="currentColor" fill-opacity="0.82"/>'
            '<path d="M60 24v12M35 35l8 8M85 35l-8 8" stroke="var(--accent-2)" stroke-width="1.4" stroke-linecap="round"/>'
        ),
        "wind": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.2"/>'
            '<path d="M22 48c14-12 30-12 44 0s20 12 30-2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>'
            '<path d="M26 62c16-10 32-10 46 2s16 10 24-2" fill="none" stroke="var(--accent-2)" stroke-width="1.7" stroke-linecap="round" stroke-opacity="0.9"/>'
            '<path d="M32 76c14-8 26-8 38 2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-opacity="0.55"/>'
        ),
        "compass": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.24"/>'
            '<circle cx="60" cy="60" r="34" fill="none" stroke="currentColor" stroke-opacity="0.14" stroke-dasharray="2 4"/>'
            '<polygon points="60,20 67,55 60,60 53,55" fill="currentColor"/>'
            '<polygon points="60,100 67,65 60,60 53,65" fill="var(--accent-2)" fill-opacity="0.72"/>'
            '<circle cx="60" cy="60" r="3.5" fill="var(--bg)"/>'
        ),
        "tide": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.2"/>'
            '<path d="M20 52q10-9 20 0t20 0 20 0 20 0" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
            '<path d="M20 65q10-9 20 0t20 0 20 0 20 0" fill="none" stroke="var(--accent-2)" stroke-width="1.6" stroke-linecap="round" stroke-opacity="0.85"/>'
            '<path d="M26 78q10-7 20 0t20 0 28 0" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-opacity="0.45"/>'
            '<circle cx="76" cy="34" r="6" fill="currentColor" fill-opacity="0.75"/>'
        ),
        "ripple": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.16"/>'
            '<circle cx="60" cy="60" r="34" fill="none" stroke="currentColor" stroke-opacity="0.32"/>'
            '<circle cx="60" cy="60" r="22" fill="none" stroke="var(--accent-2)" stroke-opacity="0.68"/>'
            '<circle cx="60" cy="60" r="9" fill="currentColor" fill-opacity="0.88"/>'
        ),
        "seasons": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.22"/>'
            '<path d="M60 22v76M22 60h76" stroke="currentColor" stroke-opacity="0.22" stroke-width="1"/>'
            '<path d="M60 26a34 34 0 0 1 34 34" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>'
            '<path d="M94 60a34 34 0 0 1-34 34" fill="none" stroke="var(--accent-2)" stroke-width="2.2" stroke-linecap="round"/>'
            '<path d="M60 94a34 34 0 0 1-34-34" fill="none" stroke="currentColor" stroke-width="1.5" stroke-opacity="0.55" stroke-linecap="round"/>'
            '<circle cx="60" cy="60" r="5" fill="currentColor"/>'
        ),
        "seed": (
            '<circle cx="60" cy="60" r="46" fill="none" stroke="currentColor" stroke-opacity="0.2" stroke-dasharray="2 5"/>'
            '<path d="M60 88V48" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>'
            '<path d="M60 54c-14-2-22-12-20-22 12-1 22 7 20 22z" fill="currentColor" fill-opacity="0.82"/>'
            '<path d="M60 62c13-2 20-10 19-19-11-1-19 6-19 19z" fill="var(--accent-2)" fill-opacity="0.78"/>'
        ),
    }.get(emblem, '<circle cx="60" cy="60" r="32" fill="none" stroke="currentColor"/>')
    return (
        f'<svg class="persona-emblem" viewBox="0 0 120 120" width="112" height="112" aria-hidden="true">'
        f"{inner}</svg>"
    )


def _render_monthly_steps_svg(monthly: list[dict[str, Any]], peak_month: dict[str, Any] | None) -> str:
    vals = [m["total_steps"] for m in monthly if m.get("total_steps")]
    if not vals:
        return ""
    max_val = max(vals)
    peak_num = peak_month["month"] if peak_month else None
    bars: list[str] = []
    width, height = 660, 178
    pad_x, top_y, base_y = 28, 22, 146
    span = width - pad_x * 2
    step_x = span / 12.0
    bar_w = 22.0
    for idx, m in enumerate(monthly):
        cx = pad_x + step_x * idx + step_x / 2.0
        bx = cx - bar_w / 2.0
        total = m.get("total_steps")
        is_peak = m["month"] == peak_num
        if total is None:
            bars.append(
                f'<circle cx="{cx:.1f}" cy="{base_y - 4:.1f}" r="2.2" fill="var(--line-strong)"/>'
            )
        else:
            bh = max(6.0, (total / max_val) * (base_y - top_y))
            by = base_y - bh
            cls = "bar-peak" if is_peak else "bar-fill"
            label_k = f"{total / 10000:.1f}万" if total >= 10000 else f"{total:,}"
            bars.append(
                f'<rect class="{cls}" x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="6">'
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
        '<div class="viz-card">'
        '<div class="viz-head"><span>月度步履起伏</span><span class="viz-sub">按月累计步数 · 无记录月份留白</span></div>'
        f'<svg class="viz-svg" viewBox="0 0 {width} {height}" role="img" aria-label="年度各月步数分布">'
        f'<line x1="{pad_x}" y1="{base_y}" x2="{width - pad_x}" y2="{base_y}" stroke="var(--line)" stroke-width="1"/>'
        f"{''.join(bars)}</svg></div>"
    )


def _render_heatmap_svg(heatmap: list[dict[str, Any]], year: int) -> str:
    if not heatmap or not any(cell["level"] is not None for cell in heatmap):
        return ""
    cell_size = 9
    gap = 3
    pitch = cell_size + gap
    first_wd = heatmap[0]["weekday"]  # Monday=0..Sunday=6
    total_slots = first_wd + len(heatmap)
    weeks = (total_slots + 6) // 7
    pad_l, pad_t = 22, 18
    svg_w = pad_l + weeks * pitch + 8
    svg_h = pad_t + 7 * pitch + 10
    rects: list[str] = []
    month_marks: list[str] = []
    seen_months: set[str] = set()
    for idx, cell in enumerate(heatmap):
        slot = first_wd + idx
        col = slot // 7
        row = slot % 7
        x = pad_l + col * pitch
        y = pad_t + row * pitch
        m_key = cell["date"][5:7]
        if m_key not in seen_months and cell["date"][8:10] <= "07":
            seen_months.add(m_key)
            month_marks.append(
                f'<text class="hm-month" x="{x}" y="11">{int(m_key)}月</text>'
            )
        lvl = cell["level"]
        cls = "hm-empty" if lvl is None else f"hm-l{lvl}"
        step_label = "未记录" if cell["steps"] is None else f"{cell['steps']:,} 步"
        tip = f"{cell['date']} · {step_label}"
        rects.append(
            f'<rect class="hm-cell {cls}" x="{x}" y="{y}" width="{cell_size}" height="{cell_size}" rx="2.2" '
            f'data-tip="{_e(tip)}"><title>{_e(tip)}</title></rect>'
        )
    wd_labels = [
        f'<text class="hm-wd" x="14" y="{pad_t + r * pitch + 7}" text-anchor="end">{lbl}</text>'
        for r, lbl in ((0, "一"), (2, "三"), (4, "五"), (6, "日"))
    ]
    return (
        '<div class="viz-card">'
        f'<div class="viz-head"><span>{year} 时光热力织锦</span>'
        '<span class="viz-sub" id="hm-readout">轻触或悬停方格查看每日步数</span></div>'
        '<div class="hm-scroll">'
        f'<svg class="hm-svg" viewBox="0 0 {svg_w} {svg_h}" role="img" aria-label="{year} 年每日步数热力图">'
        f"{''.join(month_marks)}{''.join(wd_labels)}{''.join(rects)}</svg></div>"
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
    # Midnight meridian between slot index 2 (23-00) and slot index 3 (00-01)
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
            bh = max(6.0, (n / max_n) * (base_y - top_y - 6))
            by = base_y - bh
            cls = "sleep-bar-late" if after_mid else "sleep-bar"
            elems.append(
                f'<rect class="{cls}" x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="7">'
                f"<title>{_e(b['label'])}：{n} 晚（{b['pct']}%）</title></rect>"
                f'<text class="chart-val" x="{cx:.1f}" y="{by - 6:.1f}" text-anchor="middle">{n}晚</text>'
            )
        else:
            elems.append(
                f'<circle cx="{cx:.1f}" cy="{base_y - 4:.1f}" r="2.2" fill="var(--line-strong)"/>'
            )
        elems.append(
            f'<text class="chart-axis" x="{cx:.1f}" y="{base_y + 20:.1f}" text-anchor="middle">{_e(b["label"])}</text>'
        )
    return (
        '<div class="viz-card">'
        '<div class="viz-head"><span>入睡时刻分布</span><span class="viz-sub">按设备当地时间统计主睡眠入睡钟点</span></div>'
        f'<svg class="viz-svg" viewBox="0 0 {width} {height}" role="img" aria-label="入睡时刻分布图">'
        f'<line x1="{pad_x}" y1="{base_y}" x2="{width - pad_x}" y2="{base_y}" stroke="var(--line)" stroke-width="1"/>'
        f"{''.join(elems)}</svg></div>"
    )


def _render_sleep_stages_bar(stage_pct: dict[str, float], stage_days: int) -> str:
    if not stage_pct or not stage_days:
        return ""
    order = (("deep", "深睡", "var(--c-deep)"), ("rem", "REM", "var(--c-rem)"), ("light", "浅睡", "var(--c-light)"), ("awake", "清醒", "var(--c-awake)"))
    segs = []
    legend = []
    for key, label, color in order:
        val = stage_pct.get(key)
        if not val:
            continue
        segs.append(f'<i style="width:{val}%;background:{color}" title="{label} {val}%"></i>')
        legend.append(f'<span><em style="background:{color}"></em>{label} <b>{val}%</b></span>')
    if not segs:
        return ""
    return (
        '<div class="viz-card">'
        f'<div class="viz-head"><span>睡眠分期结构</span><span class="viz-sub">仅统计有完整分期的 {stage_days} 天</span></div>'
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
        pct = max(4.0, item["sessions"] / max_s * 100.0)
        extra = f" · {item['distance_km']} km" if item.get("distance_km") else ""
        rows_html.append(
            '<div class="sport-row">'
            f'<div class="sport-meta"><b>{_e(item["label"])}</b>'
            f'<span>{item["sessions"]} 次 · {_fmt_hm(item["minutes"])}{_e(extra)}</span></div>'
            f'<div class="sport-track"><i style="width:{pct:.1f}%"></i></div>'
            "</div>"
        )
    return (
        '<div class="viz-card">'
        '<div class="viz-head"><span>专项运动偏好</span><span class="viz-sub">按全年记录次数排序</span></div>'
        f'<div class="sport-list">{"".join(rows_html)}</div>'
        "</div>"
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

    # Break path cleanly across missing months — never bridge gaps!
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
            f'<circle class="pulse-dot" cx="{x:.1f}" cy="{y:.1f}" r="3.6">'
            f"<title>{_e(label)} 静息均值：{val} bpm</title></circle>"
            f'<text class="chart-val" x="{x:.1f}" y="{y - 9:.1f}" text-anchor="middle">{val:.0f}</text>'
        )
    if len(cur_seg) >= 2:
        segments.append(f'<path class="pulse-line" d="{" ".join(cur_seg)}"/>')

    axes = [
        f'<text class="chart-axis" x="{pad_x + (i / 11.0) * span_x:.1f}" y="{bot_y + 22:.1f}" text-anchor="middle">{i + 1}月</text>'
        for i in range(12)
    ]
    return (
        '<div class="viz-card">'
        '<div class="viz-head"><span>月度静息脉搏</span><span class="viz-sub">按有效日等权均值（bpm）· 缺测月断开不插值</span></div>'
        f'<svg class="viz-svg" viewBox="0 0 {width} {height}" role="img" aria-label="月度静息心率曲线">'
        f'<line x1="{pad_x}" y1="{bot_y}" x2="{width - pad_x}" y2="{bot_y}" stroke="var(--line)" stroke-width="1"/>'
        f"{''.join(segments)}{''.join(dots)}{''.join(axes)}</svg></div>"
    )


def _render_hr_zones_bar(zone_pct: dict[str, float]) -> str:
    if not zone_pct or not any(zone_pct.values()):
        return ""
    order = (
        ("rest", "静息 <60", "var(--c-oxygen)"),
        ("light", "轻度 60–99", "var(--c-mint)"),
        ("moderate", "中等 100–139", "var(--c-amber)"),
        ("vigorous", "高强 ≥140", "var(--c-rose)"),
    )
    segs = []
    legend = []
    for key, label, color in order:
        val = zone_pct.get(key)
        if not val:
            continue
        segs.append(f'<i style="width:{val}%;background:{color}" title="{label}: {val}%"></i>')
        legend.append(f'<span><em style="background:{color}"></em>{label} <b>{val}%</b></span>')
    if not segs:
        return ""
    return (
        '<div class="viz-card">'
        '<div class="viz-head"><span>心率强度织带</span><span class="viz-sub">全年心率样本区间占比</span></div>'
        f'<div class="stage-ribbon">{"".join(segs)}</div>'
        f'<div class="stage-legend">{"".join(legend)}</div>'
        "</div>"
    )


def _stat_tile(label: str, value: str, sub: str = "") -> str:
    sub_html = f'<small class="tile-sub">{_e(sub)}</small>' if sub else ""
    return (
        '<div class="stat-tile">'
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
            f'<span class="meta-pill">{dim_names.get(d, d)}</span>'
            for d in ov["available_dimensions"]
        )
        span_note = f"{_fmt_date_dots(period['start_date'])} — {_fmt_date_dots(period['end_date'])}"
        pill_block = f'<div class="pill-row">{pills}</div>' if pills else ""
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
        tiles = [
            _stat_tile("日均步数", f"{act['avg_daily_steps']:,} 步", f"有效记录 {act['recorded_days']} 天"),
        ]
        if act["total_distance_km"] is not None:
            tiles.append(_stat_tile("累计距离", f"{act['total_distance_km']:,.1f} km", "步履总里程"))
        if act["peak_day"]:
            tiles.append(
                _stat_tile("最远一日", f"{act['peak_day']['steps']:,} 步", _fmt_date_dots(act["peak_day"]["date"]))
            )
        if act["longest_streak_days"] >= 2:
            tiles.append(
                _stat_tile("最长连步", f"{act['longest_streak_days']} 天", f"连续达标 {act['step_goal']:,} 步")
            )
        return (
            f'<div class="tile-grid">{"".join(tiles)}</div>'
            + _render_monthly_steps_svg(act["monthly"], act["peak_month"])
            + _render_heatmap_svg(act["heatmap"], report["year"])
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
        return (
            f'<div class="tile-grid">{"".join(tiles)}</div>'
            + _render_bedtime_svg(slp["bedtime_distribution"])
            + _render_sleep_stages_bar(slp["stage_share_pct"], slp["total_stage_days"] or slp["stage_nights"])
        )

    if chapter_id == "workouts":
        wk = report["workouts"]
        tiles = [
            _stat_tile("累计时长", f"{wk['total_hours']:.1f} 小时", f"活跃 {wk['active_days']} 天"),
        ]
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
        return (
            f'<div class="tile-grid">{"".join(tiles)}</div>'
            + _render_resting_hr_svg(vt["monthly_resting_hr"])
            + _render_hr_zones_bar(hr.get("zone_pct") or {})
        )

    if chapter_id == "milestones":
        cards = []
        for idx, m in enumerate(report["milestones"], 1):
            cards.append(
                '<article class="ticket-card">'
                f'<div class="ticket-top"><span>0{idx} · {_e(m["tag"])}</span><time>{_e(_fmt_date_dots(m["date"]))}</time></div>'
                f'<strong class="ticket-val">{_e(m["headline"])}</strong>'
                f'<p class="ticket-detail">{_e(m["detail"])}</p>'
                "</article>"
            )
        return f'<div class="ticket-grid">{"".join(cards)}</div>'

    if chapter_id == "persona":
        p = report["persona"]
        emblem = _persona_emblem_svg(p["emblem"])
        traits = "".join(f'<span class="trait-tag">{_e(t)}</span>' for t in p["traits"])
        reasons = "".join(f"<li>{_e(r)}</li>" for r in p["evidence_reasons"])
        return (
            '<div class="persona-shell" '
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


def _build_poster_summary(report: dict[str, Any]) -> dict[str, Any]:
    """Compact payload embedded for client-side 1080x1920 keepsake PNG canvas generation."""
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
    return {
        "year": report["year"],
        "version": report["version"],
        "source": "演示数据" if report["source"] == "demo" else "本地离线档案",
        "timezone": report["timezone"],
        "span": f"{report['period']['start_date']} — {report['period']['end_date']}",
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
  --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI Variable Text",
    "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", sans-serif;
  --font-mono: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, monospace;
  --ease: cubic-bezier(0.22, 0.82, 0.28, 1);
  --c-deep: #6b7cff;
  --c-rem: #b694ff;
  --c-light: #6ec6d8;
  --c-awake: #e8a774;
  --c-oxygen: #58cfd9;
  --c-mint: #63cc9e;
  --c-amber: #ebb364;
  --c-rose: #ec6e8a;
}

:root, :root[data-theme="moonlight"] {
  color-scheme: dark;
  --bg: #080c17;
  --bg-2: #11182c;
  --surface: rgba(18, 25, 45, 0.72);
  --surface-strong: rgba(24, 33, 58, 0.86);
  --ink: #f5f2ea;
  --ink-2: #c4cbdd;
  --ink-3: #8994b0;
  --accent: #e8c589;
  --accent-2: #8fa9ff;
  --line: rgba(245, 242, 234, 0.11);
  --line-strong: rgba(245, 242, 234, 0.22);
  --glow-1: rgba(110, 126, 235, 0.22);
  --glow-2: rgba(232, 197, 137, 0.15);
  --glow-3: rgba(88, 207, 217, 0.13);
  --hm-0: rgba(245, 242, 234, 0.045);
  --hm-1: rgba(232, 197, 137, 0.22);
  --hm-2: rgba(232, 197, 137, 0.44);
  --hm-3: rgba(232, 197, 137, 0.70);
  --hm-4: #f0ca86;
  --btn-bg: linear-gradient(135deg, #ebd09c, #d4a664);
  --btn-ink: #17120a;
  --shadow: 0 24px 60px -24px rgba(0, 0, 0, 0.65);
}

:root[data-theme="paper"] {
  color-scheme: light;
  --bg: #f6f1e7;
  --bg-2: #ece3d2;
  --surface: rgba(255, 253, 248, 0.78);
  --surface-strong: rgba(255, 253, 249, 0.94);
  --ink: #1e222d;
  --ink-2: #4a5161;
  --ink-3: #757b8a;
  --accent: #b44c34;
  --accent-2: #2f7d75;
  --line: rgba(30, 34, 45, 0.10);
  --line-strong: rgba(30, 34, 45, 0.22);
  --glow-1: rgba(214, 146, 110, 0.18);
  --glow-2: rgba(74, 152, 142, 0.13);
  --glow-3: rgba(182, 158, 120, 0.14);
  --hm-0: rgba(30, 34, 45, 0.05);
  --hm-1: rgba(180, 76, 52, 0.20);
  --hm-2: rgba(180, 76, 52, 0.42);
  --hm-3: rgba(180, 76, 52, 0.68);
  --hm-4: #b44c34;
  --btn-bg: linear-gradient(135deg, #2b3140, #1b202b);
  --btn-ink: #f8f5ee;
  --shadow: 0 22px 54px -26px rgba(45, 36, 22, 0.18);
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
  background:
    radial-gradient(ellipse 68% 48% at 14% 12%, var(--glow-1), transparent 62%),
    radial-gradient(ellipse 58% 46% at 88% 22%, var(--glow-2), transparent 58%),
    radial-gradient(ellipse 70% 52% at 50% 94%, var(--glow-3), transparent 64%),
    linear-gradient(180deg, var(--bg) 0%, var(--bg-2) 100%);
  background-attachment: fixed;
  overflow-x: hidden;
}

.progress-line {
  position: fixed;
  top: 0;
  left: 0;
  height: 2px;
  width: 0%;
  background: linear-gradient(90deg, var(--accent-2), var(--accent));
  z-index: 60;
  transition: width 120ms linear;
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
  z-index: 50;
}
.brand-mark, .theme-toggle {
  pointer-events: auto;
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 999px;
  color: var(--ink-2);
  font-size: 12.5px;
  letter-spacing: 0.08em;
  padding: 7px 14px;
}
.brand-mark { display: inline-flex; align-items: center; gap: 8px; }
.brand-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 12px var(--accent); }
.theme-toggle {
  cursor: pointer;
  font-family: inherit;
  color: var(--ink);
  background: var(--surface-strong);
  transition: border-color 180ms var(--ease), transform 180ms var(--ease);
}
.theme-toggle:hover, .theme-toggle:focus-visible {
  border-color: var(--accent);
  color: var(--ink);
  background: var(--surface-strong);
  transform: translateY(-1px);
  outline: none;
}

.chapter-rail {
  position: fixed;
  right: clamp(12px, 2.2vw, 28px);
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  flex-direction: column;
  gap: 12px;
  z-index: 45;
}
.rail-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  border: 1px solid var(--line-strong);
  background: transparent;
  padding: 0;
  cursor: pointer;
  transition: transform 240ms var(--ease), background 240ms var(--ease), border-color 240ms var(--ease);
}
.rail-dot[aria-current="true"] {
  background: var(--accent);
  border-color: var(--accent);
  transform: scale(1.45);
}

main { width: 100%; }
.chapter {
  min-height: 100svh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: clamp(78px, 10vh, 112px) clamp(20px, 5vw, 56px) clamp(56px, 8vh, 92px);
  position: relative;
}
.chapter-inner {
  width: 100%;
  max-width: 780px;
  margin: 0 auto;
  transition: opacity 720ms var(--ease), transform 720ms var(--ease);
}
.js-ready .chapter-inner { opacity: 0.16; transform: translateY(22px); }
.js-ready .chapter.is-visible .chapter-inner { opacity: 1; transform: translateY(0); }

.kicker {
  font-size: 12px;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: var(--accent);
  margin: 0 0 14px;
}
.chapter-title {
  font-family: var(--font-serif);
  font-weight: 500;
  font-size: clamp(28px, 4.6vw, 44px);
  line-height: 1.28;
  letter-spacing: 0.03em;
  margin: 0 0 16px;
}
.hero-line {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 10px 12px;
  margin: 18px 0 22px;
}
.hero-num {
  font-family: var(--font-serif);
  font-size: clamp(42px, 7.6vw, 72px);
  line-height: 1.04;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.025em;
  background: linear-gradient(125deg, var(--ink) 25%, var(--accent) 100%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.hero-unit {
  font-size: clamp(14px, 2vw, 18px);
  color: var(--ink-2);
  letter-spacing: 0.08em;
}
.prose {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin: 0 0 28px;
  max-width: 640px;
}
.prose p {
  margin: 0;
  font-size: clamp(15px, 1.9vw, 17px);
  line-height: 1.92;
  color: var(--ink-2);
  letter-spacing: 0.02em;
}
.chapter-foot {
  margin: 22px 0 0;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-3);
  border-top: 1px solid var(--line);
  padding-top: 14px;
}

/* Opening cover accents */
.chapter[data-chapter="opening"] .chapter-inner {
  text-align: center;
  max-width: 660px;
}
.chapter[data-chapter="opening"] .prose {
  margin-left: auto;
  margin-right: auto;
}
.chapter[data-chapter="opening"] .hero-line {
  justify-content: center;
}
.opening-meta {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 14px;
  margin-top: 8px;
}
.opening-badge {
  font-size: 12px;
  letter-spacing: 0.14em;
  color: var(--ink-3);
}
.opening-span {
  font-family: var(--font-mono);
  font-size: 13px;
  color: var(--ink-2);
  letter-spacing: 0.08em;
}
.pill-row, .trait-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}
.meta-pill, .trait-tag {
  font-size: 12px;
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid var(--line);
  background: var(--surface);
  color: var(--ink-2);
  letter-spacing: 0.06em;
}
.cta-btn, .ghost-btn {
  margin-top: 10px;
  border-radius: 999px;
  font-family: inherit;
  font-size: 14px;
  letter-spacing: 0.08em;
  padding: 12px 26px;
  cursor: pointer;
  min-height: 44px;
  transition: transform 220ms var(--ease), box-shadow 220ms var(--ease), border-color 220ms var(--ease);
}
.cta-btn {
  border: none;
  background: var(--btn-bg);
  color: var(--btn-ink);
  font-weight: 600;
  box-shadow: 0 12px 28px -12px rgba(232, 197, 137, 0.45);
}
.cta-btn:hover { transform: translateY(-2px); }
.ghost-btn {
  border: 1px solid var(--line-strong);
  background: transparent;
  color: var(--ink);
}
.ghost-btn:hover { border-color: var(--accent); color: var(--accent); transform: translateY(-2px); }

/* Tiles & cards */
.tile-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(158px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}
.stat-tile {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 16px;
  padding: 16px 18px;
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.tile-label { font-size: 12px; color: var(--ink-3); letter-spacing: 0.08em; }
.tile-val { font-size: 20px; font-weight: 600; font-variant-numeric: tabular-nums; color: var(--ink); }
.tile-sub { font-size: 12px; color: var(--ink-3); font-variant-numeric: tabular-nums; }

.viz-card {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 20px;
  padding: 18px 20px;
  margin-bottom: 16px;
  box-shadow: var(--shadow);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
}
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
.bar-fill { fill: var(--accent-2); fill-opacity: 0.62; transition: fill-opacity 200ms; }
.bar-fill:hover { fill-opacity: 0.9; }
.bar-peak { fill: var(--accent); }
.sleep-bar { fill: var(--c-rem); fill-opacity: 0.72; }
.sleep-bar-late { fill: var(--accent); fill-opacity: 0.88; }
.chart-axis { fill: var(--ink-3); font-size: 11px; }
.chart-val { fill: var(--ink-2); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.chart-val-peak { fill: var(--accent); font-size: 11px; font-weight: 600; font-variant-numeric: tabular-nums; }
.chart-mid { fill: var(--accent); font-size: 10.5px; letter-spacing: 0.06em; }
.pulse-line { fill: none; stroke: var(--accent); stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; }
.pulse-dot { fill: var(--bg); stroke: var(--accent); stroke-width: 2; }

/* Heatmap */
.hm-scroll { overflow-x: auto; padding-bottom: 4px; }
.hm-svg { width: 100%; min-width: 560px; height: auto; display: block; }
.hm-month, .hm-wd { fill: var(--ink-3); font-size: 9.5px; }
.hm-cell { transition: opacity 140ms; cursor: default; }
.hm-cell:hover { opacity: 0.78; stroke: var(--ink); stroke-width: 0.8; }
.hm-empty { fill: var(--hm-0); }
.hm-l0 { fill: var(--hm-0); stroke: var(--line); stroke-width: 0.6; }
.hm-l1 { fill: var(--hm-1); }
.hm-l2 { fill: var(--hm-2); }
.hm-l3 { fill: var(--hm-3); }
.hm-l4 { fill: var(--hm-4); }
.hm-legend {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 5px;
  margin-top: 8px;
  font-size: 11px;
  color: var(--ink-3);
}
.hm-swatch { width: 10px; height: 10px; border-radius: 2px; display: inline-block; }
.hm-swatch.hm-empty { background: var(--hm-0); }
.hm-swatch.hm-l1 { background: var(--hm-1); }
.hm-swatch.hm-l2 { background: var(--hm-2); }
.hm-swatch.hm-l3 { background: var(--hm-3); }
.hm-swatch.hm-l4 { background: var(--hm-4); }

/* Ribbons & sport bars */
.stage-ribbon {
  display: flex;
  height: 12px;
  border-radius: 999px;
  overflow: hidden;
  gap: 2px;
  background: var(--line);
}
.stage-ribbon i { display: block; height: 100%; }
.stage-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
  margin-top: 12px;
  font-size: 12.5px;
  color: var(--ink-2);
}
.stage-legend em {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-right: 6px;
  vertical-align: middle;
}
.sport-list { display: flex; flex-direction: column; gap: 13px; }
.sport-meta {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  font-size: 13.5px;
  margin-bottom: 6px;
}
.sport-meta span { color: var(--ink-3); font-variant-numeric: tabular-nums; }
.sport-track { height: 7px; border-radius: 999px; background: var(--line); overflow: hidden; }
.sport-track i {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent-2), var(--accent));
}

/* Milestone tickets */
.ticket-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 14px;
}
.ticket-card {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 18px;
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  position: relative;
}
.ticket-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 11.5px;
  letter-spacing: 0.08em;
  color: var(--accent);
}
.ticket-top time { font-family: var(--font-mono); color: var(--ink-3); }
.ticket-val {
  font-family: var(--font-serif);
  font-size: 26px;
  font-weight: 500;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
}
.ticket-detail { margin: 0; font-size: 13px; color: var(--ink-2); line-height: 1.65; }

/* Persona Finale */
.chapter[data-chapter="persona"] .chapter-head-default { display: none; }
.persona-shell {
  --accent: var(--p-accent, var(--accent));
  --accent-2: var(--p-accent-2, var(--accent-2));
  background: var(--surface-strong);
  border: 1px solid var(--line-strong);
  border-radius: 28px;
  padding: clamp(28px, 5vw, 48px);
  text-align: center;
  box-shadow: var(--shadow);
  position: relative;
  overflow: hidden;
}
.persona-shell::before {
  content: "";
  position: absolute;
  inset: 12px;
  border: 1px solid var(--line);
  border-radius: 20px;
  pointer-events: none;
}
.persona-emblem-wrap {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--p-accent);
  margin-bottom: 8px;
}
.persona-en {
  margin: 0;
  font-size: 12px;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: var(--ink-3);
}
.persona-title {
  font-family: var(--font-serif);
  font-size: clamp(34px, 6vw, 52px);
  font-weight: 500;
  letter-spacing: 0.08em;
  margin: 10px 0 8px;
  color: var(--ink);
}
.persona-sub {
  margin: 0 auto 22px;
  max-width: 480px;
  font-size: 15px;
  color: var(--ink-2);
  line-height: 1.75;
}
.persona-poem {
  margin: 0 auto 22px;
  padding: 16px 20px;
  max-width: 520px;
  border-top: 1px solid var(--line);
  border-bottom: 1px solid var(--line);
  font-family: var(--font-serif);
  font-size: clamp(16px, 2.2vw, 19px);
  line-height: 1.95;
  color: var(--ink);
}
.persona-poem p { margin: 0; }
.persona-reflect {
  margin: 0 auto 22px;
  max-width: 540px;
  font-size: 14.5px;
  line-height: 1.9;
  color: var(--ink-2);
}
.persona-basis {
  margin: 22px auto 0;
  max-width: 500px;
  text-align: left;
  padding: 14px 18px;
  border-radius: 14px;
  background: var(--surface);
  border: 1px solid var(--line);
}
.persona-basis span {
  display: block;
  font-size: 11.5px;
  letter-spacing: 0.14em;
  color: var(--ink-3);
  margin-bottom: 8px;
}
.persona-basis ul {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.8;
  color: var(--ink-2);
}
.keepsake-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 12px;
  margin-top: 24px;
}
.poster-status {
  margin: 12px 0 0;
  min-height: 20px;
  font-size: 12.5px;
  color: var(--ink-3);
}

.colophon {
  text-align: center;
  padding: 28px 20px 56px;
  font-size: 12px;
  line-height: 1.9;
  color: var(--ink-3);
}

@media (max-width: 720px) {
  .top-chrome {
    top: 0;
    padding-top: max(12px, env(safe-area-inset-top));
    padding-bottom: 14px;
    background: linear-gradient(180deg, var(--bg) 42%, transparent 100%);
  }
  .chapter-rail { display: none; }
  .chapter { padding-left: 18px; padding-right: 18px; }
  .viz-card { padding: 14px 14px; }
  .tile-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  .js-ready .chapter-inner { opacity: 1; transform: none; transition: none; }
}

@media print {
  body { background: #ffffff !important; color: #181b24 !important; }
  .progress-line, .top-chrome, .chapter-rail, .keepsake-actions, .cta-btn, .poster-status { display: none !important; }
  .chapter { min-height: auto; padding: 24px 12px; break-inside: avoid; }
  .js-ready .chapter-inner { opacity: 1 !important; transform: none !important; }
  .viz-card, .stat-tile, .ticket-card, .persona-shell { box-shadow: none !important; backdrop-filter: none !important; border-color: #d6d9e2 !important; }
}
"""


_JS = r"""
(() => {
  const docEl = document.documentElement;
  docEl.classList.add('js-ready');

  const dataNode = document.getElementById('annual-report-data');
  const posterData = dataNode ? JSON.parse(dataNode.textContent || '{}') : {};
  const chapters = Array.from(document.querySelectorAll('.chapter'));
  const dots = Array.from(document.querySelectorAll('.rail-dot'));
  const progress = document.getElementById('progress-line');

  function setActive(index) {
    dots.forEach((dot, i) => dot.setAttribute('aria-current', i === index ? 'true' : 'false'));
  }

  if ('IntersectionObserver' in window) {
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          const idx = chapters.indexOf(entry.target);
          if (idx >= 0) setActive(idx);
        }
      });
    }, { threshold: 0.24 });
    chapters.forEach((ch) => io.observe(ch));
  } else {
    chapters.forEach((ch) => ch.classList.add('is-visible'));
  }
  if (chapters[0]) chapters[0].classList.add('is-visible');

  function updateProgress() {
    if (!progress) return;
    const max = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    progress.style.width = Math.min(100, Math.max(0, (window.scrollY / max) * 100)).toFixed(1) + '%';
  }
  window.addEventListener('scroll', updateProgress, { passive: true });
  updateProgress();

  dots.forEach((dot, i) => {
    dot.addEventListener('click', () => chapters[i]?.scrollIntoView({ behavior: 'smooth' }));
  });
  document.querySelector('[data-scroll-next]')?.addEventListener('click', () => {
    chapters[1]?.scrollIntoView({ behavior: 'smooth' });
  });

  document.addEventListener('keydown', (ev) => {
    if (ev.target && /INPUT|TEXTAREA|SELECT|BUTTON/.test(ev.target.tagName)) return;
    if (ev.key !== 'ArrowDown' && ev.key !== 'ArrowUp' && ev.key !== 'PageDown' && ev.key !== 'PageUp') return;
    const cur = dots.findIndex((d) => d.getAttribute('aria-current') === 'true');
    const dir = (ev.key === 'ArrowDown' || ev.key === 'PageDown') ? 1 : -1;
    const next = Math.min(chapters.length - 1, Math.max(0, (cur < 0 ? 0 : cur) + dir));
    if (next !== cur) {
      ev.preventDefault();
      chapters[next]?.scrollIntoView({ behavior: 'smooth' });
    }
  });

  const readout = document.getElementById('hm-readout');
  document.querySelectorAll('.hm-cell[data-tip]').forEach((cell) => {
    cell.addEventListener('mouseenter', () => {
      if (readout) readout.textContent = cell.getAttribute('data-tip') || '';
    });
  });

  const themeBtn = document.getElementById('theme-toggle');
  function syncThemeLabel() {
    if (!themeBtn) return;
    const cur = docEl.dataset.theme || 'moonlight';
    themeBtn.textContent = cur === 'moonlight' ? '切换素笺晨雾' : '切换月色暮蓝';
  }
  syncThemeLabel();
  themeBtn?.addEventListener('click', () => {
    docEl.dataset.theme = (docEl.dataset.theme === 'paper') ? 'moonlight' : 'paper';
    syncThemeLabel();
  });

  document.getElementById('btn-print-report')?.addEventListener('click', () => window.print());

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
      ctx.arc(cx + r * 0.42, cy - r * 0.42, 4.5, 0, Math.PI * 2);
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
      const pal = (posterData.themes && posterData.themes[themeId]) || {
        bgTop: '#090d1a', bgBottom: '#151d36', accent: '#e8c589',
        ink: '#f5f2ea', muted: '#a9b2c9', line: 'rgba(232,197,137,0.28)'
      };
      const p = posterData.persona || {};
      const canvas = document.createElement('canvas');
      canvas.width = 1080;
      canvas.height = 1920;
      const ctx = canvas.getContext('2d');
      if (!ctx) throw new Error('Canvas unavailable');

      const bg = ctx.createLinearGradient(0, 0, 0, 1920);
      bg.addColorStop(0, pal.bgTop);
      bg.addColorStop(1, pal.bgBottom);
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, 1080, 1920);

      const glow = ctx.createRadialGradient(540, 460, 40, 540, 460, 540);
      glow.addColorStop(0, (p.accent_hex || pal.accent) + '30');
      glow.addColorStop(1, 'transparent');
      ctx.fillStyle = glow;
      ctx.fillRect(0, 0, 1080, 1920);

      // Editorial double hairline border
      ctx.strokeStyle = pal.line;
      ctx.lineWidth = 2;
      ctx.strokeRect(56, 56, 968, 1808);
      ctx.lineWidth = 1;
      ctx.strokeRect(72, 72, 936, 1776);

      const serif = '"Songti SC","STSong","Noto Serif CJK SC","PingFang SC",Georgia,serif';
      const sans = '-apple-system,"SF Pro Text","PingFang SC","Microsoft YaHei UI",sans-serif';

      ctx.textAlign = 'center';
      ctx.fillStyle = pal.muted;
      ctx.font = '500 26px ' + sans;
      ctx.fillText('MI FITNESS · ' + (posterData.year || '') + ' 年度健康报告', 540, 168);

      drawEmblem(ctx, p.emblem || 'crescent', 540, 390, 118, p.accent_hex || pal.accent, p.secondary_hex || pal.accent);

      ctx.fillStyle = pal.muted;
      ctx.font = '500 24px ' + sans;
      ctx.fillText((p.english_title || '').toUpperCase(), 540, 586);

      ctx.fillStyle = pal.ink;
      ctx.font = '600 84px ' + serif;
      ctx.fillText(p.title || '年度旅人', 540, 696);

      ctx.fillStyle = pal.muted;
      ctx.font = '400 32px ' + sans;
      ctx.fillText(p.subtitle || '', 540, 766);

      // Poetic couplet
      ctx.strokeStyle = pal.line;
      ctx.beginPath();
      ctx.moveTo(240, 838);
      ctx.lineTo(840, 838);
      ctx.moveTo(240, 1018);
      ctx.lineTo(840, 1018);
      ctx.stroke();

      ctx.fillStyle = pal.ink;
      ctx.font = '400 36px ' + serif;
      const poem = Array.isArray(p.poem) ? p.poem : [];
      if (poem[0]) ctx.fillText(poem[0], 540, 912);
      if (poem[1]) ctx.fillText(poem[1], 540, 972);

      // Trait row
      const traits = Array.isArray(p.traits) ? p.traits.join('  ·  ') : '';
      ctx.fillStyle = pal.accent;
      ctx.font = '500 28px ' + sans;
      ctx.fillText(traits, 540, 1102);

      // 2x2 real data tiles
      const metrics = Array.isArray(posterData.metrics) ? posterData.metrics : [];
      metrics.forEach((m, idx) => {
        const col = idx % 2;
        const row = Math.floor(idx / 2);
        const x = 138 + col * 422;
        const y = 1178 + row * 188;
        ctx.fillStyle = themeId === 'paper' ? 'rgba(255,255,255,0.55)' : 'rgba(255,255,255,0.05)';
        ctx.fillRect(x, y, 382, 154);
        ctx.strokeStyle = pal.line;
        ctx.strokeRect(x, y, 382, 154);
        ctx.textAlign = 'left';
        ctx.fillStyle = pal.muted;
        ctx.font = '400 24px ' + sans;
        ctx.fillText(m.label || '', x + 32, y + 54);
        ctx.fillStyle = pal.ink;
        ctx.font = '600 44px ' + serif;
        ctx.fillText(m.value || '—', x + 32, y + 116);
      });

      ctx.textAlign = 'center';
      const reasons = Array.isArray(p.evidence_reasons) ? p.evidence_reasons : [];
      ctx.fillStyle = pal.muted;
      ctx.font = '400 24px ' + sans;
      if (reasons[0]) ctx.fillText(reasons[0], 540, 1626);
      if (reasons[1]) ctx.fillText(reasons[1], 540, 1666);

      ctx.fillStyle = pal.muted;
      ctx.font = '400 22px ' + sans;
      ctx.fillText((posterData.span || '') + '  ·  ' + (posterData.source || ''), 540, 1762);
      ctx.fillText('mi-fitness-mcp v' + (posterData.version || '') + '  ·  数据留于本机，仅供个人回顾', 540, 1804);

      const link = document.createElement('a');
      link.download = 'mi-fitness-annual-' + (posterData.year || 'report') + '-' + (p.id || 'card') + '.png';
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


def render_annual_html(
    report: dict[str, Any],
    *,
    theme: str | None = None,
    csp_nonce: str | None = None,
) -> str:
    """Render a self-contained, zero-network single-file HTML annual report."""
    spec = resolve_theme(theme or report.get("theme"))
    year = report["year"]
    chapters = report["chapters"]
    nonce_attr = f' nonce="{_e(csp_nonce)}"' if csp_nonce else ""
    poster_json = _safe_json_for_script(_build_poster_summary(report))

    rail_dots = "".join(
        f'<button type="button" class="rail-dot" aria-label="{_e(ch["kicker"])}" '
        f'aria-current="{"true" if idx == 0 else "false"}"></button>'
        for idx, ch in enumerate(chapters)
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
                f'<span class="hero-num">{_e(ch["hero_value"])}</span>'
                f'<span class="hero-unit">{_e(ch["hero_unit"])}</span>'
                "</div>"
            )
        sections.append(
            f'<section class="chapter" data-chapter="{_e(ch_id)}" aria-label="{_e(ch["kicker"])}">'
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
        f"  <style>{_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '  <div class="progress-line" id="progress-line" aria-hidden="true"></div>\n'
        '  <header class="top-chrome">\n'
        f'    <div class="brand-mark"><i class="brand-dot" aria-hidden="true"></i><span>MI FITNESS · {year}</span></div>\n'
        '    <button type="button" class="theme-toggle" id="theme-toggle">切换主题</button>\n'
        "  </header>\n"
        f'  <nav class="chapter-rail" aria-label="章节导航">{rail_dots}</nav>\n'
        f'  <main>{"".join(sections)}</main>\n'
        '  <footer class="colophon">\n'
        f'    <div>Mi Fitness MCP v{_e(report["version"])} · 生成于 {_e(report["generated_at"])} · 时区 {_e(report["timezone"])}</div>\n'
        f"    <div>{_e(notes_text)}</div>\n"
        "  </footer>\n"
        f'  <script type="application/json" id="annual-report-data">{poster_json}</script>\n'
        f"  <script{nonce_attr}>{_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )
