import { html, mount, $ } from './dom.js';
import { icon } from './icons.js';

let box;
export function toast(message, kind = 'info', title = '') {
  if (typeof document === 'undefined' || !document.body || !document.createElement) return;
  box ||= Object.assign(document.body.appendChild(document.createElement('div')), { className: 'toasts' });
  box.setAttribute('role', 'status');
  box.setAttribute('aria-live', 'polite');
  const el = document.createElement('div');
  el.className = 'toast';
  el.dataset.kind = kind;
  if (kind === 'error') {
    el.setAttribute?.('role', 'alert');
    el.setAttribute?.('aria-live', 'assertive');
  }
  mount(el, html`${title ? html`<b>${title}</b>` : ''}${message}`);
  let dismissed = false;
  const dismiss = () => {
    if (dismissed) return;
    dismissed = true;
    el.style.opacity = '0';
    el.style.transition = 'opacity .25s';
    setTimeout(() => el.remove(), 260);
  };
  el.addEventListener?.('click', dismiss);
  box.append(el);
  setTimeout(dismiss, kind === 'error' ? 6000 : 3200);
}

export async function busy(btn, work) {
  if (!btn) return work();
  btn.classList.add('is-loading');
  btn.disabled = true;
  try { return await work(); } finally { btn.classList.remove('is-loading'); btn.disabled = false; }
}

export async function copy(text, label = '已复制') {
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(text);
      toast(label, 'ok');
      return true;
    }
  } catch { /* fallback to execCommand copy below */ }
  try {
    if (typeof document !== 'undefined' && document.body && document.createElement && typeof document.execCommand === 'function') {
      const area = document.createElement('textarea');
      area.value = String(text ?? '');
      area.setAttribute('readonly', '');
      area.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0';
      document.body.appendChild(area);
      const prev = document.activeElement;
      area.focus({ preventScroll: true });
      area.select();
      area.setSelectionRange?.(0, area.value.length);
      const ok = document.execCommand('copy');
      area.remove();
      prev?.focus?.({ preventScroll: true });
      if (ok) {
        toast(label, 'ok');
        return true;
      }
    }
  } catch { /* fall through to error toast */ }
  toast('浏览器不允许写入剪贴板，请手动复制', 'error');
  return false;
}

let modalSeq = 0;
let openModals = 0;

export function modal(content, { onClose, dismissOnBackdrop = true } = {}) {
  const scrim = document.createElement('div');
  scrim.className = 'scrim';
  scrim.innerHTML = '<div class="modal" role="dialog" aria-modal="true"></div>';
  const dlg = scrim.firstChild;
  mount(dlg, content);
  const heading = dlg.querySelector?.('h2, h3');
  if (heading) {
    if (!heading.id) heading.id = `modal-title-${++modalSeq}`;
    dlg.setAttribute?.('aria-labelledby', heading.id);
  }
  const prev = document.activeElement;
  let closed = false;
  const appRoot = typeof document.getElementById === 'function' ? document.getElementById('app') : null;
  const close = () => {
    if (closed) return;
    closed = true;
    openModals = Math.max(0, openModals - 1);
    if (openModals === 0) {
      document.body?.classList?.remove('has-modal');
      if (appRoot && 'inert' in appRoot) appRoot.inert = false;
    }
    scrim.remove();
    document.removeEventListener('keydown', onKey);
    globalThis.removeEventListener?.('hashchange', close);
    globalThis.removeEventListener?.('pagehide', close);
    if (prev && prev.isConnected !== false) prev.focus?.();
    else document.querySelector?.('#view')?.focus?.({ preventScroll: true });
    onClose?.();
  };
  const focusables = () => [...dlg.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
    .filter(el => !el.closest?.('[hidden]'));
  const onKey = (e) => {
    if (e.key === 'Escape') {
      close();
      return;
    }
    if (e.key === 'Tab' && dlg.querySelectorAll) {
      const focusable = focusables();
      if (!focusable.length) return;
      const first = focusable[0], last = focusable.at(-1);
      if (dlg.contains && !dlg.contains(document.activeElement)) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      } else if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }
  };
  if (dismissOnBackdrop) {
    scrim.addEventListener('mousedown', (e) => { if (e.target === scrim) close(); });
  }
  dlg.addEventListener('click', (e) => { if (e.target.closest('[data-close]')) close(); });
  document.addEventListener('keydown', onKey);
  globalThis.addEventListener?.('hashchange', close);
  globalThis.addEventListener?.('pagehide', close);
  document.body.append(scrim);
  openModals += 1;
  document.body?.classList?.add('has-modal');
  if (appRoot && 'inert' in appRoot) appRoot.inert = true;
  if (dlg.querySelectorAll) focusables()[0]?.focus({ preventScroll: true });
  return { el: dlg, close };
}

export function confirmDialog(title, body, action = '确认') {
  return new Promise((resolve) => {
    let done = false;
    const m = modal(html`
      <h2 class="card-title" style="margin-bottom:8px">${title}</h2>
      <p class="muted" style="margin-bottom:22px">${body}</p>
      <div style="display:flex;gap:10px;justify-content:flex-end">
        <button class="btn" data-close>取消</button>
        <button class="btn btn-primary" data-ok>${action}</button>
      </div>`, { onClose: () => !done && resolve(false) });
    m.el.querySelector('[data-ok]').addEventListener('click', () => { done = true; m.close(); resolve(true); });
  });
}

export const empty = (title, text, ic = 'empty') =>
  html`<div class="empty">${icon(ic)}<b>${title}</b>${text ? html`<p>${text}</p>` : ''}</div>`;

export const skeleton = (h = 180) => html`<div class="skel" style="height:${h}px"></div>`;

export function seg(options, value, attr = 'data-seg', ariaLabel = '') {
  return html`<div class="seg" role="group"${ariaLabel ? html` aria-label="${ariaLabel}"` : ''}>${options.map(([v, label]) =>
    html`<button type="button" ${attr}="${v}" aria-pressed="${String(v === value)}">${label}</button>`)}</div>`;
}

export function delta(cur, prev, { suffix = '%', invert = false, digits = 1 } = {}) {
  if (cur == null || prev == null || prev === 0) return html`<span class="chip">—</span>`;
  const pct = ((cur - prev) / Math.abs(prev)) * 100;
  if (Math.abs(pct) < 0.05) return html`<span class="chip">持平</span>`;
  const good = invert ? pct < 0 : pct > 0;
  return html`<span class="chip ${good ? 'chip-up' : 'chip-down'}">${icon(pct > 0 ? 'arrowUp' : 'arrowDown')}${Math.abs(pct).toFixed(digits)}${suffix}</span>`;
}

export const on = (root, ev, sel, fn) =>
  root.addEventListener(ev, (e) => { const t = e.target.closest(sel); if (t && root.contains(t)) fn(e, t); });

export { $ };
