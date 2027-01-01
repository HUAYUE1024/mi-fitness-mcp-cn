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


@pytest.mark.parametrize("failure", ["error", "incomplete"])
@pytest.mark.parametrize("has_tail", [False, True])
@pytest.mark.parametrize("gaps_only", [False, True])
def test_sync_view_resumes_from_failed_chunk_through_original_end(tmp_path, failure, has_tail, gaps_only):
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
        const failed = { start_date: '2026-04-01', end_date: '2026-04-07', status: process.argv[1] };
        const pending = process.argv[2] === 'True' ? { start_date: '2026-04-08', end_date: '2026-04-21' } : null;
        const retryEnd = pending?.end_date ?? failed.end_date;
        const gapsOnly = process.argv[3] === 'True';
        let checks = 0, finished = false;
        const posts = [];
        globalThis.fetch = async (url, request) => {
          let data;
          if (url === '/api/sync') {
            posts.push(JSON.parse(request.body));
            data = { sync_id: String(posts.length), status: 'accepted' };
          } else if (url.startsWith('/api/sync/')) {
            checks++;
            data = finished ? { status: 'partial', gaps_only: gapsOnly, results: [{ data_type: 'heart_rate',
              status: 'partial', error: 'fixture', chunks: [failed], unprocessed_range: pending }] } : { status: 'running' };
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
        assert.ok(next.job.innerHTML.includes('data-end="' + retryEnd + '"'));
        if (pending) assert.match(next.job.innerHTML, /未处理.*2026-04-08.*2026-04-21/);
        finished = false;
        const retry = { dataset: { retry: 'heart_rate', start: failed.start_date, end: retryEnd },
          classList: { add() {}, remove() {} },
          closest(selector) { return selector === '[data-retry]' ? this : null; } };
        next.clicks.forEach((fn) => fn({ target: retry }));
        await settle();
        assert.deepEqual(posts[1], { data_types: ['heart_rate'], start_date: failed.start_date,
          end_date: retryEnd, ...(gapsOnly ? { gaps_only: true } : { force_full_sync: true }), background: true });
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script, failure, str(has_tail), str(gaps_only)], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("result", ["plotted", "empty", "incomplete"])
def test_first_sync_only_navigates_for_a_successful_nonempty_chart(tmp_path, result):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = """
        import assert from 'node:assert/strict';
        const mode = process.argv[1];
        const date = '2026-04-06', end = '2026-04-12';
        const posts = [], probes = [];
        globalThis.location = { hash: '#sync' };
        globalThis.document = {
          createElement: () => ({ dataset: {}, setAttribute() {}, append() {} }),
          body: { appendChild: (el) => el },
        };
        globalThis.setTimeout = () => 1;
        globalThis.fetch = async (url, request) => {
          let data;
          if (url.startsWith('/api/status')) data = { mode: 'mi_fitness_cloud', user_id: 'fixture' };
          else if (url === '/api/coverage') data = { data: [] };
          else if (url === '/api/sync') {
            posts.push(JSON.parse(request.body));
            data = { sync_id: 'job' };
          } else if (url === '/api/sync/job') {
            const status = mode === 'incomplete' ? mode : 'ok';
            data = { status, results: [{ status, data_type: 'daily_activity', added: Number(mode !== 'empty'),
              updated: 0, skipped: 0, chunks: [{ status, start_date: date, end_date: end }] }] };
          } else {
            probes.push(url);
            const metric = new URL(url, 'http://localhost').searchParams.get('metric');
            data = { data: metric === 'active_kcal' ? [{ date, value: 42 }] : [] };
          }
          return { status: 200, text: async () => JSON.stringify(data) };
        };
        const { default: sync } = await import('./js/views/sync.js');
        const { state } = await import('./js/state.js');
        state.view = 'sync';
        state.firstSync = { step: 'range', userId: 'fixture' };
        const handlers = {}, job = {};
        const root = { isConnected: true, contains: () => true, querySelector: () => job,
          addEventListener: (kind, handler) => (handlers[kind] ??= []).push(handler) };
        sync.init(root);
        await sync.load(root);
        assert.match(root.innerHTML, /首次同步/);
        assert.equal(posts.length, 0);
        for (const [id, value] of [['sync-start', date], ['sync-end', end]]) {
          handlers.input[0]({ target: { id, value } });
        }
        const button = { classList: { add() {}, remove() {} },
          closest(selector) { return selector === '[data-run]' ? this : null; } };
        for (const click of handlers.click) click({ target: button });
        for (let i = 0; i < 80; i++) await Promise.resolve();
        assert.equal(posts.length, 1);
        assert.equal(posts[0].start_date, date);
        assert.equal(posts[0].end_date, end);
        if (mode === 'plotted') {
          assert.equal(location.hash, 'trends');
          assert.equal(state.nextTrendMetric, 'active_kcal');
          assert.deepEqual(state.range, { start: date, end, preset: 'custom' });
          assert.equal(probes.length, 2);
        } else {
          assert.equal(location.hash, '#sync');
          assert.equal(state.firstSync.step, 'range');
          assert.equal(probes.length, 0);
          assert.match(job.innerHTML, mode === 'empty' ? /没有读到可绘制的指标/ : /只重试此段/);
        }
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script, result], cwd=tmp_path,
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
    monkeypatch.setenv("MI_FITNESS_TRUST_LOOPBACK", "1")
    monkeypatch.delenv("MI_FITNESS_API_KEY", raising=False)
    monkeypatch.delenv("MI_FITNESS_ADMIN_KEY", raising=False)
    with TestClient(api_module.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as c:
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
    assert any(re.fullmatch(r"/static/v/[a-f0-9]{12}/vendor/chart\.umd\.min\.js", u) for u in urls)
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


def _run_module_test(tmp_path, script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    shutil.copytree(STATIC / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    done = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=tmp_path,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert done.returncode == 0, done.stderr


def test_report_draws_isolated_zero_and_does_not_bridge_missing_days(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        const { reportBoard } = await import('./js/views/report.js');
        const report = {
          period: { start_date: '2024-03-01', end_date: '2024-03-03' },
          previous_period: { start_date: '2024-02-27', end_date: '2024-02-29' },
          metrics: { avg_daily_steps: 3000 }, previous_metrics: {}, change_pct: {},
          daily: { steps: { current: [0, null, 6000], previous: [null, null, null] } },
        };
        const board = String(reportBoard(report));
        assert.match(board, /有效 2 \/ 3 天/);
        assert.match(board, />3,000<\/b>/);
        assert.equal((board.match(/class="current-line"/g) || []).length, 2);
        assert.match(board, /M0 200.00h0/);
        assert.doesNotMatch(board, /NaN|Infinity|undefined/);
        const partial = String(reportBoard({
          ...report, previous_metrics: { avg_daily_steps: 100 }, change_pct: { avg_daily_steps: 0 },
          comparison: {
            period: { start_date: '2024-03-01', end_date: '2024-03-02', days: 2 },
            previous_period: { start_date: '2024-02-27', end_date: '2024-02-28', days: 2 },
            metrics: { avg_daily_steps: 100 }, previous_metrics: { avg_daily_steps: 100 },
          },
        }));
        assert.match(partial, /可比区间变化/);
        assert.match(partial, /100 vs 100/);
        report.daily.steps.current.fill(null);
        assert.match(String(reportBoard(report)), /暂无每日步数记录/);
        report.metrics = { workout_count: 2, workout_kcal: 0 };
        report.previous_metrics = { workout_count: 1, workout_kcal: null };
        report.coverage = { current: { workout_kcal_records: 1 }, previous: { workout_kcal_records: 0 } };
        const table = String(reportBoard(report));
        assert.match(table, /本期运动消耗：仅统计有热量记录的运动（1 \/ 2 次）/);
        assert.match(table, /上期运动消耗：运动未记录热量/);
        assert.match(table, /平均静息心率（按有效日）/);
    """)


def test_activity_ring_and_spark_preserve_unknowns_and_measurements(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { ring, spark } = await import('./js/lib/charts.js');
        assert.match(ring(null, 8000), /暂无记录/);
        assert.doesNotMatch(ring(null, 8000), /class="progress"|<b>0%/);
        assert.match(ring(0, 8000), /<b>0%/);
        assert.doesNotMatch(ring(0, 8000), /class="progress"/);
        assert.match(ring(7999, 8000), /<b>99%/);
        assert.match(ring(10000, 8000), /<b>125%/);
        const points = [1, 2, 4, 5].map(i => ({date:'2026-04-0' + i, value:i}));
        assert.equal(spark(points, '#fff').match(/stroke-linecap/g).length, 2);
        assert.equal(spark(points.slice(0, 1), '#fff'), '');
    """)


def test_raw_workouts_render_zero_but_not_missing_calories(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { default: data } = await import('./js/views/data.js');
        const { state } = await import('./js/state.js');
        state.range = { start: '2026-04-06', end: '2026-04-07' };
        const row = { activity_type: 'run', duration_minutes: 60 };
        globalThis.fetch = async () => ({ status: 200, text: async () =>
          JSON.stringify({data: [{...row, calories_kcal: 0}, {...row, calories_kcal: null}]}) });
        const root = {isConnected: true, contains: () => true, addEventListener(_, fn) {
          fn({target: {closest: s => s === '[data-seg]' ? {dataset:{seg:'workouts'}} : null}});
        }};
        data.init(root);
        await new Promise(setImmediate);
        assert.equal((root.innerHTML.match(/>0(?:\.00)? kcal</g) || []).length, 1);
        assert.doesNotMatch(root.innerHTML, /null kcal/);
    """)


