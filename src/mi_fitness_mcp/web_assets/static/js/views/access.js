import { html, raw } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { clearCache, get, post, del, getKey, setKey, getAdminKey, setAdminKey } from '../lib/api.js';
import { empty, on, toast, busy, copy, confirmDialog, modal } from '../lib/ui.js';
import { bindRegionPickers, regionBadge, regionCompactPicker, regionMeta, regionPicker, setPickerValue } from '../lib/regions.js';
import { state } from '../state.js';

const ENDPOINTS = [
  ['GET', '/api/overview', '某天的健康快照'], ['GET', '/api/report', '区间报告，对比上一周期'], ['GET', '/api/annual-report', '年度健康报告与专属人格'],
  ['GET', '/api/metric-series', '16 个指标的时间序列'], ['GET', '/api/activity-samples', '分钟 / 30 分钟 / 小时步数与热量明细'], ['GET', '/api/sleep-summary', '睡眠规律与分期占比'],
  ['GET', '/api/heart-rate-summary', '逐日心率与区间分布'], ['GET', '/api/records', '个人纪录与连续达标'], ['GET', '/api/gaps', '缺数据的日期'],
  ['GET', '/api/export', '导出 CSV / JSON'], ['POST', '/api/sync', '同步（可后台运行）'], ['POST', '/api/auth/token-login', 'userId + passToken 验证并直接登录'],
  ['POST', '/api/auth/login', '小米账号密码登录'],
];
const ui = {
  loginRun: 0, tokenLoginRun: 0, qr: null, timer: null, tick: null, qrUrl: null, qrToken: null, qrAbort: null, qrRun: 0, seq: 0,
  loginNotice: null, qrNotice: null, region: null, session: null, refreshStatus: false,
  mcpClient: 'claude', mcpAgent: true, mcpSync: false, mcpDemo: false,
};
const MCP_CLIENTS = [
  ['claude', 'Claude Desktop'],
  ['cursor', 'Cursor'],
  ['codex', 'Codex CLI'],
  ['uvx', 'uvx / 通用 MCP'],
  ['brief', 'CLI 简报'],
];

function notifyAuthChanged() {
  clearCache();
  if (typeof document !== 'undefined' && typeof CustomEvent !== 'undefined' && document.dispatchEvent) {
    document.dispatchEvent(new CustomEvent('auth-changed'));
  }
}

function completeDirectLogin(root, { userId, region }, view) {
  const activeRegion = regionMeta(region || ui.region || 'cn').id;
  ui.region = activeRegion;
  setLoginNotice(root, null);
  setQrNotice(root, null);
  state.firstSync = { step: 'range', userId };
  state.statusAt = 0;
  try { sessionStorage.removeItem('mi_fitness_sync_job'); } catch { /* ignore */ }
  state.status = {
    ...(state.status || {}),
    mode: 'mi_fitness_cloud',
    user_id: userId,
    region: activeRegion,
    connected: true,
    error: null,
  };
  const currentKey = getKey();
  if (ui.session?.unlocked && currentKey) {
    setKey('');
  } else {
    notifyAuthChanged();
  }
  toast(`已登录小米账号 ${userId}（${regionMeta(activeRegion).name}），可直接同步与查看数据`, 'ok', '登录成功');
  return view.load(root);
}

function buildMcpSnippet() {
  if (ui.mcpClient === 'brief') {
    return 'mi-fitness-mcp brief --days 7 --metrics steps sleep' + (ui.mcpDemo ? ' --demo' : '');
  }
  const args = ['serve'];
  if (ui.mcpAgent) args.push('--agent');
  if (ui.mcpAgent && ui.mcpSync) args.push('--allow-recent-sync');
  if (ui.mcpDemo) args.push('--demo');
  if (ui.mcpClient === 'codex') {
    return `codex mcp add mi-fitness -- mi-fitness-mcp ${args.join(' ')}`;
  }
  const server = ui.mcpClient === 'uvx'
    ? { command: 'uvx', args: ['mi-fitness-mcp', ...args] }
    : { command: 'mi-fitness-mcp', args };
  return JSON.stringify({ mcpServers: { 'mi-fitness': server } }, null, 2);
}

function mcpWorkbenchMarkup() {
  const code = buildMcpSnippet();
  const brief = ui.mcpClient === 'brief';
  const targetHint = {
    claude: '写入 Claude Desktop 配置文件（claude_desktop_config.json）后重启客户端。',
    cursor: '写入 Cursor MCP 配置（~/.cursor/mcp.json 或项目 .cursor/mcp.json）。',
    codex: '在终端执行上述命令，自动注册到 Codex CLI。',
    uvx: '免预装：通过 uvx 直接拉起最新版 MCP Server，适用于任何标准 MCP 客户端。',
    brief: '在本机终端执行，检查 JSON 后按需分享。纯聊天客户端可用「洞察 / 给 Agent」。',
  }[ui.mcpClient] || '内置 5 个 Prompt 模板：晨间简报 / 周度复盘 / 睡眠排查 / 训练负荷 / 年度回顾';
  const modeNote = ui.mcpDemo
    ? '演示模式：使用本地合成数据，不读取真实账号或数据库。'
    : brief ? '本地只读，不联网。请先在本机完成同步。'
    : ui.mcpAgent
      ? (ui.mcpSync ? '只读个人 Agent + 显式授权的近期 1-7 天同步（每小时最多 1 次）。' : '推荐：6 个只读本地工具，不加载云端凭据，直接只读打开本地 SQLite。')
      : '完整 26 工具模式：包含全部查询（含日内活动明细）、分析、年度报告导出与云端同步工具。';
  return html`<section class="card" id="mcp-workbench">
    <div class="card-head">
      <div><h2>一键接入 AI 客户端</h2><p>能启动本地进程用 MCP；只能运行命令用 CLI 简报。</p></div>
      <div class="seg" role="group" aria-label="选择 AI 客户端">${MCP_CLIENTS.map(([id, name]) =>
        html`<button type="button" data-mcp-client="${id}" aria-pressed="${String(ui.mcpClient === id)}">${name}</button>`)}</div>
    </div>
    <div class="mcp-controls">
      <div class="mcp-toggles">
        ${brief ? '' : html`<button type="button" class="toggle-chip" data-mcp-opt="agent" aria-pressed="${String(ui.mcpAgent)}">只读 Agent 模式</button>`}
        ${!brief && ui.mcpAgent && !ui.mcpDemo ? html`<button type="button" class="toggle-chip" data-mcp-opt="sync" aria-pressed="${String(ui.mcpSync)}">允许近期同步</button>` : ''}
        <button type="button" class="toggle-chip" data-mcp-opt="demo" aria-pressed="${String(ui.mcpDemo)}">演示数据</button>
      </div>
      <button type="button" class="btn btn-primary btn-sm" data-copy-mcp>${raw(icon('copy'))}${brief ? '复制命令' : '复制配置'}</button>
    </div>
    <pre class="mcp-code" id="mcp-code-preview">${code}</pre>
    <div class="mcp-foot"><span class="field-hint">${modeNote}</span><span class="field-hint">${targetHint}${brief ? '' : ' 内置 5 个 Prompt：晨间简报 / 周度复盘 / 睡眠排查 / 训练负荷 / 年度回顾。'}</span></div>
  </section>`;
}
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

