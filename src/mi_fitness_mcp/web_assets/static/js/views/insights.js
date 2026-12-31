import { html, raw } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { blob, downloadFile, get, getKey } from '../lib/api.js';
import { num, sportName, daysBetween, shortDate, suppressionHint } from '../lib/format.js';
import { busy, confirmDialog, empty, on, seg, toast } from '../lib/ui.js';
import { state } from '../state.js';
import { startSync } from './sync.js';
import { mountReport, reportBoard } from './report.js';

const ZONES = [['rest', '低心率段', '低于 60', 'var(--c-oxygen)'], ['light', '轻度', '60 至 99', 'var(--c-body)'], ['moderate', '中等', '100 至 139', 'var(--c-stress)'], ['vigorous', '高强度', '140 以上', 'var(--c-heart)']];
const GAP_NAMES = { daily_activity: '每日活动', heart_rate: '心率', sleep: '睡眠', spo2: '血氧', stress: '压力' };
const MAX_STEP_GOAL = 1_000_000;
const ui = { goal: 8000, seq: 0, window: 30, annualTheme: 'moonlight', annualAbort: null, pendingWin: null };
const MEASURES = { steps: ['步数', '步'], sleep_minutes: ['睡眠', '分钟'], stress: ['压力', '分'], workout_minutes: ['运动', '分钟'] };

function annualIdentity() {
  return `${getKey()}|${state.status?.mode || ''}|${state.status?.user_id || ''}`;
}

function abortAnnualPending() {
  ui.annualAbort?.abort();
  ui.annualAbort = null;
  if (ui.pendingWin && !ui.pendingWin.closed) {
    try { ui.pendingWin.close(); } catch { /* ignore */ }
  }
  ui.pendingWin = null;
}

function comparisons(res) {
  const d = res.data;
  if (!res.ok) {
    return html`<div class="card-head"><div><h2>个人基线</h2><p>对比此前 30 或 90 天均值</p></div>
      ${seg([['30', '此前 30 天'], ['90', '此前 90 天']], String(ui.window), 'data-window', '个人基线窗口')}</div>
      ${empty('个人基线暂不可用', res.error, 'alert')}`;
  }
  const evidence = d.evidence.steps;
  return html`<div class="card-head"><div><h2>个人基线</h2><p>${d.date} 对比 ${evidence.start_date} 至 ${evidence.end_date}</p></div>
    ${seg([['30', '此前 30 天'], ['90', '此前 90 天']], String(d.window), 'data-window', '个人基线窗口')}</div>
    <div class="compare"><span class="h">指标</span><span class="h">当日</span><span class="h">基线均值</span><span class="h">差值</span></div>
    ${Object.entries(d.baseline).map(([k, m]) => {
      const [name, unit] = MEASURES[k];
      const suppressed = m.delta == null ? suppressionHint(m.delta_suppressed) : '';
      return html`<div class="compare"><span>${name}（${unit}）</span><b class="num">${num(m.value)}</b>
        <span class="num">${num(m.mean, 1)}<br><small class="faint">${d.evidence[k].coverage.observed_days} 天</small></span>
        <span class="num"><b>${m.delta != null ? `${m.delta > 0 ? '+' : ''}${num(m.delta, 1)}` : '—'}</b>${suppressed ? html`<br><small class="faint">${suppressed}</small>` : ''}</span></div>`;
    })}
    <div class="card-head"><div><h2>共同变化</h2><p>均值至少需 ${d.min_days} 天，相关系数至少需 ${d.min_pairs} 对数据，仅供描述。r 接近 1 为同向，接近 -1 为反向。</p></div></div>
    <dl class="rows">${d.associations.map((a) => html`<div><dt>${MEASURES[a.left][0]}与${a.lag_days ? '次日' : '同日'}${MEASURES[a.right][0]}</dt>
      <dd>${a.pearson_r == null ? a.reason === 'constant' ? '数值恒定' : '配对不足' : `r = ${num(a.pearson_r, 2)}`} · ${a.pairs} 对</dd></div>`)}</dl>
    <p class="muted">${d.note}</p>`;
}