def test_trends_coverage_aggregation_and_measured_resting_only(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { default: trends } = await import('./js/views/trends.js');
        const { default: overview } = await import('./js/views/overview.js');
        const { state } = await import('./js/state.js');
        state.range = { start: '2026-04-06', end: '2026-04-12' };
        const clicks = [];
        const root = {
          isConnected: true, contains: () => true, querySelector: id => id.startsWith('#c-') ? {} : null,
          addEventListener(type, fn) { if (type === 'click') clicks.push(fn); },
        };
        const calls = [];
        globalThis.fetch = async (url) => {
          const params = new URL(url, 'http://localhost').searchParams;
          const metric = params.get('metric');
          calls.push(params);
          const resting = metric === 'resting_heart_rate';
          const evidence = {
            coverage: { observed_days: 2, days_in_range: 7, missing_days: 5 },
            data_through: '2026-04-07', source: resting ? 'none' : undefined,
          };
          const value = params.get('aggregation') === 'avg' ? 3000 : 6000;
          const data = url.startsWith('/api/dashboard')
            ? { overview: { date: state.range.end, today: { steps: 7999 }, last_7_days: {} },
                report: { metrics: {} },
                series: { steps: [], resting_heart_rate: [], sleep_minutes: [], spo2: [], stress: [] },
                evidence: { resting_heart_rate: { source: 'none' } } }
            : resting ? [] : [{ date: state.range.start, value }];
          return { status: 200, text: async () => JSON.stringify({ data, evidence: { [metric]: evidence } }) };
        };
        trends.init(root);
        const click = async (attr, dataset) => {
          const button = { dataset, closest: (s) => s === attr ? button : null };
          clicks.forEach(fn => fn({ target: button }));
          await new Promise(setImmediate);
        };
        await click('[data-seg]', { seg: 'week' });
        assert.match(root.innerHTML, /有效日均/);
        await click('[data-aggregate]', { aggregate: 'avg' });
        assert.equal(calls.at(-1).get('aggregation'), 'avg');
        assert.match(root.innerHTML, /3,000 步/);
        assert.match(root.innerHTML, /有效 2 \/ 7 天 · 缺 5 天 · 最后记录 2026-04-07/);
        await click('[data-aggregate]', { aggregate: 'sum' });
        await click('[data-metric-opt]', { metricOpt: 'total_sleep_minutes' });
        assert.equal(calls.at(-1).get('aggregation'), 'avg');
        await click('[data-seg]', { seg: 'month' });
        assert.equal(calls.at(-1).get('aggregation'), 'avg');
        await click('[data-aggregate]', { aggregate: 'sum' });
        assert.equal(calls.at(-1).get('aggregation'), 'sum');
        await click('[data-metric-opt]', { metricOpt: 'sleep_minutes' });
        assert.equal(calls.at(-1).get('aggregation'), 'avg');
        await click('[data-metric-opt]', { metricOpt: 'total_sleep_minutes' });
        // A cached response need not send another request.
        assert.match(root.innerHTML, /6,000 分钟/);
        await click('[data-metric-opt]', { metricOpt: 'steps' });
        assert.equal(calls.at(-1).get('aggregation'), 'sum');
        await click('[data-seg]', { seg: 'day' });
        assert.equal(calls.at(-1).has('aggregation'), false);
        assert.doesNotMatch(root.innerHTML, /统计方式/);
        state.nextTrendMetric = 'resting_heart_rate';
        trends.init(root);
        await trends.load(root);
        assert.match(root.innerHTML, /没有静息心率记录/);
        assert.match(root.innerHTML, /请选择「平均心率」/);
        assert.doesNotMatch(root.innerHTML, /最低心率/);
        const before = calls.length;
        await overview.load(root);
        assert.equal(calls.length, before + 1);
        assert.equal(calls.at(-1).get('compact'), 'true');
        assert.match(root.innerHTML, /没有静息心率记录/);
        assert.doesNotMatch(root.innerHTML, /每日最低心率/);
        assert.match(root.innerHTML, /还差 1 步/);
    """)


def test_access_forms_and_scoped_key_headers(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const storage = () => {
          const map = new Map();
          return { getItem: (k) => map.get(k), setItem: (k,v) => map.set(k,v),
            removeItem: (k) => map.delete(k) };
        };
        globalThis.localStorage = storage();
        globalThis.sessionStorage = storage();
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        const events = [];
        globalThis.document = { dispatchEvent: (e) => events.push(e.type) };
        globalThis.FormData = class { constructor(form) { this.form = form; } get() { return this.form.value; } };
        const requests = [];
        globalThis.fetch = async (url, opts) => {
          requests.push([url, opts.headers]);
          if (url === '/api/auth/session') return Response.json({
            unlocked: false, can_unlock: false, direct_local: false, auth_required: true,
          });
          return new Response(url.endsWith('.png') ? 'png' : JSON.stringify({ data: [] }));
        };
        const { default: access } = await import('./js/views/access.js');
        const { state } = await import('./js/state.js');
        const { blob, getKey, getAdminKey, setAdminKey } = await import('./js/lib/api.js');
        const handlers = {};
        const clicks = [];
        const root = { isConnected: true, contains: () => true, addEventListener: (kind, fn) => {
          if (kind === 'click') clicks.push(fn);
          else handlers[kind] = fn;
        } };
        access.init(root);
        await access.load(root);
        assert.doesNotMatch(root.innerHTML, /无头 API 模式启动且未配置/);
        assert.match(root.innerHTML, /HTTPS 反代配置向导/);
        assert.match(root.innerHTML, /MI_FITNESS_PUBLIC_ORIGIN=/);
        assert.equal(requests.some(([url]) => url === '/api/auth/keys'), false);
        assert.doesNotMatch(root.innerHTML, /&quot;--demo&quot;/);
        assert.match(root.innerHTML, /X-API-Key<\/label><input[^>]+type="password" autocomplete="off"/);
        assert.match(root.innerHTML, /X-Admin-Key.*<\/label><input[^>]+type="password" autocomplete="off"/);
        handlers.submit({ target: { id: 'browser-api-key', value: ' api-fixture ' }, preventDefault() {} });
        handlers.submit({ target: { id: 'browser-admin-key', value: ' admin-fixture ' }, preventDefault() {} });
        assert.equal(getKey(), 'api-fixture');
        assert.equal(getAdminKey(), 'admin-fixture');
        assert.equal(localStorage.getItem('mi_fitness_admin_key'), undefined);
        assert.deepEqual(events, ['auth-changed', 'auth-changed']);
        assert.equal(sessionStorage.getItem('mi_fitness_admin_key'), 'admin-fixture');
        await access.load(root);
        assert.equal(requests.at(-1)[0], '/api/auth/keys');
        assert.deepEqual(requests.at(-1)[1], { 'X-API-Key': 'api-fixture', 'X-Admin-Key': 'admin-fixture' });
        await blob('/api/auth/qr/fixture.png');
        assert.equal(requests.at(-1)[1]['X-Admin-Key'], 'admin-fixture');
        await blob('/api/export', {format: 'csv'});
        assert.deepEqual(requests.at(-1)[1], { 'X-API-Key': 'api-fixture' });
        setAdminKey('');
        assert.equal(sessionStorage.getItem('mi_fitness_admin_key'), undefined);
        delete globalThis.sessionStorage;
        setAdminKey('in-memory');
        assert.equal(getAdminKey(), 'in-memory');
        state.status = { mode: 'demo' };
        await access.load(root);
        assert.doesNotMatch(root.innerHTML, /data-qr|id="key-form"/);
        assert.match(root.innerHTML, /演示模式不联网/);
        assert.match(root.innerHTML, /&quot;--agent&quot;[\s\S]*&quot;--demo&quot;/);
        assert.doesNotMatch(root.innerHTML, /data-mcp-opt="sync"/);
        let copied;
        Object.defineProperty(globalThis, 'navigator', { value: {
          clipboard: { writeText: async value => { copied = value; } },
        }});
        const click = selector => clicks.forEach(fn => fn({ target: {
          closest: sel => sel === selector ? { dataset: { mcpClient: 'brief' } } : null,
        }}));
        click('[data-mcp-client]');
        click('[data-copy-mcp]');
        assert.equal(copied, 'mi-fitness-mcp brief --days 7 --metrics steps sleep --demo');
    """)


