export const num = (v, d = 0) =>
  v == null || Number.isNaN(Number(v))
    ? '—'
    : Number(v).toLocaleString('zh-CN', { minimumFractionDigits: d, maximumFractionDigits: d });

const pad = (n) => String(n).padStart(2, '0');
export const ymd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
export const parseDay = (s) => {
  const [y, m, d] = s.slice(0, 10).split('-').map(Number);
  return new Date(y, m - 1, d);
};
let reportingZone = 'UTC';
export function setReportingZone(zone) {
  reportingZone = zone || 'UTC';
}
export function todayStr(now = new Date()) {
  // Format a calendar date, not a UTC instant converted by the browser's own zone.
  return new Intl.DateTimeFormat('sv-SE', { timeZone: reportingZone }).format(now);
}
export const addDays = (s, n) => {
  const d = parseDay(s);
  d.setDate(d.getDate() + n);
  return ymd(d);
};
export const daysBetween = (a, b) => Math.round((parseDay(b) - parseDay(a)) / 86400000);

const WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
export const weekday = (s) => WEEK[parseDay(s).getDay()];
export const weekdayShort = (s) => WEEK[parseDay(s).getDay()].slice(1);
export const mdLabel = (s) => `${Number(s.slice(5, 7))}月${Number(s.slice(8, 10))}日`;
export const shortDate = (s) => `${Number(s.slice(5, 7))}/${Number(s.slice(8, 10))}`;
export const hm = (iso) => (iso ? iso.slice(11, 16) : '—');

export function duration(min) {
  if (min == null) return '—';
  const total = Math.round(min);
  const h = Math.floor(total / 60);
  const m = total % 60;
  return h ? `${h} 小时 ${pad(m)} 分` : `${m} 分`;
}

export const pace = (secPerKm) => {
  if (!secPerKm) return '—';
  const total = Math.round(secPerKm);
  return `${Math.floor(total / 60)}'${pad(total % 60)}"`;
};

const SPORT = {
  running: '跑步',
  walking: '步行',
  cycling: '骑行',
  strength_training: '力量训练',
  swimming: '游泳',
  hiking: '徒步',
  yoga: '瑜伽',
  workout: '其他运动',
};
export const sportName = (k) => SPORT[k] || k;

const SUPPRESSION = {
  day_not_closed: '当天尚未结束，暂不比较',
  no_closed_days: '当天尚未结束，暂不比较',
  upload_grace: '处于设备补传宽限期，暂不比较',
  insufficient_coverage: '覆盖不足，未计算变化率',
  future_days: '包含未来日期，暂不比较',
  zero_baseline: '上期基线为零，不计算百分比',
  unequal_observation_days: '两期观测天数相差较大，隐藏变化率',
  insufficient_observations: '本期观测天数不足',
  insufficient_baseline: '历史基线天数不足',
  needs_repeated_deviation: '仅单日偏离，未触发趋势提醒',
};
export const suppressionHint = (code) => (code ? SUPPRESSION[code] || '' : '');

export const mean = (xs) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null);
