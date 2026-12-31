import { html, raw } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { chart, ring, spark, stack } from '../lib/charts.js';
import { get, getCacheEpoch, seedCache } from '../lib/api.js';
import { num, duration, mdLabel, mean, hm } from '../lib/format.js';
import { empty, on, seg } from '../lib/ui.js';
import { COLORS, NAMES } from '../lib/sleep-meta.js';
import { state } from '../state.js';

const GOAL = 8000;
let svgSeq = 0;
const METRICS = {
  steps: ['步数', 'steps', 'var(--c-steps)', '步'],
  resting_heart_rate: ['静息心率', 'heart', 'var(--c-heart)', 'bpm'],
  sleep_minutes: ['全天睡眠', 'moon', 'var(--c-sleep)', '小时'],
  spo2: ['血氧', 'drop', 'var(--c-oxygen)', '%'],
  stress: ['压力', 'mind', 'var(--c-stress)', ''],
};

function heroLine(steps) {
  if (steps == null) return '这一天还没有步数记录';
  if (steps === 0) return '这一天记录为 0 步';
  if (steps >= GOAL) return `已完成 ${num(GOAL)} 步目标`;
  return `距离 ${num(GOAL)} 步目标还差 ${num(GOAL - steps)} 步`;
}

function metricTile(key, value, detail, points) {
  const [name, symbol, color, unit] = METRICS[key];
  const sleep = key === 'sleep_minutes';
  return html`<a href="${sleep ? '#sleep' : '#trends'}" class="card metric" style="--c:${color}" data-trend="${sleep ? '' : key}">
    <div class="metric-head"><span>${icon(symbol)}${name}</span>${icon('next')}</div>
    <div class="metric-number" title="${sleep ? '趋势为按设备本地醒来日汇总的全天净睡眠（含主睡眠、小睡及分类未知）' : '曲线为最近一段有记录的日趋势'}"><div><b>${value}</b>${value !== '—' && unit ? ` ${unit}` : ''}</div>
      ${raw(spark(points, color))}
    </div>
    <small>${detail}</small>
  </a>`;
}

function sleepBreakdown(night, summary) {
  const hasAny = Boolean(summary?.has_sleep || night);
  const stageSource = summary?.stage_minutes && Object.keys(summary.stage_minutes).length
    ? summary.stage_minutes
    : null;
  const parts = ['deep', 'light', 'rem', 'awake'].map((stage) => ({
    label: NAMES[stage], color: COLORS[stage],
    value: stageSource ? (stageSource[stage] ?? 0) : (night?.stages?.find((s) => s.stage === stage)?.minutes ?? 0),
  }));
  const metaParts = [];
  if (summary?.has_sleep) {
    if (summary.main_sleep_minutes != null) metaParts.push(`主睡眠 ${duration(summary.main_sleep_minutes)}`);
    else metaParts.push('无主睡眠');
    if (summary.nap_sleep_minutes) metaParts.push(`小睡 ${duration(summary.nap_sleep_minutes)}`);
    if (summary.unknown_sleep_minutes) metaParts.push(`分类未知 ${duration(summary.unknown_sleep_minutes)}`);
    if (summary.overlap_uncertain) metaParts.push('存在重叠保守去重');
  }
  const hasStages = parts.some((s) => s.value);
  return html`<section class="card sleep-breakdown">
    <div class="card-head"><h2>睡眠结构</h2><a href="#sleep">睡眠详情 ${icon('next')}</a></div>
    ${hasStages ? html`
      ${raw(stack(parts))}
      <ul class="legend">${parts.map((s) => html`<li><i style="background:${s.color}"></i>${s.label} <b>${duration(s.value)}</b></li>`)}</ul>
    ` : empty(hasAny ? '当日记录没有可用分期' : '这一天没有睡眠记录', hasAny ? '仅展示已测得的净睡时长，不将缺失分期补为 0。' : '', 'moon')}
    ${metaParts.length ? html`<p class="muted">${metaParts.join(' · ')}</p>` : ''}
    ${night?.sleep_score != null ? html`<p class="muted">主睡眠评分 ${num(night.sleep_score)}</p>` : ''}
  </section>`;
}

function baseline(personal, o) {
  const b = personal?.baseline?.steps;
  const days = personal?.evidence?.steps?.coverage?.observed_days;
  return html`<section class="card baseline">
    <div class="card-head"><h2>个人基线</h2><a href="#insights">更多洞察 ${icon('next')}</a></div>
    ${b?.delta != null ? html`<p class="base-delta"><strong>${b.delta > 0 ? '+' : ''}${num(b.delta)}</strong> 步</p>
      <p>对比此前 30 天的日均 ${num(b.mean)} 步，有效 ${days} 天</p>`
      : b?.delta_suppressed === 'day_not_closed'
        ? html`<p>${b.mean != null ? `当天尚未结束，暂不比较。此前 30 天日均 ${num(b.mean)} 步，有效 ${days} 天。` : `当天尚未结束，暂不比较；此前 30 天有 ${days} 天记录，至少需要 7 天基线。`}</p>`
        : html`<p>${b?.value == null ? '当天没有步数记录' : `此前 30 天有 ${days} 天记录，至少需要 7 天才能比较`}</p>`}
    <small>近 7 天日均 ${num(o.last_7_days.avg_steps)} 步 · 有效 ${num(o.last_7_days.days_with_data)} 天，缺 ${num(o.last_7_days.missing_days)} 天</small>
    ${o.latest_weight?.weight_kg != null ? html`<small>最近体重 ${num(o.latest_weight.weight_kg, 1)} kg · ${o.latest_weight.timestamp.slice(0, 10)}</small>` : ''}
  </section>`;
}

function primeTrendCache(start, end, series, evidence, totalSleepSeries, totalSleepEvidence, expectedEpoch) {
  if (!series || !evidence) return;
  for (const key of Object.keys(METRICS)) {
    const pts = series[key];
    const ev = evidence[key];
    if (!Array.isArray(pts) || !ev) continue;
    const raw = { status: 'ok', count: pts.length, data: pts, evidence: { [key]: ev } };
    seedCache('/api/metric-series', { metric: key, granularity: 'day', aggregation: null, start_date: start, end_date: end }, {
      ok: true, status: 200, error: null, method: 'GET', path: '/api/metric-series', ms: 0, raw, data: pts,
    }, expectedEpoch);
  }
  const totalEv = totalSleepEvidence || evidence.total_sleep_minutes;
  if (Array.isArray(totalSleepSeries) && totalEv) {
    const raw = { status: 'ok', count: totalSleepSeries.length, data: totalSleepSeries, evidence: { total_sleep_minutes: totalEv } };
    seedCache('/api/metric-series', { metric: 'total_sleep_minutes', granularity: 'day', aggregation: null, start_date: start, end_date: end }, {
      ok: true, status: 200, error: null, method: 'GET', path: '/api/metric-series', ms: 0, raw, data: totalSleepSeries,
    }, expectedEpoch);
  }
}