def test_admin_key_memory_override_survives_session_storage_write_failures(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        let stored = null, writable = false;
        const writesDenied = () => { throw new DOMException('fixture quota', 'QuotaExceededError'); };
        globalThis.localStorage = { getItem: () => null };
        globalThis.sessionStorage = {
          getItem: () => stored,
          setItem: (_, value) => { if (!writable) writesDenied(); stored = value; },
          removeItem: () => { if (!writable) writesDenied(); stored = null; },
        };
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        const events = [], headers = [];
        globalThis.document = { dispatchEvent: (e) => events.push(e.type) };
        globalThis.fetch = async (url, opts) => {
          assert.equal(url, '/api/auth/keys');
          headers.push(opts.headers);
          return new Response('{"data":[]}');
        };
        let reloads = 0, storageChanged;
        globalThis.location = { reload() { reloads++; } };
        globalThis.addEventListener = (type, fn) => { if (type === 'storage') storageChanged = fn; };
        const { get, getAdminKey, setAdminKey } = await import('./js/lib/api.js');
        storageChanged({key: 'mi_fitness_range'});
        assert.equal(reloads, 0);
        storageChanged({key: 'mi_fitness_api_key'});
        storageChanged({key: null});
        assert.equal(reloads, 2);
        setAdminKey('adm-mem');
        setAdminKey('adm-mem');
        assert.equal(getAdminKey(), 'adm-mem');
        assert.deepEqual(events, ['auth-changed']);
        await get('/api/auth/keys');
        assert.equal(headers.at(-1)['X-Admin-Key'], 'adm-mem');
        stored = 'stale-value';
        setAdminKey('');
        assert.equal(getAdminKey(), '');
        await get('/api/auth/keys');
        assert.ok(!('X-Admin-Key' in headers.at(-1)));
        writable = true;
        setAdminKey('adm-stored');
        assert.equal(stored, 'adm-stored');
        stored = 'storage-readable';
        assert.equal(getAdminKey(), 'storage-readable');
        assert.deepEqual(events, ['auth-changed', 'auth-changed', 'auth-changed']);
    """)


def test_annual_preview_reserves_tab_before_fetch_and_discards_stale_result(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { default: insights } = await import('./js/views/insights.js');
        let key = 'test-a', valid = false, pending, tab, requested, opens = 0, blocked = false;
        globalThis.localStorage = { getItem: () => key };
        globalThis.window = {open(url) {
          assert.equal(url, 'about:blank');
          opens++;
          if (blocked) return null;
          return tab = {document:{body:{}}, close(){this.closed = true;},
                        location:{replace(url){this.url = url;}}};
        }};
        globalThis.fetch = (url, init) => {
          assert.equal(tab.opener, null);
          assert.equal(init.headers['X-API-Key'], key);
          assert.equal(url, '/api/annual-report/html?step_goal=8000&theme=paper&year=2026');
          requested = true;
          return new Promise(resolve => { pending = () => resolve(new Response('demo', {headers:{'Content-Type':'text/html'}})); });
        };
        const year = {valueAsNumber:2026, reportValidity:()=>valid};
        const handlers = [];
        const root = {contains:()=>true, isConnected:true,
          querySelector:q=>q==='#annual-year'?year:{value:'paper'},
          addEventListener:(kind,fn)=>{if(kind==='click') handlers.push(fn);}};
        const target = {closest:s=>s.includes('[data-annual-open]')?target:null,
          hasAttribute:()=>false, classList:{add(){},remove(){}}};
        insights.init(root);
        const tap = async () => { handlers.forEach(fn=>fn({target})); await new Promise(setImmediate); };
        await tap();
        assert.equal(opens, 0);
        valid = true; blocked = true;
        await tap();
        assert.equal(opens, 1);
        assert.ok(!requested);
        blocked = false;
        await tap();
        key = 'test-b';
        pending(); await new Promise(setImmediate);
        assert.ok(tab.closed && !tab.location.url);
        const timer = globalThis.setTimeout;
        globalThis.setTimeout = (fn,ms,...args) => timer(fn,ms,...args).unref();
        await tap();
        pending(); await new Promise(setImmediate);
        assert.match(tab.location.url, /^blob:/);
        URL.revokeObjectURL(tab.location.url);
    """)


