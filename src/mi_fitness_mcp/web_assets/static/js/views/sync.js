import { html, raw } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { clearCache, get, getKey, post } from '../lib/api.js';
import { addDays, num, setReportingZone, todayStr } from '../lib/format.js';
import { empty, on, toast, busy } from '../lib/ui.js';
import { regionBadge } from '../lib/regions.js';
import { setRange, state } from '../state.js';

const TYPES = [['daily_activity', '每日活动'], ['heart_rate', '心率'], ['sleep', '睡眠'], ['workouts', '运动'], ['body_measurements', '体成分'], ['spo2', '血氧'], ['stress', '压力'], ['abnormal_heart_beat', '异常心跳']];
const NAMES = Object.fromEntries(TYPES);
const CHARTS = {
  daily_activity: ['steps', 'active_kcal', 'distance_m'], heart_rate: ['avg_heart_rate', 'resting_heart_rate'],
  sleep: ['sleep_minutes'], workouts: ['workout_minutes'], body_measurements: ['weight_kg', 'body_fat_pct', 'bmi'],
  spo2: ['spo2'], stress: ['stress'],
};
const JOB_KEY = 'mi_fitness_sync_job';
const ui = { picked: new Set(TYPES.map((t) => t[0])), avail: TYPES.map((t) => t[0]), full: false, start: '', end: '', job: null, timer: null, abort: null, key: null, userId: null, seq: 0 };
const running = (job) => ['queued', 'running'].includes(job?.status);
const readJobId = () => {
  try { return sessionStorage.getItem(JOB_KEY) || ''; } catch { return ''; }
};
const saveJobId = (id) => {
  try {
    if (id) sessionStorage.setItem(JOB_KEY, id);
    else sessionStorage.removeItem(JOB_KEY);
  } catch { /* keep the current job in memory */ }
};

export async function startSync(args) {
  const key = getKey();
  const res = await post('/api/sync', { ...args, background: true });
  if (getKey() !== key) return false;
  if (!res.ok) {
    toast(res.error, 'error', '未开始同步');
    return false;
  }
  ui.key = key;
  ui.job = { id: res.raw.sync_id, status: 'queued' };
  saveJobId(ui.job.id);
  toast('任务已在后台运行', 'ok', '同步开始');
  return true;
}

