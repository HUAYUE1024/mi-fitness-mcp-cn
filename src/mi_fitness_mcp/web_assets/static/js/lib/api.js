function emitAuth(type) {
  if (typeof document !== 'undefined' && typeof CustomEvent !== 'undefined') {
    document.dispatchEvent(new CustomEvent(type));
  }
}

const LIVE_CACHE_TTL_MS = 60000;
const HISTORY_CACHE_TTL_MS = 300000;
const CACHE_MAX = 64;
const responseCache = new Map();
const inflight = new Map();
const statusInflight = new Map();
let cacheEpoch = 0;

const ASSET_VER_MATCH = /\/static\/v\/([a-f0-9]{12})\//.exec(import.meta.url || '');
export const LOADED_ASSET_VERSION = ASSET_VER_MATCH ? ASSET_VER_MATCH[1] : null;
const RELOAD_STORAGE_KEY = 'mi_fitness_asset_reload_ver';
let lastReloadAttempt = '';
const versionMismatchHandlers = new Set();

export function onAssetVersionMismatch(fn) {
  versionMismatchHandlers.add(fn);
  return () => versionMismatchHandlers.delete(fn);
}

export function handleAssetVersionMismatch(targetVersion) {
  const target = String(targetVersion || 'stale');
  if (LOADED_ASSET_VERSION && target === LOADED_ASSET_VERSION) return false;
  // Scope the one-shot reload guard to the loaded version so consecutive upgrades each reload once.
  const guardKey = `${LOADED_ASSET_VERSION || 'unversioned'}->${target}`;
  clearCache();
  versionMismatchHandlers.forEach((fn) => {
    try { fn(target); } catch { /* ignore listener errors */ }
  });
  let alreadyTried = lastReloadAttempt === guardKey;
  if (!alreadyTried) {
    try {
      alreadyTried = globalThis.sessionStorage?.getItem(RELOAD_STORAGE_KEY) === guardKey;
    } catch { /* fallback to memory guard */ }
  }
  if (!alreadyTried) {
    lastReloadAttempt = guardKey;
    try { globalThis.sessionStorage?.setItem(RELOAD_STORAGE_KEY, guardKey); } catch { /* memory guard active */ }
    if (typeof location !== 'undefined' && typeof location.reload === 'function') {
      location.reload();
      return true;
    }
  }
  return false;
}

export function clearAssetReloadGuard() {
  lastReloadAttempt = '';
  try { globalThis.sessionStorage?.removeItem(RELOAD_STORAGE_KEY); } catch { /* ignore */ }
}

export function getCacheEpoch() {
  return cacheEpoch;
}

export function clearCache() {
  cacheEpoch += 1;
  responseCache.clear();
  inflight.clear();
  statusInflight.clear();
}

function isCacheablePath(path) {
  return path !== '/api/status' && !path.startsWith('/api/sync') && !path.startsWith('/api/auth/');
}

function cacheTtlForParams(params) {
  const end = params?.end_date ?? params?.date;
  if (typeof end === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(end)) {
    // Compare against conservative UTC-12 floor so past ranges always get long TTL safely across zones.
    const floorDay = new Date(Date.now() - 12 * 3600 * 1000).toISOString().slice(0, 10);
    if (end < floorDay) return HISTORY_CACHE_TTL_MS;
  }
  return LIVE_CACHE_TTL_MS;
}

function cacheKey(url) {
  return `${getKey()}\0${getAdminKey()}\0${url}`;
}

function cachePut(key, entry) {
  responseCache.delete(key);
  if (responseCache.size >= CACHE_MAX) {
    const oldest = responseCache.keys().next().value;
    if (oldest !== undefined) responseCache.delete(oldest);
  }
  responseCache.set(key, entry);
}

export function seedCache(path, params, out, expectedEpoch) {
  if (!out?.ok || !isCacheablePath(path)) return;
  if (expectedEpoch !== undefined && expectedEpoch !== cacheEpoch) return;
  const key = cacheKey(path + qs(params));
  cachePut(key, { out, etag: out.etag || null, expiresAt: performance.now() + cacheTtlForParams(params) });
}

function browserKey(name, openStorage) {
  let memory = '', memoryOnly = false;
  const get = () => {
    if (!memoryOnly) {
      try {
        const storage = openStorage();
        if (storage) return storage.getItem(name) || '';
      } catch { /* use this page's memory */ }
    }
    return memory;
  };
  const set = (key) => {
    const previous = get();
    memory = key;
    memoryOnly = true;
    try {
      const storage = openStorage();
      if (storage) {
        if (key) storage.setItem(name, key);
        else storage.removeItem(name);
        memoryOnly = false;
      }
    } catch { /* use this page's memory */ }
    if (key !== previous) {
      clearCache();
      emitAuth('auth-changed');
    }
  };
  return { get, set };
}