def test_sleep_failed_summary_and_fractional_insight_goal(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        globalThis.document = { addEventListener() {}, dispatchEvent() {} };
        const { default: sleep } = await import('./js/views/sleep.js');
        const { default: insights } = await import('./js/views/insights.js');
        const calls = [];
        globalThis.fetch = async (url) => {
          calls.push(url);
          if (url.startsWith('/api/sleep?')) return new Response(JSON.stringify({ data: [
            { sleep_id: 'night', start_at: '2026-04-01T23:00:00', end_at: '2026-04-02T07:00:00',
              time_asleep_minutes: 420, time_awake_minutes: 60, duration_minutes: 480, stages: [] },
          ]}));
          return new Response('{"detail":"fixture down"}',{status:503});
        };
        const handlers = {};
        const root = { isConnected:true, innerHTML:'', querySelector: () => ({isConnected:true}),
          addEventListener: (kind,fn) => { handlers[kind] = fn; } };
        await sleep.load(root);
        assert.match(root.innerHTML, /1 晚有记录/);
        assert.doesNotMatch(root.innerHTML, /undefined/);
        assert.match(root.innerHTML, /这一晚没有分期数据/);
        insights.init(root);
        handlers.change({ target: { id: 'goal', value: '7999.9' } });
        assert.ok(calls.includes('/api/records?step_goal=8000'));
    """)


@pytest.mark.parametrize("storage_denied", [False, True])
def test_shell_routes_when_status_or_browser_storage_fails(tmp_path, storage_denied):
    _run_module_test(tmp_path, f"const storageDenied = {str(storage_denied).lower()};\n" + r"""
        import assert from 'node:assert/strict';
        const saved = new Map();
        if (storageDenied) {
          Object.defineProperty(globalThis, 'localStorage', { get() {
            throw new DOMException('fixture storage unavailable', 'SecurityError');
          } });
        } else {
          globalThis.localStorage = {
            getItem: (k) => saved.get(k), setItem: (k,v) => saved.set(k,v), removeItem: (k) => saved.delete(k),
          };
        }
        globalThis.location = { hash: '#access' };
        let tick;
        globalThis.window = {
          addEventListener(type,fn) { listeners.set('win:' + type, fn); }, scrollTo() {},
          setInterval(fn, ms) { assert.equal(ms, 60000); tick = fn; },
        };
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        let toasts = 0;
        globalThis.setTimeout = () => 1;
        const elements = new Map(), listeners = new Map();
        const element = (name) => ({
          innerHTML: '', isConnected: true, dataset: {}, setAttribute() {},
          cloneNode: () => element(name),
          replaceWith(next) { this.isConnected = false; elements.set(name,next); },
          querySelector: (sel) => lookup(name + sel),
          append: (node) => { if (node.className === 'toast') toasts++; },
          addEventListener(type, fn) { listeners.set(name + ':' + type, fn); },
          contains: () => true,
        });
        function lookup(name) {
          if (!elements.has(name)) elements.set(name,element(name));
          return elements.get(name);
        }
        globalThis.document = {
          documentElement: {dataset:{ theme:'light' }},
          querySelector: lookup, querySelectorAll: () => [],
          createElement: () => element('created'),
          body: {appendChild:(el)=>el},
          addEventListener(type,fn) { listeners.set('doc:'+type,fn); },
          dispatchEvent(event) { listeners.get('doc:'+event.type)?.(event); },
        };
        let releaseStatus, reads = 0, accessHeaders;
        globalThis.fetch = async (url, options) => {
          if (url.startsWith('/api/status')) {
            if (++reads === 1) await new Promise((done)=>{ releaseStatus=done; });
            return new Response(JSON.stringify({mode:'demo',connected:false}));
          }
          if (url === '/api/auth/keys') accessHeaders = options.headers;
          return new Response('{"data":[]}');
        };
        const { get, setKey, onResponse } = await import('./js/lib/api.js');
        if (storageDenied) onResponse((response) => {
          if (reads === 1 && response.path.startsWith('/api/status')) throw new Error('fixture status callback failed');
        });
        await import('./js/app.js');
        assert.equal(lookup('#view').innerHTML, '');
        releaseStatus();
        await new Promise(setImmediate);
        assert.match(lookup('#view').innerHTML, /id="browser-api-key"/);
        if (!storageDenied) {
          assert.match(lookup('#view').innerHTML, /演示模式不联网/);
          assert.doesNotMatch(lookup('#view').innerHTML, /id="key-form"/);
        }
        for (let i=0; i<8; i++) document.dispatchEvent(new CustomEvent('auth-required'));
        assert.equal(toasts, 1);
        setKey('fixture');
        await new Promise(setImmediate);
        assert.equal(reads, 2);
        await get('/api/auth/keys');
        assert.equal(accessHeaders['X-API-Key'], 'fixture');
        setKey('');
        await get('/api/auth/keys');
        assert.ok(!('X-API-Key' in accessHeaders));
        assert.match(lookup('#app').innerHTML, /topbar-theme[^>]*data-theme-toggle/);
        listeners.get('#app:click')({target:{closest:(sel)=>sel==='[data-theme-toggle]'?{}:null}});
        assert.equal(document.documentElement.dataset.theme, 'dark');

        // A suspended tab crosses local New Year while UTC is still on Dec 31.
        await new Promise(setImmediate);
        const { state, setRange } = await import('./js/state.js');
        const { setReportingZone } = await import('./js/lib/format.js');
        const { seedCache } = await import('./js/lib/api.js');
        const Clock = Date;
        let time = Clock.parse('2025-12-31T15:59:30Z');
        globalThis.Date = class extends Clock {
          constructor(...a) { super(...(a.length ? a : [time])); }
        };
        setReportingZone('Asia/Shanghai');
        setRange({preset:'month'}, {notify:false});
        const login = lookup('#view');
        document.hidden = true;
        time += 60000;
        listeners.get('doc:visibilitychange')();
        assert.equal(state.range.end, '2025-12-31');
        document.hidden = false;
        listeners.get('doc:visibilitychange')();
        assert.deepEqual(state.range,{preset:'month',start:'2026-01-01',end:'2026-01-01'});
        await new Promise(setImmediate);
        assert.equal(login,lookup('#view')); // don't discard a login or an in-progress QR poll
        const { default: overview } = await import('./js/views/overview.js');
        let renders = 0;
        overview.load = async () => { renders++; };
        location.hash = '#overview';
        await listeners.get('win:hashchange')();
        seedCache('/api/overview', {}, {ok:true, data:'old'});
        time += 86400000;
        tick();
        listeners.get('win:pageshow')();
        await new Promise(setImmediate);
        assert.equal(renders,2);
        assert.equal(state.range.end,'2026-01-02');
        assert.notEqual((await get('/api/overview')).data,'old');
        const custom = {preset:'custom',start:'2025-01-03',end:'2025-01-05'};
        setRange(custom, {notify:false});
        time += 86400000;
        tick();
        listeners.get('doc:visibilitychange')();
        await new Promise(setImmediate);
        assert.deepEqual(state.range, custom);
        assert.equal(renders,2);
    """)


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
        globalThis.getComputedStyle = () => ({
          color: 'rgb(1, 2, 3)', backgroundColor: 'transparent',
          getPropertyValue: (name) => name === '--font-sans' ? ' Fixture Sans, sans-serif ' : '',
        });
        let created = 0, destroyed = 0;
        let latest;
        globalThis.Chart = class FakeChart {
          constructor(_ctx, config) { created++; latest = config; }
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
        chart(makeEl(), [{ label: 'A', value: 3000 }, { label: 'B', value: 4000 }], { type: 'bar', ref: 8000 });
        assert.equal(latest.options.scales.y.ticks.font.family, 'Fixture Sans, sans-serif');
        assert.equal(latest.options.scales.y.grid.color, 'rgba(255,255,255,0.08)');
        assert.ok(latest.options.scales.y.suggestedMax > 8000);
        chart(makeEl(), [{ label: 'A', value: 0 }, { label: 'B', value: 0 }], { type: 'line' });
        assert.equal(latest.options.scales.y.suggestedMin, 0);
        assert.ok(latest.options.scales.y.suggestedMax > 0);
        const sparse = [{ date: '2024-02-28', value: 0 }, { date: '2024-03-01', value: 42 }];
        chart(makeEl(), sparse, { dailyRange: { start: '2024-02-27', end: '2024-03-02' } });
        assert.deepEqual(latest.data.datasets[0].data, [null, 0, null, 42, null]);
        assert.equal(latest.data.labels[2], '2/29');
        assert.equal(latest.data.datasets[0].spanGaps, false);
        globalThis.matchMedia = query => ({matches: query === '(prefers-reduced-motion: reduce)'});
        chart(makeEl(), sparse, { dailyRange: { start: '0001-01-01', end: '9999-12-31' } });
        assert.equal(latest.options.animation, false);
        assert.equal(latest.data.labels.length, 5);
        assert.match(latest.data.labels[0], /缺 .* 天/);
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
        let tick, now = 0;
        Date.now = () => now;
        globalThis.setInterval = fn => { tick = fn; return 99; };
        globalThis.clearInterval = () => {};

        let inFlight = 0, maxInFlight = 0, pollCount = 0;
        let releaseFirstPoll;
        const check = '/api/auth/qr/preflight';
        const pass = () => Response.json({ready:true, transport:'trusted_proxy'});
        globalThis.fetch = async (url) => {
          if (url === check) return pass();
          if (url.startsWith('/api/auth/qr/start')) {
            assert.equal(url, '/api/auth/qr/start?region=sg');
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
        const root = { isConnected: true, querySelector: () => ({ value: 'sg' }) };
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

        const notice = {innerHTML: ''};
        const qrRoot = {isConnected: true, querySelector: s => s === '#qr-notice-slot' ? notice : null};
        await access.startQr(qrRoot, null, true);
        assert.match(notice.innerHTML, /已识别可信 HTTPS 反代/);
        assert.equal(scheduled.length, 0);
        const attempts = [];
        globalThis.fetch = async url => {
          attempts.push(url);
          return Response.json({detail: 'Origin not allowed', hint: '保留 Host，覆盖 X-Forwarded-Proto: https'}, {status: 403});
        };
        await access.startQr(qrRoot);
        assert.deepEqual(attempts, [check]);
        assert.match(notice.innerHTML, /403.*Origin not allowed.*X-Forwarded-Proto/);
        assert.doesNotMatch(notice.innerHTML, /data-qr-compat-retry|data-focus-pw/);
        const guide = {open: false};
        globalThis.fetch = async (url) => {
          assert.equal(url, check);
          return Response.json({detail:'请配置 MI_FITNESS_SECRET_KEY_FILE'}, {status:503});
        };
        await access.startQr({isConnected: true, querySelector: s => s === '#qr-guide' ? guide : qrRoot.querySelector(s)});
        assert.equal(guide.open, true);
        assert.match(notice.innerHTML, /MI_FITNESS_SECRET_KEY_FILE/);
        globalThis.fetch = async () => new Response('proxy HTML', {status: 403});
        await access.startQr(qrRoot);
        assert.match(notice.innerHTML, /403.*代理访问规则/);
        assert.doesNotMatch(notice.innerHTML, /proxy HTML|Origin not allowed/);
        assert.equal(scheduled.length, 0);

        let focused = false;
        const regionRoot = {
          isConnected: true,
          querySelector: (s) => ({
            '#qr-region': {value: 'cn'}, '#pw-user': {focus() { focused = true; }},
            '#password-login-notice-slot': notice,
          })[s],
        };
        globalThis.fetch = async url => url === check ? pass() : Response.json({detail:'检查代理 / VPN 出口'}, {status:409});
        await access.startQr(regionRoot);
        assert.match(notice.innerHTML, /VPN/);
        assert.equal(focused, true);
        assert.equal(scheduled.length, 0);

        const compat = {checked:true};
        const original = regionRoot.querySelector;
        regionRoot.querySelector = (s) => s === '#qr-compat' ? compat : original(s);
        let requested = '', releaseLast;
        const cancelled = [];
        globalThis.fetch = async (url, init) => {
          if (url === check) return pass();
          if (url === '/api/auth/qr/cancel') {
            if (init.keepalive) cancelled.push(JSON.parse(init.body).token);
            return Response.json({status: 'expired'});
          }
          if (url.startsWith('/api/auth/qr/poll')) {
            await new Promise(resolve => { releaseLast = resolve; });
            return Response.json({status:'confirmed', api_key:'once'});
          }
          if (url.startsWith('/api/auth/qr/start')) {
            requested = url;
            return new Response(JSON.stringify({qr_token:'test', region_verified:false, expires_in:120}));
          }
          return {ok:true, blob:async () => new Blob(['png'])};
        };
        await access.startQr(regionRoot);
        assert.equal(requested, '/api/auth/qr/start?allow_unconfirmed_region=true&region=cn');
        assert.match(modalEl.innerHTML, /票据区域未确认/);
        access.stopQr();
        assert.deepEqual(cancelled, ['test']);
        scheduled.length = 0;
        let revealed;
        access.reveal = (_, key) => { revealed = key; };
        await access.startQr(regionRoot);
        const last = scheduled.shift()();
        now += 121000; // timers were throttled while the phone was confirming
        tick();
        assert.match(modalEl._msg.textContent, /等待最后/);
        releaseLast();
        await last;
        assert.equal(revealed, 'once');
        assert.deepEqual(cancelled, ['test']);
        modalEl.isConnected = true;
        modalEl._img.decode = async () => { throw new Error('invalid image'); };
        await access.startQr(qrRoot);
        assert.match(notice.innerHTML, /图片加载失败/);
        assert.deepEqual(cancelled, ['test', 'test']);
        assert.match(notice.innerHTML, /重新生成/);
        assert.equal(scheduled.length, 0);
        assert.equal(revoked.length, 4);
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


def test_sync_view_works_when_session_storage_is_denied(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const deny = () => { throw new DOMException('fixture storage unavailable', 'SecurityError'); };
        Object.defineProperty(globalThis, 'localStorage', { get: deny });
        Object.defineProperty(globalThis, 'sessionStorage', { get: deny });
        globalThis.setTimeout = () => 1;
        globalThis.clearTimeout = () => {};
        const jobBox = { innerHTML: '' };
        globalThis.document = {
          body: { appendChild: (el) => el },
          querySelector: () => ({ append() {} }),
          createElement: () => ({ className: '', innerHTML: '', dataset: {}, setAttribute() {}, append() {}, remove() {} }),
        };
        globalThis.fetch = async (url) => {
          if (url === '/api/sync') {
            return new Response(JSON.stringify({ sync_id: 'job-mem', status: 'accepted' }));
          }
          if (url === '/api/sync/job-mem') {
            return new Response(JSON.stringify({ status: 'ok', records_added: 2, records_updated: 0, records_skipped: 0 }));
          }
          return new Response(JSON.stringify({ data: [] }));
        };
        const { default: sync, startSync } = await import('./js/views/sync.js');
        const { state } = await import('./js/state.js');
        state.view = 'sync';
        const root = { isConnected: true, innerHTML: '', querySelector: (sel) => (sel === '#job' ? jobBox : null) };
        assert.equal(await startSync({ data_types: ['heart_rate'] }), true);
        await sync.load(root);
        for (let i = 0; i < 20; i++) await Promise.resolve();
        assert.match(jobBox.innerHTML, /同步完成/);
    """)


