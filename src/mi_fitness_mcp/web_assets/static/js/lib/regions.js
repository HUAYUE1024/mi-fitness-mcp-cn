import { html, raw } from './dom.js';
import { icon } from './icons.js';

export const REGIONS = [
  { id: 'cn', code: 'CN', name: '中国大陆', sub: '默认主区', host: 'hlth.io.mi.com', tz: 'UTC+8' },
  { id: 'sg', code: 'SG', name: '新加坡', sub: '亚太国际', host: 'sg.hlth.io.mi.com', tz: 'UTC+8' },
  { id: 'de', code: 'DE', name: '德国', sub: '欧洲节点', host: 'de.hlth.io.mi.com', tz: 'UTC+1' },
  { id: 'us', code: 'US', name: '美国', sub: '北美节点', host: 'us.hlth.io.mi.com', tz: 'UTC-8' },
  { id: 'ru', code: 'RU', name: '俄罗斯', sub: '东欧节点', host: 'ru.hlth.io.mi.com', tz: 'UTC+3' },
  { id: 'i2', code: 'I2', name: '印度', sub: '南亚节点', host: 'i2.hlth.io.mi.com', tz: 'UTC+5:30' },
];

const BY_ID = Object.fromEntries(REGIONS.map((r) => [r.id, r]));

export function regionMeta(id) {
  const key = typeof id === 'string' ? id.trim().toLowerCase() : '';
  return BY_ID[key] || { id: key || 'cn', code: (key || 'cn').toUpperCase(), name: key ? key.toUpperCase() : '中国大陆', sub: '自定义节点', host: key && key !== 'cn' ? `${key}.hlth.io.mi.com` : 'hlth.io.mi.com', tz: '' };
}

export function regionBadge(id) {
  if (!id) return html`<span class="faint">—</span>`;
  const r = regionMeta(id);
  return html`<span class="region-badge" title="${r.name} · ${r.host}"><i class="region-code">${r.code}</i><span>${r.name}</span></span>`;
}

export function regionPicker({ id, name = 'region', value = 'cn', label = '云端区域', syncGroup = '' }) {
  const current = regionMeta(value);
  return html`<div class="region-field" data-region-picker data-sync-group="${syncGroup}">
    <div class="region-head">
      <span class="region-label">${raw(icon('globe'))}<span>${label}</span></span>
      <span class="region-endpoint mono" data-region-endpoint>${current.host}</span>
    </div>
    <input type="hidden" id="${id}" name="${name}" value="${current.id}" data-region-input>
    <div class="region-tray" role="radiogroup" aria-label="${label}">
      ${REGIONS.map((r) => {
        const active = r.id === current.id;
        return html`<button type="button" class="region-tile" role="radio"
          aria-checked="${String(active)}" tabindex="${active ? '0' : '-1'}"
          data-region-opt="${r.id}" title="${r.name} (${r.host})">
          <span class="region-tile-top"><span class="region-tag mono">${r.code}</span><i class="region-pulse" aria-hidden="true"></i></span>
          <b class="region-name">${r.name}</b>
          <span class="region-sub">${r.sub}</span>
        </button>`;
      })}
    </div>
  </div>`;
}

export function regionCompactPicker({ id = 'qr-region', value = 'cn', label = '扫码区域', syncGroup = '' }) {
  const current = regionMeta(value);
  return html`<div class="region-strip" data-region-picker data-sync-group="${syncGroup}">
    <input type="hidden" id="${id}" value="${current.id}" data-region-input>
    <span class="region-strip-icon" title="${label}">${raw(icon('globe'))}</span>
    <div class="region-pills" role="radiogroup" aria-label="${label}">
      ${REGIONS.map((r) => {
        const active = r.id === current.id;
        return html`<button type="button" class="region-pill" role="radio"
          aria-checked="${String(active)}" tabindex="${active ? '0' : '-1'}"
          data-region-opt="${r.id}" title="${r.name} · ${r.host}">
          <span class="region-pill-code mono">${r.code}</span>
          <span class="region-pill-name">${r.name}</span>
        </button>`;
      })}
    </div>
  </div>`;
}

export function setPickerValue(picker, regionId) {
  const meta = regionMeta(regionId);
  const input = picker.querySelector?.('[data-region-input]');
  if (input) input.value = meta.id;
  const endpoint = picker.querySelector?.('[data-region-endpoint]');
  if (endpoint) endpoint.textContent = meta.host;
  picker.querySelectorAll?.('[data-region-opt]').forEach((btn) => {
    const active = btn.dataset.regionOpt === meta.id;
    btn.setAttribute('aria-checked', String(active));
    btn.setAttribute('tabindex', active ? '0' : '-1');
  });
}

export function bindRegionPickers(root, onChange) {
  const selectOption = (btn, moveFocus = false) => {
    const picker = btn.closest?.('[data-region-picker]');
    const nextId = btn.dataset?.regionOpt;
    if (!picker || !nextId) return;
    const group = picker.dataset?.syncGroup;
    if (group) {
      root.querySelectorAll?.(`[data-region-picker][data-sync-group="${group}"]`).forEach((p) => setPickerValue(p, nextId));
    } else {
      setPickerValue(picker, nextId);
    }
    if (moveFocus) btn.focus?.();
    onChange?.(nextId, picker);
  };

  root.addEventListener('click', (e) => {
    const btn = e.target?.closest?.('[data-region-opt]');
    if (btn && root.contains?.(btn)) selectOption(btn, false);
  });

  root.addEventListener('keydown', (e) => {
    const btn = e.target?.closest?.('[data-region-opt]');
    if (!btn || !root.contains?.(btn)) return;
    const delta = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1
      : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1
      : 0;
    if (!delta) return;
    const picker = btn.closest?.('[data-region-picker]');
    const opts = [...(picker?.querySelectorAll?.('[data-region-opt]') || [])];
    const idx = opts.indexOf(btn);
    if (idx === -1 || !opts.length) return;
    e.preventDefault();
    const target = opts[(idx + delta + opts.length) % opts.length];
    selectOption(target, true);
  });
}
