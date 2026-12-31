import { esc } from './dom.js';
import { shortDate } from './format.js';

const motion = () => globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  ? false : { duration: 380, easing: 'easeOutQuart' };

let uid = 0;
const id = (p) => `${p}${++uid}`;

const compact = (v) => {
  const a = Math.abs(v);
  if (a >= 1e4) return `${+(v / 1e4).toFixed(1)}万`;
  if (a >= 1e3) return `${+(v / 1e3).toFixed(1)}千`;
  return `${+v.toFixed(a < 10 ? 1 : 0)}`;
};

let colorProbe = null;
let colorCacheTheme = null;
const colorCache = new Map();
let cachedPaletteTheme = null;
let cachedPalette = null;

function resetColorCache() {
  colorCache.clear();
  colorCacheTheme = null;
  cachedPaletteTheme = null;
  cachedPalette = null;
}

function cssVar(value, fallback = '#ff6b3d') {
  if (!value) return fallback;
  const s = String(value).trim();
  if (typeof document !== 'undefined' && (s.includes('var(') || s.includes('color-mix('))) {
    const theme = document.documentElement?.dataset?.theme ?? '';
    if (theme !== colorCacheTheme) {
      colorCache.clear();
      colorCacheTheme = theme;
    }
    const cacheKey = `${s}\0${fallback}`;
    if (colorCache.has(cacheKey)) return colorCache.get(cacheKey);
    if (!colorProbe) {
      colorProbe = document.createElement('span');
      colorProbe.style.display = 'none';
      document.body.appendChild(colorProbe);
    }
    colorProbe.style.backgroundColor = '';
    colorProbe.style.backgroundColor = s;
    const computed = getComputedStyle(colorProbe).backgroundColor;
    const resolved = computed && !['rgba(0, 0, 0, 0)', 'transparent'].includes(computed) ? computed : fallback;
    colorCache.set(cacheKey, resolved);
    return resolved;
  }
  return s;
}

function withAlpha(color, alpha) {
  const c = color.trim();
  if (c.startsWith('#')) {
    const hex = c.slice(1);
    const full = hex.length === 3 ? hex.split('').map((x) => x + x).join('') : hex;
    if (full.length >= 6) {
      const r = parseInt(full.slice(0, 2), 16);
      const g = parseInt(full.slice(2, 4), 16);
      const b = parseInt(full.slice(4, 6), 16);
      return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }
  }
  if (c.startsWith('rgb(')) return c.replace('rgb(', 'rgba(').replace(')', `, ${alpha})`);
  if (c.startsWith('rgba(')) return c.replace(/,\s*[\d.]+\)$/, `, ${alpha})`);
  if (c.startsWith('color(') && c.endsWith(')')) {
    return c.includes('/') ? c.replace(/\/\s*[\d.]+\)$/, `/ ${alpha})`) : c.slice(0, -1) + ` / ${alpha})`;
  }
  return c;
}

const referenceLinePlugin = {
  id: 'miRefLine',
  afterDatasetsDraw(chartInstance, _args, pluginOptions) {
    if (!pluginOptions || pluginOptions.value == null) return;
    const { ctx, chartArea, scales } = chartInstance;
    const yScale = scales.y;
    if (!yScale || !chartArea) return;
    const y = yScale.getPixelForValue(pluginOptions.value);
    if (y < chartArea.top - 2 || y > chartArea.bottom + 2) return;
    ctx.save();
    ctx.beginPath();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = pluginOptions.color || 'rgba(150, 155, 165, 0.7)';
    ctx.lineWidth = 1;
    ctx.moveTo(chartArea.left, y);
    ctx.lineTo(chartArea.right, y);
    ctx.stroke();
    if (pluginOptions.label) {
      ctx.setLineDash([]);
      ctx.fillStyle = pluginOptions.color || 'rgba(150, 155, 165, 0.85)';
      ctx.font = `500 11px ${pluginOptions.font || 'sans-serif'}`;
      ctx.textAlign = 'right';
      const nearTop = y < chartArea.top + 14;
      ctx.textBaseline = nearTop ? 'top' : 'bottom';
      ctx.fillText(pluginOptions.label, chartArea.right, nearTop ? y + 4 : y - 4);
    }
    ctx.restore();
  },
};

