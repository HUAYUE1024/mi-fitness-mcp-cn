import { html, raw } from '../lib/dom.js';
import { chart, destroyChartsIn, hypnogram, stack } from '../lib/charts.js';
import { get } from '../lib/api.js';
import { num, duration, hm, weekday } from '../lib/format.js';
import { empty, on } from '../lib/ui.js';
import { COLORS, NAMES } from '../lib/sleep-meta.js';
import { state } from '../state.js';

export { COLORS, NAMES };
const ui = { selected: null, seq: 0, nights: [] };

const nightDate = (s) => s.end_at.slice(0, 10);

function nightDetailMarkup(sel) {
  const hasStages = Boolean(sel.stages?.length);
  const stageList = ['deep', 'rem', 'light', 'awake'].filter((k) => sel.stages?.some((x) => x.stage === k));
  return html`
    <div class="card-head"><div><h2>${weekday(nightDate(sel))}醒来的睡眠</h2><p>${sel.start_at.slice(5, 10).replace('-', '/')} ${hm(sel.start_at)} 至 ${hm(sel.end_at)}，总跨度 ${duration(sel.duration_minutes)}</p></div>${sel.sleep_score != null ? html`<span class="chip chip-accent">评分 ${sel.sleep_score}</span>` : ''}</div>
    <div id="c-hyp" class="chart">${hasStages ? '' : empty('这一晚没有分期数据', '仅计净睡与清醒时长，不推算深睡或浅睡。', 'moon')}</div>
    ${stageList.length ? html`<ul class="legend" style="margin-top:16px">${stageList.map((k) => {
      const m = sel.stages.filter((x) => x.stage === k).reduce((a, x) => a + x.minutes, 0);
      return html`<li><i style="background:${raw(COLORS[k])}"></i>${NAMES[k]} <b>${duration(m)}</b></li>`;
    })}</ul>` : html`<div class="meta-strip" style="margin-top:12px"><i class="meta-dot" style="--c:var(--c-sleep)" aria-hidden="true"></i><span>净睡 ${duration(sel.time_asleep_minutes)} · 清醒 ${duration(sel.time_awake_minutes)}</span></div>`}`;
}

