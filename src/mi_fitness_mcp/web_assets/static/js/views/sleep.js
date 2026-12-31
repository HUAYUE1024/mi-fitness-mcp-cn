import { html, raw } from '../lib/dom.js';
import { chart, destroyChartsIn, hypnogram, stack } from '../lib/charts.js';
import { get } from '../lib/api.js';
import { num, duration, hm, weekday } from '../lib/format.js';
import { empty, on } from '../lib/ui.js';
import { COLORS, NAMES } from '../lib/sleep-meta.js';
import { state } from '../state.js';

export { COLORS, NAMES };
const PAGE_SIZE = 60;
const ui = { selected: null, seq: 0, nights: [], visibleCount: PAGE_SIZE };

const nightDate = (s) => s.end_at.slice(0, 10);
const sleepTypeOf = (s) => (s.sleep_type ? s.sleep_type : (s.is_nap === true ? 'nap' : s.is_nap === null ? 'unknown' : 'main'));
const typeLabel = (s) => ({ main: '主睡眠', nap: '小睡', unknown: '分类未知' }[sleepTypeOf(s)] || '主睡眠');

const STAGE_KEYS = ['deep', 'rem', 'light', 'awake'];

function stageSums(stages) {
  const sums = { deep: 0, rem: 0, light: 0, awake: 0 };
  const present = { deep: false, rem: false, light: false, awake: false };
  if (!Array.isArray(stages)) return { sums, present };
  for (const seg of stages) {
    const k = seg?.stage;
    if (k in sums) {
      present[k] = true;
      sums[k] += Number(seg.minutes) || 0;
    }
  }
  return { sums, present };
}

function nightDetailMarkup(sel) {
  const usableStages = sel.stage_mismatch ? [] : (sel.stages || []);
  const hasStages = usableStages.length > 0;
  const { sums, present } = stageSums(usableStages);
  const stageList = STAGE_KEYS.filter((k) => present[k]);
  const label = typeLabel(sel);
  const heading = sleepTypeOf(sel) === 'unknown' ? `${weekday(nightDate(sel))}醒来的睡眠（分类未知）` : `${weekday(nightDate(sel))}醒来的${label}`;
  const emptyTitle = sel.stage_mismatch ? '这一晚分期与总时长不一致' : '这一晚没有分期数据';
  const emptySub = sel.stage_mismatch
    ? '已隐藏异常分期，仅展示净睡与清醒时长，不计入分期占比。'
    : '仅计净睡与清醒时长，不推算深睡或浅睡。';
  return html`
    <div class="card-head"><div><h2>${heading}</h2><p>${sel.start_at.slice(5, 10).replace('-', '/')} ${hm(sel.start_at)} 至 ${hm(sel.end_at)}，总跨度 ${duration(sel.duration_minutes)}</p></div>${sel.sleep_score != null ? html`<span class="chip chip-accent">评分 ${sel.sleep_score}</span>` : html`<span class="chip">${label}</span>`}</div>
    <div id="c-hyp" class="chart">${hasStages ? '' : empty(emptyTitle, emptySub, 'moon')}</div>
    ${stageList.length ? html`<ul class="legend" style="margin-top:16px">${stageList.map((k) =>
      html`<li><i style="background:${raw(COLORS[k])}"></i>${NAMES[k]} <b>${duration(sums[k])}</b></li>`
    )}</ul>` : html`<div class="meta-strip" style="margin-top:12px"><i class="meta-dot" style="--c:var(--c-sleep)" aria-hidden="true"></i><span>净睡 ${duration(sel.time_asleep_minutes)} · 清醒 ${duration(sel.time_awake_minutes)}</span></div>`}`;
}

function renderNightRow(n) {
  let stagesCell;
  if (!n.stage_mismatch && n.stages?.length) {
    const { sums } = stageSums(n.stages);
    stagesCell = raw(stack(STAGE_KEYS.map((k) => ({ label: NAMES[k], value: sums[k], color: COLORS[k] }))));
  } else {
    stagesCell = html`<span class="sleep-unclassified">${n.stage_mismatch ? '分期异常 · 已忽略' : '仅时长 · 无分期'}</span>`;
  }
  return html`<tr data-night="${n.sleep_id}" tabindex="0" ${n.sleep_id === ui.selected ? raw('aria-selected="true"') : ''}>
    <td class="num">${nightDate(n)} <span class="weekday-tag">${weekday(nightDate(n))}</span></td>
    <td><span class="chip">${typeLabel(n)}</span></td>
    <td class="num">${hm(n.start_at)}</td><td class="num">${hm(n.end_at)}</td>
    <td class="r num">${duration(n.time_asleep_minutes)}</td><td class="r num">${num(n.sleep_score)}</td>
    <td>${stagesCell}</td></tr>`;
}

