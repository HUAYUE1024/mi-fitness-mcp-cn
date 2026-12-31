import { html, raw } from '../lib/dom.js';
import { get, downloadFile } from '../lib/api.js';
import { num, duration, hm, sportName, pace } from '../lib/format.js';
import { empty, seg, on, toast, busy } from '../lib/ui.js';
import { icon } from '../lib/icons.js';
import { state } from '../state.js';

const lvl = { low: '低', medium: '中', high: '高' };
const T = (s, dupKeys) => {
  if (!s) return '—';
  const str = String(s);
  const head = str.slice(0, 16).replace('T', ' ');
  if (dupKeys?.has(head) && str.length > 19) {
    return `${head} (${str.slice(19)})`;
  }
  return head;
};

const fmtUnit = (v, unit, digits = 0) => (v == null ? '—' : `${num(v, digits)}${unit}`);

const SETS = {
  daily_activity: { label: '每日活动', path: '/api/summary', cols: [['date', '日期'], ['steps', '步数', (v) => num(v), 'r'], ['distance_m', '距离', (v) => (v == null ? '—' : `${num(v / 1000, 2)} 公里`), 'r'], ['active_kcal', '活动消耗', (v) => fmtUnit(v, ' kcal'), 'r']] },
  activity_samples: { label: '日内活动', path: '/api/activity-samples', params: { granularity: '30m', include_total: false }, limit: 400, cols: [['bucket_start', '时段', T], ['steps', '步数', (v) => num(v), 'r'], ['distance_m', '距离', (v) => (v == null ? '—' : `${num(v / 1000, 2)} 公里`), 'r'], ['active_kcal', '活动消耗', (v) => fmtUnit(v, ' kcal', 1), 'r'], ['sample_minutes', '有效分钟', (v) => fmtUnit(v, ' 分'), 'r']] },
  heart_rate: { label: '心率', path: '/api/heart-rate', limit: 400, cols: [['timestamp', '时间', T], ['bpm', '心率', (v) => fmtUnit(v, ' bpm'), 'r'], ['sample_type', '类型', (v) => ({ resting: '静息', passive: '被动', active: '主动', workout: '运动' }[v] || v || '—')]] },
  sleep: { label: '睡眠', path: '/api/sleep', params: { include_naps: true, include_stages: false }, limit: 500, cols: [['start_at', '入睡', T], ['end_at', '起床', (v) => hm(v)], ['is_nap', '类型', (v) => (v === true ? html`<span class="chip">小睡</span>` : v === null ? html`<span class="chip">分类未知</span>` : '主睡眠')], ['time_asleep_minutes', '睡着时长', duration, 'r'], ['time_awake_minutes', '清醒', (v) => fmtUnit(v, ' 分'), 'r'], ['sleep_score', '评分', (v) => num(v), 'r']] },
  workouts: { label: '运动', path: '/api/workouts', cols: [['start_at', '开始', T], ['activity_type', '类型', sportName], ['duration_minutes', '时长', (v) => fmtUnit(v, ' 分'), 'r'], ['distance_m', '距离', (v) => (v != null ? `${num(v / 1000, 2)} 公里` : '—'), 'r'], ['calories_kcal', '消耗', (v) => (v != null ? `${num(v, 2)} kcal` : '—'), 'r'], ['avg_heart_rate_bpm', '平均心率', (v) => num(v), 'r'], ['avg_pace_sec_per_km', '配速', pace, 'r']] },
  body_measurements: { label: '体成分', path: '/api/body-measurements', cols: [['timestamp', '时间', T], ['weight_kg', '体重', (v) => fmtUnit(v, ' kg', 1), 'r'], ['bmi', 'BMI', (v) => num(v, 1), 'r'], ['body_fat_pct', '体脂率', (v) => fmtUnit(v, '%', 1), 'r'], ['muscle_mass_kg', '肌肉量', (v) => fmtUnit(v, ' kg', 1), 'r'], ['water_pct', '水分', (v) => fmtUnit(v, '%', 1), 'r']] },
  spo2: { label: '血氧', path: '/api/spo2', limit: 400, cols: [['timestamp', '时间', T], ['spo2_pct', '血氧', (v) => fmtUnit(v, '%'), 'r']] },
  stress: { label: '压力', path: '/api/stress', limit: 400, cols: [['timestamp', '时间', T], ['stress_score', '压力分', (v) => num(v), 'r'], ['level', '等级', (v) => lvl[v] || v || '—']] },
  abnormal_heart_beat: { label: '异常心跳', path: '/api/abnormal-heart-beat', limit: 500, cols: [['start_at', '开始', T], ['end_at', '结束', (v) => hm(v)], ['duration_seconds', '持续', (v) => fmtUnit(v, ' 秒'), 'r']] },
};
const ui = { type: 'daily_activity', seq: 0, scrollLeft: 0 };

