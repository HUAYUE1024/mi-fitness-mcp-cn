import { addDays, parseDay, todayStr, ymd } from './lib/format.js';

const RANGE_KEY = 'mi_fitness_range';
export const PRESETS = [
  ['7', '7 天'],
  ['30', '30 天'],
  ['90', '90 天'],
  ['month', '本月'],
  ['year', '今年'],
];

function compute(preset) {
  const end = todayStr();
  if (preset === 'month') return { start: end.slice(0, 8) + '01', end, preset };
  if (preset === 'year') return { start: end.slice(0, 5) + '01-01', end, preset };
  return { start: addDays(end, -(Number(preset) - 1)), end, preset };
}

function normalizeRange(value) {
  const { preset, start, end } = value ?? {};
  if (PRESETS.some(([id]) => id === preset)) return compute(preset);
  const valid = (day) => typeof day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(day) && ymd(parseDay(day)) === day;
  if ((!preset || preset === 'custom') && valid(start) && valid(end) && start <= end) {
    return { start, end, preset: 'custom' };
  }
  return compute('30');
}

const saved = (() => {
  try { return JSON.parse(localStorage.getItem(RANGE_KEY)); } catch { return null; }
})();

export const state = {
  range: normalizeRange(saved),
  status: null,
  coverage: [],
  firstSync: null,
  nextTrendMetric: null,
};

const subs = new Set();
export const subscribe = (fn) => { subs.add(fn); return () => subs.delete(fn); };

export function setRange(next, { notify = true } = {}) {
  state.range = normalizeRange(next);
  try { localStorage.setItem(RANGE_KEY, JSON.stringify(state.range)); } catch { /* keep the current range */ }
  if (notify) subs.forEach((fn) => fn(state.range));
}

export const clampDay = (d) => (d > todayStr() ? todayStr() : d);
export { ymd };