const verticalGuidePlugin = {
  id: 'miGuide',
  afterDatasetsDraw(chartInstance, _args, pluginOptions) {
    const active = chartInstance.tooltip?.getActiveElements?.();
    if (!active || !active.length) return;
    const { ctx, chartArea } = chartInstance;
    const x = active[0].element?.x;
    if (x == null || !chartArea) return;
    ctx.save();
    ctx.beginPath();
    ctx.strokeStyle = pluginOptions?.color || 'rgba(150, 155, 165, 0.35)';
    ctx.lineWidth = 1;
    ctx.moveTo(x, chartArea.top);
    ctx.lineTo(x, chartArea.bottom);
    ctx.stroke();
    ctx.restore();
  },
};

const activeCharts = new Set();

function cleanupEl(el) {
  if (el._chart) {
    el._chart.destroy();
    el._chart = null;
  }
  if (el._themeHandler) {
    activeCharts.delete(el._themeHandler);
    el._themeHandler = null;
  }
}

function pruneDisconnectedCharts() {
  for (const handle of [...activeCharts]) {
    if (!handle.el.isConnected) cleanupEl(handle.el);
  }
}

export function destroyChartsIn(root) {
  for (const handle of [...activeCharts]) {
    if (!handle.el.isConnected || (root?.contains?.(handle.el))) {
      cleanupEl(handle.el);
    }
  }
}

if (typeof document !== 'undefined') {
  document.addEventListener('theme-changed', () => {
    resetColorCache();
    for (const redraw of [...activeCharts]) {
      if (!redraw.el.isConnected) {
        cleanupEl(redraw.el);
      } else {
        redraw.fn(false);
      }
    }
  });
}

function themePalette() {
  const theme = typeof document !== 'undefined' ? (document.documentElement?.dataset?.theme ?? '') : '';
  if (cachedPalette && cachedPaletteTheme === theme) return cachedPalette;
  cachedPaletteTheme = theme;
  cachedPalette = {
    line: cssVar('var(--line)', 'rgba(255,255,255,0.08)'),
    line2: cssVar('var(--line-2)', 'rgba(255,255,255,0.18)'),
    text: cssVar('var(--text)', '#eef0f3'),
    text3: cssVar('var(--text-3)', '#8b929e'),
    surface: cssVar('var(--surface)', '#111419'),
    surface3: cssVar('var(--surface-3)', '#1d222b'),
    font: getComputedStyle(document.documentElement).getPropertyValue('--font-sans').trim() || 'system-ui, sans-serif',
  };
  return cachedPalette;
}

// Use UTC only for calendar arithmetic; local midnight can skip or repeat an hour.
function dailySlots(points, { start, end }) {
  const day = 86400000;
  let next = Date.parse(start);
  const stop = Date.parse(end) + day;
  // ponytail: compress each gap beyond a ten-year view to one labelled break.
  // Use a continuous time scale if long-range proportional spacing is needed.
  const compress = stop - next > 3660 * day;
  const slots = [];
  const gapUntil = (until) => {
    if (compress && next < until) {
      slots.push({ label: `缺 ${(until - next) / day} 天`, value: null });
    } else {
      for (; next < until; next += day) {
        slots.push({ date: new Date(next).toISOString().slice(0, 10), value: null });
      }
    }
  };
  for (const point of points) {
    const t = Date.parse(point.date);
    gapUntil(t);
    slots.push(point);
    next = t + day;
  }
  gapUntil(stop);
  return slots;
}

/**
 * Interactive line / area / bar chart powered by vendored Chart.js (zero CDN).
 * series: [{ date|label, value }]  options: color, height, type: 'area'|'line'|'bar', unit, fmt, ref
 */
