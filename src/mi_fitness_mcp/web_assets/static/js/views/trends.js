import { html, raw } from '../lib/dom.js';
import { chart, destroyChartsIn } from '../lib/charts.js';
import { get } from '../lib/api.js';
import { icon } from '../lib/icons.js';
import { num, mean, weekdayShort } from '../lib/format.js';
import { empty, seg, on } from '../lib/ui.js';
import { state } from '../state.js';

const GROUPS = [
  ['活动', [
    ['steps', '步数', '步', 'var(--c-steps)', 'bar', 'steps'],
    ['distance_m', '距离', '米', 'var(--c-steps)', 'bar', 'run'],
    ['active_kcal', '活动消耗', 'kcal', 'var(--c-workout)', 'bar', 'flame'],
  ]],
  ['睡眠与运动', [
    ['total_sleep_minutes', '全天睡眠时长', '分钟', 'var(--c-sleep)', 'bar', 'moon'],
    ['sleep_minutes', '主睡眠时长', '分钟', 'var(--c-sleep)', 'bar', 'moon'],
    ['nap_sleep_minutes', '短睡眠/小睡', '分钟', 'var(--c-sleep)', 'bar', 'moon'],
    ['workout_minutes', '运动时长', '分钟', 'var(--c-workout)', 'bar', 'bolt'],
    ['workout_kcal', '运动消耗', 'kcal', 'var(--c-workout)', 'bar', 'flame'],
  ]],
  ['心率、血氧、压力', [
    ['resting_heart_rate', '静息心率', 'bpm', 'var(--c-heart)', 'area', 'heart'],
    ['avg_heart_rate', '平均心率', 'bpm', 'var(--c-heart)', 'area', 'pulse'],
    ['max_heart_rate', '最高心率', 'bpm', 'var(--c-heart)', 'area', 'pulse'],
    ['spo2', '血氧', '%', 'var(--c-oxygen)', 'area', 'drop'],
    ['stress', '压力', '', 'var(--c-stress)', 'area', 'mind'],
  ]],
  ['体成分', [
    ['weight_kg', '体重', 'kg', 'var(--c-body)', 'area', 'scale'],
    ['bmi', 'BMI', '', 'var(--c-body)', 'area', 'scale'],
    ['body_fat_pct', '体脂率', '%', 'var(--c-body)', 'area', 'scale'],
  ]],
];
const FLAT = Object.fromEntries(GROUPS.flatMap(([, items]) => items.map((m) => [m[0], m])));
const GRAN = [['day', '按日'], ['week', '按周'], ['month', '按月']];
const TOTALS = new Set(['steps', 'distance_m', 'active_kcal', 'sleep_minutes', 'total_sleep_minutes', 'nap_sleep_minutes', 'workout_minutes', 'workout_kcal']);
const ui = { metric: 'steps', gran: 'day', aggregates: { sleep_minutes: 'avg', total_sleep_minutes: 'avg' }, seq: 0, open: false, onDocClick: null, onDocKey: null };

function setMenuOpen(root, open, { focusSelected = false, focusTrigger = false } = {}) {
  ui.open = open;
  const box = root?.querySelector?.('.metric-select');
  const trigger = root?.querySelector?.('#metric');
  const menu = root?.querySelector?.('#metric-menu');
  if (box) box.dataset.open = String(open);
  if (trigger) trigger.setAttribute?.('aria-expanded', String(open));
  if (menu) menu.hidden = !open;
  if (open && focusSelected) {
    (menu?.querySelector?.('[aria-selected="true"]') || menu?.querySelector?.('[data-metric-opt]'))?.focus?.();
  } else if (!open && focusTrigger) {
    trigger?.focus?.();
  }
}