function proxyGuide() {
  const { protocol, hostname, origin } = globalThis.location || {};
  const https = protocol === 'https:' && /^[a-z0-9.\-:\[\]]+$/i.test(hostname);
  return html`<details class="maintenance" id="qr-guide">
    <summary>HTTPS 反代配置向导</summary>
    <p>1. ${https ? `检测到 ${origin}。请先核实这是你管理的外部地址。` : '请先用正式 HTTPS 域名打开仪表盘，或改用本机直连。'}</p>
    <p>2. 仅允许可信代理访问回源端口。代理须覆盖单个 X-Forwarded-Proto: https，不要改写 Origin。应用环境示例：</p>
    <pre data-proxy-config>MI_FITNESS_PUBLIC_ORIGIN=${https ? origin : 'https://fitness.example.org'}
MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,${https ? hostname : 'fitness.example.org'}
MI_FITNESS_ADMIN_VIA_PROXY=1
MI_FITNESS_ADMIN_PROXY_IPS=127.0.0.1,::1</pre>
    <p>示例假设同机回源。请核实实际代理连接 IP 和回源 Host，不要信任客户端转发的地址。</p>
    ${https ? html`<button type="button" class="btn btn-sm" data-copy-proxy>复制反代配置（不含密钥）</button>` : ''}
    <p>3. 使用 uv 时，可将上面四行保存到仓库外的 dashboard.env。单独配置 MI_FITNESS_API_KEY 和 MI_FITNESS_ADMIN_KEY，重启后在「此浏览器」分别填写。</p>
    <pre>uv run --extra all --env-file ~/.config/mi-fitness-mcp/dashboard.env mi-fitness-mcp dashboard --no-browser</pre>
    <p>4. 无桌面或终端提示设置 keyring 密码？请在服务端配置 MI_FITNESS_SECRET_KEY_FILE 指向只允许服务账号读取的固定主密钥文件，再重启。已有凭据请先备份，不要覆盖原密钥。检查不向小米取票。</p>
    <button type="button" class="btn btn-sm" data-qr-check>检查扫码权限</button>
  </details>`;
}

async function cancelQrTicket(token) {
  const res = await post('/api/auth/qr/cancel', { token });
  if (res.raw?.status === 'issuing' || res.raw?.status === 'confirmed') {
    toast('扫码确认已提交，关闭窗口不会撤销登录。请检查当前账号和已签发的 Key。', 'info');
  }
}

function qrAccessError(res) {
  const reason = res.raw?.detail ? res.error : '请检查代理访问规则和「此浏览器」中的访问及管理密钥。';
  if (res.status === 401 || res.status === 403) {
    const advice = {
      'Invalid X-Admin-Key': '请在「此浏览器」重新填写 X-Admin-Key（管理密钥）。',
      'Missing X-API-Key header': '请在「此浏览器」填写 X-API-Key（访问密钥）。',
      'Invalid API key': '请检查 X-API-Key 是否填错或已吊销。',
      'API key expired': '访问密钥已过期，请更换 X-API-Key。',
    };
    return `扫码请求被拒绝（${res.status}）：${advice[res.raw?.detail] || reason}`;
  }
  return `扫码权限检查失败：${res.error || '请刷新页面并检查服务版本。'}`;
}

function qrNoticeMarkup(notice) {
  if (!notice) return '';
  if (notice.checked) return html`<p class="muted" role="status">${notice.message}</p>`;
  if (notice.blocked) return html`<div class="notice-box" role="alert"><p>${notice.message}</p>
    ${notice.retry ? html`<button type="button" class="btn btn-sm" data-qr>重新生成</button>` : ''}
  </div>`;
  return html`<div id="qr-region-notice" class="notice-box" role="alert">
    <p>${notice.message}</p>
    <div class="btn-row">
      ${notice.canCompat ? html`<button type="button" class="btn btn-sm btn-primary" data-qr-compat-retry>${raw(icon('qr'))}启用代理兼容扫码并重试</button>` : ''}
      <button type="button" class="btn btn-sm" data-focus-pw>改用密码登录</button>
    </div>
  </div>`;
}

function loginNoticeMarkup(notice) {
  if (!notice) return '';
  if (notice.status === 'qr_region') return html`<p class="muted" role="alert">${notice.message}</p>`;
  const safeUrl = safeXiaomiUrl(notice.verificationUrl);
  const boundMeta = notice.verificationId && notice.username
    ? html`<div class="notice-meta"><span class="chip chip-warn">待完成二次验证（5 分钟内有效）</span><span>目标账号：${notice.username} · 区域 ${regionMeta(notice.region).name}</span></div>`
    : '';
  return html`<div id="password-login-notice" class="notice-box" role="status">
    ${boundMeta}
    <p>${notice.message}</p>
    <div class="btn-row">
      ${safeUrl ? html`<a class="btn btn-sm btn-primary" href="${safeUrl}" target="_blank" rel="noopener noreferrer">打开小米官方验证页</a>` : ''}
      ${notice.verificationId ? html`<button type="button" class="btn btn-sm btn-ghost" data-cancel-verify>取消本次验证</button>` : ''}
      <button type="button" class="btn btn-sm" data-qr data-qr-region="#pw-rg">${raw(icon('qr'))}改用扫码登录</button>
    </div>
  </div>`;
}

function setLoginNotice(root, notice) {
  ui.loginNotice = notice;
  const slot = root?.querySelector?.('#password-login-notice-slot');
  if (slot) slot.innerHTML = String(loginNoticeMarkup(notice));
}

function setQrNotice(root, notice) {
  ui.qrNotice = notice;
  const qrSlot = root?.querySelector?.('#qr-notice-slot');
  if (qrSlot) {
    qrSlot.innerHTML = String(qrNoticeMarkup(notice));
    return;
  }
  const fallbackSlot = root?.querySelector?.('#password-login-notice-slot');
  if (fallbackSlot) fallbackSlot.innerHTML = String(notice ? loginNoticeMarkup({ status: 'qr_region', message: notice.message }) : '');
}