function recordsBody(rec) {
  const k = rec.data;
  if (!k) return empty('无法读取纪录', rec.error, 'alert');
  return html`<dl class="rows">
    ${[
      ['单日最多步数', k.most_steps_day && `${num(k.most_steps_day.steps)} 步`, k.most_steps_day?.date],
      ['最长运动', k.longest_workout && `${k.longest_workout.duration_minutes} 分钟 ${sportName(k.longest_workout.activity_type)}`, k.longest_workout?.start_at],
      ['最远运动', k.farthest_workout && `${num(k.farthest_workout.distance_m / 1000, 2)} 公里 ${sportName(k.farthest_workout.activity_type)}`, k.farthest_workout?.start_at],
      ['最高消耗', k.most_calories_workout && `${num(k.most_calories_workout.calories_kcal)} kcal`, k.most_calories_workout?.start_at],
      ['最佳睡眠评分', k.best_sleep_score && `${k.best_sleep_score.sleep_score} 分`, k.best_sleep_score?.start_at],
      ['最低静息心率', k.lowest_resting_heart_rate && `${k.lowest_resting_heart_rate.bpm} bpm`, k.lowest_resting_heart_rate?.timestamp],
      ['最低体重', k.lowest_weight && `${k.lowest_weight.weight_kg} kg`, k.lowest_weight?.timestamp],
    ].map(([label, value, when]) => html`<div><dt>${label}</dt><dd>${value || '—'}${when ? html`<br><small class="faint" style="font-weight:400">${when.slice(0, 10)}</small>` : ''}</dd></div>`)}
    <div><dt>连续达标（${num(k.step_goal)} 步）</dt><dd>最长 ${k.longest_goal_streak_days} 天<br><small class="faint" style="font-weight:400">当前 ${k.current_goal_streak_days} 天</small></dd></div>
  </dl>`;
}