export default {
  id: 'trends',
  title: '趋势',
  subtitle: () => '任意指标，按日、周、月查看',
  range: true,

  init(root) {
    this.cleanup();
    if (state.nextTrendMetric) {
      ui.metric = state.nextTrendMetric;
      ui.gran = 'day';
      state.nextTrendMetric = null;
    }
    on(root, 'click', '[data-metric-toggle]', () => {
      setMenuOpen(root, !ui.open, { focusSelected: !ui.open });
    });
    on(root, 'click', '[data-metric-opt]', (e, b) => {
      const next = b.dataset.metricOpt;
      setMenuOpen(root, false, { focusTrigger: true });
      if (next && FLAT[next] && next !== ui.metric) {
        ui.metric = next;
        this.load(root, { focusSelector: '#metric' });
      }
    });
    root.addEventListener('keydown', (e) => {
      const trigger = e.target?.closest?.('[data-metric-toggle]');
      if (trigger && (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Enter' || e.key === ' ')) {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault();
          setMenuOpen(root, true, { focusSelected: true });
        }
        return;
      }
      const opt = e.target?.closest?.('[data-metric-opt]');
      if (!opt || !ui.open) return;
      if (e.key === 'Escape') {
        e.preventDefault();
        setMenuOpen(root, false, { focusTrigger: true });
        return;
      }
      if (e.key === 'Tab') {
        setMenuOpen(root, false, { focusTrigger: true });
        return;
      }
      const opts = [...(root.querySelectorAll?.('[data-metric-opt]') || [])];
      const idx = opts.indexOf(opt);
      if (idx === -1 || !opts.length) return;
      if (e.key === 'ArrowDown' || e.key === 'ArrowRight') {
        e.preventDefault();
        opts[(idx + 1) % opts.length]?.focus?.();
      } else if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') {
        e.preventDefault();
        opts[(idx - 1 + opts.length) % opts.length]?.focus?.();
      } else if (e.key === 'Home') {
        e.preventDefault();
        opts[0]?.focus?.();
      } else if (e.key === 'End') {
        e.preventDefault();
        opts.at(-1)?.focus?.();
      }
    });
    on(root, 'click', '[data-seg]', (e, b) => {
      if (!b.dataset.seg || b.dataset.seg === ui.gran) return;
      ui.gran = b.dataset.seg;
      this.load(root, { focusSelector: `[data-seg="${ui.gran}"]` });
    });
    on(root, 'click', '[data-aggregate]', (e, b) => {
      const { aggregate } = b.dataset;
      if (!['avg', 'sum'].includes(aggregate) || aggregate === (ui.aggregates[ui.metric] ?? 'sum')) return;
      ui.aggregates[ui.metric] = aggregate;
      this.load(root, { focusSelector: `[data-aggregate="${aggregate}"]` });
    });

    if (typeof document !== 'undefined' && document.addEventListener) {
      ui.onDocClick = (e) => {
        if (!ui.open) return;
        const box = root.querySelector?.('.metric-select');
        if (box && box.contains && !box.contains(e.target)) setMenuOpen(root, false);
      };
      ui.onDocKey = (e) => {
        if (ui.open && e.key === 'Escape') setMenuOpen(root, false, { focusTrigger: true });
      };
      document.addEventListener('click', ui.onDocClick);
      document.addEventListener('keydown', ui.onDocKey);
    }
  },

  cleanup() {
    ui.open = false;
    if (typeof document !== 'undefined' && document.removeEventListener) {
      if (ui.onDocClick) document.removeEventListener('click', ui.onDocClick);
      if (ui.onDocKey) document.removeEventListener('keydown', ui.onDocKey);
    }
    ui.onDocClick = ui.onDocKey = null;
  },

  async load(root, { focusSelector = null } = {}) {
    const seq = ++ui.seq;
    ui.open = false;
    const metric = ui.metric;
    const gran = ui.gran;
    const [, name, unit, color, kind, sym] = FLAT[metric];
    const aggregation = gran !== 'day' && TOTALS.has(metric) ? (ui.aggregates[metric] ?? 'sum') : null;
    const range = state.range;
    const res = await get('/api/metric-series', { metric, granularity: gran, aggregation, start_date: range.start, end_date: range.end });
    if (!root.isConnected || seq !== ui.seq) return;
    const data = res.ok && Array.isArray(res.data) ? res.data : [];
    const evidence = res.ok && res.raw?.evidence?.[metric];
    const coverage = evidence?.coverage;
    const label = aggregation === 'avg' ? `日均${name}` : name;
    const vals = data.map((d) => d.value);
    const byDay = evidence?.weighting === 'day' || evidence?.day_mean != null;
    const hideSummaryStats = ['field_missing', 'partial_sync'].includes(evidence?.source);
    const avg = hideSummaryStats ? null : (evidence?.day_mean ?? mean(vals));
    const maxVal = hideSummaryStats || !vals.length ? null : vals.reduce((a, b) => Math.max(a, b));
    const minVal = hideSummaryStats || !vals.length ? null : vals.reduce((a, b) => Math.min(a, b));
    const digits = metric === 'workout_kcal' ? 2 :
      ['weight_kg', 'bmi', 'body_fat_pct', 'resting_heart_rate', 'avg_heart_rate'].includes(metric) ? 1 : 0;
    const fmt = (v) => (v == null ? '—' : `${num(v, digits)}${unit ? ` ${unit}` : ''}`);
    const covDenom = coverage ? (coverage.denominator_days ?? coverage.days_in_range) : null;
    const covExtra = coverage ? [
      coverage.in_progress_days ? `含进行中 ${coverage.in_progress_days} 天` : '',
      coverage.grace_days ? `上传宽限 ${coverage.grace_days} 天` : '',
      coverage.future_days ? `未来 ${coverage.future_days} 天` : '',
    ].filter(Boolean).join(' · ') : '';

    destroyChartsIn(root);
    root.innerHTML = String(html`
      <section class="card trend-card" style="--c:${color}">
        <div class="trend-toolbar">
          <div class="field">
            <span class="label" id="metric-label">指标</span>
            <div class="metric-select" data-open="false">
              <button type="button" id="metric" class="metric-trigger" role="combobox"
                aria-labelledby="metric-label metric-current" aria-haspopup="listbox" aria-expanded="false" aria-controls="metric-menu"
                data-metric-toggle style="--c:${color}">
                <span class="metric-orb">${icon(sym)}</span>
                <span class="metric-trigger-text" id="metric-current"><b>${name}</b>${unit ? html`<small>${unit}</small>` : ''}</span>
                <span class="metric-caret">${icon('chevronDown')}</span>
              </button>
              <div id="metric-menu" class="metric-popover" role="listbox" aria-labelledby="metric-label" hidden>
                ${GROUPS.map(([g, items]) => html`<div class="metric-group" role="group" aria-label="${g}">
                  <div class="metric-group-title" aria-hidden="true">${g}</div>
                  <div class="metric-group-list" role="none">${items.map((m) => {
                    const active = m[0] === metric;
                    return html`<button type="button" class="metric-opt" role="option"
                      aria-selected="${String(active)}" data-metric-opt="${m[0]}" style="--c:${m[3]}">
                      <span class="metric-opt-ico">${icon(m[5])}</span>
                      <span class="metric-opt-body"><b>${m[1]}</b>${m[2] ? html`<small>${m[2]}</small>` : ''}</span>
                      ${active ? html`<span class="metric-opt-check">${icon('check')}</span>` : ''}
                    </button>`;
                  })}</div>
                </div>`)}
              </div>
            </div>
          </div>
          <div class="field"><span class="label">粒度</span>${seg(GRAN, gran, 'data-seg', '时间粒度')}</div>
          ${aggregation ? html`<div class="field"><span class="label">统计方式</span>
            ${seg([['sum', '合计'], ['avg', '有效日均']], aggregation, 'data-aggregate', '统计方式')}</div>` : ''}
        </div>
        ${coverage ? html`<div class="meta-strip" role="status"><i class="meta-dot" aria-hidden="true"></i><span>有效 ${coverage.observed_days} / ${covDenom} 天 · 缺 ${coverage.missing_days} 天${covExtra ? ` · ${covExtra}` : ''}${evidence.data_through ? ` · 最后记录 ${evidence.data_through}` : ''}</span></div>` : ''}
        ${metric === 'resting_heart_rate' && evidence?.source === 'none' ? html`<p class="muted trend-note">没有静息心率记录。如需查看全部样本，请选择「平均心率」。</p>` : ''}
        ${evidence?.includes_in_progress_day && evidence?.closed_day_mean != null ? html`<p class="muted trend-note">当前均值含进行中的今日数据；仅统计完整历史日均值：${fmt(evidence.closed_day_mean)}。</p>` : ''}
        ${evidence?.weighting && data.length ? html`<p class="muted trend-note">${['resting_heart_rate', 'stress'].includes(metric) ? '每日按样本平均，汇总与区间报告均按有效日等权。' : '每日按样本平均，汇总时各有效日等权。区间报告按样本等权。'}</p>` : ''}
        ${evidence?.note ? html`<p class="muted trend-note">${evidence.note}${evidence.field_coverage?.total_records ? `（${evidence.field_coverage.observed_records} / ${evidence.field_coverage.total_records} 次）。` : ''}</p>` : ''}
        ${aggregation === 'avg' ? html`<p class="muted trend-note">日均按有记录的天数计算，含 0，不补缺测。</p>` : ''}
        ${data.length ? html`
          <div class="grid g-4 trend-stats">
            ${[[byDay ? '有效日均' : gran === 'day' ? '平均' : '各周期平均', fmt(avg)], ['最高', fmt(maxVal)], ['最低', fmt(minVal)], ['数据点', String(data.length)]].map(([k, v]) => html`
              <div class="trend-kpi"><div class="eyebrow">${k}</div><div class="num">${v}</div></div>`)}
          </div>
          <div id="chart"></div>`
          : empty(res.ok ? '这段时间没有数据' : '读取失败', res.ok ? '换一个指标或日期范围试试，也可以先同步数据。' : res.error, res.ok ? 'trend' : 'alert')}
      </section>
      ${data.length ? html`<section class="card">
        <div class="card-head"><div><h2>明细</h2><p>${label}，最近 ${Math.min(60, data.length)} 条</p></div></div>
        <div class="table-wrap"><table class="table"><thead><tr><th>日期</th><th class="r">${label}</th></tr></thead>
          <tbody>${data.slice(-60).reverse().map((d) => html`<tr><td class="num">${d.date}${gran === 'day' ? html` <span class="weekday-tag">周${weekdayShort(d.date)}</span>` : ''}</td><td class="r num">${fmt(d.value)}${d.field_coverage?.missing_records ? html` <small>仅 ${d.field_coverage.observed_records}/${d.field_coverage.total_records} 次</small>` : ''}</td></tr>`)}</tbody></table></div>
      </section>` : ''}
    `);
    const el = root.querySelector('#chart');
    if (el) chart(el, data, { type: kind, color, height: 300, label, fmt, dailyRange: gran === 'day' ? range : null });
    if (focusSelector) root.querySelector?.(focusSelector)?.focus?.({ preventScroll: true });
  },
};
