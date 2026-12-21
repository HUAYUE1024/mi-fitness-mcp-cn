import { html, raw } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { get, post, del, getKey, setKey, getAdminKey, setAdminKey } from '../lib/api.js';
import { empty, on, toast, busy, copy, confirmDialog, modal } from '../lib/ui.js';
import { bindRegionPickers, regionBadge, regionCompactPicker, regionMeta, regionPicker, setPickerValue } from '../lib/regions.js';
import { state } from '../state.js';

const ENDPOINTS = [
  ['GET', '/api/overview', '某天的健康快照'], ['GET', '/api/report', '区间报告，对比上一周期'], ['GET', '/api/metric-series', '14 个指标的时间序列'],
  ['GET', '/api/sleep-summary', '睡眠规律与分期占比'], ['GET', '/api/heart-rate-summary', '逐日心率与区间分布'], ['GET', '/api/records', '个人纪录与连续达标'],
  ['GET', '/api/gaps', '缺数据的日期'], ['GET', '/api/export', '导出 CSV / JSON'], ['POST', '/api/sync', '同步（可后台运行）'],
  ['POST', '/api/auth/login', '小米账号密码登录换取 Key'],
];
const ui = { loginRun: 0, qr: null, timer: null, tick: null, qrUrl: null, qrRun: 0, seq: 0, loginNotice: null, region: null };
const when = (v, fallback = '从未') => (v ? v.slice(0, 16).replace('T', ' ') : fallback);

function safeXiaomiUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !/^https:\/\//i.test(rawUrl) || /[\\\s]/.test(rawUrl)) return '';
  try {
    const u = new URL(rawUrl.trim());
    const host = u.hostname.toLowerCase();
    const allowedHost = host === 'xiaomi.com' || host.endsWith('.xiaomi.com') || host === 'io.mi.com' || host.endsWith('.io.mi.com');
    if (u.protocol !== 'https:' || u.username || u.password || (u.port && u.port !== '443') || !allowedHost) return '';
    return u.href;
  } catch {
    return '';
  }
}

function loginNoticeMarkup(notice) {
  if (!notice) return '';
  if (notice.status === 'qr_region') return html`<p class="muted" role="alert">${notice.message}</p>`;
  const safeUrl = safeXiaomiUrl(notice.verificationUrl);
  return html`<div id="password-login-notice" role="status" style="margin-top:14px;padding:12px 14px;border-radius:10px;border:1px solid var(--line);background:var(--surface-2)">
    <p style="margin:0 0 10px;font-size:13px">${notice.message}</p>
    <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">
      ${safeUrl ? html`<a class="btn btn-sm btn-primary" href="${safeUrl}" target="_blank" rel="noopener noreferrer">打开小米官方验证页</a>` : ''}
      <button type="button" class="btn btn-sm" data-qr data-qr-region="#pw-rg">${raw(icon('qr'))}改用扫码登录</button>
    </div>
  </div>`;
}

function setLoginNotice(root, notice) {
  ui.loginNotice = notice;
  const slot = root?.querySelector?.('#password-login-notice-slot');
  if (slot) slot.innerHTML = String(loginNoticeMarkup(notice));
}