def test_api_client_get_cache_dedup_invalidation_and_exclusions(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const store = new Map();
        globalThis.localStorage = {
          getItem: (k) => store.get(k) || '',
          setItem: (k, v) => store.set(k, v),
          removeItem: (k) => store.delete(k),
        };
        globalThis.sessionStorage = {
          getItem: () => '',
          setItem() {},
          removeItem() {},
        };
        let calls = 0, releaseSlow;
        globalThis.fetch = async (url, init) => {
          calls++;
          if (url === '/api/slow') {
            await new Promise((r) => { releaseSlow = r; });
            return new Response(JSON.stringify({ data: { v: calls } }));
          }
          if (url === '/api/fail') {
            return new Response(JSON.stringify({ detail: 'boom' }), { status: 500 });
          }
          return new Response(JSON.stringify({ data: { url, calls, method: init.method } }));
        };
        const { get, post, setKey, seedCache } = await import('./js/lib/api.js');

        // Repeated GET hits cache.
        const a1 = await get('/api/overview');
        const a2 = await get('/api/overview');
        assert.equal(calls, 1);
        assert.deepEqual(a1.data, a2.data);

        // Concurrent in-flight GETs deduplicate.
        const p1 = get('/api/slow');
        const p2 = get('/api/slow');
        releaseSlow();
        const [s1, s2] = await Promise.all([p1, p2]);
        assert.equal(calls, 2);
        assert.deepEqual(s1.data, s2.data);

        // Non-cacheable endpoints and errors are never cached.
        await get('/api/status');
        await get('/api/status');
        assert.equal(calls, 4);
        const f1 = await get('/api/fail');
        const f2 = await get('/api/fail');
        assert.equal(f1.ok, false);
        assert.equal(f2.ok, false);
        assert.equal(calls, 6);

        // seedCache primes GET without fetching.
        seedCache('/api/metric-series', { metric: 'steps' }, { ok: true, status: 200, data: { seeded: true } });
        const seeded = await get('/api/metric-series', { metric: 'steps' });
        assert.equal(seeded.data.seeded, true);
        assert.equal(calls, 6);

        // setKey and POST invalidate cache.
        setKey('token-1');
        await get('/api/overview');
        assert.equal(calls, 7);
        await post('/api/sync', { data_types: ['steps'] });
        await get('/api/overview');
        assert.equal(calls, 9);

        // In-flight GET started before clearCache() must not repopulate cache after invalidation.
        const { clearCache } = await import('./js/lib/api.js');
        const staleP = get('/api/slow');
        clearCache();
        releaseSlow();
        await staleP;
        const freshP = get('/api/slow');
        releaseSlow();
        await freshP;
        assert.equal(calls, 11);
    """)


def test_sleep_in_place_switch_insights_partial_goal_and_modal_focus_trap(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        globalThis.sessionStorage = { getItem: () => '' };
        globalThis.document = {
          documentElement: { dataset: { theme: 'light' } },
          body: { append() {}, appendChild: (el) => el },
          createElement: () => ({ style: {} }),
          addEventListener() {},
          removeEventListener() {},
        };
        globalThis.getComputedStyle = () => ({
          color: 'rgb(1, 2, 3)', backgroundColor: 'transparent',
          getPropertyValue: () => '',
        });
        globalThis.Chart = class FakeChart {
          constructor() {}
          destroy() {}
        };
        const urls = [];
        const allDayStages = {};
        globalThis.fetch = async (url) => {
          urls.push(url);
          if (url.startsWith('/api/sleep?')) {
            return new Response(JSON.stringify({ data: [
              {
                sleep_id: 'n1', start_at: '2026-04-01T23:00:00+08:00', end_at: '2026-04-02T07:00:00+08:00',
                duration_minutes: 480, time_asleep_minutes: 450, sleep_score: 82,
                stages: [{ stage: 'deep', start_at: '2026-04-01T23:00:00+08:00', minutes: 120 }],
              },
              {
                sleep_id: 'n2', start_at: '2026-04-02T23:30:00+08:00', end_at: '2026-04-03T07:30:00+08:00',
                duration_minutes: 480, time_asleep_minutes: 460, sleep_score: 88,
                stages: [{ stage: 'rem', start_at: '2026-04-02T23:30:00+08:00', minutes: 90 }],
              },
            ] }));
          }
          if (url.startsWith('/api/sleep-summary')) {
            return new Response(JSON.stringify({ data: { ...allDayStages, avg_asleep_minutes: 455, avg_score: 85, nights: 2, stage_nights: 1, overlap_excluded: 1, daily: [{ date: '2026-04-02', value: 450 }, { date: '2026-04-03', value: 460 }], stage_share_pct: { deep: 30, rem: 20, light: 45, awake: 5 } } }));
          }
          if (url.startsWith('/api/records')) {
            const goal = Number(new URL('http://x' + url).searchParams.get('step_goal') || 8000);
            return new Response(JSON.stringify({ data: { step_goal: goal, longest_goal_streak_days: 5, current_goal_streak_days: 2 } }));
          }
          if (url.startsWith('/api/personal-insights')) {
            return new Response(JSON.stringify({ data: {
              date: '2026-04-03', window: 30, min_days: 7, note: 'ok', associations: [],
              baseline: { steps: { value: 8000, mean: 7500, delta: 500 } },
              evidence: { steps: { start_date: '2026-03-04', end_date: '2026-04-02', coverage: { observed_days: 30 } } },
            } }));
          }
          if (url.startsWith('/api/report')) {
            return new Response(JSON.stringify({ data: {
              period: { start_date: '2026-04-01', end_date: '2026-04-03', days: 3 },
              previous_period: { start_date: '2026-03-29', end_date: '2026-03-31' },
              metrics: {}, previous_metrics: {}, change_pct: {},
            } }));
          }
          return new Response(JSON.stringify({ data: [] }));
        };

        // 1) Sleep in-place night switch does 0 fetches.
        const makeCanvasBox = () => ({ isConnected: true, innerHTML: '', querySelector: () => ({ getContext: () => ({}) }) });
        const nightPanel = {
          innerHTML: '',
          querySelector: (sel) => (sel === '#c-hyp' ? makeCanvasBox() : null),
        };
        const rows = [
          { dataset: { night: 'n1' }, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } },
          { dataset: { night: 'n2' }, attrs: { 'aria-selected': 'true' }, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } },
        ];
        const sleepListeners = new Map();
        const sleepRoot = {
          isConnected: true, innerHTML: '',
          contains: () => true,
          addEventListener(ev, fn) { sleepListeners.set(ev, fn); },
          querySelector: (sel) => (sel === '#night-detail' ? nightPanel : makeCanvasBox()),
          querySelectorAll: (sel) => (sel === '[data-night]' ? rows : []),
        };
        const { default: sleep } = await import('./js/views/sleep.js');
        sleep.init(sleepRoot);
        await sleep.load(sleepRoot);
        assert.ok(urls.some((u) => u.startsWith('/api/sleep-summary') && u.includes('include_daily=true')));
        assert.ok(sleepRoot.innerHTML.includes('分期覆盖 1 / 2 晚'));
        assert.ok(sleepRoot.innerHTML.includes('已排除 1 条重叠记录'));
        const beforeSwitch = urls.length;
        sleepListeners.get('keydown')({ key: 'Enter', preventDefault() {}, target: { closest: () => rows[0] } });
        assert.equal(urls.length, beforeSwitch);
        assert.equal(rows[0].attrs['aria-selected'], 'true');
        assert.equal(rows[1].attrs['aria-selected'], undefined);
        assert.match(nightPanel.innerHTML, /评分 82/);
        const { clearCache } = await import('./js/lib/api.js');
        clearCache();
        Object.assign(allDayStages, { total_stage_share_pct: {}, stage_coverage_ratio: 0, stage_conflict_minutes: 60 });
        await sleep.load(sleepRoot);
        assert.match(sleepRoot.innerHTML, /分期覆盖 0\.0%.*冲突 60 分钟未归类/);
        assert.match(sleepRoot.innerHTML, /暂无分期数据/);
        assert.doesNotMatch(sleepRoot.innerHTML, />30%</);

        // 2) Insights #goal change fetches ONLY /api/records and patches #records-body in place.
        const recordsBox = { innerHTML: '' };
        const insightsListeners = new Map();
        const insightsRoot = {
          isConnected: true, innerHTML: '',
          contains: () => true,
          addEventListener(ev, fn) { insightsListeners.set(ev, fn); },
          querySelector: (sel) => (sel === '#records-body' ? recordsBox : null),
        };
        const { default: insights } = await import('./js/views/insights.js');
        insights.init(insightsRoot);
        await insights.load(insightsRoot);
        const afterLoad = urls.length;
        await insightsListeners.get('change')({ target: { id: 'goal', value: '10000' } });
        assert.equal(urls.length, afterLoad + 1);
        assert.equal(urls.at(-1), '/api/records?step_goal=10000');
        assert.match(recordsBox.innerHTML, /10,000/);

        // 3) modal() sets aria-labelledby and traps Tab / Shift+Tab.
        const docListeners = new Map();
        const heading = { id: '' };
        let focused = null;
        const btn1 = { focus() { focused = btn1; globalThis.document.activeElement = btn1; } };
        const btn2 = { focus() { focused = btn2; globalThis.document.activeElement = btn2; } };
        const dlgAttrs = {};
        const dlg = {
          innerHTML: '',
          setAttribute(k, v) { dlgAttrs[k] = v; },
          querySelector: (sel) => (sel === 'h2, h3' ? heading : btn1),
          querySelectorAll: () => [{ closest: () => true }, btn1, btn2],
          addEventListener() {},
        };
        const scrim = { firstChild: dlg, className: '', innerHTML: '', addEventListener() {}, remove() {} };
        globalThis.document = {
          activeElement: null,
          createElement: () => scrim,
          body: { append() {} },
          addEventListener(ev, fn) { docListeners.set(ev, fn); },
          removeEventListener() {},
        };
        const { modal } = await import('./js/lib/ui.js');
        const win = new EventTarget();
        globalThis.addEventListener = win.addEventListener.bind(win);
        globalThis.removeEventListener = win.removeEventListener.bind(win);
        let closed = 0;
        const m = modal('<h2>标题</h2><button>A</button><button>B</button>', {onClose: () => closed++});
        assert.ok(heading.id.startsWith('modal-title-'));
        assert.equal(dlgAttrs['aria-labelledby'], heading.id);
        assert.equal(focused, btn1);
        let prevented = 0;
        docListeners.get('keydown')({ key: 'Tab', shiftKey: true, preventDefault() { prevented++; } });
        assert.equal(focused, btn2);
        docListeners.get('keydown')({ key: 'Tab', shiftKey: false, preventDefault() { prevented++; } });
        assert.equal(focused, btn1);
        assert.equal(prevented, 2);
        win.dispatchEvent(new Event('hashchange'));
        assert.equal(closed, 1);
        m.close();
        assert.equal(closed, 1);
    """)