export function chart(el, series, opt = {}) {
  const {
    color = 'var(--accent)',
    height = 240,
    type = 'area',
    unit = '',
    ref,
    refLabel = '',
    label = '图表',
    fmt = (v) => `${compact(v)}${unit}`,
  } = opt;
  const observed = series.filter((d) => d.value != null);
  pruneDisconnectedCharts();
  cleanupEl(el);
  if (!observed.length) {
    el.innerHTML = '';
    return;
  }
  const data = opt.dailyRange ? dailySlots(observed, opt.dailyRange) : observed;

  const render = (animate = true) => {
    if (el._chart) {
      el._chart.destroy();
      el._chart = null;
    }
    const C = globalThis.Chart;
    if (!C) {
      el.innerHTML = '<div class="empty"><b>图表组件未加载</b><p>请刷新页面后重试。</p></div>';
      return;
    }
    const pal = themePalette();
    let currentStroke = cssVar(color, '#ff6b3d');
    const stroke = currentStroke;
    const isBar = type === 'bar';
    const isArea = type === 'area';

    el.innerHTML = `<div class="chart chart-canvas" style="height:${height}px"><canvas role="img" aria-label="${esc(label)}"></canvas></div>`;
    const canvas = el.querySelector('canvas');
    const ctx = canvas.getContext('2d');

    const labels = data.map((d) => d.label ?? shortDate(d.date));
    const values = data.map((d) => d.value);
    const dataMax = observed.reduce((m, d) => Math.max(m, d.value), -Infinity);
    const dataMin = observed.reduce((m, d) => Math.min(m, d.value), Infinity);
    const flatLine = !isBar && dataMin === dataMax;

    let cachedGrad = null;
    let gradKey = '';
    el._setChartStroke = (nextStroke) => {
      currentStroke = nextStroke;
      cachedGrad = null;
      gradKey = '';
    };
    const fillStyle = (context) => {
      const area = context.chart.chartArea;
      if (!area) return withAlpha(currentStroke, 0.22);
      const nextKey = `${area.top}:${area.bottom}:${currentStroke}`;
      if (cachedGrad && gradKey === nextKey) return cachedGrad;
      const grad = context.chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
      grad.addColorStop(0, withAlpha(currentStroke, 0.34));
      grad.addColorStop(1, withAlpha(currentStroke, 0.0));
      cachedGrad = grad;
      gradKey = nextKey;
      return grad;
    };

    const dense = data.length > 120;
    const pointRadii = observed.length <= 35
      ? 2.5
      : values.map((v, i) => (v != null && values[i - 1] == null && values[i + 1] == null ? 2.5 : 0));

    let bars = withAlpha(stroke, .9);
    if (isBar && typeof ctx?.createLinearGradient === 'function') {
      bars = ctx.createLinearGradient(0, 0, 0, height);
      if (opt.sunrise) {
        bars.addColorStop(0, '#ffa73f');
        bars.addColorStop(1, stroke);
      } else {
        bars.addColorStop(0, stroke);
        bars.addColorStop(1, withAlpha(stroke, 0.58));
      }
    }
    const dataset = isBar
      ? {
          label,
          data: values,
          backgroundColor: bars,
          hoverBackgroundColor: stroke,
          borderRadius: dense ? 0 : { topLeft: 7, topRight: 7, bottomLeft: 2, bottomRight: 2 },
          borderSkipped: false,
          maxBarThickness: 32,
          categoryPercentage: 0.72,
          barPercentage: 0.86,
        }
      : {
          label,
          data: values,
          borderColor: stroke,
          backgroundColor: isArea ? fillStyle : 'transparent',
          fill: isArea ? 'origin' : false,
          borderWidth: dense ? 1.8 : 2.2,
          cubicInterpolationMode: dense ? 'default' : 'monotone',
          tension: dense ? 0 : 0.35,
          spanGaps: false,
          pointRadius: pointRadii,
          pointHoverRadius: 5,
          pointBackgroundColor: pal.surface,
          pointBorderColor: stroke,
          pointBorderWidth: 1.8,
          pointHoverBackgroundColor: stroke,
          pointHoverBorderColor: pal.surface,
          pointHoverBorderWidth: 2,
        };

    el._chart = new C(ctx, {
      type: isBar ? 'bar' : 'line',
      data: { labels, datasets: [dataset] },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        devicePixelRatio: Math.min(globalThis.devicePixelRatio || 1, 2),
        animation: animate && data.length <= 180 ? motion() : false,
        interaction: { mode: 'index', intersect: false },
        layout: { padding: { top: 8, right: 6, bottom: 0, left: 0 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: pal.surface3,
            titleColor: pal.text3,
            bodyColor: pal.text,
            borderColor: pal.line2,
            borderWidth: 1,
            padding: 10,
            cornerRadius: 8,
            displayColors: true,
            boxWidth: 8,
            boxHeight: 8,
            boxPadding: 5,
            titleFont: { family: pal.font, size: 11, weight: '500' },
            bodyFont: { family: pal.font, size: 13, weight: '600' },
            callbacks: {
              title: (items) => {
                const idx = items[0]?.dataIndex ?? 0;
                return data[idx]?.label ?? data[idx]?.date ?? '';
              },
              label: (item) => ` ${fmt(item.parsed.y)}`,
            },
          },
          miRefLine: ref != null ? { value: ref, label: refLabel, color: pal.text3, font: pal.font } : false,
          miGuide: isBar ? false : { color: pal.line2 },
        },
        scales: {
          x: {
            grid: { display: false },
            border: { display: false },
            ticks: {
              color: pal.text3,
              font: { family: pal.font, size: 11, weight: '500' },
              maxRotation: 0,
              autoSkip: true,
              autoSkipPadding: 20,
              maxTicksLimit: 8,
            },
          },
          y: {
            beginAtZero: isBar,
            suggestedMax: ref != null && ref >= dataMax
              ? ref + (Math.abs(ref) * 0.08 || 1)
              : flatLine ? dataMax + (Math.abs(dataMax) * 0.1 || 1) : undefined,
            suggestedMin: flatLine
              ? dataMin >= 0 ? Math.max(0, dataMin - (dataMin * 0.1 || 1)) : dataMin - Math.abs(dataMin) * 0.1
              : undefined,
            border: { display: false },
            grid: { color: pal.line, drawTicks: false },
            ticks: {
              color: pal.text3,
              font: { family: pal.font, size: 11, weight: '500' },
              padding: 8,
              maxTicksLimit: height > 200 ? 5 : 4,
              callback: (v) => compact(Number(v)),
            },
          },
        },
      },
      plugins: [referenceLinePlugin, verticalGuidePlugin],
    });
  };

  const updateTheme = () => {
    const ch = el._chart;
    if (!ch || typeof ch.update !== 'function' || !ch.options || !ch.data?.datasets?.[0]) {
      render(false);
      return;
    }
    const pal = themePalette();
    const stroke = cssVar(color, '#ff6b3d');
    const ds = ch.data.datasets[0];
    if (type === 'bar') {
      let bars = withAlpha(stroke, 0.9);
      const canvasCtx = ch.ctx;
      if (typeof canvasCtx?.createLinearGradient === 'function') {
        bars = canvasCtx.createLinearGradient(0, 0, 0, height);
        if (opt.sunrise) {
          bars.addColorStop(0, '#ffa73f');
          bars.addColorStop(1, stroke);
        } else {
          bars.addColorStop(0, stroke);
          bars.addColorStop(1, withAlpha(stroke, 0.58));
        }
      }
      ds.backgroundColor = bars;
      ds.hoverBackgroundColor = stroke;
    } else {
      ds.borderColor = stroke;
      if (type === 'area' && typeof el._setChartStroke === 'function') {
        el._setChartStroke(stroke);
      }
      ds.pointBackgroundColor = pal.surface;
      ds.pointBorderColor = stroke;
      ds.pointHoverBackgroundColor = stroke;
      ds.pointHoverBorderColor = pal.surface;
    }
    const p = ch.options.plugins;
    if (p?.tooltip) {
      p.tooltip.backgroundColor = pal.surface3;
      p.tooltip.titleColor = pal.text3;
      p.tooltip.bodyColor = pal.text;
      p.tooltip.borderColor = pal.line2;
    }
    if (p?.miRefLine && typeof p.miRefLine === 'object') p.miRefLine.color = pal.text3;
    if (p?.miGuide && typeof p.miGuide === 'object') p.miGuide.color = pal.line2;
    if (ch.options.scales?.x?.ticks) ch.options.scales.x.ticks.color = pal.text3;
    if (ch.options.scales?.y?.ticks) ch.options.scales.y.ticks.color = pal.text3;
    if (ch.options.scales?.y?.grid) ch.options.scales.y.grid.color = pal.line;
    ch.update('none');
  };

  render();
  const handle = { el, fn: updateTheme };
  el._themeHandler = handle;
  activeCharts.add(handle);
}

