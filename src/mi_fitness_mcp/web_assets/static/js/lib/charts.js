import { esc } from './dom.js';
import { shortDate } from './format.js';

let uid = 0;
const id = (p) => `${p}${++uid}`;

const compact = (v) => {
  const a = Math.abs(v);
  if (a >= 1e4) return `${+(v / 1e4).toFixed(1)}万`;
  if (a >= 1e3) return `${+(v / 1e3).toFixed(1)}k`;
  return `${+v.toFixed(a < 10 ? 1 : 0)}`;
};

let colorProbe = null;

function cssVar(value, fallback = '#ff6b3d') {
  if (!value) return fallback;
  const s = String(value).trim();
  if (typeof document !== 'undefined' && (s.includes('var(') || s.includes('color-mix('))) {
    if (!colorProbe) {
      colorProbe = document.createElement('span');
      colorProbe.style.display = 'none';
      document.body.appendChild(colorProbe);
    }
    colorProbe.style.backgroundColor = '';
    colorProbe.style.backgroundColor = s;
    const computed = getComputedStyle(colorProbe).backgroundColor;
    return computed && !['rgba(0, 0, 0, 0)', 'transparent'].includes(computed) ? computed : fallback;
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
      ctx.textBaseline = 'bottom';
      ctx.fillText(pluginOptions.label, chartArea.right, y - 4);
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
    if (!handle.el.isConnected || (root && root.contains(handle.el))) {
      cleanupEl(handle.el);
    }
  }
}

if (typeof document !== 'undefined') {
  document.addEventListener('theme-changed', () => {
    for (const redraw of [...activeCharts]) {
      if (!redraw.el.isConnected) {
        cleanupEl(redraw.el);
      } else {
        redraw.fn();
      }
    }
  });
}

