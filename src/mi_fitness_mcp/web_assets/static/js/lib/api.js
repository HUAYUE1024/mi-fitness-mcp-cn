const KEY = 'mi_fitness_api_key';
const ADMIN_KEY = 'mi_fitness_admin_key';
let sessionKey = '';
let useMemoryAdminKey = false;

function emitAuth(type) {
  if (typeof document !== 'undefined' && typeof CustomEvent !== 'undefined') {
    document.dispatchEvent(new CustomEvent(type));
  }
}

export const getKey = () => localStorage.getItem(KEY) || '';
export function setKey(k) {
  if (k === getKey()) return;
  if (k) localStorage.setItem(KEY, k);
  else localStorage.removeItem(KEY);
  emitAuth('auth-changed');
}

export function getAdminKey() {
  if (useMemoryAdminKey) return sessionKey;
  try {
    if (typeof sessionStorage !== 'undefined') return sessionStorage.getItem(ADMIN_KEY) || '';
  } catch { /* session storage is unavailable */ }
  return sessionKey;
}

export function setAdminKey(k) {
  const previous = getAdminKey();
  sessionKey = k;
  useMemoryAdminKey = true;
  try {
    if (typeof sessionStorage !== 'undefined') {
      if (k) sessionStorage.setItem(ADMIN_KEY, k);
      else sessionStorage.removeItem(ADMIN_KEY);
      useMemoryAdminKey = false;
    }
  } catch { /* keep the in-memory value */ }
  if (k !== previous) emitAuth('auth-changed');
}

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
  for (const [k, v] of Object.entries(params)) {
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
  return d || `HTTP ${status}`;
}

export async function request(method, path, { body, params } = {}) {
  const url = path + qs(params);
  const headers = keyHeaders(path);
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const t0 = performance.now();
  let status = 0;
  let text = '';
  let error = null;
  try {
    const res = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    status = res.status;
    text = await res.text();
  } catch {
    error = '无法连接到仪表盘服务，请确认它仍在运行';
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
    ok, status, error, method, path: url, body,
    ms: Math.round(performance.now() - t0),
    raw: json ?? text,
    data: ok ? (json && json.data !== undefined ? json.data : json) : null,
  };
  log.last = out;
  listeners.forEach((fn) => fn(out));
  if (status === 401) emitAuth('auth-required');
  return out;
}

export const get = (path, params) => request('GET', path, { params });
export const post = (path, body, params) => request('POST', path, { body: body ?? {}, params });
export const del = (path) => request('DELETE', path);

async function fetchFile(path, params) {
  const res = await fetch(path + qs(params), { headers: keyHeaders(path) });
  if (res.status === 401) emitAuth('auth-required');
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res;
}

export async function blob(path, params) {
  return (await fetchFile(path, params)).blob();
}

export async function downloadFile(path, params, filename) {
  let file;
  if (typeof window.showSaveFilePicker === 'function') {
    try {
      // Ask before fetch: the picker needs the activation from the export button.
      file = await window.showSaveFilePicker({ suggestedName: filename });
    } catch (err) {
      if (err.name === 'AbortError') return false;
      if (err.name !== 'SecurityError') throw err;
    }
  }

  const res = await fetchFile(path, params);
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
    setTimeout(() => URL.revokeObjectURL(href), 2000);
  }
  return true;
}