/** Smooth monotone path helper for tiny inline sparklines. */
function monotone(pts) {
  const n = pts.length;
  if (n < 3) return pts.map((p, i) => `${i ? 'L' : 'M'}${p[0]},${p[1]}`).join('');
  const dx = [], m = [], t = [];
  for (let i = 0; i < n - 1; i++) {
    dx[i] = pts[i + 1][0] - pts[i][0];
    m[i] = (pts[i + 1][1] - pts[i][1]) / (dx[i] || 1);
  }
  t[0] = m[0];
  t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) t[i] = m[i - 1] * m[i] <= 0 ? 0 : (m[i - 1] + m[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (m[i] === 0) { t[i] = 0; t[i + 1] = 0; continue; }
    const a = t[i] / m[i], b = t[i + 1] / m[i], s = a * a + b * b;
    if (s > 9) { const k = 3 / Math.sqrt(s); t[i] = k * a * m[i]; t[i + 1] = k * b * m[i]; }
  }
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    d += `C${pts[i][0] + h},${pts[i][1] + t[i] * h} ${pts[i + 1][0] - h},${pts[i + 1][1] - t[i + 1] * h} ${pts[i + 1][0]},${pts[i + 1][1]}`;
  }
  return d;
}

/** Last 42 calendar days at most, with a separate path per observed run. */
export function spark(points, color) {
  if (points.length < 2) return '';
  const day = 86400000, end = Date.parse(points.at(-1).date);
  const recent = points.slice(-42).filter((p) => end - Date.parse(p.date) < 42 * day);
  if (recent.length < 2) return '';
  const values = recent.map((p) => p.value);
  const lo = Math.min(...values), hi = Math.max(...values);
  const start = Date.parse(recent[0].date);
  const runs = [];
  let previous;
  for (const point of recent) {
    const t = Date.parse(point.date);
    if (t - previous !== day) runs.push([]);
    const x = 3 + (t - start) / (end - start) * 92;
    const y = hi === lo ? 22 : 40 - (point.value - lo) / (hi - lo) * 35;
    runs.at(-1).push([x, y]);
    previous = t;
  }
  const gid = id('s');
  const paths = runs.map((pts) => {
    const line = monotone(pts);
    const [x, y] = pts.at(-1);
    if (pts.length === 1) return `<circle cx="${x}" cy="${y}" r="1.8" fill="${color}"/>`;
    return `<path d="${line}L${x},44L${pts[0][0]},44Z" fill="url(#${gid})"/>
      <path d="${line}" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round"/>`;
  });
  return `<svg viewBox="0 0 98 44" aria-hidden="true">
    <defs><linearGradient id="${gid}" x2="0" y2="1"><stop stop-color="${color}" stop-opacity=".29"/>
      <stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
    ${paths.join('')}</svg>`;
}