export default {
  id: 'sleep',
  title: '睡眠',
  subtitle: () => '时长、分期与作息规律',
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
    if (sel.stages?.length) hypnogram(panel.querySelector('#c-hyp'), sel.stages, COLORS, sel.start_at);
    root.querySelectorAll?.('[data-night]').forEach((tr) => {
      if (tr.dataset.night === sel.sleep_id) tr.setAttribute('aria-selected', 'true');
      else tr.removeAttribute('aria-selected');
    });
  },

  init(root) {
    on(root, 'click', '[data-night]', (e, row) => { this.selectNight(root, row.dataset.night); });
    on(root, 'keydown', '[data-night]', (e, row) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        this.selectNight(root, row.dataset.night);
      }
    });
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
    const nights = allRows.filter((n) => !n.is_nap);
    const naps = allRows.filter((n) => n.is_nap);
    ui.nights = nights;
    if (!nights.length) {
      destroyChartsIn(root);
      const emptyMsg = !list.ok
        ? list.error
        : naps.length
          ? `当前范围仅有 ${naps.length} 条小睡记录，可在「数据」页查看；若刚醒来未看到昨晚主睡眠，请核对报表时区设置。`
          : '手环需要在睡眠时佩戴，并在小米运动健康里开启睡眠监测；如 App 有记录但未同步，可运行 doctor --diagnose sleep 排查。';
      root.innerHTML = String(html`<section class="card">${empty(list.ok ? '这段时间没有夜间主睡眠记录' : '读取失败', emptyMsg, 'moon')}</section>`);
      return;
    }
    const s = sum.ok && sum.data ? sum.data : {};
    const futureFiltered = Boolean(sum.ok && Array.isArray(s.daily) && !s.daily.length && nights.length);
    const sel = nights.find((n) => n.sleep_id === ui.selected) || nights.at(-1);
    ui.selected = sel.sleep_id;
    const share = s.stage_share_pct || {};
    const shareOrder = ['deep', 'rem', 'light', 'awake'].filter((k) => share[k] != null);

    destroyChartsIn(root);
    root.innerHTML = String(html`
      <div class="grid g-4">
        ${[
          ['平均睡眠', duration(s.avg_asleep_minutes), sum.ok ? `平均评分 ${num(s.avg_score)}` : '汇总暂不可用'],
          ['平均入睡', s.avg_bedtime || '—', sum.ok ? `波动 ±${num(s.bedtime_variability_minutes)} 分钟` : '汇总暂不可用'],
          ['平均起床', s.avg_wake_time || '—', `${s.nights ?? nights.length} 晚有记录`],
          ['睡眠不足', sum.ok ? `${s.short_nights_under_6h ?? 0} 晚` : '—', '少于 6 小时'],
        ].map(([k, v, f]) => html`<article class="card stat" style="--c:var(--c-sleep)"><span class="stat-name">${k}</span><div class="stat-value"><b class="num" style="font-size:28px">${v}</b></div><div class="stat-foot"><small>${f}</small></div></article>`)}
      </div>

      <section class="card">
        <div class="card-head"><div><h2>每晚睡眠时长</h2><p>${s.daily?.length ? '按醒来日统计' : futureFiltered ? '汇总已按当前报表时区截止至今日，以下展示原始记录（请核对时区设置）' : '原始记录，未合并'}${s.overlap_excluded ? ` · 已排除 ${s.overlap_excluded} 条重叠记录` : ''} · 虚线为 8 小时</p></div></div>
        <div id="c-dur"></div>
      </section>

      <div class="grid g-main">
        <section class="card" id="night-detail">${nightDetailMarkup(sel)}</section>
        <section class="card">
          <div class="card-head"><div><h2>分期占比（含清醒）</h2><p>${s.stage_nights != null ? `分期覆盖 ${s.stage_nights} / ${s.nights} 晚` : '仅统计有分期的记录'}</p></div></div>
          ${shareOrder.length ? html`
            ${raw(stack(shareOrder.map((k) => ({ label: NAMES[k], value: share[k], color: COLORS[k] }))))}
            <div class="rows" style="margin-top:18px">${shareOrder.map((k) => html`<div><span class="k" style="display:flex;align-items:center;gap:8px"><i style="width:9px;height:9px;border-radius:3px;background:${raw(COLORS[k])}"></i>${NAMES[k]}</span><span class="v">${share[k]}%</span></div>`)}</div>`
            : empty(sum.ok ? '暂无分期数据' : '汇总读取失败', sum.ok ? '' : sum.error, 'moon')}
        </section>
      </div>

      <section class="card">
        <div class="card-head"><div><h2>逐晚记录</h2><p>保留各来源明细，点击或按回车查看分期</p></div></div>
        <div class="table-wrap"><table class="table"><thead><tr><th>醒来日期</th><th>入睡</th><th>起床</th><th class="r">睡着时长</th><th class="r">评分</th><th style="width:28%">分期</th></tr></thead>
          <tbody>${[...nights].reverse().map((n) => html`<tr data-night="${n.sleep_id}" tabindex="0" ${n.sleep_id === sel.sleep_id ? raw('aria-selected="true"') : ''}>
            <td class="num">${nightDate(n)} <span class="weekday-tag">${weekday(nightDate(n))}</span></td><td class="num">${hm(n.start_at)}</td><td class="num">${hm(n.end_at)}</td>
            <td class="r num">${duration(n.time_asleep_minutes)}</td><td class="r num">${num(n.sleep_score)}</td>
            <td>${n.stages?.length ? raw(stack(['deep', 'rem', 'light', 'awake'].map((k) => ({ label: NAMES[k], value: n.stages.filter((x) => x.stage === k).reduce((a, x) => a + x.minutes, 0), color: COLORS[k] })))) : html`<span class="sleep-unclassified">仅时长 · 无分期</span>`}</td></tr>`)}</tbody></table></div>
      </section>
    `);

    const durPoints = s.daily?.length ? s.daily : nights.map((n) => ({ date: nightDate(n), value: n.time_asleep_minutes }));
    chart(root.querySelector('#c-dur'), durPoints, {
      type: 'bar', color: 'var(--c-sleep)', ref: 480, height: 240, label: '每晚睡眠时长', fmt: (v) => duration(v),
      dailyRange: s.daily?.length ? { start, end } : null,
    });
    if (sel.stages?.length) hypnogram(root.querySelector('#c-hyp'), sel.stages, COLORS, sel.start_at);
  },
};
