import { html, mount } from './lib/dom.js';
import { destroyChartsIn } from './lib/charts.js';
import { icon } from './lib/icons.js';
import {
  clearAssetReloadGuard,
  clearCache,
  get,
  getKey,
  handleAssetVersionMismatch,
  onAssetVersionMismatch,
  onResponse,
  setKey,
  unlockFromFragment,
} from './lib/api.js';
import { setReportingZone, todayStr } from './lib/format.js';
import { seg, on, skeleton, toast } from './lib/ui.js';
import { state, setRange, subscribe, PRESETS } from './state.js';

const NAV = [
  ['overview', 'overview', '总览', true],
  ['trends', 'trend', '趋势', true],
  ['sleep', 'moon', '睡眠', true],
  ['insights', 'insight', '洞察', true],
  ['data', 'data', '数据', true],
  ['sync', 'sync', '同步', false],
  ['access', 'key', '接入', false],
];
const LOADERS = {
  overview: () => import('./views/overview.js'),
  trends: () => import('./views/trends.js'),
  sleep: () => import('./views/sleep.js'),
  insights: () => import('./views/insights.js'),
  data: () => import('./views/data.js'),
  sync: () => import('./views/sync.js'),
  access: () => import('./views/access.js'),
};
const VIEW_CACHE = new Map();
const STATUS_DEPENDENT = new Set(['insights', 'sync']);
let current = null;
let token = 0;
let statusSeq = 0;
let lastAuthToast = -Infinity;
let lastIdentity = null;

const $ = (s) => document.querySelector(s);

function routeId() {
  const raw = location.hash.slice(1) || 'overview';
  return LOADERS[raw] ? raw : 'overview';
}

async function loadViewModule(id) {
  const key = LOADERS[id] ? id : 'overview';
  if (VIEW_CACHE.has(key)) return VIEW_CACHE.get(key);
  const mod = await LOADERS[key]();
  const view = mod.default;
  VIEW_CACHE.set(key, view);
  return view;
}

function syncThemeChrome(theme) {
  const isDark = theme === 'dark';
  const btn = $('[data-theme-toggle]');
  btn?.setAttribute?.('aria-pressed', String(isDark));
  btn?.setAttribute?.('aria-label', isDark ? '切换为浅色主题' : '切换为深色主题');
  const color = isDark ? '#0b0e18' : '#eff2f8';
  document.querySelectorAll?.('meta[name="theme-color"]').forEach((m) => m.setAttribute?.('content', color));
}

const LOGO_URL = new URL('../logo.svg', import.meta.url).pathname;
let assetReloadNotified = false;

onAssetVersionMismatch(() => {
  VIEW_CACHE.clear();
  if (!assetReloadNotified) {
    assetReloadNotified = true;
    toast('检测到新版前端资源，正在尝试刷新。如未更新请手动刷新页面。', 'info', '页面版本已更新');
  }
});

function renderShell() {
  const initialIdx = Math.max(0, NAV.findIndex(([id]) => id === routeId()));
  mount($('#app'), html`
    <header class="mast">
      <a class="brand" href="#overview" aria-label="Mi Fitness 首页"><img src="${LOGO_URL}" width="38" height="38" alt="">Mi Fitness</a>
      <nav class="dock glass" aria-label="主导航" style="--active:${initialIdx}">
        ${NAV.map(([id, ic, title]) => html`<a href="#${id}" data-nav="${id}">${icon(ic)}<span>${title}</span></a>`)}
      </nav>
      <div class="utilities">
        <a class="source" id="source" href="#sync"><i class="dot"></i><b>检测中</b><span class="sr-only"></span></a>
        <button class="topbar-theme glass" type="button" data-theme-toggle aria-label="切换明暗主题">${icon('moon')}${icon('sun')}</button>
      </div>
    </header>
    <header class="topbar">
      <div class="page-title"><h1 id="title"></h1><p id="subtitle"></p></div>
      <div class="topbar-tools" id="tools"></div>
    </header>
    <main><div class="view" id="view" tabindex="-1"></div></main>
    <dialog class="dates glass" id="dates" aria-labelledby="dates-title">
      <form method="dialog">
        <h2 id="dates-title">自定义日期范围</h2>
        <div class="field"><label for="r-start">开始日期</label><input class="input" type="date" id="r-start" required max="9999-12-31"></div>
        <div class="field"><label for="r-end">结束日期</label><input class="input" type="date" id="r-end" required max="9999-12-31"></div>
        <div class="actions"><button type="button" class="btn" id="cancel-dates">取消</button><button class="btn btn-primary" value="apply">应用范围</button></div>
      </form>
    </dialog>`);
  mount($('#tools'), seg([...PRESETS, ['custom', '自定义']], '', 'data-preset', '日期范围'));
  syncThemeChrome(document.documentElement?.dataset?.theme || 'dark');
}