export default {
  id: 'access',
  title: '接入',
  subtitle: () => 'API Key、账号密码 / 扫码登录与接口说明',

  init(root) {
    bindRegionPickers(root, (nextRegion) => { ui.region = nextRegion; });
    on(root, 'click', '[data-qr]', (e, button) => this.startQr(root, button));
    on(root, 'click', '[data-check-connection]', (e, button) => busy(button, async () => {
      const flow = state.firstSync, key = getKey();
      if (flow?.step !== 'check' || !key) return;
      const res = await get('/api/status', { deep: true });
      if (!root.isConnected || getKey() !== key || state.firstSync !== flow) return;
      if (res.ok && res.data?.connected && res.data.user_id) {
        state.firstSync = { step: 'range', userId: res.data.user_id };
      } else {
        flow.error = res.error || res.data?.error || '尚未连通，请核对所选区域后重试。';
      }
      await this.load(root);
    }));
    on(root, 'click', '[data-copy-curl]', () => copy(`curl "${location.origin}/api/overview" -H "X-API-Key: ${getKey() || 'mif_sk_...'}"`, 'cURL 命令已复制'));
    on(root, 'click', '[data-clear-key]', () => { state.firstSync = null; setLoginNotice(root, null); setKey(''); this.load(root); });
    on(root, 'click', '[data-clear-admin-key]', () => { setLoginNotice(root, null); setAdminKey(''); this.load(root); });
    on(root, 'click', '[data-revoke]', async (e, b) => {
      if (!(await confirmDialog('吊销这个 Key？', `前缀 ${b.dataset.revoke}。使用它的程序会立刻失去访问权限，无法撤销。`, '吊销'))) return;
      const res = await del(`/api/auth/keys/${encodeURIComponent(b.dataset.revoke)}`);
      res.ok ? toast('Key 已吊销', 'ok') : toast(res.error, 'error', '吊销失败');
      this.load(root);
    });
    root.addEventListener('submit', (e) => {
      if (['browser-api-key', 'browser-admin-key'].includes(e.target.id)) {
        e.preventDefault();
        const value = String(new FormData(e.target).get('key') ?? '').trim();
        setLoginNotice(root, null);
        if (e.target.id === 'browser-api-key') {
          if (value !== getKey()) state.firstSync = null;
          setKey(value);
        }
        else setAdminKey(value);
        this.load(root);
        return;
      }
      if (e.target.id === 'password-login-form') {
        e.preventDefault();
        if (globalThis.isSecureContext === false) {
          e.target.reset();
          toast('密码登录需要本机直连或 HTTPS', 'error');
          return;
        }
        const form = e.target;
        const f = new FormData(form);
        const payload = {
          username: String(f.get('username') ?? '').trim(),
          password: String(f.get('password') ?? ''),
          region: String(f.get('region') ?? 'cn'),
          label: String(f.get('label') ?? '').trim() || null,
        };
        if (ui.loginNotice?.verificationId) payload.verification_id = ui.loginNotice.verificationId;
        const loginRun = ++ui.loginRun;
        setLoginNotice(root, null);
        const pwInput = form.querySelector?.('input[name="password"]');
        if (pwInput) pwInput.value = '';
        busy(form.querySelector('button[type=submit]'), async () => {
          const res = await post('/api/auth/login', payload);
          if (loginRun !== ui.loginRun || !root.isConnected || form.isConnected === false) return;
          if (!res.ok) {
            setLoginNotice(root, null);
            toast(res.error, 'error', '登录失败');
            return;
          }
          if (res.raw?.status === 'ok' && res.raw?.api_key) {
            setLoginNotice(root, null);
            form.reset?.();
            root.querySelectorAll?.('[data-region-picker][data-sync-group="access"]').forEach((p) => setPickerValue(p, ui.region || 'cn'));
            this.reveal(root, res.raw.api_key, true);
            return;
          }
          const verificationUrl = res.raw?.status === 'verification_required' ? safeXiaomiUrl(res.raw.verification_url) : '';
          setLoginNotice(root, {
            status: res.raw?.status,
            message: verificationUrl ? '请在小米官方页面完成验证，然后回到这里重新输入密码。若未自动打开，请点击下方按钮。'
              : res.raw?.message || '小米账号要求额外验证，请改用扫码登录。',
            verificationUrl,
            verificationId: verificationUrl ? res.raw.verification_id : null,
          });
          if (verificationUrl && e.isTrusted) {
            try { window.open(verificationUrl, '_blank', 'noopener,noreferrer'); } catch { /* use the visible link */ }
          }
        });
        return;
      }
      if (e.target.id !== 'key-form') return;
      e.preventDefault();
      const form = e.target;
      const f = new FormData(form);
      const payload = {
        user_id: String(f.get('user_id') ?? '').trim(),
        pass_token: String(f.get('pass_token') ?? '').trim(),
        region: String(f.get('region') ?? 'cn'),
        label: String(f.get('label') ?? '').trim() || null,
      };
      const ptInput = form.querySelector?.('input[name="pass_token"]');
      if (ptInput) ptInput.value = '';
      busy(form.querySelector('button[type=submit]'), async () => {
        const res = await post('/api/auth/keys', payload);
        if (!root.isConnected) return;
        if (!res.ok) return toast(res.error, 'error', '发放失败');
        form.reset?.();
        root.querySelectorAll?.('[data-region-picker][data-sync-group="access"]').forEach((p) => setPickerValue(p, ui.region || 'cn'));
        this.reveal(root, res.raw.api_key);
      });
    });
  },

  reveal(root, key, fromLogin = false) {
    const m = modal(html`<h2 class="card-title" style="margin-bottom:6px">API Key 已生成</h2>
      <p class="muted" style="margin-bottom:16px">完整的 Key 只显示这一次，请现在保存。</p>
      <input class="input mono" readonly value="${key}" aria-label="API Key">
      <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:20px">
        <button class="btn" data-copy>${raw(icon('copy'))}复制</button>
        <button class="btn btn-primary" data-use>在此浏览器中使用</button></div>`, { onClose: () => this.load(root) });
    m.el.querySelector('input').addEventListener('focus', (e) => e.target.select());
    m.el.querySelector('[data-copy]').addEventListener('click', () => copy(key, 'Key 已复制'));
    m.el.querySelector('[data-use]').addEventListener('click', () => {
      state.firstSync = fromLogin ? { step: 'check' } : null;
      setLoginNotice(root, null);
      setKey(key);
      toast('已保存到此浏览器', 'ok');
      m.close();
    });
  },

  async startQr(root, trigger = null) {
    if (state.status?.mode === 'demo') return;
    this.stopQr();
    const runId = ++ui.qrRun;
    const regionSelector = trigger?.dataset?.qrRegion || '#qr-region';
    const region = root.querySelector?.(regionSelector)?.value || root.querySelector?.('#qr-region')?.value || 'cn';
    const compat = root.querySelector?.('#qr-compat');
    const params = compat?.checked ? { region, allow_unconfirmed_region: true } : { region };
    const res = await post('/api/auth/qr/start', {}, params);
    if (runId !== ui.qrRun || !root.isConnected) return;
    if (res.status === 409) {
      setLoginNotice(root, { status: 'qr_region', message: res.error });
      if (compat && !compat.checked) compat.focus();
      else root.querySelector('#pw-user')?.focus();
      return;
    }
    if (!res.ok) return toast(res.error, 'error', '无法生成二维码');
    setLoginNotice(root, null);
    const { qr_token: token, expires_in: ttl, login_url: url } = res.raw;
    let left = ttl;
    const m = modal(html`<h2 class="card-title" style="margin-bottom:4px">扫码登录</h2>
      <p class="muted" id="qr-msg" style="margin-bottom:16px">${res.raw.region_verified === false
        ? '票据区域未确认。请核对账号区域，扫码后还需验证运动健康服务会话。' : ''}手机打开「设置 / 小米账号」扫一扫，在手机上确认。</p>
      <div style="display:grid;place-items:center;padding:14px;border-radius:12px;background:#fff;margin-bottom:14px"><img id="qr-img" alt="登录二维码" width="220" height="220" style="display:block"></div>
      <div style="display:flex;justify-content:space-between;color:var(--text-3);font-size:12.5px;margin-bottom:16px"><span id="qr-left" class="num"></span><button class="btn btn-ghost btn-sm" data-copy-url>复制登录链接</button></div>
      <div style="display:flex;justify-content:flex-end;gap:10px"><button class="btn" data-close>取消</button></div>`, { onClose: () => { ui.qr = null; this.stopQr(); } });
    ui.qr = m;
    try {
      const { blob } = await import('../lib/api.js');
      const objUrl = URL.createObjectURL(await blob(`/api/auth/qr/${token}.png`));
      if (runId !== ui.qrRun || !m.el.isConnected) {
        URL.revokeObjectURL(objUrl);
        return;
      }
      ui.qrUrl = objUrl;
      m.el.querySelector('#qr-img').src = objUrl;
    } catch {
      if (runId === ui.qrRun && m.el.isConnected) toast('二维码图片加载失败', 'error');
    }
    if (runId !== ui.qrRun || !m.el.isConnected) return;
    m.el.querySelector('[data-copy-url]').addEventListener('click', () => copy(url, '登录链接已复制'));
    const paint = () => { const el = m.el.querySelector('#qr-left'); if (el) el.textContent = `有效期剩余 ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`; };
    paint();
    ui.tick = setInterval(() => {
      left -= 1;
      paint();
      if (left <= 0) {
        this.stopQr();
        const msg = m.el.querySelector('#qr-msg');
        if (msg) msg.textContent = '二维码已过期，请关闭后重新生成。';
      }
    }, 1000);
    // 串行长轮询：等当前请求返回后再发起下一次，避免与后端 15s 长轮询重叠堆积
    const pollNext = async () => {
      if (runId !== ui.qrRun || !m.el.isConnected) return;
      const r = await get('/api/auth/qr/poll', { token });
      if (runId !== ui.qrRun || !m.el.isConnected) return;
      if (r.raw?.status === 'confirmed') {
        this.stopQr();
        setLoginNotice(root, null);
        m.close();
        if (r.raw.api_key) {
          this.reveal(root, r.raw.api_key, true);
        } else {
          toast(r.raw.note || '已确认，但没有拿到凭据', 'info', '扫码完成');
          this.load(root);
        }
        return;
      }
      if (!r.ok || r.raw?.status === 'expired') {
        this.stopQr();
        const msg = m.el.querySelector('#qr-msg');
        if (msg) msg.textContent = r.ok || r.status === 404 ? '二维码已过期，请关闭后重新生成。'
          : r.error || '扫码连接中断，请检查网络后重试。';
        return;
      }
      ui.timer = setTimeout(pollNext, 1000);
    };
    ui.timer = setTimeout(pollNext, 1000);
  },

  stopQr() {
    ui.qrRun += 1;
    clearTimeout(ui.timer);
    clearInterval(ui.tick);
    ui.timer = ui.tick = null;
    if (ui.qrUrl) {
      URL.revokeObjectURL(ui.qrUrl);
      ui.qrUrl = null;
    }
  },

  cleanup() {
    const m = ui.qr;
    ui.qr = null;
    ui.loginRun += 1;
    ui.loginNotice = null;
    this.stopQr();
    m?.close();
  },

  async load(root) {
    const seq = ++ui.seq;
    const res = await get('/api/auth/keys');
    if (!root.isConnected || seq !== ui.seq) return;
    const keys = res.ok ? res.data : [];
    const demo = state.status?.mode === 'demo';
    const flow = state.firstSync;
    const activeRegion = regionMeta(ui.region || state.status?.region || 'cn').id;
    ui.region = activeRegion;
    root.innerHTML = String(html`
      ${!demo && flow && getKey() ? html`<section class="card">
        <div class="card-head"><div><h2>首次同步</h2><p>登录后检查连接，再选择范围并同步，最后查看首张图表。</p></div></div>
        ${flow.step === 'check' ? html`<button type="button" class="btn btn-primary" data-check-connection>检查连接</button>
          ${flow.error ? html`<p class="down" role="status" style="margin-top:10px">${flow.error}</p>` : ''}`
          : html`<a class="btn btn-primary" data-first-sync href="#sync">${flow.step === 'syncing' ? '查看同步进度' : '连接正常，去选同步范围'}</a>`}
      </section>` : ''}
      <div class="grid g-main">
        <section class="card">
          <div class="card-head"><div><h2>API Key</h2><p>为程序或脚本发放独立的访问凭据，可随时吊销</p></div>
            ${demo ? '' : html`<div class="qr-bar">${regionCompactPicker({ id: 'qr-region', value: activeRegion, label: '扫码区域', syncGroup: 'access' })}
              <button class="btn btn-primary btn-sm" data-qr>${raw(icon('qr'))}扫码登录</button></div>`}
          </div>
          ${demo ? html`<p class="muted">演示模式不联网、不连接真实小米账号。</p>`
            : html`<label class="muted"><input type="checkbox" id="qr-compat"> 代理兼容扫码（仅限票据区域无法确认时）</label>`}
          ${res.status === 403 || res.status === 401 ? empty('需要管理员权限', '请先在「此浏览器」设置访问 Key，以及服务要求的 Admin Key。', 'key')
            : !res.ok ? empty('无法读取 Key 列表', res.error, 'alert')
            : keys.length ? html`<div class="table-wrap"><table class="table"><thead><tr><th>标签</th><th>Key</th><th>账号</th><th>区域</th><th>最近使用</th><th></th></tr></thead>
              <tbody>${keys.map((k) => html`<tr><td>${k.label || '未命名'}${k.revoked ? html` <span class="chip" style="margin-left:6px">已吊销</span>` : ''}</td><td class="mono">${k.key_masked}</td><td class="mono">${k.user_id}</td><td>${regionBadge(k.region)}</td><td class="faint">${when(k.last_used_at)}</td>
                <td class="r">${k.revoked ? '' : html`<button class="btn btn-ghost btn-sm btn-danger" data-revoke="${k.prefix}">${raw(icon('trash'))}吊销</button>`}</td></tr>`)}</tbody></table></div>`
            : empty('还没有发放过 Key', demo ? '' : '用下面的表单，或点击右上角扫码登录。', 'key')}
        </section>
        <section class="card">
          <div class="card-head"><div><h2>此浏览器</h2><p>仪表盘请求使用的 Key</p></div></div>
          <dl class="rows"><div><dt>状态</dt><dd>${getKey() ? html`<span class="chip chip-up">已设置</span>` : html`<span class="chip">未设置</span>`}</dd></div>
            <div><dt>说明</dt><dd class="muted" style="font-weight:400;max-width:62%">未设置服务访问 Key 时，可使用本机已配置的账号。</dd></div></dl>
          <form id="browser-api-key" autocomplete="off" style="margin-top:16px">
            <div class="field"><label for="browser-api-key-value">X-API-Key</label><input id="browser-api-key-value" class="input mono" name="key" type="password" autocomplete="off"></div>
            <button class="btn btn-sm" type="submit">保存 Key</button>
            ${getKey() ? html`<button class="btn btn-sm" type="button" data-clear-key>清除 Key</button>` : ''}
          </form>
          <p class="muted">启动前设置 MI_FITNESS_ADMIN_KEY，在这里填入同一值。仅查看本地数据无需管理密钥。</p>
          <form id="browser-admin-key" autocomplete="off" style="margin-top:16px">
            <div class="field"><label for="browser-admin-key-value">X-Admin-Key（扫码、密码登录及密钥管理必填）</label><input id="browser-admin-key-value" class="input mono" name="key" type="password" autocomplete="off"></div>
            <p class="muted">用于管理与扫码，仅当前标签页有效。${getAdminKey() ? '已设置。' : '未设置。'}</p>
            <button class="btn btn-sm" type="submit">保存 Admin Key</button>
            ${getAdminKey() ? html`<button class="btn btn-sm" type="button" data-clear-admin-key>清除 Admin Key</button>` : ''}
          </form>
          <button class="btn btn-sm" data-copy-curl style="margin-top:16px">${raw(icon('copy'))}复制 cURL 示例</button>
        </section>
      </div>

      ${demo ? '' : html`<section class="card">
        <div class="card-head"><div><h2>账号密码登录</h2><p>使用小米账号密码直连官方接口换取 passToken 并签发 Key；密码不落盘、不记录日志。若触发风控或二次验证，可一键改用扫码登录。</p></div></div>
        <form id="password-login-form" autocomplete="off"><div class="form-row" style="margin-bottom:14px">
          <div class="field"><label for="pw-user">小米账号</label><input id="pw-user" class="input" name="username" placeholder="手机号 / 邮箱 / 小米 ID" required autocomplete="username"></div>
          <div class="field"><label for="pw-pass">密码</label><input id="pw-pass" class="input" name="password" type="password" required autocomplete="current-password"></div>
          <div class="field"><label for="pw-lb">标签（可选）</label><input id="pw-lb" class="input" name="label" placeholder="例如：本机登录"></div></div>
          ${regionPicker({ id: 'pw-rg', name: 'region', value: activeRegion, label: '云端区域', syncGroup: 'access' })}
          <button class="btn btn-primary" type="submit">${raw(icon('key'))}账号密码登录</button></form>
        <div id="password-login-notice-slot">${loginNoticeMarkup(ui.loginNotice)}</div>
      </section>`}

      ${demo ? '' : html`<section class="card">
        <div class="card-head"><div><h2>手动发放</h2><p>已有 userId 与 passToken 时，直接换取 Key。凭据会在发放时真实登录验证一次。</p></div></div>
        <form id="key-form" autocomplete="off"><div class="form-row" style="margin-bottom:14px">
          <div class="field"><label for="f-uid">userId</label><input id="f-uid" class="input mono" name="user_id" required></div>
          <div class="field"><label for="f-pt">passToken</label><input id="f-pt" class="input mono" name="pass_token" type="password" required autocomplete="new-password"></div>
          <div class="field"><label for="f-lb">标签（可选）</label><input id="f-lb" class="input" name="label" placeholder="例如：家里的树莓派"></div></div>
          ${regionPicker({ id: 'f-rg', name: 'region', value: activeRegion, label: '云端区域', syncGroup: 'access' })}
          <button class="btn btn-primary" type="submit">${raw(icon('key'))}发放 Key</button></form>
      </section>`}

      <section class="card">
        <div class="card-head"><div><h2>接口一览</h2><p>完整的交互式文档在后端的 <span class="mono">/docs</span></p></div></div>
        <div class="table-wrap"><table class="table"><tbody>${ENDPOINTS.map(([m, p, d]) => html`<tr><td style="width:64px"><span class="chip ${m === 'POST' ? 'chip-accent' : ''}">${m}</span></td><td class="mono">${p}</td><td class="muted">${d}</td></tr>`)}</tbody></table></div>
      </section>`);
  },
};