/** The number is real progress; the visual arc stops at one lap. */
export function ring(value, goal) {
  const ratio = value == null ? null : (value * 100) / goal;
  const p = Math.min(100, Math.max(0, ratio ?? 0));
  const label = ratio == null ? '—' : `${Math.floor(ratio)}%`;
  const gid = id('pace');
  return `<div class="ring">
    <svg viewBox="0 0 220 220" aria-hidden="true"><defs>
 <linearGradient id="${gid}" gradientTransform="rotate(60 .5 .5)"><stop stop-color="#ffb22c"/><stop offset=".56" stop-color="#ff7025"/><stop offset="1" stop-color="#ff3e58"/></linearGradient></defs>
 <circle cx="110" cy="110" r="107" class="rim"/>
 <circle cx="110" cy="110" r="88" fill="none" stroke-width="26" class="track"/>
 ${p ? `<circle cx="110" cy="110" r="88" fill="none" stroke-width="26" stroke="url(#${gid})" stroke-linecap="round" transform="rotate(-90 110 110)" pathLength="100" class="progress" stroke-dasharray="${p} 100" />` : ''}
 <circle cx="110" cy="110" r="67" fill="none" stroke="currentColor" opacity=".28" stroke-width="5" stroke-dasharray="1 5.55"/>
</svg>
    <div class="ring-in"><b>${label}</b><span>${ratio == null ? '暂无记录' : '目标进度'}</span></div>
  </div>`;
}

/** Horizontal stacked proportion bar. */
export function stack(parts, total) {
  const sum = (total ?? parts.reduce((a, p) => a + p.value, 0)) || 1;
  return `<div class="stack" role="img" aria-label="${esc(parts.map((p) => `${p.label} ${Math.round((p.value / sum) * 100)}%`).join('，'))}">${parts.filter((p) => p.value > 0).map((p) => `<i style="flex:${p.value};background:${p.color}" title="${esc(p.label)}"></i>`).join('')}</div>`;
}

/** Sleep hypnogram powered by Chart.js floating horizontal bars (awake / REM / light / deep). */
export function hypnogram(el, stages, colors, startIso = null) {
  const lanes = ['awake', 'rem', 'light', 'deep'];
  const labels = { awake: '清醒', rem: 'REM', light: '浅睡', deep: '深睡' };
  const total = stages.reduce((a, s) => a + s.minutes, 0) || 1;
  const startBaseMin = typeof startIso === 'string' && startIso.length >= 16
    ? (Number(startIso.slice(11, 13)) * 60 + Number(startIso.slice(14, 16)))
    : null;
  const clockAt = (offsetMin) => {
    if (startBaseMin == null || Number.isNaN(startBaseMin)) return '';
    const m = ((Math.round(startBaseMin + offsetMin) % 1440) + 1440) % 1440;
    return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
  };
  pruneDisconnectedCharts();
  cleanupEl(el);

  const render = (animate = true) => {
    if (el._chart) {
      el._chart.destroy();
      el._chart = null;
    }
    const C = globalThis.Chart;
    if (!C) {
      el.innerHTML = '<div class="empty"><b>图表组件未加载</b><p>请刷新页面后重试。</p></div>';
      return;
    }
    const pal = themePalette();
    const resolvedColors = Object.fromEntries(
      lanes.map((lane) => [lane, cssVar(colors[lane], '#5a8dee')])
    );
    let cursor = 0;
    const points = stages.map((s) => {
      const start = cursor;
      cursor += s.minutes;
      return {
        x: [start, cursor],
        y: labels[s.stage] || s.stage,
        stage: s.stage,
        minutes: s.minutes,
        color: resolvedColors[s.stage] || cssVar(colors[s.stage], '#5a8dee'),
      };
    });

    el.innerHTML = '<div class="chart chart-canvas" style="height:146px"><canvas role="img" aria-label="睡眠分期"></canvas></div>';
    const canvas = el.querySelector('canvas');
    const ctx = canvas.getContext('2d');

    el._chart = new C(ctx, {
      type: 'bar',
      data: {
        labels: lanes.map((k) => labels[k]),
        datasets: [
          {
            label: '睡眠分期',
            data: points,
            backgroundColor: points.map((p) => p.color),
            borderRadius: 4,
            borderSkipped: false,
            barThickness: 18,
          },
        ],
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        devicePixelRatio: Math.min(globalThis.devicePixelRatio || 1, 2),
        animation: animate ? motion() : false,
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: pal.surface3,
            titleColor: pal.text3,
            bodyColor: pal.text,
            borderColor: pal.line2,
            borderWidth: 1,
            padding: 9,
            cornerRadius: 8,
            displayColors: true,
            callbacks: {
              title: (items) => {
                const raw = items[0]?.raw;
                if (!raw) return '';
                const from = clockAt(raw.x[0]);
                const to = clockAt(raw.x[1]);
                return from && to ? `${raw.y} · ${from} - ${to}` : `${raw.y}`;
              },
              label: (item) => {
                const raw = item.raw;
                return raw ? ` ${raw.minutes} 分钟` : '';
              },
            },
          },
        },
        scales: {
          x: {
            min: 0,
            max: total,
            border: { display: false },
            grid: { display: false },
            ticks: {
              display: startBaseMin != null && !Number.isNaN(startBaseMin),
              maxTicksLimit: 5,
              color: pal.text3,
              font: { family: pal.font, size: 11, weight: '500' },
              callback: (v) => clockAt(Number(v)),
            },
          },
          y: {
            border: { display: false },
            grid: { color: pal.line, drawTicks: false },
            ticks: {
              color: pal.text3,
              font: { family: pal.font, size: 11, weight: '500' },
              padding: 8,
            },
          },
        },
      },
    });
  };

  render(true);
  const handle = { el, fn: render };
  el._themeHandler = handle;
  activeCharts.add(handle);
}