def test_access_password_login_form_clears_secret_redacts_log_and_handles_2fa(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.sessionStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        const opened = [];
        globalThis.window = { open(...args) { opened.push(args); return null; } };
        let mode = 'ver';
        const posted = [];
        globalThis.fetch = async (url, init) => {
          if (url === '/api/auth/keys') return new Response(JSON.stringify({ data: [] }));
          if (url === '/api/auth/login') {
            posted.push(JSON.parse(init.body));
            if (mode === 'ver') {
              return new Response(JSON.stringify({
                status: 'verification_required',
                message: '需要二次验证',
                verification_url: 'https://account.xiaomi.com/pass/verify', verification_id: 'only-once',
              }));
            }
            if (mode === 'xss') {
              return new Response(JSON.stringify({
                status: 'verification_required',
                message: '需要二次验证',
                verification_url: 'javascript:alert(1)',
              }));
            }
            return new Response(JSON.stringify({
              status: 'ok', api_key: 'mif_sk_password_fixture', user_id: 'u1',
            }));
          }
          return new Response(JSON.stringify({ data: [] }));
        };

        let modalHtml = '';
        const dlg = {
          isConnected: true,
          innerHTML: '',
          setAttribute() {},
          querySelector: () => ({ addEventListener() {}, focus() {}, select() {} }),
          querySelectorAll: () => [],
          addEventListener() {},
        };
        const scrim = { firstChild: dlg, className: '', innerHTML: '', addEventListener() {}, remove() {} };
        globalThis.document = {
          activeElement: null,
          createElement: () => scrim,
          body: { append() { modalHtml = dlg.innerHTML; }, appendChild: (el) => el },
          addEventListener() {},
          removeEventListener() {},
          dispatchEvent() {},
        };
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        globalThis.FormData = class {
          constructor(form) { this._m = form._fields; }
          get(k) { return this._m[k]; }
        };

        const { default: access } = await import('./js/views/access.js');
        const { log } = await import('./js/lib/api.js');
        const { state } = await import('./js/state.js');
        state.status = { mode: 'mi_fitness_cloud' };

        const listeners = new Map();
        const noticeSlot = { innerHTML: '' };
        const root = {
          isConnected: true,
          innerHTML: '',
          contains: () => true,
          addEventListener(ev, fn) { listeners.set(ev, fn); },
          querySelector: (sel) => (sel === '#password-login-notice-slot' ? noticeSlot : null),
        };
        access.init(root);
        await access.load(root);
        assert.match(root.innerHTML, /id="password-login-form"/);

        const makeForm = (pw) => {
          const pwInput = { value: pw };
          let resetCount = 0;
          return {
            id: 'password-login-form',
            _fields: { username: 'alice@example.com', password: pw, region: 'sg', label: 'home' },
            pwInput,
            get resetCount() { return resetCount; },
            reset() { resetCount++; },
            querySelector: (sel) => (sel === 'input[name="password"]' ? pwInput : { classList: { add() {}, remove() {} }, disabled: false }),
          };
        };

        // 1) 2FA renders official https link, clears password input, and redacts log.last.body.
        const f1 = makeForm('my-secret-pw');
        listeners.get('submit')({ target: f1, isTrusted: true, preventDefault() {} });
        for (let i = 0; i < 20; i++) await Promise.resolve();
        assert.equal(f1.pwInput.value, '');
        assert.equal(log.last.body, undefined);
        assert.match(noticeSlot.innerHTML, /https:\/\/account\.xiaomi\.com\/pass\/verify/);
        assert.match(noticeSlot.innerHTML, /data-qr/);
        assert.deepEqual(opened, [['https://account.xiaomi.com/pass/verify','_blank','noopener,noreferrer']]);
        assert.equal(posted.length, 1);
        assert.doesNotMatch(JSON.stringify(log.last), /verify/);

        // 2) Non-Xiaomi https URL is never rendered as an official link.
        mode = 'xss';
        const f2 = makeForm('my-secret-pw');
        listeners.get('submit')({ target: f2, isTrusted: true, preventDefault() {} });
        for (let i = 0; i < 20; i++) await Promise.resolve();
        assert.doesNotMatch(noticeSlot.innerHTML, /javascript:|href=/);
        assert.equal(opened.length, 1);
        assert.equal(posted[1].verification_id, 'only-once');
        assert.doesNotMatch(JSON.stringify(log.last) + noticeSlot.innerHTML, /only-once/);

        // 3) Successful password login resets form, clears notice slot, and opens reveal modal.
        mode = 'ok';
        const f3 = makeForm('my-secret-pw');
        listeners.get('submit')({ target: f3, preventDefault() {} });
        for (let i = 0; i < 20; i++) await Promise.resolve();
        assert.equal(f3.pwInput.value, '');
        assert.equal(posted[2].verification_id, undefined);
        assert.equal(f3.resetCount, 1);
        assert.equal(noticeSlot.innerHTML, '');
        assert.match(modalHtml, /mif_sk_password_fixture/);

        // 4) Demo mode hides password login form.
        state.status = { mode: 'demo' };
        await access.load(root);
        assert.doesNotMatch(root.innerHTML, /id="password-login-form"/);
    """)


def test_region_picker_synchronizes_groups_endpoints_and_keyboard_navigation(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { bindRegionPickers, regionBadge, regionCompactPicker, regionPicker } = await import('./js/lib/regions.js');

        const pickerMarkup = String(regionPicker({ id: 'pw-rg', value: 'cn', syncGroup: 'access' }));
        const stripMarkup = String(regionCompactPicker({ id: 'qr-region', value: 'cn', syncGroup: 'access' }));
        assert.match(pickerMarkup, /hlth\.io\.mi\.com/);
        assert.match(pickerMarkup, /中国大陆/);
        assert.match(pickerMarkup, /新加坡/);
        assert.match(stripMarkup, /id="qr-region"/);
        assert.match(String(regionBadge('sg')), /SG/);
        assert.match(String(regionBadge('sg')), /新加坡/);

        const makePicker = (group, initial = 'cn') => {
          const input = { value: initial };
          const endpoint = { textContent: 'hlth.io.mi.com' };
          const opts = ['cn', 'sg', 'de'].map((code) => {
            const btn = {
              dataset: { regionOpt: code },
              attrs: { 'aria-checked': String(code === initial), tabindex: code === initial ? '0' : '-1' },
              focused: false,
              setAttribute(k, v) { this.attrs[k] = v; },
              focus() { this.focused = true; },
              closest: (sel) => (sel === '[data-region-opt]' ? btn : sel === '[data-region-picker]' ? picker : null),
            };
            return btn;
          });
          const picker = {
            dataset: { syncGroup: group },
            input,
            endpoint,
            opts,
            querySelector: (sel) => (sel === '[data-region-input]' ? input : sel === '[data-region-endpoint]' ? endpoint : null),
            querySelectorAll: (sel) => (sel === '[data-region-opt]' ? opts : []),
          };
          return picker;
        };

        const p1 = makePicker('access');
        const p2 = makePicker('access');
        const listeners = new Map();
        const root = {
          contains: () => true,
          addEventListener(ev, fn) { listeners.set(ev, fn); },
          querySelectorAll: () => [p1, p2],
        };
        const seen = [];
        bindRegionPickers(root, (next) => seen.push(next));

        // Click SG in p1 synchronizes both pickers and endpoint text.
        listeners.get('click')({ target: p1.opts[1] });
        assert.deepEqual(seen, ['sg']);
        assert.equal(p1.input.value, 'sg');
        assert.equal(p2.input.value, 'sg');
        assert.equal(p1.endpoint.textContent, 'sg.hlth.io.mi.com');
        assert.equal(p2.opts[1].attrs['aria-checked'], 'true');
        assert.equal(p2.opts[0].attrs['aria-checked'], 'false');

        // ArrowRight on SG moves selection & focus to DE across synced group.
        let prevented = false;
        listeners.get('keydown')({ key: 'ArrowRight', target: p1.opts[1], preventDefault() { prevented = true; } });
        assert.equal(prevented, true);
        assert.equal(p1.input.value, 'de');
        assert.equal(p2.input.value, 'de');
        assert.equal(p1.endpoint.textContent, 'de.hlth.io.mi.com');
        assert.equal(p1.opts[2].focused, true);
    """)


