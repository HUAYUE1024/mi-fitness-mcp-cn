import { html } from '../lib/dom.js';
import { addDays, mdLabel, num, shortDate } from '../lib/format.js';
import { copy, modal } from '../lib/ui.js';
import { state } from '../state.js';

const CHARTS = {
  steps: ['avg_daily_steps', '日均步数', '每日步数', '步', '#c7fb77'],
  workout_minutes: ['workout_minutes', '运动时长', '每日运动时长', '分钟', '#ff9946'],
  avg_heart_rate: ['avg_heart_rate', '平均心率', '每日平均心率', 'bpm', '#ff708b'],
  sleep_minutes: ['avg_sleep_minutes', '平均睡眠', '每日主睡眠', '小时', '#b2a2ff'],
};

const ROWS = [
  ['total_steps', '总步数', '步'], ['avg_daily_steps', '日均步数', '步'],
  ['total_distance_km', '总距离', 'km', 2], ['total_active_kcal', '活动消耗', 'kcal'],
  ['workout_count', '运动次数', '次'], ['workout_minutes', '运动时长', '分钟'],
  ['workout_kcal', '运动消耗', 'kcal', 2],
  ['avg_heart_rate', '平均心率（按样本）', 'bpm', 1], ['avg_resting_heart_rate', '平均静息心率（按样本）', 'bpm', 1],
  ['avg_spo2', '平均血氧', '%', 1], ['avg_stress', '平均压力', '分', 1],
  ['avg_sleep_minutes', '平均睡眠', '分钟'],
];

// Keep the selected metric when the shell remounts the view for a new date range.
let selected = 'steps';

const span = ({ start_date: start, end_date: end }) =>
  start === end ? start : `${start} — ${start.slice(0, 4) === end.slice(0, 4) ? end.slice(5) : end}`;
const percent = (v) => v == null ? '—' : `${v > 0 ? '+' : ''}${num(v, 1)}%`;
const observed = (a) => a.filter(Number.isFinite);
const position = (i, n) => n === 1 ? 0.5 : i / (n - 1);

function value(metric, v) {
  if (v == null) return '—';
  if (metric === 'sleep_minutes') return `${Math.floor(v / 60)}:${String(v % 60).padStart(2, '0')}`;
  return num(v, metric === 'avg_heart_rate' ? 1 : 0);
}

// Only the server knows whether a zero is backed by complete sync evidence.
function metricValue(metrics, key) {
  return metrics[key] ?? null;
}

function summary(r) {
  const c = r.coverage;
  return html`<section class="card report-table" aria-label="指标对照">
    <div class="card-head"><div><h2>指标对照</h2><p>上期 ${span(r.previous_period)}</p></div></div>
    <table>
      <thead><tr><th scope="col">指标</th><th scope="col">本期</th><th scope="col">上期</th><th scope="col">变化</th></tr></thead>
      <tbody>${ROWS.map(([key, label, unit, digits]) => {
        const now = metricValue(r.metrics, key), prev = metricValue(r.previous_metrics, key);
        return html`<tr><th scope="row">${label} <small>${unit}</small></th><td>${num(now, digits)}</td>
          <td>${num(prev, digits)}</td><td>${percent(now == null || prev == null ? null : r.change_pct[key])}</td></tr>`;
      })}</tbody>
    </table>
    ${c ? html`<div class="report-notes">
      <p>本期 / 上期：活动 ${c.current.activity_days} / ${c.previous.activity_days} 天，步数 ${c.current.steps_days} / ${c.previous.steps_days} 天，
      主睡眠 ${c.current.sleep_days} / ${c.previous.sleep_days} 天，心率 ${num(c.current.heart_rate_samples)} / ${num(c.previous.heart_rate_samples)} 条，
      血氧 ${num(c.current.spo2_samples)} / ${num(c.previous.spo2_samples)} 条，压力 ${num(c.current.stress_samples)} / ${num(c.previous.stress_samples)} 条。</p>
      ${[['本期', c.current, r.metrics], ['上期', c.previous, r.previous_metrics]].map(([period, stats, metrics]) =>
        stats.workout_kcal_records < metrics.workout_count
          ? html`<p>${period}运动消耗：${stats.workout_kcal_records ? '仅统计有热量记录的运动' : '运动未记录热量'}（${stats.workout_kcal_records} / ${metrics.workout_count} 次）。</p>` : '')}
      <p>缺测不补零。${!c.activity_comparable || !c.steps_comparable ? '步数或活动覆盖不足时，隐藏对应变化率。' : ''}平均心率按样本计算，睡眠按醒来日主睡眠均值计算，不含小睡。只有两个周期数据都完整才显示变化率。</p>
    </div>` : ''}
  </section>`;
}