const API_KEY_STORAGE = 'mi_fitness_api_key';
export const { get: getKey, set: setKey } = browserKey(API_KEY_STORAGE, () => globalThis.localStorage);
export const { get: getAdminKey, set: setAdminKey } = browserKey('mi_fitness_admin_key', () => globalThis.sessionStorage);

// Other tabs share the API key, but not the current report or pending requests.
globalThis.addEventListener?.('storage', event => {
  if (event.key === API_KEY_STORAGE || event.key === null) location.reload();
});

function keyHeaders(path) {
  const headers = {};
  const key = getKey();
  const admin = path.startsWith('/api/auth/') ? getAdminKey() : '';
  if (key) headers['X-API-Key'] = key;
  if (admin) headers['X-Admin-Key'] = admin;
  return headers;
}

const listeners = new Set();
export const log = { last: null };
export const onResponse = (fn) => {
  listeners.add(fn);
  return () => listeners.delete(fn);
};

export function qs(params = {}) {
  const u = new URLSearchParams();
  for (const k of Object.keys(params).sort()) {
    const v = params[k];
    if (v == null || v === '') continue;
    (Array.isArray(v) ? v : [v]).forEach((x) => u.append(k, x));
  }
  const s = u.toString();
  return s ? `?${s}` : '';
}

function describe(json, status) {
  const d = json && (json.detail ?? json.error);
  if (Array.isArray(d)) return d.map((x) => x.msg || JSON.stringify(x)).join('；');
  if (d && typeof d === 'object') return JSON.stringify(d);
  if (status === 403 && d && typeof json.hint === 'string') return `${d}：${json.hint}`;
  return d || `HTTP ${status}`;
}

export async function request(method, path, { body, params, signal, cache } = {}) {
  const url = path + qs(params);
  const cacheable = method === 'GET' && isCacheablePath(path);
  const useCache = cacheable && cache !== false;
  const coalesceInflight = useCache && !signal;
  const coalesceStatus = method === 'GET' && !signal && path === '/api/status';
  const key = (cacheable || coalesceStatus) ? cacheKey(url) : null;
  if (method !== 'GET') clearCache();
  let staleEntry = null;
  if (useCache) {
    if (signal?.aborted) {
      return { ok: false, status: 0, error: '请求已取消', method, path: url, body: undefined, ms: 0, raw: null, data: null };
    }
    const hit = responseCache.get(key);
    if (hit && hit.expiresAt > performance.now()) {
      // Touch entry for true LRU eviction order.
      responseCache.delete(key);
      responseCache.set(key, hit);
      log.last = hit.out;
      return hit.out;
    }
    if (hit) {
      staleEntry = hit;
      responseCache.delete(key);
    }
    if (coalesceInflight) {
      const pending = inflight.get(key);
      if (pending) return pending;
    }
  } else if (coalesceStatus) {
    const pending = statusInflight.get(key);
    if (pending) return pending;
  }

  const startEpoch = cacheEpoch;
  const ttlMs = cacheTtlForParams(params);
  const run = async () => {
    const headers = keyHeaders(path);
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (useCache && staleEntry?.etag) headers['If-None-Match'] = staleEntry.etag;
    const t0 = performance.now();
    let status = 0;
    let text = '';
    let error = null;
    let respEtag = null;
    try {
      const init = {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
      };
      if (signal) init.signal = signal;
      if (path === '/api/auth/qr/cancel') init.keepalive = true;
      const res = await fetch(url, init);
      status = res.status;
      respEtag = res.headers?.get?.('ETag') || null;
      const serverAssetVer = res.headers?.get?.('X-Asset-Version');
      if (LOADED_ASSET_VERSION && serverAssetVer && serverAssetVer !== LOADED_ASSET_VERSION) {
        handleAssetVersionMismatch(serverAssetVer);
      }
      if (status !== 304) text = await res.text();
    } catch (err) {
      error = err?.name === 'AbortError' ? '请求已取消' : '无法连接到仪表盘服务，请确认它仍在运行';
    }
    if (status === 304 && staleEntry?.out) {
      const refreshed = { ...staleEntry.out, ms: Math.round(performance.now() - t0) };
      if (startEpoch === cacheEpoch) {
        cachePut(key, { out: refreshed, etag: respEtag || staleEntry.etag, expiresAt: performance.now() + ttlMs });
        log.last = refreshed;
      }
      listeners.forEach((fn) => fn(refreshed));
      return refreshed;
    }
    let json = null;
    try {
      json = text ? JSON.parse(text) : null;
    } catch {
      /* 非 JSON 响应 */
    }
    const ok = status >= 200 && status < 300;
    if (!ok && !error) error = describe(json, status);
    const out = {
      ok, status, error, method, path: url,
      body: path.startsWith('/api/auth/') ? undefined : body,
      ms: Math.round(performance.now() - t0),
      raw: json ?? text,
      data: ok ? (json && json.data !== undefined ? json.data : json) : null,
    };
    if (method !== 'GET') {
      clearCache();
    } else if (cacheable && ok && startEpoch === cacheEpoch) {
      if (useCache) {
        cachePut(key, { out, etag: respEtag, expiresAt: performance.now() + ttlMs });
      } else {
        responseCache.delete(key);
      }
    }
    // The caller needs the one-time result. Diagnostics must not retain it or QR query strings.
    const event = path.startsWith('/api/auth/') ? {
      ok, status, method, path: '/api/auth/', ms: out.ms,
      pendingMigrations: path === '/api/auth/keys' && ok && Number.isInteger(json?.pending_credential_migrations)
        ? json.pending_credential_migrations : undefined,
    } : out;
    if (method !== 'GET' || startEpoch === cacheEpoch) log.last = event;
    listeners.forEach((fn) => fn(event));
    const onAccessStatus = path === '/api/status' && typeof location !== 'undefined' && location.hash === '#access';
    if (!onAccessStatus && (status === 401 || (status === 403 && !path.startsWith('/api/auth/')))) emitAuth('auth-required');
    return out;
  };

  if (coalesceInflight) {
    const promise = run().finally(() => {
      if (inflight.get(key) === promise) inflight.delete(key);
    });
    inflight.set(key, promise);
    return promise;
  }
  if (coalesceStatus) {
    const promise = run().finally(() => {
      if (statusInflight.get(key) === promise) statusInflight.delete(key);
    });
    statusInflight.set(key, promise);
    return promise;
  }
  return run();
}

