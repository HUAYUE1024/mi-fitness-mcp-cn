import { html, raw } from '../lib/dom.js';
import { get } from '../lib/api.js';
import { addDays, mdLabel, num, shortDate, suppressionHint, todayStr } from '../lib/format.js';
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
  ['avg_heart_rate', '平均心率（按样本）', 'bpm', 1], ['avg_resting_heart_rate', '平均静息心率（按有效日）', 'bpm', 1],
  ['avg_spo2', '平均血氧', '%', 1], ['avg_stress', '平均压力（按有效日）', '分', 1],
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
  if (metric === 'sleep_minutes') {
    const mins = Math.round(v);
    return `${Math.floor(mins / 60)}:${String(mins % 60).padStart(2, '0')}`;
  }
  return num(v, metric === 'avg_heart_rate' ? 1 : 0);
}

// Only the server knows whether a zero is backed by complete sync evidence.
function metricValue(metrics, key) {
  return metrics[key] ?? null;
}

function summary(r) {
  const c = r.coverage;
  return html`<section class="card report-table" aria-label="指标对照">
    <div class="card-head"><div><h2>指标对照</h2><p>上期 ${span(r.previous_period)}</p>
      ${r.comparison ? html`<p>可比区间（累计量仅已结束日）：${span(r.comparison.period)} vs ${span(r.comparison.previous_period)}</p>` : ''}
      ${Object.entries(r.comparison?.metric_periods || {}).map(([name, w]) =>
        html`<p>${name === 'workouts' ? '运动（不含上传宽限期）' : name === 'sleep' ? '主睡眠' : '体重'}：${span(w.period)} vs ${span(w.previous_period)}</p>`)}
    </div></div>
    <div class="table-wrap"><table>
      <thead><tr><th scope="col">指标</th><th scope="col">本期</th><th scope="col">上期</th><th scope="col">${r.comparison ? '可比区间变化' : '变化'}</th></tr></thead>
      <tbody>${ROWS.map(([key, label, unit, digits]) => {
        const now = metricValue(r.metrics, key), prev = metricValue(r.previous_metrics, key);
        const change = now == null || prev == null ? null : r.change_pct[key];
        const suppressed = change == null ? suppressionHint(r.change_pct_suppressed?.[key]) : '';
        return html`<tr><th scope="row">${label} <small>${unit}</small></th><td>${num(now, digits)}</td>
          <td>${num(prev, digits)}</td><td title="${suppressed}">${percent(change)}
            ${r.comparison && change != null ? html`<br><small>${num(r.comparison.metrics[key], digits)} vs ${num(r.comparison.previous_metrics[key], digits)}</small>` : suppressed ? html`<br><small class="faint">${suppressed}</small>` : ''}
          </td></tr>`;
      })}</tbody>
    </table></div>
    ${c ? html`<div class="report-notes">
      <p>本期 / 上期：活动 ${c.current.activity_days} / ${c.previous.activity_days} 天，步数 ${c.current.steps_days} / ${c.previous.steps_days} 天，
      主睡眠 ${c.current.sleep_days} / ${c.previous.sleep_days} 天，心率 ${num(c.current.heart_rate_samples)} / ${num(c.previous.heart_rate_samples)} 条，
      血氧 ${num(c.current.spo2_samples)} / ${num(c.previous.spo2_samples)} 条，压力 ${num(c.current.stress_samples)} / ${num(c.previous.stress_samples)} 条。</p>
      ${[['本期', c.current, r.metrics], ['上期', c.previous, r.previous_metrics]].map(([period, stats, metrics]) =>
        stats.workout_kcal_records < metrics.workout_count
          ? html`<p>${period}运动消耗：${stats.workout_kcal_records ? '仅统计有热量记录的运动' : '运动未记录热量'}（${stats.workout_kcal_records} / ${metrics.workout_count} 次）。</p>` : '')}
      ${r.evidence?.workout_count?.note ? html`<p>运动：${r.evidence.workout_count.note}</p>` : ''}
      <p>缺测不补零。${!c.activity_comparable || !c.steps_comparable ? '步数或活动覆盖不足时，隐藏对应变化率。' : ''}普通心率按样本、静息心率和压力按有效日等权。主睡眠按醒来日，不含小睡；${r.sleep?.avg_total_sleep_minutes != null ? `全天总睡眠均值 ${num(r.sleep.avg_total_sleep_minutes)} 分钟（有效 ${r.sleep.total_sleep_days} 天）。` : ''}已结束的睡眠和体重读数可计入今天。</p>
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
      ${r.comparison && change != null ? html`<span>可比 ${r.comparison.metric_periods?.[metric === 'workout_minutes' ? 'workouts' : metric === 'sleep_minutes' ? 'sleep' : '']?.period.days || r.comparison.period.days} 天：${value(metric, r.comparison.metrics[key])} vs ${value(metric, r.comparison.previous_metrics[key])} ${unit}</span>` : ''}
      ${change == null && suppressionHint(r.change_pct_suppressed?.[key]) ? html`<span>${suppressionHint(r.change_pct_suppressed[key])}</span>` : ''}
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
          <button type="button" data-agent>给 Agent</button>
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

const briefGroup = key => key.startsWith('workout_') ? 'workouts'
  : key.includes('heart_rate') ? 'heart_rate' : key === 'avg_daily_steps' ? 'steps' : 'sleep';

export function agentBrief(r, keys, compare) {
  const extract = (values, evidence) => Object.fromEntries(keys.map(key => {
    const { coverage, data_through, unit, source, quality, aggregation, weighting, stale,
      staleness_days, includes_in_progress_day, field_coverage, note, overlap_uncertain_days } = evidence[key];
    return [key, { value: metricValue(values, key), unit, quality, source, aggregation, weighting,
      data_through, stale, staleness_days, includes_in_progress_day, field_coverage, note, overlap_uncertain_days, ...coverage }];
  }));
  const brief = {
    schema: 'mi-fitness.brief.v1', generated_at: new Date().toISOString(),
    source: state.status?.mode === 'demo' ? 'demo' : state.status?.mode ? 'local' : 'unknown',
    timezone: state.status?.timezone, period: r.period, metrics: extract(r.metrics, r.evidence),
  };
  if (compare) {
    brief.previous_period = r.previous_period;
    brief.previous_metrics = extract(r.previous_metrics, r.previous_evidence);
    if (r.comparison) {
      const { basis, period, previous_period } = r.comparison;
      brief.comparison = { basis, period, previous_period };
      const windows = Object.entries(r.comparison.metric_periods || {}).filter(([name]) =>
        keys.some(k => name === briefGroup(k)));
      if (windows.length) brief.comparison.metric_periods = Object.fromEntries(windows);
    }
    for (const key of keys) {
      if (r.comparison) {
        brief.metrics[key].comparison_value = r.comparison.metrics[key];
        brief.metrics[key].comparison_previous_value = r.comparison.previous_metrics[key];
      }
      brief.metrics[key].change_pct = r.change_pct[key];
      brief.metrics[key].change_pct_suppressed = r.change_pct_suppressed?.[key];
    }
  }
  return brief;
}

function briefReading(m, unit) {
  const fields = [m.value == null ? '未知' : `${m.value} ${unit}`];
  const days = m.denominator_days ?? m.days_in_range;
  if (days > 0) fields.push(`覆盖 ${m.complete_days ?? days - m.missing_days}/${days} 天`);
  if (m.missing_days) fields.push(`缺 ${m.missing_days} 天`);
  if (m.in_progress_days) fields.push(m.includes_in_progress_day ? '含今日，进行中' : '今日未结束');
  if (m.future_days) fields.push(`未来 ${m.future_days} 天不计`);
  if (m.grace_days) fields.push(`补传期 ${m.grace_days} 天`);
  if (m.data_through) fields.push(`截至 ${m.data_through}`);
  if (m.stale && m.source !== 'field_missing' && m.quality !== 'future') {
    fields.push(m.data_through ? '数据非最新' : '区间无记录，可核对同步范围');
  }
  if (m.overlap_uncertain_days) fields.push(`重叠或分期不确定 ${m.overlap_uncertain_days} 天`);
  if (m.field_coverage?.missing_records) {
    fields.push(`有值 ${m.field_coverage.observed_records}/${m.field_coverage.total_records} 次`);
  }
  if (m.note) fields.push(m.note);
  return fields.join('，');
}

export function briefText(brief) {
  const { period, previous_period, comparison } = brief;
  const source = brief.source === 'demo' ? '演示数据 · ' : '';
  const lines = [`${source}${span(period)}${brief.timezone ? ' · ' + brief.timezone : ''}`];
  if (previous_period) lines.push('上期 ' + span(previous_period));
  for (const [key, m] of Object.entries(brief.metrics)) {
    const [, title, unit] = ROWS.find(([name]) => name === key);
    const label = key === 'avg_sleep_minutes' ? '平均主睡眠（醒来日）' : title;
    lines.push(`${label}：${briefReading(m, unit)}`);
    if (!previous_period) continue;
    lines.push('上期：' + briefReading(brief.previous_metrics[key], unit));
    if (m.change_pct == null) {
      lines.push(suppressionHint(m.change_pct_suppressed) || '暂无可比变化率');
    } else if (comparison) {
      const dates = comparison.metric_periods?.[briefGroup(key)] || comparison;
      lines.push(`可比区间：${span(dates.period)} = ${m.comparison_value} vs ${span(dates.previous_period)} = ${m.comparison_previous_value}，变化 ${percent(m.change_pct)}`);
    } else {
      lines.push('变化 ' + percent(m.change_pct));
    }
  }
  return lines.join('\n');
}

export function briefPreview(format, brief) {
  if (format === 'prompt') {
    return '你是我的运动记录助手。只根据我主动提供的摘要回答，不假定能访问设备或云端。'
      + '用我的语言先给一句结论，再列统计区间、时区、单位、有效天数和各项数据截至日。'
      + '区分真实零值、缺测和今天尚未结束。没有记录不代表没有运动，旧记录不当作今天的数据。'
      + '只引用摘要提供的可比区间和变化率；证据不足就说明缺什么，不自行估算。'
      + '按需给一个可执行的下一步，不作诊断，不索要账号、密码或密钥。';
  }
  return format === 'json' ? JSON.stringify(brief, null, 2) : briefText(brief);
}

// Cache within one dialog and one selected scope; never request unchecked groups.
export function weeklyBriefLoader(end, signal) {
  const reports = new Map();
  return async keys => {
    const metrics = [...new Set(keys.map(briefGroup))].sort().join(',');
    if (!reports.has(metrics)) {
      // Don't let the global GET cache pin an incomplete 200 response across retries.
      reports.set(metrics, get('/api/report', {
        start_date: addDays(end, -6), end_date: end, metrics, include_previous_evidence: true,
      }, { signal, cache: false }));
    }
    const res = await reports.get(metrics);
    const r = res.data;
    if (res.ok && r?.period && r.previous_period && keys.every(k =>
      r.evidence?.[k] && r.previous_evidence?.[k] && r.metrics?.[k] !== undefined &&
      r.previous_metrics?.[k] !== undefined)) return res;
    reports.delete(metrics);
    return res.ok ? { ok: false, error: '周摘要或上期证据不完整，请检查服务版本后重试。' } : res;
  };
}

function previewBrief(r, metric) {
  const choices = [...Object.values(CHARTS), ['avg_resting_heart_rate', '静息心率'], ['workout_kcal', '运动消耗']];
  const isHistorical = r.period.end_date !== todayStr();
  const weekLabel = isHistorical ? '末尾 7 天 vs 前 7 天' : '近 7 天 vs 前 7 天';
  const { el, close } = modal(html`
    <div class="brief-body">
      <div class="brief-head"><h2 class="card-title">给 Agent</h2>
        <select class="select" data-format aria-label="摘要格式">
          <option value="text">对话摘要</option><option value="json">JSON</option><option value="prompt">系统提示词</option>
        </select>
      </div>
      <p class="muted" data-brief-hint>只复制所选汇总，不含账号或明细。</p>
      <fieldset class="brief-fieldset"><legend>分享指标</legend>${choices.map(([key, title]) => html`
        <label class="check"><input data-brief type="checkbox" value="${key}" ${key === CHARTS[metric][0] ? raw('checked') : ''}> ${title}</label>`)}
      </fieldset>
      <select class="select" aria-label="比较范围" data-compare>
        <option value="current">仅本期</option>${r.previous_evidence ? html`<option value="prior">本期 vs 等长上期</option>` : ''}
        <option value="week">${weekLabel}</option>
      </select>
      <textarea class="report-preview" readonly aria-label="摘要预览"></textarea>
    </div>
    <div class="actions"><button class="btn" data-close>关闭</button>
      <button type="button" class="btn" data-retry-brief hidden>重试</button>
      <button class="btn btn-primary" data-copy-brief>复制摘要</button></div>`, {
    onClose: () => {
      document.removeEventListener('auth-changed', close);
      weekAbort?.abort();
    },
  });
  document.addEventListener('auth-changed', close);
  el.classList.add('brief-modal');
  const preview = el.querySelector('textarea'), button = el.querySelector('[data-copy-brief]');
  const retryBtn = el.querySelector('[data-retry-brief]');
  const format = el.querySelector('[data-format]');
  const hint = el.querySelector('[data-brief-hint]'), summaryHint = hint.textContent;
  const fields = el.querySelector('fieldset'), comparison = el.querySelector('[data-compare]');
  const weekAbort = typeof AbortController !== 'undefined' ? new AbortController() : null;
  const loadWeekReport = weeklyBriefLoader(r.period.end_date, weekAbort?.signal);
  let seq = 0;
  function render(brief) {
    preview.value = briefPreview(format.value, brief);
    preview.scrollTop = 0;
    button.disabled = false;
  }
  async function refresh() {
    const request = ++seq;
    if (retryBtn) retryBtn.hidden = true;
    const prompt = format.value === 'prompt';
    fields.hidden = comparison.hidden = prompt;
    hint.textContent = prompt ? '不含个人数据。粘贴到 Agent 的自定义指令，再单独分享选好的摘要。' : summaryHint;
    button.textContent = prompt ? '复制提示词' : '复制摘要';
    preview.setAttribute('aria-label', prompt ? '系统提示词预览' : '摘要预览');
    if (prompt) return render();
    const keys = Array.from(el.querySelectorAll('[data-brief]:checked'), box => box.value);
    const compare = comparison.value;
    button.disabled = true;
    preview.value = keys.length ? '正在准备…' : '请至少选择一个指标。';
    if (!keys.length) return;
    let report = r;
    if (compare === 'week' && (r.period.days !== 7 || !r.previous_evidence)) {
      const res = await loadWeekReport(keys);
      if (request !== seq || !el.isConnected) return;
      if (!res.ok) {
        preview.value = `读取失败：${res.error || '请检查网络连接后重试。'}`;
        if (retryBtn) retryBtn.hidden = false;
        return;
      }
      report = res.data;
    }
    render(agentBrief(report, keys, compare !== 'current'));
  }
  el.addEventListener('change', refresh);
  retryBtn?.addEventListener('click', refresh);
  button.addEventListener('click', async () => {
    if (!await copy(preview.value, format.value === 'prompt' ? '已复制系统提示词' : '已复制所选摘要')) {
      preview.focus();
      preview.select();
    }
  });
  refresh();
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
    let lastIdx = -1;
    function show() {
      const i = input.valueAsNumber;
      if (i === lastIdx && !cursor.hidden) return;
      lastIdx = i;
      cursor.style.left = `${position(i, current.length) * 100}%`;
      output.textContent = read(i);
      input.setAttribute('aria-valuetext', output.textContent);
      cursor.hidden = output.hidden = false;
      peak.hidden = true;
    }
    function hide() {
      lastIdx = -1;
      cursor.hidden = output.hidden = true;
      peak.hidden = false;
    }
    const scrubToClientX = (clientX) => {
      const rect = input.getBoundingClientRect?.();
      if (!rect || !rect.width) return;
      const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
      input.value = String(Math.round(ratio * (current.length - 1)));
      show();
    };
    input.addEventListener('input', show);
    input.addEventListener('focus', show);
    input.addEventListener('blur', hide);
    input.addEventListener('pointerdown', (event) => {
      if (event.pointerType === 'touch') scrubToClientX(event.clientX);
    });
    input.addEventListener('pointermove', (event) => {
      if (event.pointerType === 'touch') {
        scrubToClientX(event.clientX);
        return;
      }
      if (event.pointerType !== 'mouse' || event.buttons || !input.clientWidth) return;
      const ratio = Math.min(1, Math.max(0, event.offsetX / input.clientWidth));
      input.value = String(Math.round(ratio * (current.length - 1)));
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
      const nextMetric = btn.dataset.report;
      if (!nextMetric || !CHARTS[nextMetric]) return;
      metric = selected = nextMetric;
      for (const card of board.querySelectorAll('[data-report]')) card.setAttribute('aria-pressed', card === btn);
    }
    panel.style.setProperty('--ink', CHARTS[metric][4]);
    panel.innerHTML = String(plot(r, metric, compare));
    bindCursor();
    if (btn.hasAttribute('data-prior')) panel.querySelector('[data-prior]').focus({ preventScroll: true });
  });
}