export default {
  id: 'overview',
  title: '总览',
  range: true,
  subtitle: ({ start, end }) => `${start.slice(0, 4)} 年 ${mdLabel(start)} 至 ${start.slice(0, 4) === end.slice(0, 4) ? '' : end.slice(0, 4) + ' 年 '}${mdLabel(end)}`,

  init(root) {
    if (root._overviewBound) return;
    root._overviewBound = true;
    on(root, 'click', '[data-daily]', (event, button) => {
      if (button.getAttribute('aria-pressed') === 'true') return;
      root.querySelectorAll('[data-daily]').forEach((b) => b.setAttribute('aria-pressed', String(b === button)));
      root._overviewDraw?.(button.dataset.daily);
    });
    on(root, 'click', '[data-trend]', (event, a) => {
      if (a.dataset.trend && !event.ctrlKey && !event.metaKey && !event.shiftKey) state.nextTrendMetric = a.dataset.trend;
    });
  },

  async load(root) {
    this.init(root);
    const { start, end } = state.range;
    const reqEpoch = getCacheEpoch();
    const res = await get('/api/dashboard', { start_date: start, end_date: end, compact: true });
    if (!root.isConnected) return;
    if (!res.ok) {
      root.innerHTML = String(html`<section class="card">${empty('无法读取数据', res.error, 'alert')}</section>`);
      return;
    }
    const {
      overview: o,
      report,
      series,
      evidence,
      personal,
      total_sleep_series: totalSleepSeries,
      total_sleep_evidence: totalSleepEvidence,
    } = res.data;
    if (reqEpoch === getCacheEpoch()) {
      primeTrendCache(start, end, series, evidence, totalSleepSeries, totalSleepEvidence);
    }
    const t = o.today, night = o.sleep_last_night, sleepDay = o.sleep_summary;
    const sleepTotalMin = sleepDay?.has_sleep ? sleepDay.total_sleep_minutes : night?.time_asleep_minutes;
    const sleepDetailParts = [];
    if (sleepDay?.has_sleep) {
      if (sleepDay.main_sleep_minutes != null) sleepDetailParts.push(`主睡眠 ${duration(sleepDay.main_sleep_minutes)}`);
      else if (night) sleepDetailParts.push(`主睡眠 ${duration(night.time_asleep_minutes)}`);
      else sleepDetailParts.push('无主睡眠');
      if (sleepDay.nap_sleep_minutes) sleepDetailParts.push(`小睡 ${duration(sleepDay.nap_sleep_minutes)}`);
      if (sleepDay.unknown_sleep_minutes) sleepDetailParts.push(`未知 ${duration(sleepDay.unknown_sleep_minutes)}`);
    } else if (night) {
      sleepDetailParts.push(`${hm(night.start_at)} 入睡 · ${hm(night.end_at)} 醒来`);
    }
    const sleepSub = sleepDetailParts.length ? sleepDetailParts.join(' · ') : '当日无记录';
    const sleepSpark = Array.isArray(totalSleepSeries) ? totalSleepSeries : series.sleep_minutes;
    const options = [['steps', '步数'], ['resting_heart_rate', '静息心率'], ['stress', '压力']];
    const sid = ++svgSeq;
    const hazeId = `haze-${sid}`, ridgeId = `ridge-${sid}`;

    root.innerHTML = String(html`
      <div class="grid g-2 spotlight">
        <section class="card hero">
          <svg class="silk" viewBox="0 0 600 300" preserveAspectRatio="none" aria-hidden="true">
           <defs>
            <linearGradient id="${hazeId}" x1=".15" x2=".7" y1="0" y2="1"><stop stop-color="#fff" stop-opacity=".85"/><stop offset="1" stop-color="#ff875d" stop-opacity=".3"/></linearGradient>
            <linearGradient id="${ridgeId}"><stop stop-color="#fff" stop-opacity=".68"/><stop offset=".65" stop-color="#ffa35b" stop-opacity=".11"/><stop offset="1" stop-color="#fa795c" stop-opacity=".5"/></linearGradient>
           </defs>
           <g stroke="#fff" stroke-opacity=".6">
            <path d="M-10 120 C200 420 362 46 622 136 V320 H-10Z" fill="url(#${ridgeId})"/>
            <path d="M-10 177 C188 288 343 307 620 57 V320 H-10Z" fill="url(#${hazeId})"/>
            <path d="M-10 235 C149 310 288 138 620 267 V330 H-10Z" fill="url(#${hazeId})"/>
            <path d="M-10 176 C162 159 344 386 618 170 V320 H-10Z" fill="url(#${ridgeId})"/>
            <path d="M-10 270 C212 357 400 154 630 204 V320 H-10Z" fill="url(#${hazeId})"/>
           </g></svg>
          <div class="hero-meta">
            <h2>${icon('run')}${mdLabel(o.date)} · 活动</h2>
            <p class="total"><b>${num(t?.steps)}</b> 步</p>
            <p class="goal">${heroLine(t?.steps)}</p>
            <div class="mini-stats">
              <span><b>${t?.distance_m == null ? '—' : num(t.distance_m / 1000, 2)}</b> 公里</span>
              <span><b>${num(t?.active_kcal)}</b> 活动千卡</span>
            </div>
          </div>
          ${raw(ring(t?.steps, GOAL))}
        </section>
        <section class="card daily">
          <div class="card-head"><h2>每日趋势</h2>${seg(options, 'steps', 'data-daily', '每日趋势指标')}</div>
          <div id="c-summary" aria-live="polite"></div>
          <div id="c-steps"></div>
        </section>
      </div>
      <div class="grid g-4 vitals">
        ${metricTile('resting_heart_rate', num(o.resting_heart_rate), o.latest_heart_rate != null ? `近 7 天最新心率 ${num(o.latest_heart_rate)} bpm` : '近 7 天暂无心率记录', series.resting_heart_rate)}
        ${metricTile('sleep_minutes', sleepTotalMin != null ? num(sleepTotalMin / 60, 1) : '—',
          sleepSub, sleepSpark)}
        ${metricTile('spo2', num(o.latest_spo2), report.metrics.min_spo2 != null ? `近 7 天最新 · 区间最低 ${num(report.metrics.min_spo2)}%` : '近 7 天最新 · 区间暂无血氧', series.spo2)}
        ${metricTile('stress', num(o.latest_stress), report.metrics.avg_stress != null ? `近 7 天最新 · 区间均值 ${num(report.metrics.avg_stress)}` : '近 7 天最新 · 区间暂无压力', series.stress)}
      </div>
      <div class="grid g-2">${sleepBreakdown(night, sleepDay)}${baseline(personal, o)}</div>
      ${evidence?.resting_heart_rate?.source === 'none' ? html`<p class="muted">没有静息心率记录。全部样本的平均心率可在「趋势」单独查看。</p>` : ''}
    `);

    const draw = (key) => {
      const data = series[key], isSteps = key === 'steps';
      const [label, , color, unit] = METRICS[key];
      const coverage = evidence?.[key]?.coverage;
      const avg = isSteps ? report.metrics.avg_daily_steps : mean(data.map((p) => p.value));
      root.querySelector('#c-summary').innerHTML = String(html`
        <a href="#trends" data-trend="${key}" aria-label="查看${label}详细趋势">
          <b>${num(avg, isSteps ? 0 : 1)}</b> ${isSteps ? '步 / 日' : `${label}${key === 'resting_heart_rate' ? '（按日等权）' : '均值'} ${unit}`} ${icon('next')}
        </a>
        <small>有效 ${num(coverage?.observed_days)} 天 · 缺 ${num(coverage?.missing_days)} 天</small>`);
      const el = root.querySelector('#c-steps');
      chart(el, data, {
        type: isSteps ? 'bar' : 'area', color, height: 170, label, dailyRange: { start, end },
        ref: isSteps ? GOAL : undefined, refLabel: isSteps ? `目标 ${num(GOAL)}` : '', sunrise: isSteps,
        fmt: (v) => `${num(v, isSteps ? 0 : 1)}${unit ? ` ${unit}` : ''}`,
      });
      if (!data.some((d) => d.value != null)) el.innerHTML = String(empty(`这段时间没有${label}记录`, '换一个日期范围，或先同步数据', METRICS[key][1]));
    };
    root._overviewDraw = draw;
    draw('steps');
  },
};
