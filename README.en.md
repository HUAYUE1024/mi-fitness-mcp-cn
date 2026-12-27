<p align="center">
  <img src="docs/images/logo.svg" alt="Mi Fitness MCP Logo" width="84" height="84">
</p>

<h1 align="center">Mi Fitness MCP</h1>

<p align="center">
  <strong>Local-first Xiaomi Band & Watch health data hub: sync to SQLite, ask AI via MCP, explore in a local dashboard, and export anytime.</strong><br>
  <a href="README.md">中文文档</a> · English Documentation
</p>

<p align="center">
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml"><img src="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/badge/PyPI-mi--fitness--mcp-blue.svg" alt="PyPI"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pkgs/container/mi-fitness-mcp-cn"><img src="https://img.shields.io/badge/Docker-GHCR-2496ED.svg" alt="Docker"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/pypi/v/mi-fitness-mcp?color=orange&label=version" alt="PyPI Version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/images/demo.gif" alt="Mi Fitness Local Dashboard Demo" width="820">
</p>

> **Project Identity:** Independently evolved and actively maintained by [@HUAYUE1024](https://github.com/HUAYUE1024) (originally forked from [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp), rewritten with a covering-index SQLite engine, analytics suite, single-stack FastAPI dashboard, AES-256-GCM encrypted vault, and MCP Python SDK v2 server). Supports China (`cn`) and all global regions (`de`, `i2`, `ru`, `sg`, `us`).

---

**[v1.0.25](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.25) · SQLite v12** — This patch corrects annual sleep, workout, heart-rate and SpO2 statistics, fixes authenticated mobile previews and improves read-only Agent prompts. The **Annual Health Report** turns local records into one offline HTML file with two themes, interactive monthly charts, a 24-hour sleep dial, seasonal comparisons and a 1080×1920 PNG keepsake. Use the CLI, full MCP mode or dashboard. Upgrading from 1.0.11 requires no schema migration, new dependencies or re-sync. Restart MCP and the dashboard after upgrading.

<p align="center">
  <img src="docs/images/annual-moonlight.jpg" alt="Annual Health Report — Moonlight Liquid Glass" width="265">
  <img src="docs/images/annual-sleep.jpg" alt="Annual Health Report — 24h Circadian Sleep Dial" width="265">
  <img src="docs/images/annual-persona.jpg" alt="Annual Health Report — Dawn Paper Glass Persona" width="265">
</p>

Try `uvx --from "mi-fitness-mcp==1.0.25" mi-fitness-mcp annual --demo --year 2026 --open`. Omit `--year 2026` for the current demo year. The current year only covers elapsed days. Initial installation may need network access; the report uses synthetic data and is self-contained. The cover shows days with **any** recorded health dimension, not a health score or complete coverage of every metric. The chapter dock sits at the top on wide screens and near your thumb on phones. Tap a monthly bar or focus the chart and use the arrow keys to see steps and recorded days. A recorded zero is distinct from a gap or a future date. Charts animate as they enter view, without counting through invented values. Use the date slider to explore individual days. Compact mobile layouts and system reduced-motion preferences are supported. Print to PDF or save a PNG at the end. Review exported files before sharing.

---

**[v1.0.11](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.11) · SQLite v12** — [Terminal QR login](#quick-setup-your-own-account), more reliable morning briefs and current-only reports. Weekly and monthly sleep trends weight observed days equally by default. Pass `aggregation="sum"` for totals.

Upgrading from 1.0.10 requires no database migration or re-sync. Pillow is installed automatically and loaded for terminal QR login. Restart MCP and the dashboard, then reload the page. For `403 Origin not allowed`, check the public scheme, hostname and port as described under Quick Setup. Updating the app does not reconfigure your proxy.

**Current auth & policy:** Without an unlocked local session, QR/password logins mint only `["read"]` unless `grant_sync=true` is explicitly checked; unlocked local dashboard sessions use `issue_key=false`. Headless mode requires both an access key (`MI_FITNESS_API_KEY` or issued `X-API-Key`) and `MI_FITNESS_ADMIN_KEY` (setting only the admin key never opens admin/QR routes). Library objects retain `region="ru"` for compatibility while CLI/Web QR flows default to `"cn"`. Phone confirmation and the Mi Fitness connection were tested in Windows Terminal. Long-term token rotation, other regions and other OS keyrings still require separate verification.

> **Upgrading from 1.0.4.5 or earlier: breaking API key change introduced in 1.0.5 (SQLite v12):**
> - Upgrading from `v11` adds `scopes`, `expires_at`, and `rate_limit_rpm` to `api_keys` and **migrates all existing keys to read-only `["read"]`**. Any existing integration calling `POST /api/sync` or `GET /api/sync/{id}` will immediately receive HTTP `403` until revoked and re-issued with `["read", "sync"]` (QR login also mints `["read"]` only).
> - Stop all readers/writers and take a full pre-upgrade snapshot (database + uncheckpointed WAL + config + secret vault). Older `v1.0.4`/`v1.0.4.5` (`v11`) binaries refuse to open or write `v12` databases (including read-only `serve --agent`); rollback requires restoring the pre-upgrade snapshot.
> - `mi-fitness-mcp database check/backup/restore` now supports `v7–v12`.
> - **Issue #9 & unverified items:** Reporter `xinge3787` confirmed on `2026-12-23` that `v1.0.4.5` restored short-sleep display and matched Mi Band total sleep duration ([Issue #9](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/9) is closed). Long-term real Xiaomi Cloud `passToken` rotation/expiry and exhaustive parity across all devices/App versions remain unverified.

To diagnose missing sleep records without mutating the database or leaking secrets:

```bash
mi-fitness-mcp doctor --diagnose sleep --days 14 --json
```

(Add `--offline` to inspect only the local database without touching the credential store.)

## 30-second demo (v1.0.25)

Run `uv run --locked --extra all mi-fitness-mcp dashboard --demo` in this directory. For a morning brief, run `uv run --locked mi-fitness-mcp brief --demo --morning`. First-time dependency installation needs network access, but demo queries use only synthetic data.

**Upgrading to SQLite schema v12:**

1. Stop all readers and writers. Keep a consistent full database snapshot including any uncheckpointed WAL, configuration and credential vault. Preserve Docker's `/data` and the matching master key. A health-only `database backup` excludes access keys and is not a downgrade snapshot.
2. With your existing configuration, run `mi-fitness-mcp doctor --offline` to inspect the build commit and actual/target schema without using credentials, going online or migrating.
3. Configure access keys and start one instance. The first normal database open upgrades `v7–v11` atomically to `v12`, preserving health records, cursors, `sync_failures`, and issued keys (defaulting migrated keys to read-only `["read"]`). Re-issue `["read", "sync"]` keys for integrations that require sync access. If WAL checkpointing is busy after commit, close other connections and let the server retry; do not delete the WAL.
4. Confirm both versions are `12` via `doctor --offline` or `/api/info`. To downgrade, stop services and restore the matching pre-upgrade snapshot. [All changes](CHANGELOG.md).

**Calendar & timezone migration:** set `MI_FITNESS_TIMEZONE` to an explicit IANA name (e.g., `Asia/Shanghai`), then restart. Otherwise reports use `config.json` → `timezone`, default `UTC`. Compose defaults to `Asia/Shanghai`; demo ignores local config. Changing timezone adjusts date boundaries, coverage, and freshness without guessing the timezone of legacy naive rows or rewriting historical records. When legacy naive and aware sleep records overlap, aggregation deduplicates conservatively and sets `mixed_timezone_detected` / `overlap_uncertain` — re-sync those dates if you need verified offsets.

To run without a checkout:

**Option 1: One-line `uvx` (no `git clone`, no virtualenv)**

```bash
uvx --from "mi-fitness-mcp[all]" mi-fitness-mcp dashboard --demo
```

**Option 2: One-line Docker**

```bash
# Set MI_FITNESS_API_KEY first and enter it on the Access page.
docker run --rm -p 127.0.0.1:8321:8321 -e MI_FITNESS_API_KEY -e MI_FITNESS_DEMO=1 ghcr.io/huayue1024/mi-fitness-mcp-cn:latest
```

Open **http://127.0.0.1:8321** to explore overview cards, Chart.js trends, sleep stage hypnograms, and period comparisons.

---

## What Can You Ask Your AI?

Once connected to a local MCP client (25 tools in full mode including `get_annual_report`; six read-only tools in the default agent profile):

- *"Generate my 2026 annual health report and save an offline web version."* → `get_annual_report(year=2026, save_html=true)`

- *"How am I doing today, and how did I sleep last night?"* → `get_health_overview`
- *"Write my weekly health report and compare it with last week."* → `get_period_report`
- *"How consistent is my bedtime this month, and how many nights were under 6 hours?"* → `get_sleep_summary`
- *"Plot my resting heart rate and sleep duration over the past 90 days."* → `query_metric_series`
- *"Which days are missing data this month — did I skip wearing my band or skip syncing?"* → `find_data_gaps`
- *"What are my all-time personal records and longest 8,000-step streak?"* → `get_personal_records`

---

## Own Your Data Permanently (Built for Resilience)

Xiaomi's cloud protocol is unofficial and can change without notice. This project is architected so **your history never disappears**:

1. **Local SQLite archive:** Previously synced data is available offline for local analysis. Login, cloud checks and sync require a connection. Your AI client may send shared results to its own model provider.
2. **Streaming CSV / JSON export anytime:** Back up an entire year of per-minute heart rate (500k+ rows) with constant memory via CLI or directly to disk from the dashboard:
   ```bash
   mi-fitness-mcp export --type heart_rate --start-date 2026-01-01 -o heart_rate.csv
   mi-fitness-mcp export --type sleep --format json -o sleep.json
   ```
3. **Rapid breakage reporting:** Use the dedicated [Xiaomi Cloud API Change template](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/new?template=api_change.yml) to report regional endpoint changes safely.

---

## Quick Setup (Your Own Account)

**Terminal QR login ([#16](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/16), 1.0.11+):** Check `mi-fitness-mcp --version`, then run `mi-fitness-mcp setup` (Enter: scan, 2: password, 3: existing credentials), or `mi-fitness-mcp setup --qr --region cn`. From a source checkout, prefix the command with `uv run --locked`.

Use a private interactive UTF-8/ANSI terminal (SSH: request a TTY). Scan from Settings → Xiaomi Account and approve on the phone. The CLI renders Xiaomi's PNG locally with Pillow, never via a QR website or a Web server. Redirected I/O is rejected. Enlarge the terminal if prompted. Ctrl+C cancels a pending scan; rerun after expiry. Only a verified Mi Fitness session with the matching user replaces the default login. No API key is issued and no health data is synced. Restart existing MCP sessions. On headless servers, configure a stable `MI_FITNESS_SECRET_KEY_FILE` first. For **unknown** routing hints only, `--qr --allow-unconfirmed-region` still requires verification and does not override conflicting or mismatched regions.

Stop earlier processes, back up the database, configuration and vault, then install the package. Follow the key or loopback unlock instructions below. Opening the database for writing upgrades it to schema v12 offline.

```bash
uv tool install --force "mi-fitness-mcp[all]==1.0.25"
mi-fitness-mcp dashboard                # Open http://127.0.0.1:8321 -> Access -> QR Login
```

**Local single-user unlock (released):** On a single-user loopback machine, `mi-fitness-mcp dashboard` with neither static key set opens a browser using a per-launch unlock secret. Loading the page alone grants no access. For `dashboard --no-browser`, enter the code from the interactive terminal on Access. Locking or restarting invalidates the browser session (24 h maximum). Direct login replaces the local default account; restart MCP clients and verify the account before syncing. To disable this flow, set `MI_FITNESS_DASHBOARD_NO_SESSION=1` and use the keys below.

**QR sign-in behind HTTPS ([#15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)).** A 403 `Origin not allowed` happens before contacting Xiaomi. Open the reverse-proxy guide in Access, check the suggested browser origin, then confirm the real proxy peer yourself. For an isolated upstream set `MI_FITNESS_ADMIN_VIA_PROXY=1` and `MI_FITNESS_ADMIN_PROXY_IPS` to the actual proxy connection IP. Use `proxy_set_header Host $http_host;` and `proxy_set_header X-Forwarded-Proto https;` in the HTTPS-only Nginx location. Leave Origin untouched.

If the proxy rewrites Host or drops the port, set `MI_FITNESS_PUBLIC_ORIGIN=https://fitness.example.org:8443` to the exact external HTTPS origin, with no path or wildcard. On trusted TLS proxy requests this pins the browser origin for sign-in instead of matching the internal address. The upstream host must still pass `MI_FITNESS_ALLOWED_HOSTS`. No CORS exception is needed. Restart the service, then enter both keys in Access. The guide and QR button use `POST /api/auth/qr/preflight` to check access without requesting a ticket. Actual QR requests always authenticate separately. If the image or poll fails, regenerate the code. Terminal unlock is local only.

**Headless QR login ([#15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)):** The Web service skips backends containing `keyrings.alt.file`, including at startup, to avoid interactive prompts or plaintext storage. Use a non-interactive OS store or set `MI_FITNESS_SECRET_KEY_FILE` to the absolute path of a stable, private master key. Never overwrite an existing key. Back up the original store and configuration first: switching backends does not migrate credentials. Preflight checks known backend issues and encrypted vault readability, not future writes.

Copy the four non-secret proxy settings from Access into a private file outside the checkout. Supply distinct access and admin keys privately. From the updated source tree, run `uv run --extra all --env-file ~/.config/mi-fitness-mcp/dashboard.env mi-fitness-mcp dashboard --no-browser`. Custom clients can release a pending ticket with `POST /api/auth/qr/cancel` and `{"token":"<qr_token>"}` under the original access, admin and origin checks. This does not revoke a committed login.

**Personal Agent:** With `sleep_scope="total"`, baselines and correlations now use `total_sleep_minutes`, not main sleep. Weekly and monthly trend text shows the actual dates covered; structured results identify granularity and bucket aggregation. Mobile sharing dismisses stale previews when switching keys or leaving the page.

> **Reverse-proxy port isolation:** When running behind a reverse proxy, bind the upstream service to a dedicated loopback/internal port reachable only by the proxy so direct and proxied traffic do not share the same trusted peer; **never** enable `MI_FITNESS_TRUST_LOOPBACK=1` behind a proxy. External API keys now default to read-only (`["read"]`); triggering `/api/sync` requires explicit `"sync"` scope.

**Status and rate limits:** `GET /api/status` defaults to `deep=false`. A local `connected: false` does not mean the credentials are invalid. An explicit `?deep=true` can probe the cloud and requires the `sync` scope for database-issued keys (otherwise HTTP 403). Read-only agents should poll with the default.

`rate_limit_rpm` counts requests per key in a rolling 60-second window **per process**. Counters reset on restart. N workers or replicas can allow up to N times the configured rate. Use one process or enforce a shared per-key limit at the gateway across all entry points.

> **Remote integration scope:** Port `8321` serves the Web dashboard and REST API, **not** Streamable HTTP MCP. MCP currently supports local stdio transport only (`mi-fitness-mcp serve`).

**Static-key mode:** set a strong `MI_FITNESS_API_KEY` and enter it in Access. A valid issued key is also accepted via `X-API-Key`. Non-loopback binds (including Docker) require the static key at startup. Data, docs and OpenAPI are gated even on localhost. Only on a single-user machine **without a proxy** and no static key, `MI_FITNESS_TRUST_LOOPBACK=1` opts into headerless direct loopback (default only for `--demo` or `MI_FITNESS_DEMO=1`, disabled with explicit `MI_FITNESS_TRUST_LOOPBACK=0`). Both peer and Host must be local, with no Forwarded, X-Forwarded-*, Via, X-Real-IP, CF-Connecting-IP or True-Client-IP. A headerless local proxy may look identical; never enable this exception behind one.

For QR, password login and key management also set a distinct random `MI_FITNESS_ADMIN_KEY` and provide `X-Admin-Key`. Management requires direct loopback or HTTPS at the app by default. CLI login needs neither header. Web password failures are limited to five per 15 minutes per worker, socket peer and account digest. Forwarded IPs are ignored; 429 includes Retry-After. Success resets the counter; challenges do not count.

After confirming the QR login, use the issued key in this browser, check the connection, and choose a date range (the previous seven days including today are prefilled). Sync only starts when you confirm. A successful sync opens the first chart with data; empty or incomplete results stay on the sync page. Demo mode never signs in or syncs with Xiaomi.

Alternatively, choose password login on your own local dashboard, or use the CLI. Enter your phone number, email or Xiaomi ID and type the password at the hidden terminal prompt. The app exchanges it for credentials without storing the password. In 1.0.3 an interactive login tries to open the validated Xiaomi verification page. Confirm there yourself and re-enter the password once in the same terminal or Web form (same server worker and account, within five minutes on Web). Use `login --no-browser` for a manual link in a terminal. A browser “OK” is not proof of a valid service session. If challenged again, stop and check the network or QR option. QR routing depends on the service host's egress; proxy settings alone do not establish the route. A new browser key does not replace an existing default CLI/MCP account. Restart the MCP server after changing the default.

```bash
mi-fitness-mcp login --region cn        # Choose the region used by your account
mi-fitness-mcp doctor                   # Verify connectivity
mi-fitness-mcp doctor --diagnose sleep --days 14 --json  # Read-only privacy-safe sleep diagnostic
mi-fitness-mcp sync --start-date 2026-01-01 -v
```

**Diagnostics & coverage:** `get_data_coverage` and `/api/coverage` accept closed `start_date`/`end_date` pairs with per-type `sync` proof and `runtime.build_commit`; 5 built-in MCP Prompts (`morning_brief`, `weekly_review`, `sleep_audit`, `training_load_check`, `annual_review`) are exposed; `doctor --diagnose <type>` runs a read-only, secret-free local + cloud probe distinguishing `upstream_empty`, `parse_skipped`, `pagination_incomplete`, `cloud_error`, `schema_incompatible`, `database_corrupted`, `missing_tables`, and `stored_but_filtered`. Evidence separates recency (`stale` / `freshness`) from coverage (`completeness`).

---

## Personal agents: dot, Muse, Grok Bot and Gorkbot

**Source checkout:** `uv sync --locked --extra all --extra dev`. Stop old processes and back up the DB, configuration and vault before the offline schema v12 upgrade. Existing rows and cursors survive; older keys become read-only; SQLite stores prefixes and digests rather than bearer keys. Legacy tokens are cleared only after a successful vault write. Key and old token cleanup uses secure deletion followed by WAL truncation. If busy, close other readers and restart; pending cleanup is retried even at v10. Older backups may still contain plaintext. Roll back with the matching pre-upgrade backup. QR login uses Settings → Xiaomi Account. The default rejects unknown or conflicting ticket regions (409). If a proxy produces an unrecognized routing hint such as `dc=ak` or no hint, select **代理兼容扫码** or pass `allow_unconfirmed_region=true` to `/api/auth/qr/start` for that request. A `region_verified=false` ticket requires a successful Mi Fitness service session with a matching identity before key issuance. This does not verify that the selected region has data. Explicit mismatches, conflicting hints and untrusted URLs remain blocked. No proxy settings are changed. SOCKS support is included; invalid proxy configuration fails closed.

For cloud agents, use **Insights → 给 Agent** to preview one or more metrics. Choose current only, equal preceding period or rolling seven days vs the previous seven ending at the chosen date. Only the checked aggregates and evidence are copied. In this checkout, choose conversational text or JSON. Access also offers a CLI brief command. Demo dashboards default to `--demo`; remove it only after preparing your local database. Or run `mi-fitness-mcp brief --demo --morning`: main sleep on the wake date (default today), yesterday’s steps and measured resting heart rate, each with its own prior 30-day baseline. Use `--end-date` to anchor the morning, not `--days` or `--start-date`. Remove `--demo` for the local account. Review before sharing; never supply credentials.

Both JSON briefs include timezone-aware `generated_at`. When today's main sleep is not available, the morning brief returns `value=null, observed_days=0, missing_days=0, in_progress_days=1`. Only a closed day counts as missing. Morning mode rejects future anchors and only reports main sleep. For all-day sleep use `mi-fitness-mcp brief --days 7 --metrics sleep --sleep-scope total` and check `total_stage_days` instead of `stage_nights`. If the requested end precedes yesterday, `staleness_days` is the distance from the last reading to the requested end and `stale=false` does not imply completeness. Otherwise it is relative to today. This does not measure sync age.

For a current-only report or chart, use `compare="none"` on `get_period_report` or `get_health_context`; both default to the previous period. Only context has a separate `include_baseline` toggle. Omit `days` when using `start_date`. For personal insights, choose a 30- or 90-day window.

> Morning prompt for dot or Muse: Use only this mi-fitness.brief.v1. In three sentences, state dates, coverage, last observation and units. Summarize sleep, steps and measured resting heart rate. Mention only reported deviations; stale values are not today’s readings. Never fill gaps with zeros or diagnose.

Display values include today. For a seven-day report ending today, changes and highlights for cumulative metrics use the first six closed days of each original seven-day window. Check `comparison` for the exact dates and values, or `comparison_value` and `comparison_previous_value` for each context metric. Completed nights and weight readings can include today. Workout comparisons exclude upload grace days. Check `comparison.metric_periods` for exceptions. Future windows have no percentage change. Daily deltas wait for day close. For Agent reports spanning over 31 days, omit `chart_metric` or use `query_metric_series(granularity="week")`; `get_period_report` does not accept a granularity.

Select `metrics` and either `start_date` or `days`. Set `compare="none"` for current only; independently opt into `include_baseline=true` for the preceding 30/90 days. Optional nulls mean omitted. Unknown MCP arguments are rejected by Agent and ignored in full mode. Daily points and charts are limited to 31 days per Agent window, weekly/monthly points to 104/60 calendar buckets including partial buckets. Use `query_metric_series(detail="summary")` for longer spans. Read actual point bounds, not bucket labels. Prefer `structuredContent`. Compact text avoids duplicating JSON while retaining quality, data_through, coverage, available changes and baselines. Set `MI_FITNESS_MCP_TEXT=json` for older clients. Reuse a single stdio process.

For Claude Desktop, Cursor or other local stdio hosts, merge the [mcpServers example](mcp-server-config.example.json) and make sure the installed command is on the host PATH. Test with demo first. Once signed in and synced locally, **replace** the demo entry with the [local read-only example](mcp-server-config.local.example.json). If the host has no shell PATH, use the absolute path to the installed executable, or the absolute path to `uvx` with `["--from","mi-fitness-mcp","mi-fitness-mcp","serve","--agent"]` or `pipx` with `["run","--spec","mi-fitness-mcp","mi-fitness-mcp","serve","--agent"]`. These launchers may download the published PyPI release; point directly at your checkout's virtualenv for unreleased changes.

`doctor` exits 1 for missing credentials or a failed session. `doctor --offline` reports pending credential and WAL cleanup without loading secrets. Fix the vault and restart Web to retry. Writers reject schemas newer than v12. Default read-only Agent discovery leaves SQLite unopened; queries use `mode=ro` and require a prepared v12 database. A missing or incompatible database returns `not_configured` in MCP and exits with code 1 in local `brief` in this checkout. Neither creates nor upgrades the database. Reuse the same stdio session for follow-up questions. For a trusted local Codex installation, use `codex mcp add mi-fitness -- <absolute Python path> -I -m mi_fitness_mcp serve --agent`. This is a user-wide registration. Remove it with `codex mcp remove mi-fitness`.

Default `serve --agent` checks the same six-tool allowlist at discovery and invocation: coverage, health context, period reports, personal insights, metric series and `get_anomalies`. It does not load cloud tokens or expose raw records. This is a tool boundary, not an OS sandbox or a certified integration.

Personal insights default to yesterday when `end_date` is omitted. In Agent `get_health_context` compact and summary responses, read units, weighting, dates and coverage from `evidence.<metric>`. Subfields inherit identical evidence, except calorie record coverage stays explicit. Read freshness from `metrics`, common in-progress/future days and denominator from `period` (metric coverage takes precedence). `comparison.full_period_metrics` compares `value` against `previous_value` on the original dates; trimmed metrics retain explicit comparison values. Use `stage_nights` for main sleep and `total_stage_days` for all-day sleep. Use full mode for sleep stages. Baseline evidence contains only quality, last date and observed/missing days. Check `change_pct_suppressed` for reasons. Use `detail=full` for the original structure.

`get_anomalies(days=7)` checks 1–31 days through yesterday by default. Only a completed main sleep can count today. It needs at least half the requested days and seven observed days in the prior 30 with a nonzero mean. The equal-day window average must cross the threshold with two days over it in the same direction, or reach 1.5× the threshold for a large deviation. Single-day checks only flag large deviations.

| Metric | Change from personal baseline | Rationale |
| --- | --- | --- |
| Steps | Down ≥40% | Allow routine weekend variation |
| Main sleep | ±20% or more **and** ≥45 min | Avoid magnifying short nights |
| Resting HR | Up ≥8% **or** ≥5 bpm | Allow for different baselines |
| SpO₂ (opt in) | Down ≥2 percentage points | Bounded scale, not relative percent |
| Stress (opt in) | Up ≥10 points | Avoid amplifying low scores |
| Weight (opt in) | ±2% or more | Scale by personal weight |

Read `metrics.*.threshold`, `reason`, `supporting_days` and `level`. Legacy `threshold_pct` is the sleep percentage only. These are notification filters, not clinical thresholds. An empty list may reflect missing data.

Only with explicit permission to contact Xiaomi and write local records, replace demo args with `["serve","--agent","--allow-recent-sync"]`. This adds `sync_recent` instead of exposing full sync. Refresh only when authorized, then query again. 1–7 days including today (default 3), optional `data_types` (default activity, sleep and heart rate); one success per DB/account/hour across processes. A separate 60-second failure cooldown limits retry loops without blocking a corrected login for an hour. Respect `retry_after_seconds`; a pre-upgrade attempt can retain its original one-hour cooldown. Success distinguishes the requested `window`, newly represented dates (`added_days`), the last in-window date (`window_data_through`, also `data_through`) and `local_data_through`. See `synced_at` and `cloud_verified` for the sync itself. On failure request manual login or sync, never passwords. No changes to account settings; no demo sync.

## Full MCP mode for local clients

GUI MCP clients often do not inherit your shell virtualenv `PATH`. Prefer **`uvx`** (recommended) or an explicit absolute path to the binary:

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "uvx",
      "args": ["mi-fitness-mcp", "serve"]
    }
  }
}
```

Use `["mi-fitness-mcp", "serve", "--demo"]` to try MCP immediately with synthetic data. Use the launcher's absolute path if it is not on the GUI host's PATH.

---

## Unified Single-Port Dashboard & REST API (`8321`)

Both the web dashboard (powered by locally vendored `Chart.js`, zero external CDN) and the REST API run in **one FastAPI process on port `8321`**:

- Dashboard UI: `http://127.0.0.1:8321/`
- REST API: `http://127.0.0.1:8321/api/overview`, `/api/report`, `/api/annual-report`, `/api/export`, `/api/sync`, etc.
- Interactive OpenAPI docs: `http://127.0.0.1:8321/docs`

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="Dashboard Overview" width="265">
  <img src="docs/images/dashboard-sleep.jpg" alt="Dashboard Sleep Hypnogram" width="265">
  <img src="docs/images/dashboard-insights.jpg" alt="Dashboard Insights & Annual Report" width="265">
</p>

### Dashboard and personal baselines

The activity ring uses the selected end date and an 8,000-step goal. A missing reading is not 0%. Latest seven-day readings need not be from that day. Change charts locally, open metric cards for details, or apply a custom date pair. The floating navigation moves to the bottom on mobile. The dashboard respects reduced motion and supports light and dark modes.

`GET /api/personal-insights?end_date=2026-04-12&window=30` and MCP `get_personal_insights` compare one day to the **previous** 30 or 90 days. Means require seven observed days. Pair sleep or steps with same-day stress, and exercise with next-day sleep, within that historical window. Sleep uses mean main-session minutes per wake date, excluding naps. Only fully synced closed days can prove zero logged workouts. Descriptive Pearson r requires at least 14 pairs and variation in both series. Associations are descriptive, not causal.

Preview missing dates in Insights. `POST /api/sync` with `gaps_only: true` requires explicit dates (1–90 days), an explicit subset of daily activity, heart rate, sleep, SpO2 or stress and no full-sync flag. It checks again under the sync reservation, fetches only whole days missing that type and preserves the incremental cursor. Use normal date-range sync for partial days. Legitimately empty days can remain missing.

```sh
mi-fitness-mcp database check --source health.db
mi-fitness-mcp database backup --source health.db --output backup.db
mi-fitness-mcp database restore --source backup.db --output restored.db
```

Reads schema v7–v12 offline; new copies use schema v12. Checks SQLite integrity and reports possible duplicate groups (same account and exact sleep/workout interval); never deletes rows. Both copy operations create a verified new database with **all accounts’** health data and cursors, without API keys or credentials. Protect this unencrypted file. Non-Windows targets require hard links. Check the restored file, stop services, then manually switch the database path; keep the original for rollback. **Downgrading from v12 to a version that requires an older schema requires restoring the matching pre-upgrade full backup snapshot.**

### Trends

`GET /api/dashboard?start_date=2026-04-06&end_date=2026-04-12&compact=true` returns the end-date overview, five daily series and their evidence in one authenticated request. The dashboard requests just the observed-day step average, minimum SpO₂, average stress and personal step baseline. Omit `compact` for the full report and personal insights. This is not a transaction across all reads; refresh after an active sync completes.

Long, overlapping heart rate, SpO₂ and stress queries can reuse monthly statistics. Means are weighted by sample count. This process-local cache is invalidated by writes, manual clears or expiry. Disabling caching or missing the time index skips partitioning. The cache itself needs no additional migration.

Weekly and monthly views can show totals or observed-day averages for steps, distance, active calories, sleep minutes, workout minutes and workout calories. Each bucket excludes missing days. The chart-level average weights displayed buckets equally. Daily charts leave gaps; ranges longer than 3,660 days collapse each gap into a single marker.

`/api/metric-series` keeps its `data` array and adds MCP-style `evidence.<metric>` with day coverage, unit and last observed date. Resting HR uses only measured resting samples. With none, the series is empty (`source=none`), never substituted from `avg_heart_rate` (all samples). A daily resting trend now defaults to the mean; request `aggregation=min` for the measured minimum. The daily summary `resting_bpm` uses the same mean.

- **Weighting:** for 60, 60, 60 on day one and 100 on day two, if all four are resting readings, all-sample HR gives 70 bpm (`weighting=sample`); resting HR reports, health context and weekly/monthly resting trends give 80 (`weighting=day`). Stress and its personal baseline also weight observed days equally. `day_mean` and MCP trend summaries use unrounded daily values, not equally weighted weeks.
- **Workout energy:** one hour with no calorie reading is one session, 60 minutes and `null` kcal. Recorded zeros count. Partial sums include only measured sessions and cannot drive percentage comparisons. Read `evidence.workout_kcal.field_coverage` or `evidence.workouts.fields.workout_kcal.field_coverage` in health context: observed/total **records**, distinct from day coverage. Historical nulls are not backfilled.
- **No event vs unknown:** a verified empty day has a zero total but no latest session. `synced_empty_days` and `not_applicable_days` distinguish this from missing days. Full-profile `query_workouts` returns structured results alongside JSON text; `count` is matching rows only, not evidence of inactivity. The six-tool read-only Agent profile still excludes raw workouts.

### Trusted Sync

- Recorded 0 and 6,000 steps in a seven-day window average 3,000 (two observed, five missing); calories alone do not count. Ongoing days do not block comparison; `includes_in_progress_day` flags inclusion in the value. Steps/activity require nonempty complete closed days in each period. Sleep, HR, SpO₂ and stress require seven observed closed days per period, or at least half rounded up and at least three for windows under 14 days. A completed night counts on the wake date. Weight compares last observations. Because extrema depend on exposure, minimum SpO₂ changes are also suppressed when one period has fewer than 75% as many observed days as the other (`unequal_observation_days`); the mean is unaffected. Future windows, missing coverage or zero prior values suppress change and highlights; see `change_pct_suppressed`.
- Workouts: today and the previous two closed days do not prove zeros or count against coverage. A 30-day report through today compares 27 matched days per period. Recent recorded sessions remain visible. A verified zero applies only to the mature subtotal; if only provisional dates were requested and no sessions exist, expect `null` and `upload_grace`, not zero.
- Empty successful chunks advance the cursor. Incremental sync rechecks three days before its boundary to allow two full local days for late uploads. Day D must be successfully fetched on D+3 or later to prove zero workouts. Recent proof is reopened on upgrade; time alone does not close a day. Re-sync older late arrivals manually. Since 1.0.8, a `Retry-After` longer than 300 seconds fails promptly without blocking and keeps the real remaining cooldown across new adapters in the same process (300-second single-call blocking cap; 30-day persistence cap with `retry_after_truncated=true`), and `sync_recent` persists cooldown deadlines in SQLite across restarts without allowing shorter failures to overwrite longer waits. (Historical `v1.0.3` required caching and kept only a 300-second in-memory cooldown.)
- Schema v7 adds nullable step provenance without rewriting historical rows or requiring a network connection. Legacy positive counts remain valid; a legacy zero is unknown until a sync provides explicit step evidence. Unknown steps are `null` in JSON and blank in CSV; real zeros are still `0`.
- Missing/repeated cursors or malformed successful responses mark the affected chunk `incomplete` (`incomplete_page`), with no row or cursor writes for it. Earlier successful chunks remain committed. The sync page shows any unattempted range and can continue from the failed chunk through the original end date. Retrying is idempotent. Explicitly empty results still succeed. Live Xiaomi responses across regions are not verified.
- `get_health_overview`, `get_period_report`, and `query_metric_series` expose structured output alongside the original JSON text. Evidence for step averages/totals and the selected series includes units, range, and coverage. `data_through` is the last observed local date within the range, not a sync checkpoint; valid empty output is not an error.
- Overnight sleep revisions may show up on different dates. Sync reconciles matching IDs or valid bedtimes within an account and retains the better-supported record. To reconcile existing duplicates, re-sync the affected range. This reconciliation requires no bulk rewrite.

---

## Self-Hosted Docker & Headless Linux

On headless Linux servers without an OS keyring, set `MI_FITNESS_SECRET_KEY` or `MI_FITNESS_SECRET_KEY_FILE` (Docker secret) to enable the built-in **AES-256-GCM + Scrypt encrypted vault** (`secrets.enc`, mode `0600`) — credentials are never stored in plaintext.

Demo mode needs no real credentials. A single-user loopback install can omit the vault key if the OS keyring works. Shared, network-facing, and persistent Docker deployments should use a strong, stable key backed up separately from the credential volume. See [SECURITY.md](SECURITY.md) for the storage and recovery behavior.

```bash
# Set distinct MI_FITNESS_SECRET_KEY and MI_FITNESS_API_KEY in .env first
docker compose run --rm mi-fitness mi-fitness-mcp login --region cn
docker compose run --rm mi-fitness mi-fitness-mcp sync
docker compose up -d
```

Compose maps a loopback port, but the app sees bridge HTTP. Prefer CLI login as above. **Only behind a trusted HTTPS terminator with an isolated upstream**, set a separate strong `MI_FITNESS_ADMIN_KEY`, `MI_FITNESS_ADMIN_VIA_PROXY=1`, `MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,fitness.example.org` using your real domain. Set `MI_FITNESS_ADMIN_PROXY_IPS` to the actual proxy socket peer IP(s), comma-separated, default `127.0.0.1,::1`. The proxy must **overwrite** `X-Forwarded-Proto` with one `https` value, not append. If the upstream cannot be isolated, use CLI login. Recreate the container, preserve Host and both key headers, never enable loopback trust. See [docker-compose.yml](docker-compose.yml) and [.env.example](.env.example).

---

## Security, Privacy & Technical Docs

- **Zero third-party outbound requests:** Outbound traffic contacts only official Xiaomi domains (`*.xiaomi.com`, `*.io.mi.com`) to pull your own data; zero telemetry, zero external fonts/CDNs. See [docs/PRIVACY.md](docs/PRIVACY.md).
- **Vulnerability reporting:** See [SECURITY.md](SECURITY.md) (GitHub Private Vulnerability Reporting).
- **Architecture, MCP tools & benchmarks:** See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- **Release history:** See [CHANGELOG.md](CHANGELOG.md).

## Disclaimer & License

Not affiliated with Xiaomi Corporation. Cloud APIs are community reverse-engineered; use only to access and analyze your own personal health data.

[MIT License](LICENSE) · Originally derived from [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp); actively maintained by [@HUAYUE1024](https://github.com/HUAYUE1024).