function renderTools(view) {
  $('#tools').hidden = !view.range;
  const buttons = document.querySelectorAll('[data-preset]');
  buttons.forEach((b, i) => {
    const active = state.range.preset === b.dataset.preset;
    b.setAttribute('aria-pressed', String(active));
    if (active) b.parentElement?.style?.setProperty('--active', i);
  });
}

let calendarRefreshing = false;

function refreshCalendar(force = false) {
  const forced = force === true;
  const { preset, end } = state.range;
  if ((!forced && document.hidden) || preset === 'custom' || end === todayStr()) return;
  clearCache();
  // Login and sync own their in-flight forms; only date-driven views need to reload.
  calendarRefreshing = true;
  try {
    setRange({ preset }, { notify: !!current?.range });
  } finally {
    calendarRefreshing = false;
  }
}

let booted = false;

async function paintStatus() {
  const seq = ++statusSeq;
  const reqKey = getKey();
  const res = await get('/api/status', { deep: false }).catch(() => ({
    ok: false, status: 0, data: null, error: '无法读取连接状态',
  }));
  if (seq !== statusSeq) return;
  const previousMode = lastIdentity?.mode ?? state.status?.mode;
  const previousUserId = lastIdentity?.userId ?? state.status?.user_id;
  state.status = res.data;
  state.statusOk = Boolean(res.ok);
  state.statusStatus = res.status;
  state.statusError = res.error;
  state.statusKey = reqKey;
  state.statusAt = Date.now();
  const s = res.data || {};
  if (res.ok) lastIdentity = { mode: s.mode, userId: s.user_id };
  if (s.timezone) {
    setReportingZone(s.timezone);
    refreshCalendar(true);
  }
  const box = $('#source');
  if (!box) return;
  const authBlocked = !res.ok && (res.status === 401 || res.status === 403);
  if (authBlocked && res.status === 401) {
    const sessRes = await get('/api/auth/session').catch(() => null);
    if (seq !== statusSeq) return;
    const sess = sessRes?.ok ? sessRes.raw : null;
    if (sess?.unlocked && sess?.stale_api_key && getKey()) {
      setKey('');
      return paintStatus();
    }
    if (sess?.can_unlock && !sess?.unlocked && routeId() !== 'access') {
      if (booted) {
        location.hash = '#access';
      } else {
        history.replaceState?.(null, '', '#access');
      }
    }
  }
  const demo = res.ok && s.mode === 'demo';
  const unconfigured = res.ok && s.mode === 'not_configured';
  const ok = res.ok && s.connected;
  const configuredIdle = res.ok && !demo && !unconfigured && !ok;
  const dotState = authBlocked || unconfigured ? 'warn' : !res.ok ? 'off' : demo ? 'demo' : ok ? 'ok' : 'idle';
  const label = authBlocked ? (res.status === 401 ? '需要解锁' : '需要密钥') : !res.ok ? '后端离线' : demo ? '演示数据' : ok ? '已连接小米云' : unconfigured ? '未配置账号' : '已配置';
  const detail = authBlocked
    ? (res.error || '请到接入页解锁本机会话或设置访问密钥')
    : !res.ok ? res.error
    : demo ? '合成数据，非真实记录'
    : configuredIdle ? (s.user_id ? `账号 ${s.user_id}，等待云端同步` : '已配置账号')
    : s.user_id ? `账号 ${s.user_id}` : '运行 setup 或扫码登录';
  box.setAttribute?.('href', authBlocked || unconfigured ? '#access' : '#sync');
  box.querySelector('.dot').dataset.state = dotState;
  box.querySelector('b').textContent = label;
  box.querySelector('span').textContent = detail;
  const identityChanged = (previousMode !== undefined && s.mode !== previousMode)
    || (previousUserId !== undefined && s.user_id !== previousUserId)
    || (demo && previousMode !== 'demo');
  if (res.ok && identityChanged && STATUS_DEPENDENT.has(current?.id)) void route();
}