export default {
  id: 'sync',
  title: '同步',
  subtitle: () => '从小米云把数据拉到本地',

  init(root) {
    on(root, 'click', '[data-pick]', (e, b) => {
      const k = b.dataset.pick;
      ui.picked.has(k) ? ui.picked.delete(k) : ui.picked.add(k);
      b.setAttribute('aria-pressed', String(ui.picked.has(k)));
    });
    on(root, 'click', '[data-all]', () => {
      const selectable = ui.avail.length ? ui.avail : TYPES.map((t) => t[0]);
      const all = ui.picked.size < selectable.length;
      ui.picked = new Set(all ? selectable : []);
      root.querySelectorAll('[data-pick]').forEach((b) => {
        if (!b.disabled) b.setAttribute('aria-pressed', String(all));
      });
    });
    root.addEventListener('input', (e) => {
      if (e.target.id === 'sync-start') ui.start = e.target.value;
      if (e.target.id === 'sync-end') ui.end = e.target.value;
      if (e.target.id === 'sync-full') ui.full = e.target.checked;
    });
    on(root, 'click', '[data-run]', (e, b) => busy(b, async () => {
      if (!ui.picked.size) return toast('至少选择一类数据', 'error');
      const flow = state.firstSync;
      if (flow?.step === 'range' && (!ui.start || !ui.end)) return toast('请选择开始和结束日期', 'error');
      if (ui.start && ui.end && ui.start > ui.end) return toast('开始日期不能晚于结束日期', 'error');
      const body = { data_types: [...ui.picked], start_date: ui.start || null, end_date: ui.end || null, force_full_sync: ui.full };
      if (!(await startSync(body))) return;
      if (flow?.step === 'range' && state.firstSync === flow) {
        Object.assign(flow, { step: 'syncing', jobId: ui.job.id, start: body.start_date, end: body.end_date });
      }
      this.poll(root);
    }));
    on(root, 'click', '[data-retry]', (e, b) => busy(b, async () => {
      const { retry, start, end } = b.dataset;
      if (await startSync({ data_types: [retry], start_date: start, end_date: end, ...(ui.job?.gaps_only ? { gaps_only: true } : { force_full_sync: true }) })) this.poll(root);
    }));
  },

  poll(root) {
    clearTimeout(ui.timer);
    if (ui.abort) ui.abort.abort();
    const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
    ui.abort = ac;
    const job = ui.job?.id;
    const current = () => root.isConnected && state.view === 'sync' && ui.job?.id === job && ui.key === getKey();
    let consecutiveErrors = 0;
    const tick = async () => {
      if (!job || !current()) return;
      const res = await get(`/api/sync/${encodeURIComponent(job)}`, undefined, ac ? { signal: ac.signal } : undefined);
      if (!current()) return;
      if (res.ok) {
        consecutiveErrors = 0;
        ui.job = { id: job, ...res.raw };
      } else if ([401, 403, 404].includes(res.status)) {
        saveJobId('');
        ui.job = {
          status: 'error',
          error: res.status === 403
            ? '当前凭据缺少同步权限（sync），已停止轮询。请使用本机解锁会话或含 sync 权限的 Key。'
            : '找不到当前任务。请确认账号未切换、服务未重启。',
        };
      } else {
        consecutiveErrors += 1;
        ui.job.pollError = res.error;
        if (consecutiveErrors >= 5) {
          saveJobId('');
          ui.job = { status: 'error', error: `连续 ${consecutiveErrors} 次查询同步进度失败（${res.error || '网络异常'}），已停止轮询。请刷新后检查同步状态。` };
        }
      }
      this.paintJob(root);
      if (running(ui.job)) {
        const delay = consecutiveErrors ? Math.min(10000, 1500 * (2 ** consecutiveErrors)) : 1500;
        ui.timer = setTimeout(tick, delay);
      } else {
        saveJobId('');
        const completed = ui.job;
        const succeeded = completed.status === 'ok' || completed.status === 'partial';
        const hadWrites = succeeded || completed.records_added > 0 || completed.records_updated > 0;
        if (hadWrites) {
          clearCache();
          state.statusAt = 0;
          if (typeof document !== 'undefined' && typeof CustomEvent !== 'undefined') {
            document.dispatchEvent?.(new CustomEvent('sync-completed'));
          }
        }
        const flow = state.firstSync;
        if (flow?.jobId === job && flow.step === 'syncing') {
          if (completed.status === 'ok' && await this.openFirstChart(flow, current)) return;
          if (!root.isConnected || state.firstSync !== flow || ui.key !== getKey() || ui.job !== completed) return;
          flow.step = 'range';
          if (completed.status === 'ok') {
            completed.nextMessage = '此范围没有读到可绘制的指标。可调整范围再试，或到「数据」查看本地记录。';
          }
        }
        if (succeeded) {
          toast(`新增 ${num(completed.records_added)}，更新 ${num(completed.records_updated)}`, completed.status === 'ok' ? 'ok' : 'info', completed.status === 'ok' ? '同步完成' : '部分完成');
          void this.load(root);
        } else if (completed.status === 'incomplete' || completed.status === 'error' || completed.status === 'cancelled') {
          void this.load(root);
        }
      }
    };
    tick();
  },

  async openFirstChart(flow, current) {
    const { start, end } = flow;
    const populated = new Set((ui.job.results || [])
      .filter((r) => r.status === 'ok' && r.added + r.updated + r.skipped > 0)
      .map((r) => r.data_type));
    for (const [type, metrics] of Object.entries(CHARTS)) {
      if (!populated.has(type)) continue;
      for (const metric of metrics) {
        const res = await get('/api/metric-series', { metric, granularity: 'day', start_date: start, end_date: end });
        if (!current() || state.firstSync !== flow) return false;
        if (!res.ok || !Array.isArray(res.data) || !res.data.length) continue;
        setRange({ start, end, preset: 'custom' }, { notify: false });
        toast('已打开本次同步范围', 'ok', '同步完成');
        state.nextTrendMetric = metric;
        state.firstSync = null;
        location.hash = 'trends';
        return true;
      }
    }
    return false;
  },

  cleanup() {
    clearTimeout(ui.timer);
    ui.timer = null;
    if (ui.abort) {
      ui.abort.abort();
      ui.abort = null;
    }
  },

  paintJob(root) {
    const el = root.querySelector('#job');
    if (!el) return;
    const j = ui.job;
    const active = running(j);
    const runBtn = root.querySelector?.('[data-run]');
    if (runBtn && runBtn !== el && 'disabled' in runBtn) {
      runBtn.disabled = active || Boolean(state.status?.sync_in_progress);
    }
    if (!j) { el.innerHTML = ''; return; }
    const progress = Object.values(j.progress || {});
    const title = { ok: '同步完成', partial: '部分完成', incomplete: '上游数据不完整', cancelled: '同步已取消' }[j.status] || '同步失败';
    const status = { ok: '成功', partial: '部分成功', incomplete: '不完整', cancelled: '已取消' }[j.status] || '失败';
    el.innerHTML = String(html`<div class="job-panel">
      <div class="card-head" style="margin-bottom:${j.results || progress.length ? 14 : 0}px"><div><h2>${active ? '同步进行中' : title}</h2>
        <p>${j.error || j.pollError || (active ? '后台按类型和日期分块同步。' : `新增 ${num(j.records_added)} 条，更新 ${num(j.records_updated)} 条，未变化 ${num(j.records_skipped)} 条`)}</p></div>
        <span class="chip ${active ? 'chip-warn' : j.status === 'ok' ? 'chip-up' : 'chip-down'}">${active ? '运行中' : status}</span></div>
      ${j.nextMessage ? html`<p class="muted" role="status">${j.nextMessage}</p>` : ''}
      ${active && progress.length ? html`<div class="rows">${progress.map((c) => html`<div><span class="k">${NAMES[c.data_type]}</span><span class="v">已完成 ${num(c.completed_chunks)} 段 · ${c.start_date} 至 ${c.end_date}${c.status === 'incomplete' ? ' 不完整' : c.status === 'error' ? ' 失败' : ''}</span></div>`)}</div>` : ''}
      ${j.results ? html`<div class="rows">${j.results.map((r) => {
        const failed = r.chunks?.find((chunk) => ['error', 'incomplete'].includes(chunk.status));
        const pending = r.unprocessed_range;
        const diag = r.diagnostics;
        const emptyOk = r.status === 'ok' && !r.added && !r.updated && !r.skipped;
        return html`<div><span class="k">${NAMES[r.data_type] || r.data_type}</span><span class="v">
          ${r.status === 'ok' ? html`新增 ${num(r.added)}，更新 ${num(r.updated)}，未变 ${num(r.skipped)}${emptyOk ? '（本次范围无可用记录，不代表测量值为 0）' : ''}` : html`<span class="down">${r.error || r.status}</span>`}
          ${diag?.skipped_records ? html`<br><small>上游返回 ${num(diag.upstream_records)} 条，解析 ${num(diag.parsed_records)} 条，跳过 ${num(diag.skipped_records)} 条（未推进游标）</small>` : ''}
          ${pending ? html`<br><small>未处理 ${pending.start_date} 至 ${pending.end_date}</small>` : ''}
          ${failed ? html`<br><small>失败 ${failed.start_date} 至 ${failed.end_date}</small> <button type="button" class="btn btn-sm" data-retry="${r.data_type}" data-start="${failed.start_date}" data-end="${pending?.end_date ?? failed.end_date}">${pending ? '继续同步剩余部分' : '只重试此段'}</button>` : ''}
        </span></div>`;
      })}</div>` : ''}
    </div>`);
  },

  async load(root) {
    const seq = ++ui.seq;
    const key = getKey();
    if (ui.key !== null && ui.key !== key) {
      ui.job = null;
      saveJobId('');
    }
    ui.key = key;
    const remembered = readJobId();
    if (!ui.job && remembered) ui.job = { id: remembered, status: 'queued' };
    const freshStatus = state.status && state.statusOk && state.statusKey === key
      && typeof state.statusAt === 'number' && (Date.now() - state.statusAt) < 5000;
    const statusPromise = freshStatus
      ? Promise.resolve({ ok: true, status: state.statusStatus || 200, data: state.status, error: null })
      : get('/api/status', { deep: false });
    const [st, cov] = await Promise.all([statusPromise, get('/api/coverage')]);
    if (!root.isConnected || seq !== ui.seq || key !== getKey()) return;
    const s = st.data || {}, c = cov.ok ? cov.data : [];
    const activeUserId = st.ok ? (s.user_id || null) : null;
    if (ui.userId !== null && activeUserId !== ui.userId) {
      ui.job = null;
      saveJobId('');
    }
    ui.userId = activeUserId;
    if (s.timezone) setReportingZone(s.timezone);
    const demo = s.mode === 'demo';
    const needsSetup = !demo && (st.status === 401 || st.status === 403 || s.mode === 'not_configured');
    const cmap = Object.fromEntries(c.map((x) => [x.data_type, x]));
    const flow = state.firstSync;
    if (flow?.userId && st.ok && flow.userId !== s.user_id) state.firstSync = null;
    const availList = Array.isArray(s.available_data_types) && s.available_data_types.length
      ? TYPES.map((t) => t[0]).filter((k) => s.available_data_types.includes(k))
      : TYPES.map((t) => t[0]);
    const availSet = new Set(availList);
    ui.avail = availList;
    const pruned = [...ui.picked].filter((k) => availSet.has(k));
    ui.picked = new Set(pruned.length ? pruned : availList);
    const first = !demo && ['range', 'syncing'].includes(state.firstSync?.step);
    const isReadonlyKey = !demo && (state.firstSync?.step === 'readonly' || s.can_sync === false);
    const needsCheck = state.firstSync?.step === 'check';
    if (first && !flow.prefilled) {
      ui.end = todayStr();
      ui.start = addDays(ui.end, -6);
      flow.prefilled = true;
    }

    root.innerHTML = String(html`
      <div class="grid g-main">
        <section class="card">
          <div class="card-head"><div><h2>${first ? '首次同步：选择日期范围' : '开始同步'}</h2><p>${first ? '已完成连接检查。确认日期后手动开始；同步成功且有可绘制的数据时，会打开首张图表。' : '不填日期时，会从上次同步的位置继续；第一次同步默认拉取最近 30 天。'}</p></div></div>
          ${demo ? html`<div class="empty" style="padding:20px 0 8px">${raw(icon('sync'))}<b>演示模式不连接小米云</b><p>当前看到的是合成数据，所以无需同步。用自己的账号启动后，这里就可以拉取真实数据。</p></div>`
          : needsSetup ? html`<div class="empty" style="padding:20px 0 8px">${raw(icon('key'))}<b>${st.status === 401 || st.status === 403 ? '请先在「接入」页配置访问密钥' : '请先登录小米账号'}</b><p>${st.error || '完成账号登录或填入 X-API-Key 后即可从小米云拉取健康数据。'}</p><a class="btn btn-primary btn-sm" href="#access">前往接入页</a></div>`
          : isReadonlyKey ? html`<div class="empty" style="padding:20px 0 8px">${raw(icon('key'))}<b>当前 Key 仅含只读权限（read）</b><p>如需在此浏览器执行同步，请返回「接入」解锁本机仪表盘直接登录，或勾选「同时授予此登录 Key 同步权限」后重新扫码。</p><div class="btn-row"><a class="btn btn-primary btn-sm" href="#overview">查看已有数据</a><a class="btn btn-sm" href="#access">前往接入页</a></div></div>`
          : needsCheck ? html`<a class="btn btn-primary" href="#access">先检查账号连接</a>` : html`
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px"><span class="label muted" style="font-size:12px;font-weight:550">数据类型</span><button class="btn btn-ghost btn-sm" data-all>全选 / 清空</button></div>
            <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:22px">${TYPES.map(([k, n]) => html`<button type="button" class="toggle-chip" data-pick="${k}" aria-pressed="${String(ui.picked.has(k))}" ${availSet.has(k) ? '' : raw('disabled title="当前数据源不支持此类型"')}>${n}</button>`)}</div>
            <div class="form-row" style="margin-bottom:18px">
              <div class="field"><label for="sync-start">开始日期${first ? '' : '（可选）'}</label><input id="sync-start" class="input" type="date" value="${ui.start}" ${first ? raw('required') : ''}></div>
              <div class="field"><label for="sync-end">结束日期${first ? '' : '（可选）'}</label><input id="sync-end" class="input" type="date" value="${ui.end}" ${first ? raw('required') : ''}></div>
            </div>
            <label class="check" style="margin-bottom:22px"><input id="sync-full" type="checkbox" ${ui.full ? raw('checked') : ''}> 忽略断点，重新拉取（数据量大时较慢）</label>
            <div><button class="btn btn-primary" data-run ${running(ui.job) || s.sync_in_progress ? raw('disabled') : ''}>${raw(icon('sync'))}开始同步</button></div>`}
          <div id="job" style="margin-top:22px"></div>
        </section>
        <section class="card">
          <div class="card-head"><div><h2>连接状态</h2><p>${demo ? '演示模式' : '小米云'}</p></div><span class="chip ${s.connected ? 'chip-up' : demo ? 'chip-warn' : 'chip-down'}">${demo ? '演示' : s.connected ? '已连接' : '未连接'}</span></div>
          <dl class="rows">
            <div><dt>账号</dt><dd class="mono">${s.user_id || '—'}</dd></div>
            <div><dt>区域</dt><dd>${regionBadge(s.region)}</dd></div>
            <div><dt>正在同步</dt><dd>${s.sync_in_progress ? '是' : '否'}</dd></div>
            ${(s.error || (!st.ok && st.error)) ? html`<div><dt>最近错误</dt><dd class="down" style="max-width:60%">${s.error || st.error}</dd></div>` : ''}
          </dl>
        </section>
      </div>
      <section class="card">
        <div class="card-head"><div><h2>本地数据覆盖</h2><p>查看缺失日期，按类型补齐整日无记录的区间。</p></div><a class="btn btn-sm" href="#insights">检查缺口</a></div>
        ${!cov.ok ? empty('无法读取覆盖范围', cov.error, 'alert')
          : c.length ? html`<div class="table-wrap"><table class="table"><thead><tr><th>类型</th><th>起</th><th>止</th><th class="r">有数据天数</th><th class="r">记录数</th></tr></thead>
          <tbody>${TYPES.map(([k, n]) => cmap[k] ? html`<tr><td>${n}</td><td class="num">${cmap[k].first_date}</td><td class="num">${cmap[k].last_date}</td><td class="r num">${num(cmap[k].days_with_data)}</td><td class="r num">${num(cmap[k].record_count)}</td></tr>` : html`<tr><td>${n}</td><td colspan="4" class="faint">没有数据</td></tr>`)}</tbody></table></div>`
          : empty('本地库还是空的', '完成一次同步后，这里会显示每类数据的覆盖范围。', 'data')}
      </section>`);
    this.paintJob(root);
    if (running(ui.job) || (first && flow.step === 'syncing' && flow.jobId === ui.job?.id)) this.poll(root);
  },
};