export const get = (path, params, opts) => request('GET', path, { params, ...opts });
export const post = (path, body, params) => request('POST', path, { body: body ?? {}, params });
export const del = (path) => request('DELETE', path);

// The launch secret never belongs in HTTP URLs, storage, or diagnostic events.
export async function unlockFromFragment() {
  if (!location.hash.startsWith('#unlock=')) return;
  const token = location.hash.slice('#unlock='.length);
  history.replaceState(null, '', location.pathname);
  if (globalThis.isSecureContext === false || !/^mif_ses_[A-Za-z0-9_-]{32}$/.test(token)) return;
  const res = await post('/api/auth/session/unlock', { token });
  if (!res.ok) {
    if (history.replaceState) history.replaceState(null, '', '#access');
    else location.hash = '#access';
  }
}

async function fetchFile(path, params, { signal } = {}) {
  const init = { headers: keyHeaders(path) };
  if (signal) init.signal = signal;
  const res = await fetch(path + qs(params), init);
  const serverAssetVer = res.headers?.get?.('X-Asset-Version');
  if (LOADED_ASSET_VERSION && serverAssetVer && serverAssetVer !== LOADED_ASSET_VERSION) {
    handleAssetVersionMismatch(serverAssetVer);
    throw new Error('后端资源已更新，请刷新页面后重试');
  }
  if (res.status === 401 || (res.status === 403 && !path.startsWith('/api/auth/'))) emitAuth('auth-required');
  if (!res.ok) {
    let detail = '';
    try {
      const parsed = JSON.parse(await res.text());
      detail = describe(parsed, res.status);
    } catch { /* fallback to status code */ }
    throw new Error(detail || `HTTP ${res.status}`);
  }
  return res;
}

export async function blob(path, params, opts) {
  return (await fetchFile(path, params, opts)).blob();
}

export async function downloadFile(path, params, filename, opts = {}) {
  let file;
  if (typeof window.showSaveFilePicker === 'function') {
    try {
      // Ask before fetch: the picker needs the activation from the export button.
      file = await window.showSaveFilePicker({ suggestedName: filename });
    } catch (err) {
      if (err?.name === 'AbortError') return false;
      // Fall back to standard blob download on permission/gesture/platform errors.
    }
  }

  const res = await fetchFile(path, params, opts);
  const expectedType = opts?.expectedType;
  const contentType = res.headers?.get?.('Content-Type') || '';
  if (expectedType && contentType && !expectedType.test(contentType)) {
    throw new Error('响应文件类型与预期不符');
  }
  if (file) {
    if (!res.body) throw new Error('导出响应没有可读内容');
    let writable;
    try {
      writable = await file.createWritable();
    } catch (err) {
      await res.body.cancel().catch(() => {});
      throw err;
    }
    await res.body.pipeTo(writable);
  } else {
    const href = URL.createObjectURL(await res.blob());
    const anchor = Object.assign(document.createElement('a'), { href, download: filename });
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(href), 60000);
  }
  return true;
}