export default {
  id: 'data',
  title: '数据',
  subtitle: () => '浏览本地库中的原始记录并导出',
  range: true,

  init(root) {
    on(root, 'click', '[data-seg]', (e, b) => {
      const next = b.dataset.seg;
      if (!next || next === ui.type) return;
      const scroller = root.querySelector?.('.seg-scroll');
      if (scroller) ui.scrollLeft = scroller.scrollLeft || 0;
      ui.type = next;
      this.load(root, { restoreFocus: true });
    });
    on(root, 'click', '[data-export]', (e, b) => busy(b, async () => {
      const { start, end } = state.range, fmt = b.dataset.export;
      try {
        const saved = await downloadFile('/api/export', { data_type: ui.type, start_date: start, end_date: end, format: fmt }, `mi_fitness_${ui.type}_${start}_${end}.${fmt}`);
        if (saved) toast('文件已生成', 'ok', '导出完成');
      } catch (err) { toast(String(err.message || err), 'error', '导出失败'); }
    }));
  },

  async load(root, { restoreFocus = false } = {}) {
    const seq = ++ui.seq;
    const type = ui.type;
    const set = SETS[type];
    const { start, end } = state.range;
    const res = await get(set.path, { start_date: start, end_date: end, limit: set.limit, ...(set.params || {}) });
    if (!root.isConnected || seq !== ui.seq) return;
    const rows = res.ok && Array.isArray(res.data) ? res.data : [];
    const shown = rows.slice(type === 'heart_rate' || type === 'spo2' || type === 'stress' ? -set.limit : 0);
    const previewCap = 500;
    const clippedByPreview = !set.limit && shown.length > previewCap;
    const rawResp = res.raw && typeof res.raw === 'object' ? res.raw : null;
    const hasMoreFlag = rawResp && typeof rawResp.has_more === 'boolean' ? rawResp.has_more : null;
    const totalAvailable = rawResp && typeof rawResp.total_available === 'number' ? rawResp.total_available : null;
    const isTruncated = hasMoreFlag !== null ? hasMoreFlag : Boolean(set.limit && rows.length >= set.limit);

    // Detect DST fall-back duplicate local timestamps (same YYYY-MM-DD HH:MM with different offsets).
    const seenOffsets = new Map();
    const dupTimeHeads = new Set();
    for (const row of shown.slice(0, previewCap)) {
      const ts = row[set.cols[0][0]];
      if (typeof ts === 'string' && ts.length > 19) {
        const head = ts.slice(0, 16).replace('T', ' ');
        const off = ts.slice(19);
        const prev = seenOffsets.get(head);
        if (prev && prev !== off) dupTimeHeads.add(head);
        else seenOffsets.set(head, off);
      }
    }

    const metaText = (() => {
      if (!rows.length) return '';
      if (type === 'activity_samples') {
        if (isTruncated) {
          const totalLabel = totalAvailable != null ? ` / 共 ${num(totalAvailable)} 个 30 分钟时段` : '';
          return `已展示前 ${num(rows.length)} 条${totalLabel}；导出文件包含完整 1 分钟原始明细`;
        }
        return `共 ${num(rows.length)} 个 30 分钟时段（导出文件包含完整 1 分钟原始明细）`;
      }
      if (isTruncated) {
        const totalLabel = totalAvailable != null ? `（共 ${num(totalAvailable)} 条）` : '';
        return `已展示最早的 ${num(rows.length)} 条${totalLabel}，导出文件包含全部`;
      }
      if (clippedByPreview) {
        return `共 ${num(rows.length)} 条，页面仅预览前 ${previewCap} 条，导出文件包含全部`;
      }
      return `共 ${num(rows.length)} 条`;
    })();

    root.innerHTML = String(html`
      <section class="card">
        <div class="card-head">
          <div class="seg-scroll">${seg(Object.entries(SETS).map(([k, v]) => [k, v.label]), type, 'data-seg', '数据类型')}</div>
          <div class="btn-row"><button class="btn btn-sm" data-export="csv">${raw(icon('download'))}导出 CSV</button><button class="btn btn-sm" data-export="json">${raw(icon('code'))}JSON</button></div>
        </div>
        <div class="data-meta-bar">
          ${rows.length ? html`<div class="meta-strip" role="status"><i class="meta-dot" aria-hidden="true"></i><span>${metaText}</span></div>` : ''}
          <span class="data-hint">支持文件选择器的浏览器可边下载边写入；大范围导出也可使用命令行。</span>
        </div>
        ${rows.length ? html`
          <div class="table-wrap"><table class="table"><thead><tr>${set.cols.map((c) => html`<th class="${c[3] || ''}">${c[1]}</th>`)}</tr></thead>
            <tbody>${shown.slice(0, previewCap).map((row) => html`<tr>${set.cols.map((c) => html`<td class="${c[3] || ''} ${c[3] === 'r' ? 'num' : ''}">${c[2] ? (c[2] === T ? T(row[c[0]], dupTimeHeads) : c[2](row[c[0]])) : row[c[0]] ?? '—'}</td>`)}</tr>`)}</tbody></table></div>`
          : empty(res.ok ? '这段时间没有记录' : '读取失败', res.ok ? '换一个日期范围，或先同步数据。' : res.error, res.ok ? 'empty' : 'alert')}
      </section>
      <details class="card maintenance">
        <summary>本地库检查、备份与恢复</summary>
        <p class="muted">在数据库所在电脑运行，替换示例路径。检查完整性与睡眠、运动的疑似重复时段，不删除记录。</p>
        <pre>mi-fitness-mcp database check --source "health.db"
mi-fitness-mcp database backup --source "health.db" --output "backup.db"
mi-fitness-mcp database restore --source "backup.db" --output "restored.db"</pre>
        <p class="muted">包含所有账号的健康表及同步游标，不含 API 密钥。文件未加密，请妥善保管。恢复只创建新库，不覆盖或自动切换。</p>
      </details>`);
    const scroller = root.querySelector?.('.seg-scroll');
    if (scroller && ui.scrollLeft) scroller.scrollLeft = ui.scrollLeft;
    const activeBtn = root.querySelector?.(`[data-seg="${type}"]`);
    if (activeBtn) {
      activeBtn.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
      if (restoreFocus) activeBtn.focus?.({ preventScroll: true });
    }
  },
};