// End each segment at a missing day. A round, zero-length stroke marks an isolated record.
function line(values, top, previous) {
  const paths = [];
  let path = '', start;
  for (let i = 0; i < values.length; i++) {
    if (!Number.isFinite(values[i])) continue;
    const x = +(position(i, values.length) * 1000).toFixed(2);
    if (!path) start = x;
    path += `${path ? 'L' : 'M'}${x} ${(200 - values[i] * 200 / top).toFixed(2)}`;
    if (Number.isFinite(values[i + 1])) continue;
    const dot = start === x;
    paths.push(html`${previous || dot ? '' : html`<path fill="url(#report-fill)" d="${path}V200H${start}Z"/>`}
      <path class="${previous ? 'prior-line' : 'current-line'}" fill="none" stroke-linecap="round"
        stroke-width="${dot ? 6 : previous ? 1.8 : 2.8}" vector-effect="non-scaling-stroke" d="${path}${dot ? 'h0' : ''}"/>`);
    path = '';
  }
  return paths;
}

function plot(r, metric, compare) {
  const { current, previous } = r.daily[metric];
  const [key, , label, unit] = CHARTS[metric];
  const days = current.length;
  const a = observed(current), b = observed(previous);
  const max = Math.max(1, ...a, ...(compare ? b : []));
  const step = metric === 'sleep_minutes' ? 60 : 10 ** Math.max(0, Math.floor(Math.log10(max / 4)));
  const top = Math.ceil(max / (4 * step)) * 4 * step;
  const ticks = Math.min(days, 7);
  const peak = Math.max(...a);
  const prior = metricValue(r.previous_metrics, key);
  const change = metricValue(r.metrics, key) != null && prior != null ? r.change_pct[key] : null;
  return html`<div class="plot-head">
    <div><h3>${label}</h3>${change != null ? html`<b>${percent(change)}</b>` : ''}
      ${metric === 'steps' && r.coverage?.steps_comparable === false ? html`<span>覆盖不足，未计算变化率</span>` : ''}
      <span>上期${metric === 'steps' ? '日均' : ''} ${value(metric, prior)} ${prior == null ? '' : unit}</span></div>
    <div class="report-key"><span>本期</span><button type="button" data-prior aria-pressed="${compare}" aria-label="显示上期曲线">上期</button></div>
  </div>
  ${a.length || (compare && b.length) ? html`<div class="plot-wrap">
    <div class="plot-area">
      ${[0, 1, 2, 3, 4].map((i) => html`<div class="plot-grid" style="top:${i * 25}%"><span>${value(metric === 'sleep_minutes' ? metric : 'steps', top * (4 - i) / 4)}</span></div>`)}
      <svg viewBox="0 0 1000 200" preserveAspectRatio="none" aria-hidden="true">
        <defs><linearGradient id="report-fill" x2="0" y2="1">
          <stop stop-color="currentColor" stop-opacity=".35"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/>
        </linearGradient></defs>
        ${compare ? line(previous, top, true) : ''}${line(current, top, false)}
      </svg>
      <i class="plot-cursor" hidden></i>
      <input class="plot-range" type="range" aria-label="${label}，逐日查看" min="0" max="${days - 1}" value="0">
      ${Array.from({ length: ticks }, (_, i) => {
        const index = Math.round(position(i, ticks) * (days - 1));
        return html`<span class="plot-date" style="left:${100 * position(index, days)}%">${shortDate(addDays(r.period.start_date, index))}</span>`;
      })}
    </div>
  </div>` : html`<p class="plot-empty">所选区间暂无${label}记录</p>`}
  <div class="plot-foot">
    <div class="plot-peak">${a.length ? html`峰值 <b>${value(metric, peak)}</b> ${unit}　${mdLabel(addDays(r.period.start_date, current.indexOf(peak)))}` : '本期无记录'}</div>
    <output hidden></output>
    <div>有效 ${a.length} / ${days} 天　·　上期 ${b.length} / ${days} 天
      ${metric === 'sleep_minutes' ? html`<a href="#sleep">逐夜详情</a>` : html`<a href="#trends">查看趋势</a>`}
    </div>
  </div>`;
}

export function reportBoard(r) {
  return html`<article id="period-report" class="num">
    <section class="report-board" aria-label="区间报告">
      <div class="report-head"><div><h2>区间报告</h2><span>${span(r.period).replaceAll('-', '.')}</span></div>
        <div class="report-actions">
          ${r.daily ? html`<button type="button" data-agent>给 Agent</button>` : ''}
          <button type="button" data-print>打印报告</button>
        </div></div>
      <div class="report-metrics" role="group" aria-label="选择图表指标">
        ${Object.entries(CHARTS).map(([metric, [key, title, , unit, color]]) => {
          const v = metricValue(r.metrics, key);
          return html`<button type="button" data-report="${metric}" style="--ink:${color}"
            aria-pressed="${metric === selected && !!r.daily}" ${r.daily ? '' : 'disabled'}>
            <span>${title}</span><b>${value(metric, v)}</b> ${v == null ? '' : unit}
          </button>`;
        })}
      </div>
      <div class="report-plot" style="--ink:${CHARTS[selected][4]}">
        ${r.daily ? plot(r, selected, true) : '每日对比图支持最多 366 天，请缩短所选区间。'}
      </div>
    </section>
    ${summary(r)}
  </article>`;
}

