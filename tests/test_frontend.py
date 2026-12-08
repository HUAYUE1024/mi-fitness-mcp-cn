"""Dashboard front-end guarantees: no emoji, CSP-safe markup, security headers, XSS-safe templating."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mi_fitness_mcp import api as api_module
from mi_fitness_mcp.web import DEFAULT_ASSETS_DIR

STATIC = DEFAULT_ASSETS_DIR / "static"
SOURCES = [
    *(STATIC / "js").rglob("*.js"),
    *(STATIC / "css").rglob("*.css"),
    *DEFAULT_ASSETS_DIR.rglob("*.html"),
]
EMOJI = re.compile(
    "[\U0001f000-\U0001faff☀-➿⬀-⯿←-⇿️‍]"
)
VIEWS = ["overview", "trends", "sleep", "insights", "data", "sync", "access"]


def test_there_are_front_end_sources_to_check():
    assert len(SOURCES) >= 15


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_emoji_anywhere_in_the_ui(path: Path):
    hits = EMOJI.findall(path.read_text(encoding="utf-8"))
    assert not hits, f"{path.name} 含有 emoji / 符号字符: {hits[:5]}"


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_inline_handlers_or_javascript_urls(path: Path):
    """CSP 为 script-src 'self'：内联事件属性会被浏览器静默拦截，等于坏掉的按钮。"""
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"\son[a-z]+\s*=\s*[\"'`]", text, re.I), "内联事件处理器"
    assert "javascript:" not in text.lower()


def test_html_shell_has_no_inline_script_and_loads_one_module():
    html = (DEFAULT_ASSETS_DIR / "templates" / "index.html").read_text(encoding="utf-8")
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html)
    assert inline == [], "内联 <script> 会被 CSP 拦截"
    assert html.count('type="module"') == 1
    assert 'name="viewport"' in html and "viewport-fit=cover" in html


def test_every_view_module_exists_and_is_wired_into_the_router():
    app_js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
    for view in VIEWS:
        assert (STATIC / "js" / "views" / f"{view}.js").exists()
        assert f"./views/{view}.js" in app_js


def test_old_monolith_is_gone():
    assert not (STATIC / "css" / "style.css").exists()


def test_templating_escapes_untrusted_values():
    """html`` 必须转义插值，否则 API Key 的标签、账号名之类字段就是 XSS 入口。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    dom = (STATIC / "js" / "lib" / "dom.js").as_posix()
    script = (
        f"import {{ html, raw }} from 'file:///{dom}';"
        "const evil = '<img src=x onerror=alert(1)>\"&';"
        "const out = String(html`<td>${evil}</td><td>${[evil, raw('<b>ok</b>')]}</td>`);"
        "if (/<img/.test(out)) { console.error('UNESCAPED', out); process.exit(1); }"
        "if (!out.includes('<b>ok</b>')) { console.error('raw lost', out); process.exit(2); }"
    )
    done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_sync_view_resumes_and_retries_only_failed_chunk(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        const saved = new Map();
        globalThis.sessionStorage = {
          getItem: (k) => saved.get(k), setItem: (k, v) => saved.set(k, v),
          removeItem: (k) => saved.delete(k),
        };
        const element = () => ({ dataset: {}, setAttribute() {}, append() {} });
        globalThis.document = { createElement: element, body: { appendChild: (el) => el } };
        globalThis.setTimeout = () => 1;
        const failed = { start_date: '2026-04-01', end_date: '2026-04-07', status: 'error' };
        let checks = 0, finished = false;
        const posts = [];
        globalThis.fetch = async (url, request) => {
          let data;
          if (url === '/api/sync') {
            posts.push(JSON.parse(request.body));
            data = { sync_id: String(posts.length), status: 'accepted' };
          } else if (url.startsWith('/api/sync/')) {
            checks++;
            data = finished ? { status: 'partial', results: [{ data_type: 'heart_rate',
              status: 'partial', error: 'fixture', chunks: [failed] }] } : { status: 'running' };
          } else {
            data = url.startsWith('/api/status') ? { mode: 'mi_fitness_cloud' } : { data: [] };
          }
          return { status: 200, text: async () => JSON.stringify(data) };
        };
        const { default: sync, startSync } = await import('./js/views/sync.js');
        const { state } = await import('./js/state.js');
        const root = () => {
          const clicks = [], job = {};
          return { clicks, job, isConnected: true, contains: () => true,
            addEventListener(type, fn) { if (type === 'click') clicks.push(fn); },
            querySelector: () => job };
        };
        const settle = async () => { for (let i = 0; i < 25; i++) await Promise.resolve(); };
        state.view = 'sync';
        await startSync({ data_types: ['heart_rate', 'sleep'] });
        await sync.load(root());
        await settle();
        assert.equal(checks, 1);
        // A fresh module represents a page reload. Only sessionStorage retains the ID.
        finished = true;
        const { default: reloaded } = await import('./js/views/sync.js?reload');
        const next = root();
        reloaded.init(next);
        await reloaded.load(next);
        await settle();
        assert.equal(checks, 2);
        assert.match(next.job.innerHTML, /data-retry="heart_rate"/);
        finished = false;
        const retry = { dataset: { retry: 'heart_rate', start: failed.start_date, end: failed.end_date },
          classList: { add() {}, remove() {} },
          closest(selector) { return selector === '[data-retry]' ? this : null; } };
        next.clicks.forEach((fn) => fn({ target: retry }));
        await settle();
        assert.deepEqual(posts[1], { data_types: ['heart_rate'], start_date: failed.start_date,
          end_date: failed.end_date, force_full_sync: true, background: true });
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_export_download_stream_and_fallback(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copyfile(STATIC / "js" / "lib" / "api.js", tmp_path / "api.mjs")
    script = """
        import assert from 'node:assert/strict';
        import { downloadFile } from './api.mjs';
        let requests = 0, selected = false, closed = false, aborted = false;
        const writes = [];
        const file = 'heart-rate.csv';
        const path = '/api/export';
        const params = { data_type: 'heart_rate', format: 'csv' };
        const headers = { 'X-API-Key': 'fixture-key' };
        globalThis.localStorage = { getItem: () => headers['X-API-Key'] };
        const picker = async ({ suggestedName }) => {
          assert.equal(suggestedName, file);
          selected = true;
          return { createWritable: async () => new WritableStream({
            write: (chunk) => writes.push(chunk),
            close: () => { closed = true; },
            abort: () => { aborted = true; },
          }) };
        };
        globalThis.window = { showSaveFilePicker: picker };
        let interrupted = false;
        globalThis.fetch = async (url, opts) => {
          requests++;
          assert.equal(url, '/api/export?data_type=heart_rate&format=csv');
          assert.deepEqual(opts.headers, headers);
          assert.equal(selected, true);
          return { ok: true, body: new ReadableStream({
            start(ctrl) {
              ctrl.enqueue('first');
              ctrl.enqueue('second');
              if (interrupted) ctrl.error(new Error('fixture interrupted')); else ctrl.close();
            },
          }), blob: () => assert.fail('buffered a stream-capable export') };
        };
        assert.equal(await downloadFile(path, params, file), true);
        assert.deepEqual(writes, ['first', 'second']);
        assert.equal(closed, true);
        interrupted = true;
        closed = false;
        await assert.rejects(downloadFile(path, params, file), /interrupted/);
        assert.equal(aborted, true);
        assert.equal(closed, false);

        window.showSaveFilePicker = async () => { throw new DOMException('fixture', 'AbortError'); };
        assert.equal(await downloadFile(path, params, file), false);
        assert.equal(requests, 2);

        delete window.showSaveFilePicker;
        let clicked = '';
        globalThis.document = { body: { append() {} }, createElement: () => ({
          click() { clicked = this.download; }, remove() {},
        }) };
        globalThis.setTimeout = (fn) => { fn(); };
        globalThis.fetch = async () => ({ ok: true, blob: async () => new Blob(['fallback']) });
        assert.equal(await downloadFile(path, params, file), true);
        assert.equal(clicked, file);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    with TestClient(api_module.app, base_url="http://127.0.0.1") as c:
        yield c


def test_dashboard_sends_strict_security_headers(client):
    resp = client.get("/", headers={"Accept": "text/html"})
    assert resp.status_code == 200
    csp = resp.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-eval" not in csp and "script-src 'self' 'unsafe-inline'" not in csp
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Cache-Control"] == "no-store"


def test_all_assets_referenced_by_the_page_are_served(client):
    page = client.get("/", headers={"Accept": "text/html"}).text
    urls = re.findall(r'(?:src|href)="(/static/[^"]+)"', page)
    assert len(urls) >= 8
    assert "/static/vendor/chart.umd.min.js" in urls
    for url in urls:
        assert client.get(url).status_code == 200, url
    for view in VIEWS:
        assert client.get(f"/static/js/views/{view}.js").status_code == 200


def test_vendored_chartjs_is_local_and_csp_safe():
    bundle = (STATIC / "vendor" / "chart.umd.min.js").read_text(encoding="utf-8")
    assert len(bundle) > 50_000
    assert not re.search(r"\beval\s*\(|new Function\s*\(", bundle)
    assert (STATIC / "vendor" / "CHARTJS-LICENSE.md").is_file()


def test_page_makes_no_third_party_requests(client):
    page = client.get("/", headers={"Accept": "text/html"}).text
    assert not re.search(r'(?:src|href)="https?://', page), "页面不应引用任何外部资源"


def test_api_error_sets_data_null_and_insights_handles_401_and_503(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
        globalThis.document = {
          dispatchEvent() {},
          addEventListener() {},
          createElement: () => ({ dataset: {}, setAttribute() {}, append() {} }),
          body: { appendChild: (el) => el },
        };
        globalThis.CustomEvent = class CustomEvent { constructor(type) { this.type = type; } };
        let status = 401, detail = 'Invalid API key';
        globalThis.fetch = async () => ({
          status,
          text: async () => JSON.stringify({ detail }),
        });
        const { get } = await import('./js/lib/api.js');
        const res401 = await get('/api/report', { start_date: '2026-04-01', end_date: '2026-04-07' });
        assert.equal(res401.ok, false);
        assert.equal(res401.status, 401);
        assert.equal(res401.data, null);
        assert.equal(res401.error, 'Invalid API key');

        const { default: insights } = await import('./js/views/insights.js');
        const root = { isConnected: true, innerHTML: '' };
        await insights.load(root);
        assert.match(root.innerHTML, /无法生成报告/);
        assert.match(root.innerHTML, /无法读取纪录/);
        assert.match(root.innerHTML, /无法读取心率/);
        assert.match(root.innerHTML, /无法检测缺口/);
        assert.match(root.innerHTML, /Invalid API key/);

        status = 503;
        detail = 'Server not configured';
        await insights.load(root);
        assert.match(root.innerHTML, /Server not configured/);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_charts_destroy_on_view_switch_and_prune_disconnected(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        const listeners = new Map();
        globalThis.document = {
          documentElement: {},
          body: { appendChild() {} },
          createElement: () => ({ style: {} }),
          addEventListener(type, fn) { listeners.set(type, fn); },
        };
        globalThis.getComputedStyle = () => ({ color: '', getPropertyValue: () => '' });
        let created = 0, destroyed = 0;
        globalThis.Chart = class FakeChart {
          constructor() { created++; }
          destroy() { destroyed++; }
        };
        const { chart, destroyChartsIn } = await import('./js/lib/charts.js');
        const makeEl = () => ({
          isConnected: true,
          innerHTML: '',
          querySelector: () => ({ getContext: () => ({}) }),
        });
        const el1 = makeEl(), el2 = makeEl();
        const root = { contains: (node) => node === el1 || node === el2 };
        const pts = [{ date: '2026-04-01', value: 100 }, { date: '2026-04-02', value: 200 }];
        chart(el1, pts);
        chart(el2, pts);
        assert.equal(created, 2);
        assert.equal(destroyed, 0);

        destroyChartsIn(root);
        assert.equal(destroyed, 2);
        assert.equal(el1._chart, null);
        assert.equal(el2._chart, null);

        // Theme switch must not recreate destroyed view charts.
        listeners.get('theme-changed')();
        assert.equal(created, 2);

        // Disconnected elements are pruned automatically when drawing a new chart.
        const el3 = makeEl(), el4 = makeEl();
        chart(el3, pts);
        assert.equal(created, 3);
        el3.isConnected = false;
        chart(el4, pts);
        assert.equal(created, 4);
        assert.equal(destroyed, 3);
        assert.equal(el3._chart, null);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_qr_poll_runs_sequentially_and_revokes_object_url_on_cleanup(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        const revoked = [];
        globalThis.URL = {
          createObjectURL: () => 'blob:qr-fixture',
          revokeObjectURL: (u) => revoked.push(u),
        };
        const modalEl = {
          isConnected: true,
          className: '',
          innerHTML: '',
          querySelector(sel) {
            if (sel === '#qr-img') return (this._img ??= { src: '' });
            if (sel === '#qr-msg') return (this._msg ??= { textContent: '' });
            if (sel === '#qr-left') return (this._left ??= { textContent: '' });
            if (sel === '[data-copy-url]') return { addEventListener() {} };
            return null;
          },
          addEventListener() {},
          remove() { this.isConnected = false; },
        };
        globalThis.document = {
          createElement: () => ({
            firstChild: modalEl,
            addEventListener() {},
            remove() { modalEl.isConnected = false; },
          }),
          body: { append() {}, appendChild: (el) => el },
          addEventListener() {},
          removeEventListener() {},
          dispatchEvent() {},
        };
        globalThis.CustomEvent = class CustomEvent { constructor(type) { this.type = type; } };
        const scheduled = [];
        let clearedTimeouts = 0;
        globalThis.setTimeout = (fn) => { scheduled.push(fn); return scheduled.length; };
        globalThis.clearTimeout = () => { clearedTimeouts++; };
        globalThis.setInterval = () => 99;
        globalThis.clearInterval = () => {};

        let inFlight = 0, maxInFlight = 0, pollCount = 0;
        let releaseFirstPoll;
        globalThis.fetch = async (url) => {
          if (url.startsWith('/api/auth/qr/start')) {
            return { status: 200, text: async () => JSON.stringify({ qr_token: 'tok1', expires_in: 120, login_url: 'https://account.xiaomi.com/qr' }) };
          }
          if (url === '/api/auth/qr/tok1.png') {
            return { ok: true, blob: async () => new Blob(['png']) };
          }
          if (url.startsWith('/api/auth/qr/poll')) {
            pollCount++;
            inFlight++;
            maxInFlight = Math.max(maxInFlight, inFlight);
            if (pollCount === 1) {
              await new Promise((resolve) => { releaseFirstPoll = resolve; });
              inFlight--;
              return { status: 200, text: async () => JSON.stringify({ status: 'waiting' }) };
            }
            inFlight--;
            return { status: 200, text: async () => JSON.stringify({ status: 'expired' }) };
          }
          return { status: 200, text: async () => JSON.stringify({ data: [] }) };
        };

        const { default: access } = await import('./js/views/access.js');
        const root = { isConnected: true };
        await access.startQr(root);
        assert.equal(modalEl._img.src, 'blob:qr-fixture');
        assert.equal(scheduled.length, 1);

        // Start first poll: no second timer is scheduled until first poll settles.
        const firstRun = scheduled.shift()();
        assert.equal(scheduled.length, 0);
        releaseFirstPoll();
        await firstRun;
        assert.equal(maxInFlight, 1);
        assert.equal(scheduled.length, 1);

        // Second poll gets expired: polling stops and object URL is revoked.
        await scheduled.shift()();
        assert.equal(scheduled.length, 0);
        assert.deepEqual(revoked, ['blob:qr-fixture']);
        assert.match(modalEl._msg.textContent, /已过期/);
        assert.ok(clearedTimeouts >= 1);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_format_rounding_modal_idempotency_and_sync_clears_finished_job(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        import { duration, pace } from './js/lib/format.js';
        assert.equal(pace(359.7), `6'00"`);
        assert.equal(duration(419.7), '7 小时 00 分');
        assert.equal(duration(59.6), '1 小时 00 分');

        // modal().close() must be idempotent (onClose fires once).
        let closes = 0;
        const dlg = {
          innerHTML: '',
          addEventListener() {},
          querySelector() { return null; },
        };
        const scrim = {
          firstChild: dlg,
          className: '',
          innerHTML: '',
          dataset: {},
          setAttribute() {},
          append() {},
          addEventListener() {},
          remove() {},
        };
        globalThis.document = {
          activeElement: null,
          createElement: () => scrim,
          body: { append() {}, appendChild: (el) => el },
          addEventListener() {},
          removeEventListener() {},
        };
        const { modal } = await import('./js/lib/ui.js');
        const m = modal('hello', { onClose: () => { closes++; } });
        m.close();
        m.close();
        assert.equal(closes, 1);

        // sync.js must clear JOB_KEY from sessionStorage once a job reaches terminal status.
        globalThis.localStorage = { getItem: () => '' };
        const saved = new Map();
        globalThis.sessionStorage = {
          getItem: (k) => saved.get(k),
          setItem: (k, v) => saved.set(k, v),
          removeItem: (k) => saved.delete(k),
        };
        globalThis.setTimeout = () => 1;
        globalThis.clearTimeout = () => {};
        globalThis.fetch = async (url) => {
          if (url === '/api/sync') {
            return { status: 200, text: async () => JSON.stringify({ sync_id: 'job-done', status: 'accepted' }) };
          }
          if (url === '/api/sync/job-done') {
            return { status: 200, text: async () => JSON.stringify({ status: 'ok', records_added: 1, records_updated: 0, records_skipped: 0 }) };
          }
          return { status: 200, text: async () => JSON.stringify({ data: [] }) };
        };
        const { default: sync, startSync } = await import('./js/views/sync.js');
        const { state } = await import('./js/state.js');
        state.view = 'sync';
        const root = { isConnected: true, innerHTML: '', querySelector: () => ({ innerHTML: '' }) };
        await startSync({ data_types: ['heart_rate'] });
        assert.equal(saved.get('mi_fitness_sync_job'), 'job-done');
        await sync.load(root);
        for (let i = 0; i < 20; i++) await Promise.resolve();
        assert.equal(saved.has('mi_fitness_sync_job'), false);
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr
