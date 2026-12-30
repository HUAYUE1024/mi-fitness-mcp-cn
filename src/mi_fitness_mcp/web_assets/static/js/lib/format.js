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
  outdoor_running: '户外跑',
  indoor_running: '室内跑',
  treadmill: '室内跑',
  walking: '健走',
  outdoor_walking: '户外健走',
  indoor_walking: '室内健走',
  cycling: '骑行',
  outdoor_cycling: '户外骑行',
  indoor_cycling: '室内骑行',
  riding: '骑行',
  outdoor_riding: '户外骑行',
  indoor_riding: '室内骑行',
  strength_training: '力量训练',
  swimming: '游泳',
  pool_swimming: '泳池游泳',
  open_water_swimming: '公开水域游泳',
  hiking: '徒步',
  mountaineering: '登山',
  badminton: '羽毛球',
  basketball: '篮球',
  football: '足球',
  tennis: '网球',
  table_tennis: '乒乓球',
  yoga: '瑜伽',
  pilates: '普拉提',
  jump_rope: '跳绳',
  rope_skipping: '跳绳',
  elliptical: '椭圆机',
  rowing: '划船机',
  skiing: '滑雪',
  skating: '滑冰',
  climbing: '攀岩',
  dance: '舞蹈',
  boxing: '拳击',
  hiit: '间歇训练',
  free_training: '自由训练',
  free_exercise: '自由训练',
  workout: '综合训练',
};
export const sportName = (k) => {
  if (!k) return '运动';
  const norm = String(k).trim().toLowerCase().replace(/[-\s]+/g, '_');
  if (SPORT[norm]) return SPORT[norm];
  if (norm.includes('run')) return '跑步';
  if (norm.includes('walk')) return '健走';
  if (norm.includes('cycl') || norm.includes('rid') || norm.includes('bike')) return '骑行';
  if (norm.includes('swim')) return '游泳';
  if (norm.includes('hike')) return '徒步';
  if (norm.includes('strength')) return '力量训练';
  if (norm.includes('yoga')) return '瑜伽';
  return k;
};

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