async function show(id) {
  const prevView = current;
  const preserveScroll = calendarRefreshing;
  const mine = ++token;
  let view;
  try {
    view = await loadViewModule(id);
  } catch (err) {
    if (mine !== token) return;
    console.error(err);
    VIEW_CACHE.delete(id);
    if (handleAssetVersionMismatch('chunk-reload')) return;
    prevView?.cleanup?.();
    current = null;
    state.view = null;
    const oldBox = $('#view');
    if (oldBox) {
      destroyChartsIn(oldBox);
      const box = oldBox.cloneNode ? oldBox.cloneNode(false) : oldBox;
      if (box !== oldBox) oldBox.replaceWith(box);
      mount(box, html`<div class="card"><div class="empty"><b>页面模块加载失败</b><p>检测到前端版本可能已升级，请手动刷新页面后重试。（${String(err.message || err)}）</p><button type="button" class="btn btn-sm" data-retry-view>刷新页面</button></div></div>`);
      box.querySelector?.('[data-retry-view]')?.addEventListener('click', () => { clearAssetReloadGuard(); location.reload(); });
    }
    return;
  }
  if (mine !== token) return;
  prevView?.cleanup?.();
  current = view;
  state.view = view.id;
  document.title = `${view.title} · Mi Fitness`;
  $('#title').textContent = view.id === 'overview' ? '健康总览' : view.title;
  const baseSub = view.subtitle(state.range);
  const customTag = view.range && view.id !== 'overview' && state.range.preset === 'custom'
    ? ` · ${state.range.start} 至 ${state.range.end}` : '';
  $('#subtitle').textContent = baseSub + customTag;
  document.querySelectorAll('[data-nav]').forEach((a, i) => {
    if (a.dataset.nav === view.id) {
      a.setAttribute('aria-current', 'page');
      a.parentElement?.style?.setProperty('--active', i);
    } else a.removeAttribute('aria-current');
  });
  renderTools(view);

  // 每次切换换一个全新的容器：先销毁旧图表实例并释放监听，避免内存泄漏
  const old = $('#view');
  destroyChartsIn(old);
  const fresh = old.cloneNode(false);
  old.replaceWith(fresh);
  mount(fresh, html`<div class="grid g-4">${[1, 2, 3, 4].map(() => skeleton(132))}</div>${skeleton(300)}`);
  try {
    view.init?.(fresh);
    await view.load(fresh);
  } catch (err) {
    if (mine !== token) return;
    console.error(err);
    mount(fresh, html`<div class="card"><div class="empty"><b>页面出错了</b><p>${String(err.message || err)}</p><button type="button" class="btn btn-sm" data-retry-view>重试</button></div></div>`);
    fresh.querySelector?.('[data-retry-view]')?.addEventListener('click', () => { void show(view.id); });
  }
  if (mine === token && !preserveScroll) window.scrollTo({ top: 0 });
}

const route = () => show(routeId());

function bind() {
  window.addEventListener('hashchange', () => (
    location.hash.startsWith('#unlock=')
      ? unlockFromFragment().then(paintStatus).then(route)
      : route()
  ));
  window.addEventListener('pageshow', () => refreshCalendar());
  document.addEventListener('visibilitychange', () => refreshCalendar());
  window.setInterval(() => refreshCalendar(), 60000);
  on($('#app'), 'click', '[data-theme-toggle]', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('mi_fitness_theme', next); } catch { /* this page still has a theme */ }
    syncThemeChrome(next);
    document.dispatchEvent(new CustomEvent('theme-changed'));
  });
  const dates = $('#dates');
  const start = $('#r-start'), end = $('#r-end');
  on($('#tools'), 'click', '[data-preset]', (e, b) => {
    const preset = b.dataset.preset;
    if (preset !== 'custom') {
      if (preset === state.range.preset) return;
      return setRange({ preset });
    }
    start.value = state.range.start;
    end.value = state.range.end;
    end.min = start.value;
    dates.showModal();
    start.focus();
  });
  $('#cancel-dates').addEventListener('click', () => dates.close());
  dates.addEventListener('click', (e) => {
    if (e.target !== dates) return;
    const r = dates.getBoundingClientRect?.();
    if (!r || e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dates.close();
  });
  start.addEventListener('input', () => { end.min = start.value; });
  dates.addEventListener('close', () => {
    if (dates.returnValue === 'apply') setRange({ start: start.value, end: end.value, preset: 'custom' });
    dates.returnValue = '';
  });
  subscribe(route);
  onResponse(({ pendingMigrations }) => {
    if (pendingMigrations > 0) {
      toast(`仍有 ${pendingMigrations} 条旧凭据待迁移。请检查凭据库并重启服务，再运行 doctor --offline。`, 'error', '凭据迁移未完成');
    }
  });
  document.addEventListener('auth-changed', () => { void paintStatus(); });
  document.addEventListener('sync-completed', () => { void paintStatus(); });
  document.addEventListener('auth-required', () => {
    if (!booted) return;
    const now = performance.now();
    if (now - lastAuthToast < 3000) return;
    lastAuthToast = now;
    toast('请到「接入」页解锁本机仪表盘会话，或填写有效的访问密钥', 'error', '需要授权');
  });
}

renderShell();
bind();
// Preload the active view chunk in parallel while resolving the server calendar.
void loadViewModule(routeId()).catch(() => {});
void unlockFromFragment().then(paintStatus).then(() => { booted = true; return route(); });