function previewBrief(r, metric) {
  const [key, title] = CHARTS[metric];
  const ev = r.evidence[key] ?? r.evidence.workout_count;
  const { observed_days, missing_days, in_progress_days, future_days, complete_days, denominator_days } = ev.coverage;
  const summary = JSON.stringify({
    schema: 'mi-fitness.brief.v1', source: state.status?.mode === 'demo' ? 'demo' : state.status?.mode ? 'local' : 'unknown',
    period: r.period,
    metrics: { [key]: {
      value: metricValue(r.metrics, key), unit: metric === 'workout_minutes' ? 'min' : ev.unit,
      observed_days, missing_days, data_through: ev.data_through,
      in_progress_days, future_days, complete_days, denominator_days,
      source: ev.source, aggregation: ev.aggregation, weighting: ev.weighting,
      quality: ev.quality ?? (future_days === r.period.days ? 'future' : in_progress_days && !missing_days
        ? 'in_progress' : !observed_days ? 'empty' : missing_days || future_days ? 'partial' : 'complete'),
    } },
  }, null, 2);
  const dialog = modal(html`<h2 class="card-title">给 Agent · ${title}</h2>
    <p class="muted">仅包含本期这一个指标和覆盖信息。请先检查内容，复制后由你决定是否分享。</p>
    <textarea class="report-preview" readonly aria-label="摘要预览">${summary}</textarea>
    <div class="actions"><button class="btn" data-close>关闭</button>
      <button class="btn btn-primary" data-copy-brief>复制摘要</button></div>`);
  dialog.el.querySelector('[data-copy-brief]').addEventListener('click', () => copy(summary, '已复制本期摘要'));
}

export function mountReport(root, r) {
  const board = root.querySelector?.('#period-report');
  if (!board) return;
  const panel = board.querySelector('.report-plot');
  let metric = selected, compare = true;

  function bindCursor() {
    const input = panel.querySelector('input');
    if (!input) return;
    const cursor = panel.querySelector('.plot-cursor'), output = panel.querySelector('output');
    const peak = panel.querySelector('.plot-peak');
    const { current, previous } = r.daily[metric];
    const read = (i) => {
      const at = (period, v) => `${shortDate(addDays(period.start_date, i))} ${v == null ? '缺测' : value(metric, v) + ' ' + CHARTS[metric][3]}`;
      return `本期 ${at(r.period, current[i])}` + (compare ? `　上期 ${at(r.previous_period, previous[i])}` : '');
    };
    input.setAttribute('aria-valuetext', read(0));
    function show() {
      const i = input.valueAsNumber;
      cursor.style.left = `${position(i, current.length) * 100}%`;
      output.textContent = read(i);
      input.setAttribute('aria-valuetext', output.textContent);
      cursor.hidden = output.hidden = false;
      peak.hidden = true;
    }
    function hide() {
      cursor.hidden = output.hidden = true;
      peak.hidden = false;
    }
    input.addEventListener('input', show);
    input.addEventListener('focus', show);
    input.addEventListener('blur', hide);
    input.addEventListener('pointermove', (event) => {
      if (event.pointerType !== 'mouse' || event.buttons) return;
      input.value = Math.round(event.offsetX / input.clientWidth * (current.length - 1));
      show();
    });
    input.addEventListener('pointerleave', (event) => {
      if (event.pointerType === 'mouse' && !input.matches(':focus-visible')) hide();
    });
  }

  bindCursor();
  board.addEventListener('click', (event) => {
    if (event.target.closest('a[href="#trends"]') && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      state.nextTrendMetric = metric;
    }
    const btn = event.target.closest('button');
    if (!btn) return;
    if (btn.hasAttribute('data-print')) return window.print();
    if (btn.hasAttribute('data-agent')) return previewBrief(r, metric);
    if (btn.hasAttribute('data-prior')) compare = !compare;
    else {
      metric = selected = btn.dataset.report;
      for (const card of board.querySelectorAll('[data-report]')) card.setAttribute('aria-pressed', card === btn);
    }
    panel.style.setProperty('--ink', CHARTS[metric][4]);
    panel.innerHTML = String(plot(r, metric, compare));
    bindCursor();
    if (btn.hasAttribute('data-prior')) panel.querySelector('[data-prior]').focus({ preventScroll: true });
  });
}