export default {
  id: 'sleep',
  title: '睡眠',
  subtitle: () => '全天净睡眠、主睡眠、分期与作息规律',
  range: true,

  selectNight(root, sleepId) {
    const sel = ui.nights.find((n) => n.sleep_id === sleepId);
    if (!sel) {
      ui.selected = sleepId;
      void this.load(root);
      return;
    }
    if (ui.selected === sel.sleep_id) return;
    ui.selected = sel.sleep_id;
    const panel = root.querySelector('#night-detail');
    if (!panel) {
      void this.load(root);
      return;
    }
    destroyChartsIn(panel);
    panel.innerHTML = String(nightDetailMarkup(sel));
    if (!sel.stage_mismatch && sel.stages?.length) hypnogram(panel.querySelector('#c-hyp'), sel.stages, COLORS, sel.start_at);
    root.querySelectorAll?.('[data-night]').forEach((tr) => {
      if (tr.dataset.night === sel.sleep_id) tr.setAttribute('aria-selected', 'true');
      else tr.removeAttribute('aria-selected');
    });
    const rect = panel.getBoundingClientRect?.();
    if (rect && typeof window !== 'undefined') {
      const wide = (window.innerWidth || 1024) > 980;
      const topPad = wide ? 88 : 12;
      const bottomPad = wide ? 24 : 96;
      if (rect.top < topPad || rect.bottom > (window.innerHeight || 800) - bottomPad) {
        const reduced = globalThis.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
        panel.scrollIntoView?.({ behavior: reduced ? 'auto' : 'smooth', block: 'nearest' });
      }
    }
  },

  cleanup() {
    ui.nights = [];
  },

  init(root) {
    on(root, 'click', '[data-night]', (e, row) => { this.selectNight(root, row.dataset.night); });
    on(root, 'keydown', '[data-night]', (e, row) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        this.selectNight(root, row.dataset.night);
      }
    });
    on(root, 'click', '[data-sleep-more]', () => {
      const prevCount = ui.visibleCount;
      ui.visibleCount += PAGE_SIZE;
      this.paintTimeline(root, prevCount);
    });
  },

  paintTimeline(root, fromIndex = 0) {
    const tbody = root.querySelector?.('#sleep-timeline-body');
    const foot = root.querySelector?.('#sleep-timeline-foot');
    if (!tbody) return;
    const total = ui.nights.length;
    const endIdx = Math.min(total, ui.visibleCount);
    const slice = [];
    for (let i = fromIndex; i < endIdx; i++) {
      slice.push(ui.nights[total - 1 - i]);
    }
    const markup = String(html`${slice.map(renderNightRow)}`);
    if (fromIndex > 0 && typeof tbody.insertAdjacentHTML === 'function') {
      tbody.insertAdjacentHTML('beforeend', markup);
    } else {
      tbody.innerHTML = fromIndex > 0 ? (tbody.innerHTML || '') + markup : markup;
    }
    if (foot) {
      const remaining = total - endIdx;
      foot.innerHTML = remaining > 0
        ? String(html`<button type="button" class="btn btn-sm" data-sleep-more>显示更多（剩余 ${remaining} 条）</button>`)
        : '';
    }
  },

  async load(root) {
    const seq = ++ui.seq;
    const { start, end } = state.range;
    const [list, sum] = await Promise.all([
      get('/api/sleep', { start_date: start, end_date: end, include_naps: true }),
      get('/api/sleep-summary', { start_date: start, end_date: end, include_daily: true }),
    ]);
    if (!root.isConnected || seq !== ui.seq) return;
    const allRows = list.ok && Array.isArray(list.data) ? list.data : [];
    const nights = allRows.filter((n) => sleepTypeOf(n) === 'main');
    const naps = allRows.filter((n) => sleepTypeOf(n) === 'nap');
    const unknowns = allRows.filter((n) => sleepTypeOf(n) === 'unknown');
    ui.nights = allRows;
    ui.visibleCount = PAGE_SIZE;
    if (!allRows.length) {
      destroyChartsIn(root);
      const emptyMsg = !list.ok
        ? list.error
        : '手环需要在睡眠时佩戴，并在小米运动健康里开启睡眠监测；如 App 有记录但未同步，可运行 doctor --diagnose sleep 排查。';
      root.innerHTML = String(html`<section class="card">${empty(list.ok ? '这段时间没有睡眠记录' : '读取失败', emptyMsg, 'moon')}</section>`);
      return;
    }
    const s = sum.ok && sum.data ? sum.data : {};
    const hasTotalDaily = Array.isArray(s.daily_total) && s.daily_total.length > 0;
    const hasMainDaily = Array.isArray(s.daily) && s.daily.length > 0;
    const futureFiltered = Boolean(sum.ok && Array.isArray(s.daily) && !s.daily.length && !hasTotalDaily && allRows.length);
    const sel = allRows.find((n) => n.sleep_id === ui.selected) || nights.at(-1) || allRows.at(-1);
    ui.selected = sel.sleep_id;
    // Empty means no attributable all-day stages, not a request for main-sleep data.
    const share = s.total_stage_share_pct ?? s.stage_share_pct ?? {};
    const shareOrder = ['deep', 'rem', 'light', 'awake'].filter((k) => share[k] != null);
    const avgDisplay = s.avg_total_sleep_minutes ?? s.avg_asleep_minutes;
    const avgFoot = sum.ok
      ? (s.nights ? `主睡眠均值 ${duration(s.avg_asleep_minutes)} · 评分 ${num(s.avg_score)}` : '无主睡眠，仅统计短睡眠/未知')
      : '汇总暂不可用';
    const stageCovText = s.stage_coverage_ratio != null
      ? `分期覆盖 ${num(100 * s.stage_coverage_ratio, 1)}% 的去重时长${s.stage_conflict_minutes ? ` · 冲突 ${num(s.stage_conflict_minutes)} 分钟未归类` : ''}`
      : s.stage_nights != null && s.nights
        ? `分期覆盖 ${s.stage_nights} / ${s.nights} 晚`
        : '仅统计有分期的记录';
    const overlapCount = s.total_overlap_excluded ?? s.overlap_excluded ?? 0;

    destroyChartsIn(root);
    root.innerHTML = String(html`
      <div class="grid g-4">
        ${[
          ['平均全天睡眠', duration(avgDisplay), avgFoot],
          ['主睡眠入睡', s.avg_bedtime || '—', sum.ok ? (s.bedtime_variability_minutes != null ? `波动 ±${num(s.bedtime_variability_minutes)} 分钟` : '无主睡眠记录') : '汇总暂不可用'],
          ['主睡眠起床', s.avg_wake_time || '—', `${s.nights ?? nights.length} 晚有记录${s.total_sleep_days != null ? ` · 全天 ${s.total_sleep_days} 天` : ''}`],
          ['短睡眠/未知', `小睡 ${s.nap_count ?? naps.length} · 未知 ${s.unknown_count ?? unknowns.length}`, `${s.overlap_uncertain_days ? `重叠待核 ${s.overlap_uncertain_days} 天` : `已排除重叠 ${overlapCount} 条`}`],
        ].map(([k, v, f]) => html`<article class="card stat" style="--c:var(--c-sleep)"><span class="stat-name">${k}</span><div class="stat-value"><b class="num" style="font-size:28px">${v}</b></div><div class="stat-foot"><small>${f}</small></div></article>`)}
      </div>

      <section class="card">
        <div class="card-head"><div><h2>每日全天睡眠时长</h2><p>${hasTotalDaily ? '按设备本地醒来日汇总（含主睡眠、小睡及分类未知）' : hasMainDaily ? '按醒来日统计' : futureFiltered ? '汇总已按当前报表时区截止至今日，以下展示原始记录（请核对时区设置）' : '原始记录，未合并'}${overlapCount ? ` · 已排除 ${overlapCount} 条重叠记录` : ''} · 虚线为 8 小时</p></div></div>
        <div id="c-dur"></div>
      </section>

      <div class="grid g-main">
        <section class="card" id="night-detail">${nightDetailMarkup(sel)}</section>
        <section class="card">
          <div class="card-head"><div><h2>分期占比（含清醒）</h2><p>${stageCovText}</p></div></div>
          ${shareOrder.length ? html`
            ${raw(stack(shareOrder.map((k) => ({ label: NAMES[k], value: share[k], color: COLORS[k] }))))}
            <div class="rows" style="margin-top:18px">${shareOrder.map((k) => html`<div><span class="k" style="display:flex;align-items:center;gap:8px"><i style="width:9px;height:9px;border-radius:3px;background:${raw(COLORS[k])}"></i>${NAMES[k]}</span><span class="v">${share[k]}%</span></div>`)}</div>`
            : empty(sum.ok ? '暂无分期数据' : '汇总读取失败', sum.ok ? '缺少分期的记录不计为 0 分钟深睡/浅睡/REM。' : sum.error, 'moon')}
        </section>
      </div>

      <section class="card">
        <div class="card-head"><div><h2>完整睡眠时间线</h2><p>包含主睡眠、小睡及分类未知记录（共 ${allRows.length} 条），点击或按回车查看分期</p></div></div>
        <div class="table-wrap"><table class="table"><thead><tr><th>醒来日期</th><th>类型</th><th>入睡</th><th>起床</th><th class="r">睡着时长</th><th class="r">评分</th><th style="width:26%">分期</th></tr></thead>
          <tbody id="sleep-timeline-body"></tbody></table></div>
        <div id="sleep-timeline-foot" style="display:flex;justify-content:center;margin-top:14px"></div>
      </section>
    `);
    this.paintTimeline(root);

    const durPoints = hasTotalDaily ? s.daily_total : hasMainDaily ? s.daily : allRows.map((n) => ({ date: nightDate(n), value: n.time_asleep_minutes }));
    chart(root.querySelector('#c-dur'), durPoints, {
      type: 'bar', color: 'var(--c-sleep)', ref: 480, height: 240, label: '每日全天睡眠时长', fmt: (v) => duration(v),
      dailyRange: (hasTotalDaily || hasMainDaily) ? { start, end } : null,
    });
    if (!sel.stage_mismatch && sel.stages?.length) hypnogram(root.querySelector('#c-hyp'), sel.stages, COLORS, sel.start_at);
  },
};