export default {
  id: 'access',
  title: '接入',
  subtitle: () => '小米账号登录、本机仪表盘解锁、AI 客户端与 API Key',

  init(root) {
    bindRegionPickers(root, (nextRegion) => { ui.region = nextRegion; });
    on(root, 'click', '[data-qr]', (e, button) => this.startQr(root, button));
    on(root, 'click', '[data-copy-proxy]', () =>
      copy(root.querySelector('[data-proxy-config]').textContent, '已复制四项反代配置，不含任何密钥'));
    on(root, 'click', '[data-qr-check]', (e, button) => this.startQr(root, button, true));
    on(root, 'click', '[data-qr-compat-retry]', (e, button) => {
      const compat = root.querySelector?.('#qr-compat');
      if (compat) compat.checked = true;
      setQrNotice(root, null);
      return this.startQr(root, root.querySelector?.('[data-qr]') || button);
    });
    on(root, 'click', '[data-focus-pw]', () => { root.querySelector?.('#pw-user')?.focus?.(); });
    on(root, 'click', '[data-cancel-verify]', () => { setLoginNotice(root, null); });
    on(root, 'click', '[data-lock-session]', (e, button) => busy(button, async () => {
      const result = await post('/api/auth/session/logout', {});
      if (!root.isConnected) return;
      if (!result.ok) return toast(result.error, 'error', '锁定失败');
      state.firstSync = null;
      state.status = null;
      state.statusAt = 0;
      try { sessionStorage.removeItem('mi_fitness_sync_job'); } catch { /* ignore */ }
      notifyAuthChanged();
      toast('已锁定当前浏览器的本机仪表盘会话', 'info');
      await this.load(root);
    }));
    const repaintMcp = (button) => {
      const box = root.querySelector?.('#mcp-workbench');
      if (!box) return;
      box.outerHTML = String(mcpWorkbenchMarkup());
      const { mcpClient, mcpOpt } = button.dataset;
      root.querySelector(mcpClient ? `[data-mcp-client="${mcpClient}"]` : `[data-mcp-opt="${mcpOpt}"]`)?.focus({ preventScroll: true });
    };
    on(root, 'click', '[data-mcp-client]', (e, b) => { ui.mcpClient = b.dataset.mcpClient; repaintMcp(b); });
    on(root, 'click', '[data-mcp-opt]', (e, b) => {
      const opt = b.dataset.mcpOpt;
      if (opt === 'agent') { ui.mcpAgent = !ui.mcpAgent; if (!ui.mcpAgent) ui.mcpSync = false; }
      else if (opt === 'sync') ui.mcpSync = !ui.mcpSync;
      else if (opt === 'demo') { ui.mcpDemo = !ui.mcpDemo; if (ui.mcpDemo) ui.mcpSync = false; }
      repaintMcp(b);
    });
    on(root, 'click', '[data-copy-mcp]', () =>
      copy(buildMcpSnippet(), ui.mcpClient === 'brief' ? '简报命令已复制' : 'MCP 配置已复制'));
    on(root, 'click', '[data-check-connection]', (e, button) => busy(button, async () => {
      const flow = state.firstSync, key = getKey();
      if (flow?.step !== 'check' || !key) return;
      const res = await get('/api/status', { deep: Boolean(flow.canSync) });
      if (!root.isConnected || getKey() !== key || state.firstSync !== flow) return;
      if (res.ok && res.data?.connected && res.data.user_id) {
        state.firstSync = { step: 'range', userId: res.data.user_id, canSync: Boolean(flow.canSync) };
      } else {
        flow.error = res.error || res.data?.error || '尚未连通，请核对所选区域后重试。';
      }
      await this.load(root);
    }));
    on(root, 'click', '[data-copy-curl]', () => copy(`curl "${location.origin}/api/overview" -H "X-API-Key: ${getKey() || 'mif_sk_...'}"`, 'cURL 命令已复制'));
    on(root, 'click', '[data-clear-key]', () => { state.firstSync = null; state.status = null; state.statusOk = false; state.statusAt = 0; setLoginNotice(root, null); setKey(''); toast('已清除 X-API-Key', 'info'); this.load(root); });
    on(root, 'click', '[data-clear-admin-key]', () => { setLoginNotice(root, null); setAdminKey(''); toast('已清除 X-Admin-Key', 'info'); this.load(root); });
    on(root, 'click', '[data-revoke]', (e, b) => busy(b, async () => {
      if (!(await confirmDialog('吊销这个 Key？', `前缀 ${b.dataset.revoke}。使用它的程序会立刻失去访问权限，无法撤销。`, '吊销'))) return;
      if (!root.isConnected) return;
      const res = await del(`/api/auth/keys/${encodeURIComponent(b.dataset.revoke)}`);
      if (!root.isConnected) return;
      res.ok ? toast('Key 已吊销', 'ok') : toast(res.error, 'error', '吊销失败');
      await this.load(root);
    }));
    root.addEventListener('submit', (e) => {
      if (globalThis.isSecureContext === false && e.target.id !== 'browser-api-key') {
        e.preventDefault();
        e.target.reset();
        toast('登录与管理凭据需要本机直连或 HTTPS', 'error');
        return;
      }
      if (e.target.id === 'dashboard-unlock-form') {
        e.preventDefault();
        const form = e.target;
        const token = String(new FormData(form).get('token') ?? '').trim();
        if (!token) return;
        const input = form.querySelector?.('input[name="token"]');
        if (input) input.value = '';
        return busy(form.querySelector('button[type=submit]'), async () => {
          const res = await post('/api/auth/session/unlock', { token });
          if (!root.isConnected) return;
          if (!res.ok) return toast(res.error, 'error', '解锁失败');
          form.reset?.();
          state.status = null;
          ui.refreshStatus = true;
          if (getKey() && !ui.session?.env_api_key) {
            setKey('');
          } else {
            notifyAuthChanged();
          }
          toast('本机仪表盘会话已解锁', 'ok');
          await this.load(root);
        });
      }
      if (['browser-api-key', 'browser-admin-key'].includes(e.target.id)) {
        e.preventDefault();
        const value = String(new FormData(e.target).get('key') ?? '').trim();
        setLoginNotice(root, null);
        setQrNotice(root, null);
        if (e.target.id === 'browser-api-key') {
          if (value !== getKey()) {
            state.firstSync = null;
            state.status = null;
            state.statusOk = false;
            state.statusAt = 0;
            ui.refreshStatus = Boolean(value);
          }
          setKey(value);
          toast(value ? 'X-API-Key 已保存，正在生效' : '已清除 X-API-Key', value ? 'ok' : 'info');
        } else {
          setAdminKey(value);
          toast(value ? 'X-Admin-Key 已保存，正在生效' : '已清除 X-Admin-Key', value ? 'ok' : 'info');
        }
        this.load(root);
        return;
      }
      if (e.target.id === 'token-login-form') {
        e.preventDefault();
        const form = e.target;
        const f = new FormData(form);
        const payload = {
          user_id: String(f.get('user_id') ?? '').trim(),
          pass_token: String(f.get('pass_token') ?? '').trim(),
          region: String(f.get('region') ?? 'cn'),
        };
        const ptInput = form.querySelector?.('input[name="pass_token"]');
        if (ptInput) ptInput.value = '';
        const runId = ++ui.tokenLoginRun;
        return busy(form.querySelector('button[type=submit]'), async () => {
          const res = await post('/api/auth/token-login', payload);
          if (runId !== ui.tokenLoginRun || !root.isConnected || form.isConnected === false) return;
          if (!res.ok) return toast(res.error, 'error', '登录失败');
          form.reset?.();
          root.querySelectorAll?.('[data-region-picker][data-sync-group="access"]').forEach((p) => setPickerValue(p, res.raw?.region || payload.region));
          await completeDirectLogin(root, { userId: res.raw?.user_id || payload.user_id, region: res.raw?.region || payload.region }, this);
        });
      }
      if (e.target.id === 'password-login-form') {
        e.preventDefault();
        const form = e.target;
        const f = new FormData(form);
        const payload = {
          username: String(f.get('username') ?? '').trim(),
          password: String(f.get('password') ?? ''),
          region: String(f.get('region') ?? 'cn'),
          label: String(f.get('label') ?? '').trim() || null,
        };
        if (ui.session?.unlocked === true) payload.issue_key = false;
        const notice = ui.loginNotice;
        const canResume = notice?.verificationId
          && (!notice.expiresAt || Date.now() < notice.expiresAt)
          && (!notice.username || notice.username.toLowerCase() === payload.username.toLowerCase())
          && (!notice.region || notice.region === payload.region);
        if (canResume) payload.verification_id = notice.verificationId;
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
          if (res.raw?.status === 'ok' && res.raw?.logged_in && !res.raw?.api_key) {
            form.reset?.();
            root.querySelectorAll?.('[data-region-picker][data-sync-group="access"]').forEach((p) => setPickerValue(p, res.raw?.region || payload.region));
            await completeDirectLogin(root, { userId: res.raw.user_id, region: res.raw.region || payload.region }, this);
            return;
          }
          if (res.raw?.status === 'ok' && res.raw?.api_key) {
            setLoginNotice(root, null);
            form.reset?.();
            root.querySelectorAll?.('[data-region-picker][data-sync-group="access"]').forEach((p) => setPickerValue(p, ui.region || 'cn'));
            this.reveal(root, res.raw.api_key, true, Array.isArray(res.raw.scopes) && res.raw.scopes.includes('sync'));
            return;
          }
          const verificationUrl = res.raw?.status === 'verification_required' ? safeXiaomiUrl(res.raw.verification_url) : '';
          setLoginNotice(root, {
            status: res.raw?.status,
            message: verificationUrl ? '请在小米官方页面完成验证，然后回到这里重新输入密码。若未自动打开，请点击下方按钮。'
              : res.raw?.message || '小米账号要求额外验证，请改用扫码登录。',
            verificationUrl,
            verificationId: verificationUrl ? res.raw.verification_id : null,
            username: payload.username,
            region: payload.region,
            expiresAt: verificationUrl ? Date.now() + 300000 : 0,
          });
          if (verificationUrl && e.isTrusted) {
            try { window.open(verificationUrl, '_blank', 'noopener,noreferrer'); } catch { /* use the visible link */ }
          }
        });
        return;
      }
      if (e.target.id === 'session-key-form') {
        e.preventDefault();
        const form = e.target;
        const f = new FormData(form);
        const rawScope = String(f.get('scope_preset') ?? 'read');
        const scopes = rawScope === 'read_sync' ? ['read', 'sync'] : ['read'];
        const rawDays = String(f.get('expires_in_days') ?? '').trim();
        const payload = {
          label: String(f.get('label') ?? '').trim() || 'session-issued',
          scopes,
          ...(rawDays ? { expires_in_days: Number(rawDays) } : {}),
        };
        busy(form.querySelector('button[type=submit]'), async () => {
          const res = await post('/api/auth/keys/from-session', payload);
          if (!root.isConnected) return;
          if (!res.ok) return toast(res.error, 'error', '发放失败');
          form.reset?.();
          this.reveal(root, res.raw.api_key);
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

  reveal(root, key, fromLogin = false, canSync = false) {
    const m = modal(html`<h2 class="card-title" style="margin-bottom:6px">API Key 已生成</h2>
      <p class="muted" style="margin-bottom:16px">完整的 Key 只显示这一次，请现在保存。</p>
      <input class="input mono" readonly value="${key}" aria-label="API Key">
      <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:20px">
        <button class="btn" data-copy>${raw(icon('copy'))}复制</button>
        <button class="btn btn-primary" data-use>在此浏览器中使用</button></div>`, { onClose: () => { if (root.isConnected && (!state.view || state.view === 'access')) this.load(root); } });
    m.el.querySelector('input').addEventListener('focus', (e) => e.target.select());
    m.el.querySelector('[data-copy]').addEventListener('click', () => copy(key, 'Key 已复制'));
    m.el.querySelector('[data-use]').addEventListener('click', () => {
      state.firstSync = fromLogin ? { step: canSync ? 'check' : 'readonly', canSync } : null;
      state.status = null;
      ui.refreshStatus = true;
      setLoginNotice(root, null);
      setKey(key);
      toast('已保存到此浏览器', 'ok');
      m.close();
    });
  },

  async startQr(root, trigger = null, checkOnly = false) {
    if (state.status?.mode === 'demo') return;
    return busy(trigger, async () => {
      this.stopQr();
      const runId = ++ui.qrRun;
      const regionSelector = trigger?.dataset?.qrRegion || '#qr-region';
      const region = root.querySelector?.(regionSelector)?.value || root.querySelector?.('#qr-region')?.value || 'cn';
      const compat = root.querySelector?.('#qr-compat');
      const grantSync = root.querySelector?.('#qr-grant-sync');
      const params = compat?.checked ? { region, allow_unconfirmed_region: true } : { region };
      if (ui.session?.unlocked === true) params.issue_key = false;
      else if (grantSync?.checked) params.grant_sync = true;
      const preflightParams = ui.session?.unlocked === true ? { issue_key: false } : undefined;
      const check = await post('/api/auth/qr/preflight', {}, preflightParams);
      if (runId !== ui.qrRun || !root.isConnected) return;
      if (!check.ok || check.raw?.ready !== true) {
        const showGuide = check.raw?.detail === 'Origin not allowed' || check.status === 503;
        setQrNotice(root, { blocked: true, showGuide, message: qrAccessError(check) });
        const guide = root.querySelector?.('#qr-guide');
        if (guide && showGuide) {
          guide.hidden = false;
          guide.open = true;
        }
        return;
      }
      if (checkOnly) {
        const mode = check.raw.transport === 'trusted_proxy' ? '已识别可信 HTTPS 反代' : '已验证直连';
        setQrNotice(root, { checked: true, message: `${mode}，扫码权限与凭据库预检通过，尚未取票。` });
        return;
      }
      const res = await post('/api/auth/qr/start', {}, params);
      const { qr_token: token, expires_in: ttl, login_url: url } = res.raw || {};
      if (runId !== ui.qrRun || !root.isConnected) {
        if (res.ok && token) void cancelQrTicket(token);
        return;
      }
      if (res.status === 401 || res.status === 403) {
        setQrNotice(root, { blocked: true, message: qrAccessError(res) });
        return;
      }
      if (res.status === 409) {
        const canCompat = Boolean(compat && !compat.checked && /代理兼容扫码/.test(res.error || ''));
        setQrNotice(root, { message: res.error, canCompat });
        if (canCompat) compat.focus?.();
        else root.querySelector?.('#pw-user')?.focus?.();
        return;
      }
      if (!res.ok || !token || !Number.isInteger(ttl) || ttl <= 0) {
        if (res.ok && token) void cancelQrTicket(token);
        const message = res.error?.startsWith('已取票') ? res.error : `扫码取票失败：${res.error || '返回的票据不完整'}`;
        setQrNotice(root, { blocked: true, retry: true, message });
        return;
      }
      setQrNotice(root, null);
      setLoginNotice(root, null);
      ui.qrToken = token;
      const ac = typeof AbortController !== 'undefined' ? new AbortController() : null;
      ui.qrAbort = ac;
      const deadline = Date.now() + ttl * 1000;
      let polling = false;
      const m = modal(html`<h2 class="card-title" style="margin-bottom:4px">扫码登录</h2>
        <p class="muted" id="qr-msg" role="status" style="margin-bottom:16px">${res.raw.region_verified === false
          ? '票据区域未确认。请核对账号区域，扫码后还需验证运动健康服务会话。' : ''}手机打开「设置 / 小米账号」扫一扫，在手机上确认。</p>
        <div class="qr-frame is-loading"><img id="qr-img" alt="登录二维码" width="220" height="220" style="display:block"></div>
        <div style="display:flex;justify-content:space-between;align-items:center;color:var(--text-3);font-size:12.5px;margin-bottom:16px"><span id="qr-left" class="num"></span>${url ? html`<button class="btn btn-ghost btn-sm" data-copy-url>复制登录链接</button>` : ''}</div>
        <div style="display:flex;justify-content:flex-end;gap:10px"><button type="button" hidden class="btn btn-primary" data-qr-again>重新生成</button><button class="btn" data-close>取消</button></div>`, { dismissOnBackdrop: false, onClose: () => { ui.qr = null; this.stopQr(); } });
      ui.qr = m;
      try {
        const { blob } = await import('../lib/api.js');
        const objUrl = URL.createObjectURL(await blob(`/api/auth/qr/${token}.png`, undefined, ac ? { signal: ac.signal } : undefined));
        if (runId !== ui.qrRun || !m.el.isConnected) {
          URL.revokeObjectURL(objUrl);
          return;
        }
        ui.qrUrl = objUrl;
        const img = m.el.querySelector('#qr-img');
        img.src = objUrl;
        await img.decode?.();
        m.el.querySelector('.qr-frame')?.classList?.remove('is-loading');
      } catch {
        if (runId !== ui.qrRun || !m.el.isConnected) return;
        m.close();
        setQrNotice(root, { blocked: true, retry: true, message: '已获取扫码票据，但二维码图片加载失败。请检查图片请求的权限和响应后重试。' });
        return;
      }
      if (runId !== ui.qrRun || !m.el.isConnected) return;
      if (url) m.el.querySelector('[data-copy-url]')?.addEventListener('click', () => copy(url, '登录链接已复制'));
      const hideTicket = (message) => {
        m.el.querySelector('#qr-msg').textContent = message;
        const frame = m.el.querySelector('.qr-frame');
        if (frame) frame.hidden = true;
        const copyUrl = m.el.querySelector('[data-copy-url]');
        if (copyUrl) copyUrl.hidden = true;
        m.el.querySelector('#qr-left').textContent = '';
      };
      const finish = (message) => {
        this.stopQr();
        hideTicket(message);
        const retry = m.el.querySelector('[data-qr-again]');
        if (retry) {
          retry.hidden = false;
          retry.focus?.({ preventScroll: true });
          retry.addEventListener('click', () => { m.close(); this.startQr(root, trigger); }, { once: true });
        }
      };
      const expired = '二维码已过期，请重新生成。';
      const paint = () => {
        const left = Math.ceil((deadline - Date.now()) / 1000);
        if (left <= 0) {
          clearInterval(ui.tick);
          ui.tick = null;
          // A final long poll may still return the only copy of the new key.
          if (polling) hideTicket('正在等待最后一次扫码确认…');
          else finish(expired);
          return;
        }
        m.el.querySelector('#qr-left').textContent = `有效期剩余 ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
      };
      const pollNext = async () => {
        if (runId !== ui.qrRun || !m.el.isConnected) return;
        if (Date.now() >= deadline) return finish(expired);
        polling = true;
        const r = await get('/api/auth/qr/poll', { token }, ac ? { signal: ac.signal } : undefined);
        polling = false;
        if (runId !== ui.qrRun || !m.el.isConnected) return;
        if (r.ok && r.raw?.status === 'confirmed') {
          ui.qrToken = null;
          if (!r.raw.logged_in && !r.raw.api_key) {
            return finish('扫码已确认，但本页未收到登录结果。请先检查接入状态或已签发的 Key。');
          }
          this.stopQr();
          setLoginNotice(root, null);
          m.close();
          if (r.raw.logged_in && !r.raw.api_key) {
            await completeDirectLogin(root, { userId: r.raw.user_id, region: r.raw.region || region }, this);
          } else {
            this.reveal(root, r.raw.api_key, true, Array.isArray(r.raw.scopes) && r.raw.scopes.includes('sync'));
          }
          return;
        }
        if (r.raw?.status === 'expired' || r.status === 404) {
          ui.qrToken = null;
          return finish(expired);
        }
        if (!r.ok || r.raw?.status !== 'waiting') {
          if (r.status === 503 && /凭据|keyring/i.test(r.error)) {
            return finish(`登录保存失败：${r.error}`);
          }
          return finish(`扫码轮询失败：${r.error || '未收到有效状态'}`);
        }
        if (Date.now() >= deadline) return finish(expired);
        ui.timer = setTimeout(pollNext, 1000);
      };
      ui.timer = setTimeout(pollNext, 1000);
      ui.tick = setInterval(paint, 1000);
      paint();
    });
  },

  stopQr() {
    ui.qrRun += 1;
    clearTimeout(ui.timer);
    clearInterval(ui.tick);
    ui.timer = ui.tick = null;
    if (ui.qrAbort) {
      ui.qrAbort.abort();
      ui.qrAbort = null;
    }
    if (ui.qrToken) {
      void cancelQrTicket(ui.qrToken);
      ui.qrToken = null;
    }
    if (ui.qrUrl) {
      URL.revokeObjectURL(ui.qrUrl);
      ui.qrUrl = null;
    }
  },

  cleanup() {
    const m = ui.qr;
    ui.qr = null;
    ui.loginRun += 1;
    ui.tokenLoginRun += 1;
    ui.loginNotice = null;
    ui.qrNotice = null;
    this.stopQr();
    m?.close();
  },

  async load(root) {
    const seq = ++ui.seq;
    const sessRes = await get('/api/auth/session');
    if (!root.isConnected || seq !== ui.seq) return;
    const session = sessRes.ok && sessRes.raw && typeof sessRes.raw === 'object' ? sessRes.raw : null;
    ui.session = session;
    const demo = state.status?.mode === 'demo' || session?.demo === true;
    if (ui.mcpHostDemo !== demo) {
      ui.mcpHostDemo = ui.mcpDemo = demo;
      ui.mcpAgent = true;
      ui.mcpSync = false;
    }
    const canUnlock = Boolean(session?.can_unlock);
    const unlocked = Boolean(session?.unlocked);
    if (!demo && unlocked && session?.stale_api_key && getKey()) {
      setKey('');
      return this.load(root);
    }
    const hasSessionMeta = session && typeof session.unlocked === 'boolean';
    // Remote session metadata deliberately omits the server's key configuration.
    const remote = session?.direct_local === false;
    const needStatus = ui.refreshStatus;
    ui.refreshStatus = false;
    if (needStatus && !demo && (unlocked || Boolean(getKey()))) {
      const statusRes = await get('/api/status', { deep: false }).catch(() => null);
      if (!root.isConnected || seq !== ui.seq) return;
      state.status = statusRes?.ok && statusRes.data ? statusRes.data : null;
      state.statusOk = Boolean(statusRes?.ok);
    }
    const skipKeys = demo || (hasSessionMeta && (
      remote ? !getKey() || !getAdminKey()
        : session.env_admin_key ? (!getAdminKey() || (session.env_api_key && !getKey())) : !unlocked
    ));
    const res = skipKeys
      ? { ok: false, status: canUnlock ? 401 : 403, data: [], error: '' }
      : await get('/api/auth/keys');
    if (!root.isConnected || seq !== ui.seq) return;
    const keys = res.ok ? res.data : [];
    const loggedIn = !demo && state.status?.mode === 'mi_fitness_cloud' && Boolean(state.status?.user_id);
    const usingIssuedKeyOnly = Boolean(getKey()) && getKey().startsWith('mif_sk_') && !unlocked;
    const canIssueFromSession = loggedIn && !usingIssuedKeyOnly;
    const flow = state.firstSync;
    const activeRegion = regionMeta(ui.region || state.status?.region || 'cn').id;
    ui.region = activeRegion;

    const headlessUnconfigured = !demo && session && !canUnlock && !session.env_admin_key && !session.env_api_key && !session.trust_loopback;
    const adminOnlyHeadless = !demo && session && !canUnlock && session.env_admin_key && !session.env_api_key && !unlocked && !session.trust_loopback;
    const browserStatusChip = unlocked
      ? html`<span class="chip chip-up">本机仪表盘已就绪</span>`
      : demo ? html`<span class="chip chip-up">演示模式免密</span>`
      : canUnlock ? html`<span class="chip chip-warn">等待本机会话解锁</span>`
      : getKey() ? html`<span class="chip chip-up">已设置 X-API-Key</span>`
      : html`<span class="chip">未设置</span>`;
    const browserStatusNote = unlocked
      ? '本机仪表盘已解锁。可使用扫码、账号密码或 passToken 登录。'
      : remote ? '远程扫码需使用 HTTPS，分别填入 X-API-Key 和 X-Admin-Key。本机解锁口令仅限本机直连。'
      : canUnlock
        ? '服务重启或锁定后，请使用本次启动的终端口令重新解锁。'
        : headlessUnconfigured
          ? '当前以无头 API 模式启动且未配置环境变量。本地使用请运行 mi-fitness-mcp dashboard；无头部署请设置 MI_FITNESS_API_KEY 与 MI_FITNESS_ADMIN_KEY 后重启。'
          : adminOnlyHeadless
            ? '仅设置 MI_FITNESS_ADMIN_KEY 不能单独解锁管理或扫码接口；请同时配置 MI_FITNESS_API_KEY（或传入已签发 X-API-Key），或改用 mi-fitness-mcp dashboard 本机解锁会话。'
            : '真实模式下默认需填入 X-API-Key；演示模式或开启 MI_FITNESS_TRUST_LOOPBACK=1 时本机直连可免填。';

    root.innerHTML = String(html`
      ${!demo && canUnlock && !unlocked ? html`<section class="card unlock-card">
        <div class="card-head">
          <div><h2>解锁本次本机仪表盘</h2><p>每次启动 <span class="mono">mi-fitness-mcp dashboard</span> 会自动生成仅内存保存的会话口令，防止本机其他程序越权读取健康数据。</p></div>
        </div>
        <form id="dashboard-unlock-form" class="unlock-form" autocomplete="off">
          <div class="field">
            <label for="dashboard-unlock-token">本次会话口令（见本机启动终端，请勿转发）</label>
            <input id="dashboard-unlock-token" class="input mono" name="token" type="password" placeholder="mif_ses_..." required autocomplete="off">
          </div>
          <button class="btn btn-primary" type="submit">${raw(icon('key'))}解锁本次会话</button>
        </form>
      </section>` : ''}

      ${!demo && flow && getKey() && (!loggedIn || ['readonly', 'check', 'range', 'syncing'].includes(flow.step)) ? html`<section class="card">
        <div class="card-head"><div><h2>${flow.step === 'readonly' ? '只读 Key 已就绪' : '首次同步'}</h2><p>${flow.step === 'readonly'
          ? '当前 Key 仅含只读权限（read），可查看和导出已有本地数据。如需在此浏览器执行首次同步，请先解锁本机仪表盘直接登录，或勾选「同时授予此登录 Key 同步权限」后重新扫码。'
          : '登录后检查连接，再选择范围并同步，最后查看首张图表。'}</p></div></div>
        ${flow.step === 'readonly' ? html`<a class="btn btn-primary" href="#overview">查看已有数据</a>`
          : flow.step === 'check' ? html`<button type="button" class="btn btn-primary" data-check-connection>检查连接</button>
          ${flow.error ? html`<p class="down" role="status" style="margin-top:10px">${flow.error}</p>` : ''}`
          : html`<a class="btn btn-primary" data-first-sync href="#sync">${flow.step === 'syncing' ? '查看同步进度' : '连接正常，去选同步范围'}</a>`}
      </section>` : ''}

      <div class="grid g-main">
        <section class="card">
          <div class="card-head">
            <div><h2>${demo ? '演示模式' : '登录小米账号'}</h2><p>${demo ? '演示模式不联网、不连接真实小米账号。' : unlocked
              ? '扫码、密码或 passToken 登录会替换本机默认账号。已运行的 MCP 需重启后才会切换。'
              : '扫码或密码登录可签发账号专用 Key，不会替换已有的本机默认账号。'}</p></div>
            ${demo ? '' : html`<div class="qr-bar">${regionCompactPicker({ id: 'qr-region', value: activeRegion, label: '扫码区域', syncGroup: 'access' })}
              <button class="btn btn-primary btn-sm" data-qr>${raw(icon('qr'))}扫码登录</button></div>`}
          </div>
          ${demo ? '' : html`
            ${loggedIn ? html`<div class="account-banner" role="status">
              <div class="account-banner-meta">
                <span class="chip chip-up">${state.status?.connected ? '已连接小米云' : '已登录'}</span>
                <span>账号 <b class="mono">${state.status.user_id}</b></span>
                ${regionBadge(state.status.region || activeRegion)}
              </div>
              <div class="btn-row">
                ${flow?.step === 'readonly' || flow?.step === 'check' ? '' : html`<a class="btn btn-primary btn-sm" data-first-sync href="#sync">去同步数据</a>`}
                <a class="btn btn-sm" href="#overview">查看健康总览</a>
              </div>
            </div>` : ''}
            <div class="qr-compat-row">
              <label class="check"><input type="checkbox" id="qr-compat"> 代理兼容扫码（仅限票据区域无法确认时）</label>
              ${unlocked ? '' : html`<label class="check"><input type="checkbox" id="qr-grant-sync"> 同时授予此登录 Key 同步权限（read + sync，默认仅只读）</label>`}
            </div>
            <div id="qr-notice-slot">${qrNoticeMarkup(ui.qrNotice)}</div>
            ${remote || globalThis.location?.protocol === 'https:' || ui.qrNotice?.showGuide ? proxyGuide() : ''}

            <hr class="login-divider">
            <div class="login-section-head">
              <div><h3>passToken 直接登录</h3><p>验证成功会替换本机默认账号，不额外签发 Key。请重启已运行的 MCP。</p></div>
            </div>
            <form id="token-login-form" autocomplete="off">
              <div class="form-row" style="margin-bottom:14px">
                <div class="field"><label for="tl-uid">userId</label><input id="tl-uid" class="input mono" name="user_id" placeholder="小米数字 ID" required></div>
                <div class="field"><label for="tl-pt">passToken</label><input id="tl-pt" class="input mono" name="pass_token" type="password" placeholder="粘贴 passToken" required autocomplete="new-password"></div>
              </div>
              ${regionPicker({ id: 'tl-rg', name: 'region', value: activeRegion, label: '云端区域', syncGroup: 'access' })}
              <button class="btn btn-primary" type="submit">${raw(icon('key'))}验证并直接登录</button>
            </form>

            <hr class="login-divider">
            <div class="login-section-head">
              <div><h3>账号密码登录</h3><p>直连小米官方接口验证，密码不落盘、不记录日志；遇风控或二次验证可改用扫码或 passToken</p></div>
            </div>
            <form id="password-login-form" autocomplete="off"><div class="form-row" style="margin-bottom:14px">
              <div class="field"><label for="pw-user">小米账号</label><input id="pw-user" class="input" name="username" placeholder="手机号 / 邮箱 / 小米 ID" required autocomplete="username"></div>
              <div class="field"><label for="pw-pass">密码</label><input id="pw-pass" class="input" name="password" type="password" required autocomplete="current-password"></div>
              ${unlocked ? '' : html`<div class="field"><label for="pw-lb">标签（可选）</label><input id="pw-lb" class="input" name="label" placeholder="例如：本机登录"></div>`}</div>
              ${regionPicker({ id: 'pw-rg', name: 'region', value: activeRegion, label: '云端区域', syncGroup: 'access' })}
              <button class="btn" type="submit">${raw(icon('key'))}账号密码登录</button></form>
            <div id="password-login-notice-slot">${loginNoticeMarkup(ui.loginNotice)}</div>`}
        </section>

        <section class="card">
          <div class="card-head"><div><h2>此浏览器</h2><p>${unlocked ? '本机解锁会话与远程连接选项' : '本机会话与远程密钥设置'}</p></div></div>
          <dl class="rows">
            <div><dt>状态</dt><dd>${browserStatusChip}</dd></div>
            <div><dt>说明</dt><dd class="muted" style="font-weight:400;max-width:66%">${browserStatusNote}</dd></div>
          </dl>
          ${unlocked ? html`<details class="maintenance" style="margin-top:16px;padding-top:14px;border-top:1px solid var(--line)">
            <summary>高级：手动配置 X-API-Key / X-Admin-Key（仅远程或自定义服务需要）</summary>
            <form id="browser-api-key" class="browser-auth-form" autocomplete="off">
              <div class="field"><label for="browser-api-key-value">X-API-Key</label><input id="browser-api-key-value" class="input mono" name="key" type="password" autocomplete="off" placeholder="本机已解锁，通常无需填写"></div>
              <div class="btn-row">
                <button class="btn btn-sm" type="submit">保存 Key</button>
                ${getKey() ? html`<button class="btn btn-sm" type="button" data-clear-key>清除 Key</button>` : ''}
              </div>
            </form>
            <form id="browser-admin-key" class="browser-auth-form" autocomplete="off">
              <div class="field"><label for="browser-admin-key-value">X-Admin-Key（远程或环境变量管理密钥）</label><input id="browser-admin-key-value" class="input mono" name="key" type="password" autocomplete="off"></div>
              <p class="field-hint">仅当前标签页有效。${getAdminKey() ? '已设置。' : '未设置。'}</p>
              <div class="btn-row">
                <button class="btn btn-sm" type="submit">保存 Admin Key</button>
                ${getAdminKey() ? html`<button class="btn btn-sm" type="button" data-clear-admin-key>清除 Admin Key</button>` : ''}
              </div>
            </form>
          </details>` : html`<form id="browser-api-key" class="browser-auth-form" autocomplete="off">
            <div class="field"><label for="browser-api-key-value">X-API-Key</label><input id="browser-api-key-value" class="input mono" name="key" type="password" autocomplete="off" placeholder="填入 MI_FITNESS_API_KEY 或已签发的 mif_sk_..."></div>
            <div class="btn-row">
              <button class="btn btn-sm" type="submit">保存 Key</button>
              ${getKey() ? html`<button class="btn btn-sm" type="button" data-clear-key>清除 Key</button>` : ''}
            </div>
          </form>
          <p class="helper-note">无头 API 模式请先设置 MI_FITNESS_ADMIN_KEY 后重启，并在此填入同一值。</p>
          <form id="browser-admin-key" class="browser-auth-form" autocomplete="off">
            <div class="field"><label for="browser-admin-key-value">X-Admin-Key（远程或环境变量管理密钥）</label><input id="browser-admin-key-value" class="input mono" name="key" type="password" autocomplete="off"></div>
            <p class="field-hint">仅当前标签页有效。${getAdminKey() ? '已设置。' : '未设置。'}</p>
            <div class="btn-row">
              <button class="btn btn-sm" type="submit">保存 Admin Key</button>
              ${getAdminKey() ? html`<button class="btn btn-sm" type="button" data-clear-admin-key>清除 Admin Key</button>` : ''}
            </div>
          </form>`}
          <div class="btn-row" style="margin-top:16px">
            <button class="btn btn-sm" data-copy-curl>${raw(icon('copy'))}复制 cURL 示例</button>
            ${unlocked ? html`<button class="btn btn-sm btn-ghost" type="button" data-lock-session>锁定当前浏览器</button>` : ''}
          </div>
        </section>
      </div>

      ${mcpWorkbenchMarkup()}

      <section class="card">
        <div class="card-head"><div><h2>外部程序 API Key（进阶）</h2><p>仅为第三方脚本或远程 REST 调用签发独立可吊销的 Key；日常本机登录不需要签发 Key</p></div></div>
        ${res.status === 403 || res.status === 401 ? empty(canUnlock && !unlocked ? '请先解锁本机仪表盘会话' : '需要管理员或访问权限', res.error || '解锁本机会话或填入服务端密钥后可管理外部 API Key。', 'key')
          : !res.ok ? empty('无法读取 Key 列表', res.error, 'alert')
          : keys.length ? html`<div class="table-wrap"><table class="table"><thead><tr><th>标签</th><th>Key</th><th>账号</th><th>区域</th><th>最近使用</th><th></th></tr></thead>
            <tbody>${keys.map((k) => html`<tr><td>${k.label || '未命名'}${k.revoked ? html` <span class="chip" style="margin-left:6px">已吊销</span>` : ''}</td><td class="mono">${k.key_masked}</td><td class="mono">${k.user_id}</td><td>${regionBadge(k.region)}</td><td class="faint">${when(k.last_used_at)}</td>
              <td class="r">${k.revoked ? '' : html`<button class="btn btn-ghost btn-sm btn-danger" data-revoke="${k.prefix}">${raw(icon('trash'))}吊销</button>`}</td></tr>`)}</tbody></table></div>`
          : empty('还没有为外部程序签发过 Key', demo ? '' : '本地仪表盘与 MCP 无需签发 Key；仅需对外开放脚本接口时再展开下方手动签发。', 'key')}
        ${demo ? '' : html`${canIssueFromSession ? html`<form id="session-key-form" autocomplete="off" style="margin-top:16px;padding-top:14px;border-top:1px solid var(--line)">
          <div class="login-section-head"><div><h3>从当前已登录账号签发 Key</h3><p>默认只读，无需重复粘贴 passToken；仅在确实需要外部触发同步时选择「只读 + 同步」。</p></div></div>
          <div class="form-row" style="margin-bottom:12px">
            <div class="field"><label for="sk-lb">标签（可选）</label><input id="sk-lb" class="input" name="label" placeholder="例如：家庭脚本"></div>
            <div class="field"><label for="sk-scope">权限范围</label><select id="sk-scope" class="select" name="scope_preset"><option value="read">仅只读（推荐）</option><option value="read_sync">只读 + 同步</option></select></div>
            <div class="field"><label for="sk-days">有效期（天，可选）</label><input id="sk-days" class="input" name="expires_in_days" type="number" min="1" max="3650" placeholder="留空表示不过期"></div>
          </div>
          <button class="btn btn-primary btn-sm" type="submit">${raw(icon('key'))}直接签发外部 Key</button>
        </form>` : ''}
        <details class="maintenance" style="margin-top:18px;padding-top:14px;border-top:1px solid var(--line)">
          <summary>高级：手动为外部脚本签发独立 API Key</summary>
          <form id="key-form" autocomplete="off" style="margin-top:14px"><div class="form-row" style="margin-bottom:14px">
            <div class="field"><label for="f-uid">userId</label><input id="f-uid" class="input mono" name="user_id" required></div>
            <div class="field"><label for="f-pt">passToken</label><input id="f-pt" class="input mono" name="pass_token" type="password" required autocomplete="new-password"></div>
            <div class="field"><label for="f-lb">标签（可选）</label><input id="f-lb" class="input" name="label" placeholder="例如：家里的树莓派"></div></div>
            ${regionPicker({ id: 'f-rg', name: 'region', value: activeRegion, label: '云端区域', syncGroup: 'access' })}
            <button class="btn" type="submit">${raw(icon('key'))}签发独立 Key</button></form>
        </details>`}
      </section>

      <section class="card">
        <div class="card-head"><div><h2>接口一览</h2><p>完整的交互式文档在后端的 <span class="mono">/docs</span></p></div></div>
        <div class="table-wrap"><table class="table"><tbody>${ENDPOINTS.map(([m, p, d]) => html`<tr><td style="width:68px"><span class="chip ${m === 'POST' ? 'chip-accent' : 'chip-get'}">${m}</span></td><td class="mono">${p}</td><td class="muted">${d}</td></tr>`)}</tbody></table></div>
      </section>`);
  },
};