def test_trends_custom_metric_popover_opens_selects_and_cleans_up(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const docListeners = new Map();
        globalThis.document = {
          documentElement: { dataset: { theme: 'dark' } },
          body: { appendChild: (el) => el },
          createElement: () => ({ style: {} }),
          addEventListener(ev, fn) { docListeners.set(ev, fn); },
          removeEventListener(ev, fn) { if (docListeners.get(ev) === fn) docListeners.delete(ev); },
        };
        globalThis.getComputedStyle = () => ({ color: 'rgb(1,2,3)', backgroundColor: 'transparent', getPropertyValue: () => '' });
        globalThis.Chart = class { constructor() {} destroy() {} };
        const requested = [];
        globalThis.fetch = async (url) => {
          requested.push(new URL(url, 'http://localhost').searchParams.get('metric'));
          return new Response(JSON.stringify({ data: [{ date: '2026-04-01', value: 65 }] }));
        };
        const { default: trends } = await import('./js/views/trends.js');
        const { state } = await import('./js/state.js');
        state.range = { start: '2026-04-01', end: '2026-04-07' };

        const box = { dataset: { open: 'false' }, contains: () => false };
        const trigger = {
          attrs: { 'aria-expanded': 'false' }, focused: false,
          setAttribute(k, v) { this.attrs[k] = v; },
          focus() { this.focused = true; },
          closest: (s) => (s === '[data-metric-toggle]' ? trigger : null),
        };
        const optSpo2 = {
          dataset: { metricOpt: 'spo2' }, focused: false,
          focus() { this.focused = true; },
          closest: (s) => (s === '[data-metric-opt]' ? optSpo2 : null),
        };
        const menu = { hidden: true, querySelector: () => optSpo2 };
        const listeners = new Map();
        const emit = (ev, event) => { for (const fn of listeners.get(ev) || []) fn(event); };
        const root = {
          isConnected: true, innerHTML: '',
          contains: () => true,
          addEventListener(ev, fn) { (listeners.get(ev) || listeners.set(ev, []).get(ev)).push(fn); },
          querySelector: (sel) => (sel === '.metric-select' ? box : sel === '#metric' ? trigger : sel === '#metric-menu' ? menu : null),
          querySelectorAll: (sel) => (sel === '[data-metric-opt]' ? [optSpo2] : []),
        };
        trends.init(root);
        await trends.load(root);
        assert.match(root.innerHTML, /class="metric-popover"/);
        assert.match(root.innerHTML, /class="trend-kpi"/);

        // Open popover via trigger click.
        emit('click', { target: trigger });
        assert.equal(box.dataset.open, 'true');
        assert.equal(trigger.attrs['aria-expanded'], 'true');
        assert.equal(menu.hidden, false);

        // Escape closes popover and restores focus to trigger.
        docListeners.get('keydown')({ key: 'Escape' });
        assert.equal(box.dataset.open, 'false');
        assert.equal(menu.hidden, true);
        assert.equal(trigger.focused, true);

        // Selecting spo2 closes menu and reloads metric series.
        emit('click', { target: trigger });
        emit('click', { target: optSpo2 });
        for (let i = 0; i < 10; i++) await Promise.resolve();
        assert.equal(requested.at(-1), 'spo2');
        assert.equal(menu.hidden, true);

        // Outside click closes popover.
        emit('click', { target: trigger });
        assert.equal(box.dataset.open, 'true');
        docListeners.get('click')({ target: {} });
        assert.equal(box.dataset.open, 'false');
        assert.equal(menu.hidden, true);

        trends.cleanup();
        assert.equal(docListeners.has('click'), false);
        assert.equal(docListeners.has('keydown'), false);
    """)



def test_weekly_agent_preview_fetches_only_selected_groups_and_retries(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { weeklyBriefLoader } = await import('./js/views/report.js');
        const calls = [];
        globalThis.fetch = async url => {
          const params = new URL(url, 'http://localhost').searchParams;
          calls.push(params.get('metrics'));
          assert.equal(params.has('chart_metric'), false, 'summary does not need daily charts');
          assert.equal(params.get('include_previous_evidence'), 'true');
          assert.equal(params.get('start_date'), '2026-04-06');
          const evidence = { avg_sleep_minutes: {}, avg_heart_rate: {}, avg_resting_heart_rate: {},
            workout_kcal: {}, avg_daily_steps: {} };
          const metrics = Object.fromEntries(Object.keys(evidence).map(k => [k, null]));
          const data = { period: {}, previous_period: {}, metrics, previous_metrics: metrics,
            evidence, previous_evidence: calls.length === 3 ? {} : evidence };
          return Response.json({ data }, { status: calls.length === 2 ? 503 : 200 });
        };
        const load = weeklyBriefLoader('2026-04-12', new AbortController().signal);
        const sleep = ['avg_sleep_minutes'];
        await Promise.all([load(sleep), load(sleep)]);
        const heart = ['avg_resting_heart_rate', 'avg_heart_rate'];
        assert.equal((await load(heart)).ok, false);
        assert.equal((await load(heart)).ok, false, 'missing evidence must be retryable');
        assert.equal((await load(heart)).ok, true);
        await load(sleep);
        assert.equal((await load(['workout_kcal', 'avg_daily_steps'])).ok, true);
        assert.deepEqual(calls, ['sleep', 'heart_rate', 'heart_rate', 'heart_rate', 'steps,workouts']);
    """)