function themePalette() {
  return {
    line: cssVar('var(--line)', 'rgba(255,255,255,0.08)'),
    line2: cssVar('var(--line-2)', 'rgba(255,255,255,0.18)'),
    text: cssVar('var(--text)', '#eef0f3'),
    text3: cssVar('var(--text-3)', '#8b929e'),
    surface: cssVar('var(--surface)', '#111419'),
    surface3: cssVar('var(--surface-3)', '#1d222b'),
    font: getComputedStyle(document.documentElement).getPropertyValue('--font-sans').trim() || 'system-ui, sans-serif',
  };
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
  const data = series.filter((d) => d.value != null);
  pruneDisconnectedCharts();
  cleanupEl(el);
  if (!data.length) {
    el.innerHTML = '';
    return;
  }

  const render = () => {
    if (el._chart) {
      el._chart.destroy();
      el._chart = null;
    }
    const C = globalThis.Chart;
    if (!C) {
      el.innerHTML = '';
      return;
    }
    const pal = themePalette();
    const stroke = cssVar(color, '#ff6b3d');
    const isBar = type === 'bar';
    const isArea = type === 'area';

    el.innerHTML = `<div class="chart chart-canvas" style="height:${height}px"><canvas role="img" aria-label="${esc(label)}"></canvas></div>`;
    const canvas = el.querySelector('canvas');
    const ctx = canvas.getContext('2d');

    const labels = data.map((d) => d.label ?? shortDate(d.date));
    const values = data.map((d) => d.value);
    const dataMax = Math.max(...values);
    const dataMin = Math.min(...values);
    const flatLine = !isBar && dataMin === dataMax;

    const fillStyle = (context) => {
      const area = context.chart.chartArea;
      if (!area) return withAlpha(stroke, 0.22);
      const grad = context.chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
      grad.addColorStop(0, withAlpha(stroke, 0.34));
      grad.addColorStop(1, withAlpha(stroke, 0.0));
      return grad;
    };

    const dataset = isBar
      ? {
          label,
          data: values,
          backgroundColor: withAlpha(stroke, 0.88),
          hoverBackgroundColor: stroke,
          borderRadius: 5,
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
          borderWidth: 2.2,
          cubicInterpolationMode: 'monotone',
          tension: 0.35,
          pointRadius: data.length <= 35 ? 2.5 : 0,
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
        animation: { duration: 240 },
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

  render();
  const handle = { el, fn: render };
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

/** Tiny inline trend line for stat cards. */
export function spark(values, color = 'var(--accent)', w = 112, h = 34) {
  const v = values.filter((x) => x != null);
  if (v.length < 2) return '';
  const lo = Math.min(...v), hi = Math.max(...v);
  const pts = v.map((x, i) => [(i / (v.length - 1)) * (w - 4) + 2, h - 3 - ((x - lo) / (hi - lo || 1)) * (h - 8)]);
  const gid = id('s');
  const line = monotone(pts);
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true"><defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".28"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><path d="${line}L${w - 2},${h}L2,${h}Z" fill="url(#${gid})"/><path d="${line}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/><circle cx="${pts.at(-1)[0]}" cy="${pts.at(-1)[1]}" r="2.6" fill="${color}"/></svg>`;
}

/** Circular progress ring. */
export function ring({ value, max, color = 'var(--accent)', size = 148, stroke = 12, big, small }) {
  const r = (size - stroke) / 2, c = 2 * Math.PI * r;
  const p = Math.max(0, Math.min(1, max ? value / max : 0));
  return `<div class="ring" style="width:${size}px;height:${size}px"><svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" role="img" aria-label="${esc(big)}，${esc(small)}"><circle cx="${size / 2}" cy="${size / 2}" r="${r}" fill="none" stroke="var(--surface-3)" stroke-width="${stroke}"/><circle cx="${size / 2}" cy="${size / 2}" r="${r}" fill="none" stroke="${color}" stroke-width="${stroke}" stroke-linecap="round" stroke-dasharray="${c * p} ${c}" transform="rotate(-90 ${size / 2} ${size / 2})"/></svg><div class="ring-in"><b class="num">${esc(big)}</b><span>${esc(small)}</span></div></div>`;
}

/** Horizontal stacked proportion bar. */
export function stack(parts, total) {
  const sum = (total ?? parts.reduce((a, p) => a + p.value, 0)) || 1;
  return `<div class="stack" role="img" aria-label="${esc(parts.map((p) => `${p.label} ${Math.round((p.value / sum) * 100)}%`).join('，'))}">${parts.filter((p) => p.value > 0).map((p) => `<i style="flex:${p.value};background:${p.color}" title="${esc(p.label)}"></i>`).join('')}</div>`;
}

/** Sleep hypnogram powered by Chart.js floating horizontal bars (awake / REM / light / deep). */
export function hypnogram(el, stages, colors) {
  const lanes = ['awake', 'rem', 'light', 'deep'];
  const labels = { awake: '清醒', rem: 'REM', light: '浅睡', deep: '深睡' };
  const total = stages.reduce((a, s) => a + s.minutes, 0) || 1;
  pruneDisconnectedCharts();
  cleanupEl(el);

  const render = () => {
    if (el._chart) {
      el._chart.destroy();
      el._chart = null;
    }
    const C = globalThis.Chart;
    if (!C) {
      el.innerHTML = '';
      return;
    }
    const pal = themePalette();
    let cursor = 0;
    const points = stages.map((s) => {
      const start = cursor;
      cursor += s.minutes;
      return {
        x: [start, cursor],
        y: labels[s.stage] || s.stage,
        stage: s.stage,
        minutes: s.minutes,
        color: cssVar(colors[s.stage], '#5a8dee'),
      };
    });

    el.innerHTML = '<div class="chart chart-canvas" style="height:132px"><canvas role="img" aria-label="睡眠分期"></canvas></div>';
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
        animation: { duration: 220 },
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
                return raw ? `${raw.y}` : '';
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
            ticks: { display: false },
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

  render();
  const handle = { el, fn: render };
  el._themeHandler = handle;
  activeCharts.add(handle);
}

/** Calendar heat strip: one cell per day, intensity by value / max. */
export function heatStrip(el, days, color) {
  const max = Math.max(...days.map((d) => d.value || 0), 1);
  el.innerHTML = `<div class="heat">${days.map((d) => {
    const a = d.value == null ? 0 : 0.14 + 0.86 * Math.min(1, d.value / max);
    return `<i class="${d.value == null ? 'gap' : ''}" style="--a:${a};--c:${color}" title="${esc(d.title)}"></i>`;
  }).join('')}</div>`;
}