export default {
  id: 'insights',
  title: '洞察',
  subtitle: () => '与上一周期对比、个人纪录、心率区间、数据缺口',
  range: true,

  cleanup() {
    abortAnnualPending();
  },

  init(root) {
    root.addEventListener('change', async (e) => {
      if (e.target.id === 'annual-theme') {
        ui.annualTheme = e.target.value === 'paper' ? 'paper' : 'moonlight';
        return;
      }
      if (e.target.id !== 'goal') return;
      const rawGoal = Math.round(Number(e.target.value));
      const goal = ui.goal = Number.isFinite(rawGoal) && rawGoal >= 1 ? Math.min(MAX_STEP_GOAL, rawGoal) : 8000;
      e.target.value = String(goal);
      const seq = ui.seq;
      const res = await get('/api/records', { step_goal: goal }, { cache: false });
      if (!root.isConnected || seq !== ui.seq || goal !== ui.goal) return;
      const box = root.querySelector?.('#records-body');
      if (box) box.innerHTML = String(recordsBody(res));
      else void this.load(root);
    });
    on(root, 'click', '[data-window]', async (e, b) => {
      const window = ui.window = Number(b.dataset.window), seq = ui.seq;
      const res = await get('/api/personal-insights', { end_date: state.range.end, window });
      if (!root.isConnected || seq !== ui.seq || window !== ui.window) return;
      root.querySelector('#personal').innerHTML = String(comparisons(res));
      root.querySelector(`[data-window="${window}"]`)?.focus({ preventScroll: true });
    });
    on(root, 'click', '[data-annual-open], [data-annual-save]', (e, b) => busy(b, async () => {
      const input = root.querySelector('#annual-year');
      if (!input.reportValidity()) return;
      const year = input.valueAsNumber;
      const theme = ui.annualTheme = root.querySelector('#annual-theme').value;
      const path = '/api/annual-report/html', params = { year, theme, step_goal: ui.goal };
      const identity = annualIdentity(), seq = ui.seq;
      abortAnnualPending();
      const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
      ui.annualAbort = ctrl;
      let win;
      try {
        if (b.hasAttribute('data-annual-save')) {
          const saved = await downloadFile(
            path,
            { ...params, download: 'true' },
            `mi-fitness-annual-${year}.html`,
            { signal: ctrl?.signal, expectedType: /^text\/html(?:;|$)/i },
          );
          if (!root.isConnected || identity !== annualIdentity() || seq !== ui.seq) return;
          if (saved) toast(`已导出 ${year} 年度健康报告离线版`, 'ok', '年度报告');
          return;
        }
        // Reserve a tab during the tap. noopener would return null even on success.
        win = window.open('about:blank', '_blank');
        if (!win) {
          toast('请允许打开新标签页，或选择「保存离线版」。', 'warn', '浏览器拦截了预览');
          return;
        }
        ui.pendingWin = win;
        win.opener = null;
        win.document.title = win.document.body.textContent = `正在生成 ${year} 年度报告…`;
        const file = await blob(path, params, { signal: ctrl?.signal });
        if (win.closed) return;
        if (!root.isConnected || identity !== annualIdentity() || seq !== ui.seq) return win.close();
        if (!/^text\/html(?:;|$)/i.test(file.type)) throw new Error('未收到年度报告页面');
        const url = URL.createObjectURL(file);
        ui.pendingWin = null;
        setTimeout(() => URL.revokeObjectURL(url), 600000);
        win.location.replace(url);
      } catch (err) {
        win?.close();
        if (err?.name === 'AbortError') return;
        toast(err?.message || '生成年度报告失败', 'error', '年度报告');
      } finally {
        if (ui.annualAbort === ctrl) ui.annualAbort = null;
        if (ui.pendingWin === win) ui.pendingWin = null;
      }
    }));
    on(root, 'click', '[data-fill-gap]', (e, b) => busy(b, async () => {
      const { fillGap, start, end } = b.dataset;
      const key = getKey();
      const types = fillGap.split(',');
      const label = types.map((k) => GAP_NAMES[k]).join('、');
      if (!await confirmDialog('确认补缺', `${start} 至 ${end} · ${label}。只请求整日无记录的区间，不移动常规同步断点。`, '开始补缺')) return;
      if (!root.isConnected || key !== getKey()) return;
      if (await startSync({ data_types: types, start_date: start, end_date: end, gaps_only: true })) {
        location.hash = 'sync';
      }
    }));
  },

  async load(root) {
    abortAnnualPending();
    const seq = ++ui.seq;
    const { start, end } = state.range;
    const [rep, rec, gaps, hr, personal] = await Promise.all([
      get('/api/report', { start_date: start, end_date: end, ...(daysBetween(start, end) < 366 ? { chart_metric: 'all' } : {}) }),
      get('/api/records', { step_goal: ui.goal }),
      get('/api/gaps', { start_date: start, end_date: end }),
      get('/api/heart-rate-summary', { start_date: start, end_date: end }),
      get('/api/personal-insights', { end_date: end, window: ui.window }),
    ]);
    if (!root.isConnected || seq !== ui.seq) return;
    const r = rep.data, k = rec.data, g = Array.isArray(gaps.data) ? gaps.data : [], h = hr.data;
    const missing = g.filter((item) => item.missing_days);
    const canSync = Boolean(
      state.status?.mode
      && state.status.mode !== 'demo'
      && state.status.mode !== 'not_configured'
      && state.status.can_sync !== false
      && state.firstSync?.step !== 'readonly'
    );
    const zoneTotal = h?.zone_samples ? Object.values(h.zone_samples).reduce((a, b) => a + b, 0) : 0;

    const parsedYear = Number(String(end || '').slice(0, 4)) || new Date().getFullYear();
    const annualYear = Math.min(2100, Math.max(1970, parsedYear));
    root.innerHTML = String(html`
      <section class="card" aria-label="年度健康报告">
        <div class="card-head">
          <div>
            <h2>年度健康报告</h2>
            <p>${state.status?.mode === 'demo' ? '演示数据' : '本机记录'} · 按年查看步数、睡眠和运动，可离线浏览并保存纪念海报。</p>
          </div>
          <div class="annual-actions">
            <div class="field"><label for="annual-year">年份</label><input id="annual-year" class="input" type="number" inputmode="numeric" required min="1970" max="2100" value="${annualYear}"></div>
            <div class="field"><label for="annual-theme">主题</label><select id="annual-theme" class="select"><option value="moonlight" ${ui.annualTheme === 'moonlight' ? raw('selected') : ''}>月色液态玻璃</option><option value="paper" ${ui.annualTheme === 'paper' ? raw('selected') : ''}>晨雾素笺玻璃</option></select></div>
            <button type="button" class="btn btn-primary" data-annual-open>沉浸预览</button>
            <button type="button" class="btn" data-annual-save>保存离线版</button>
          </div>
        </div>
      </section>
      ${r ? reportBoard(r) : empty('无法生成报告', rep.error, 'alert')}
      <section class="card" id="personal">${comparisons(personal)}</section>

      <div class="grid g-2">
        <section class="card" id="records">
          <div class="card-head"><div><h2>个人纪录</h2><p>全部历史数据</p></div>
            <div class="field" style="width:130px"><label for="goal">步数目标</label><input id="goal" class="input" type="number" min="1" max="${MAX_STEP_GOAL}" step="500" value="${ui.goal}"></div></div>
          <div id="records-body">${recordsBody(rec)}</div>
        </section>

        <section class="card">
          <div class="card-head"><div><h2>心率区间</h2><p>被动测量样本在各强度的分布</p></div></div>
          ${zoneTotal ? html`<div class="rows">${ZONES.map(([key, name, range, color]) => {
            const n = h.zone_samples[key] || 0, p = (n / zoneTotal) * 100;
            return html`<div class="zone-row"><span><b style="font-weight:600">${name}</b><br><small class="faint">${range}</small></span>
              <div class="zone-track"><i class="zone-fill" style="width:${p}%;background:${raw(color)}"></i></div><b class="num" style="text-align:right">${p.toFixed(1)}%</b></div>`;
          })}</div>
          ${h.overall?.count ? html`<p class="muted" style="margin-top:14px;font-size:12.5px">共 ${num(h.overall.count)} 个样本，区间最低 ${h.overall.min}，平均 ${h.overall.avg}，最高 ${h.overall.max} bpm。</p>` : ''}` : empty(hr.ok ? '没有心率样本' : '无法读取心率', hr.ok ? '' : hr.error, hr.ok ? 'heart' : 'alert')}
        </section>
      </div>

      <section class="card">
        <div class="card-head"><div><h2>数据缺口</h2><p>按类型查找整日无记录的日期，不含单项缺测。缺口不代表数值为零，云端也可能没有数据。</p></div>
          ${!missing.length || !canSync ? '' : daysBetween(start, end) >= 90 ? html`<span class="muted">选择 90 天以内可批量补缺</span>`
            : html`<button class="btn btn-primary" data-fill-gap="${missing.map((item) => item.data_type).join(',')}" data-start="${start}" data-end="${end}">智能补缺 · ${missing.length} 类</button>`}</div>
        ${g.length ? html`<div style="display:flex;flex-direction:column;gap:22px">${g.map((item) => {
          const total = item.days_in_range;
          const present = item.days_with_data;
          return html`<div>
            <div style="display:flex;justify-content:space-between;gap:12px;margin-bottom:10px"><b style="font-weight:600">${GAP_NAMES[item.data_type] || item.data_type}</b>
              <span class="${item.missing_days ? 'down' : 'up'}" style="font-size:12.5px;font-weight:550">${item.missing_days ? `缺 ${item.missing_days} 天` : '完整'}<span class="faint" style="font-weight:400"> / ${present} / ${total} 天</span></span></div>
            <div class="gap-bar">${item.gaps.map((x) => html`<i title="${x.start_date} 至 ${x.end_date}" style="left:${(daysBetween(start, x.start_date) / total) * 100}%;width:${(x.days / total) * 100}%"></i>`)}</div>
            ${item.gaps.length ? html`<div class="rows" style="margin-top:8px">${item.gaps.slice(0, 4).map((x) => html`<div><span>${x.days === 1 ? shortDate(x.start_date) : `${shortDate(x.start_date)} 至 ${shortDate(x.end_date)}`}</span>
              ${!canSync || x.days > 90 ? '' : html`<button type="button" class="btn btn-sm" data-fill-gap="${item.data_type}" data-start="${x.start_date}" data-end="${x.end_date}" aria-label="补拉${GAP_NAMES[item.data_type] || item.data_type} ${x.start_date} 至 ${x.end_date}">补拉此段</button>`}</div>`)}
              ${item.gaps.length > 4 ? html`<p class="faint">另有 ${item.gaps.length - 4} 段，请缩小日期范围查看。</p>` : ''}</div>` : ''}
          </div>`;
        })}</div>` : empty(gaps.ok ? '该范围没有可检测的类型' : '无法检测缺口', gaps.ok ? '' : gaps.error, 'alert')}
      </section>
    `);
    if (r) mountReport(root, r);
  },
};