def test_agent_brief_shares_only_checked_metrics_across_both_periods(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '' };
        const { agentBrief, briefText, briefPreview } = await import('./js/views/report.js');
        const { setReportingZone, todayStr } = await import('./js/lib/format.js');
        const instant = new Date('2025-06-30T00:30:00Z');
        setReportingZone('America/Los_Angeles');
        assert.equal(todayStr(instant), '2025-06-29');
        setReportingZone('UTC');
        assert.equal(todayStr(instant), '2025-06-30');
        const ev = { coverage: { days_in_range: 7, observed_days: 1, missing_days: 6 }, stale: true, data_through: '2024-03-01' };
        const evidence = { avg_sleep_minutes: ev, avg_daily_steps: ev, weight_kg_end: ev };
        const report = {
          metrics: { avg_sleep_minutes: null, avg_daily_steps: 0, weight_kg_end: 51 },
          previous_metrics: { avg_sleep_minutes: 420, avg_daily_steps: 2000, weight_kg_end: 52 },
          evidence, previous_evidence: evidence, change_pct: { avg_daily_steps: -100 },
          previous_period: { start_date: '2024-02-23', end_date: '2024-02-29', days: 7 },
          period: { start_date: '2024-03-01', end_date: '2024-03-07', days: 7 },
        };
        const keys = ['avg_sleep_minutes', 'avg_daily_steps'];
        const brief = agentBrief(report, keys, true);
        assert.ok(Date.parse(brief.generated_at));
        assert.deepEqual(Object.keys(brief.metrics), keys);
        assert.deepEqual(Object.keys(brief.previous_metrics), keys);
        assert.equal(brief.metrics.avg_daily_steps.value, 0);
        assert.equal(brief.metrics.avg_daily_steps.change_pct, -100);
        assert.equal(brief.metrics.avg_sleep_minutes.value, null);
        assert.equal(brief.previous_metrics.avg_sleep_minutes.stale, true);
        assert.equal(brief.previous_metrics.avg_sleep_minutes.value, 420);
        assert.ok(!('previous_metrics' in agentBrief(report, keys, false)));
        report.comparison = {
          basis: 'closed_days',
          period: { ...report.period, end_date: '2024-03-06', days: 6 },
          previous_period: { ...report.previous_period, end_date: '2024-02-28', days: 6 },
          metrics: { avg_daily_steps: 100, weight_kg_end: 51 },
          previous_metrics: { avg_daily_steps: 100, weight_kg_end: 52 },
        };
        report.change_pct.avg_daily_steps = 0;
        const closed = agentBrief(report, keys, true);
        assert.equal(closed.comparison.period.days, 6);
        assert.equal(closed.metrics.avg_daily_steps.comparison_value, 100);
        assert.equal(closed.metrics.avg_daily_steps.comparison_previous_value, 100);
        assert.equal(closed.metrics.avg_daily_steps.change_pct, 0);
        assert.ok(!JSON.stringify(closed).includes('weight_kg_end'));
        assert.ok(!('comparison' in agentBrief(report, keys, false)));
        const message = briefText(closed);
        assert.equal(briefPreview('text', closed), message);
        assert.deepEqual(JSON.parse(briefPreview('json', closed)), JSON.parse(JSON.stringify(closed)));
        const prompt = briefPreview('prompt', closed);
        assert.equal(prompt, briefPreview('prompt'));
        assert.match(prompt, /缺测/);
        assert.doesNotMatch(prompt, /2024-|420|2000|weight_kg_end/);
        const open = agentBrief(report, ['avg_sleep_minutes'], false);
        open.metrics.avg_sleep_minutes.data_through = null;
        assert.match(briefText(open), /核对同步/);
        assert.doesNotMatch(briefText(open), /数据非最新/);
        const kcal = briefText({ period: report.period, metrics: { workout_kcal: {
          value: null, source: 'field_missing', stale: true, note: '运动未记录热量',
          field_coverage: { observed_records: 0, missing_records: 1, total_records: 1 },
        } } });
        assert.match(kcal, /运动未记录热量/);
        assert.doesNotMatch(kcal, /区间无记录|核对同步|数据非最新/);
        assert.match(message, /主睡眠（醒来日）：未知/);
        assert.match(message, /日均步数：0 步，覆盖 1\/7 天，缺 6 天/);
        assert.match(message, /03-06 = 100 vs .*02-28 = 100，变化 0/);
        assert.doesNotMatch(message, /51|52|null|undefined/);
        const onlySteps = briefText(agentBrief(report, ['avg_daily_steps'], false));
        assert.doesNotMatch(onlySteps, /睡眠|上期|变化|心率/);
        report.change_pct = {};
        report.change_pct_suppressed = { avg_daily_steps: 'insufficient_coverage' };
        assert.match(briefText(agentBrief(report, ['avg_daily_steps'], true)), /覆盖不足/);
    """)


def test_auth_response_diagnostics_exclude_tokens_and_credentials(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const { post, get, log, onResponse } = await import('./js/lib/api.js');
        const events = [];
        onResponse(r => events.push(r));
        globalThis.fetch = async () => new Response(JSON.stringify({
          api_key: 'secret-key', user_id: 'secret-id', verification_url: 'secret-url',
        }));
        const response = await post('/api/auth/login', {password: 'secret-password'});
        assert.equal(response.raw.api_key, 'secret-key');
        await get('/api/auth/qr/poll', { token:'secret-ticket' });
        assert.equal(events.length, 2);
        assert.doesNotMatch(JSON.stringify([log.last, events]), /secret-/);
    """)


def test_saved_date_range_rejects_broken_or_obsolete_presets(tmp_path):
    _run_module_test(tmp_path, r"""
        import assert from 'node:assert/strict';
        const {todayStr, addDays} = await import('./js/lib/format.js');
        const end = todayStr();
        const fallback = {start: addDays(end, -29), end, preset: '30'};
        let id = 0;
        async function restore(saved) {
          globalThis.localStorage = {getItem: () => JSON.stringify(saved)};
          return (await import('./js/state.js?' + ++id)).state.range;
        }
        for (const saved of [
          {preset: 'obsolete'}, {preset: 'custom', start: '2024-01-01'},
          {start: '2023-02-29', end: '2023-03-02'}, {start: '2024-01-03', end: '2024-01-02'},
          {start: ['2024-01-01'], end: '2024-01-02'},
        ]) assert.deepEqual(await restore(saved), fallback);
        const leap = {start:'2024-02-29', end:'2024-03-01'};
        assert.deepEqual(await restore(leap), {...leap, preset:'custom'});
        assert.deepEqual(await restore({preset:'7'}), {start:addDays(end, -6), end, preset:'7'});
    """)


def test_annual_preview_asset_version_check_cleanup_and_access_counts(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("需要 node 来执行前端模块")
    versioned = tmp_path / "static" / "v" / "aaaaaaaaaaaa" / "js"
    shutil.copytree(STATIC / "js", versioned)
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    script = r"""
        import assert from 'node:assert/strict';
        globalThis.localStorage = { getItem: () => '', setItem() {}, removeItem() {} };
        globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
        let reloaded = false;
        globalThis.location = { hash: '#insights', reload() { reloaded = true; } };
        globalThis.document = { dispatchEvent() {} };
        const api = await import('./static/v/aaaaaaaaaaaa/js/lib/api.js');
        assert.equal(api.LOADED_ASSET_VERSION, 'aaaaaaaaaaaa');
        globalThis.fetch = async () => ({
          ok: true,
          status: 200,
          headers: { get: (k) => (k === 'X-Asset-Version' ? 'bbbbbbbbbbbb' : 'text/html') },
          blob: async () => new Blob(['<html></html>'], { type: 'text/html' }),
        });
        await assert.rejects(api.blob('/api/annual-report/html', { year: 2025 }), /后端资源已更新/);
        assert.equal(reloaded, true);

        const insights = (await import('./static/v/aaaaaaaaaaaa/js/views/insights.js')).default;
        assert.equal(typeof insights.cleanup, 'function');
    """
    done = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert done.returncode == 0, done.stderr
    access_js = (STATIC / "js" / "views" / "access.js").read_text(encoding="utf-8")
    assert "完整 26 工具模式" in access_js
    assert "内置 5 个 Prompt" in access_js
    assert "/api/annual-report" in access_js
    assert "24 工具" not in access_js and "4 个 Prompt" not in access_js
