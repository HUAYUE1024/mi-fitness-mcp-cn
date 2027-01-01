<p align="center">
  <img src="docs/images/logo.svg" alt="Mi Fitness MCP Logo" width="84" height="84">
</p>

<h1 align="center">Mi Fitness MCP</h1>

<p align="center">
  <strong>Keep every heartbeat, midnight sleep, and seasonal mile quietly on your own machine.</strong><br>
  Local-first Xiaomi Band & Watch health hub · Annual Health Report · Single-Port Dashboard · MCP Server<br>
  <a href="README.md">中文文档</a> · English Documentation
</p>

<p align="center">
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml"><img src="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/badge/PyPI-mi--fitness--mcp-blue.svg" alt="PyPI"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pkgs/container/mi-fitness-mcp-cn"><img src="https://img.shields.io/badge/Docker-GHCR-2496ED.svg" alt="Docker"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.1.8"><img src="https://img.shields.io/badge/release-v1.1.8-d4a664.svg" alt="Release v1.1.8"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#30-second-zero-config-demo">30s Demo</a> ·
  <a href="#annual-health-report">Annual Report</a> ·
  <a href="#single-port-web-dashboard--rest-api-8321">Dashboard</a> ·
  <a href="#connect-your-xiaomi-account">Quick Setup</a> ·
  <a href="#ai-clients--personal-agents">AI / MCP</a> ·
  <a href="#data-ownership-self-hosting--security">Self-Hosting & Privacy</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

> **Latest release [`v1.1.8`](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.1.8)** keeps workout minutes visible when calories are missing and fixes weekly comparisons in the sharing preview. Personal agents do fewer database reads. You can copy the instructions without sharing health data.

> **Back up before upgrading**: No migration is needed from 1.1.7 (SQLite v14). Earlier schemas migrate offline on first writable open. Stop older services and agents and back up the database (including its WAL), configuration, and secret vault. Clients without v14 support cannot open the upgraded database.

<p align="center">
  <img src="docs/images/demo.gif" alt="Mi Fitness MCP v1.0.26 Annual Report & Local Web Dashboard Demo" width="820">
</p>

---

## 30-Second Zero-Config Demo

First-time package or image installation needs network access; every demo below runs on synthetic data without contacting Xiaomi or touching a real database:

```bash
# 1. Open the 2026 synthetic Annual Health Report (~79 KB standalone zero-network HTML; omit --year for current year)
uvx --from "mi-fitness-mcp==1.1.8" mi-fitness-mcp annual --demo --year 2026 --open

# 2. Launch the single-port local web dashboard (http://127.0.0.1:8321)
uvx --from "mi-fitness-mcp[all]==1.1.8" mi-fitness-mcp dashboard --demo

# 3. One-line Docker demo (set MI_FITNESS_API_KEY first and enter the same key on the Access page)
docker run --rm -p 127.0.0.1:8321:8321 -e MI_FITNESS_API_KEY -e MI_FITNESS_DEMO=1 ghcr.io/huayue1024/mi-fitness-mcp-cn:latest
```

| Workflow | Entrypoint | What You Get |
| --- | --- | --- |
| **Annual Retrospective · Dashboard · Backup** | `annual` · `dashboard` · `export` | Local SQLite archive across 8 data types + intraday activity samples, offline charts & streaming CSV/JSON |
| **Local AI Clients** (Claude / Cursor / Codex) | `serve --agent` or `serve` | 6 strict read-only tools (`mode=ro`) by default, or 26 full tools incl. intraday activity, annual export & sync |
| **Cloud Chat Agents** (Dot / Muse / Grok Bot) | `brief` · Web "给 Agent" | Reviewable short text or `mi-fitness.brief.v1` JSON summaries you paste manually |
| **NAS / Headless Linux** | Docker Compose + TLS proxy | Built-in AES-256-GCM encrypted credential vault and guided HTTPS reverse-proxy setup |

---

## Annual Health Report

<p align="center">
  <img src="docs/images/annual-moonlight.jpg" alt="Annual Health Report — Moonlight Liquid Glass" width="265">
  <img src="docs/images/annual-sleep.jpg" alt="Annual Health Report — 24h Circadian Sleep Dial" width="265">
  <img src="docs/images/annual-persona.jpg" alt="Annual Health Report — Dawn Paper Glass Persona" width="265">
</p>

A zero-network, single-file interactive year-in-review (~79 KB for the 2026 demo) crafted in an **Apple Liquid Glass** aesthetic with instant **Moonlight** (`moonlight`) and **Dawn Paper** (`paper`) theme switching, responsive chapter navigation, reduced-motion support, and an offline `1080 × 1920` Canvas PNG poster generator. Every figure, chart, and persona is derived strictly from real local SQLite records — missing dates stay blank and are never filled with zeros.

### Seven Chapters & Eight Data-Derived Personas

| Chapter | Real-Data Insights & Visuals |
| --- | --- |
| **Opening** | Coverage ring (days with any recorded dimension / elapsed days), active date span, timezone footnote |
| **1 · Activity** | Total steps, distance, peak day, goal streaks, 12-month interactive bar chart (touch & arrow keys), 7-day weekday rhythm, 53×7 heatmap |
| **2 · Sleep** | Cumulative hours, wake-date deduplicated main sleep, 24h circadian dial SVG, `18:00–06:59` bedtime histogram, ≥7h streaks, weekend catch-up, stage coverage |
| **3 · Workouts** | Session count, total hours, favorite sport, preferred time of day, 12-month pulse dots, confirmed-zero vs unconfirmed gaps |
| **4 · Vitals** | Equal-day measured resting HR curve (gaps left uninterpolated), HR intensity zones, stress distribution ribbon, SpO₂ & weight trajectory |
| **5 · Four Seasons & Milestones** | Spring/Summer/Autumn/Winter glass quadrants + 2–6 authentic date milestones |
| **Finale · Annual Persona** | One of **8 transparent, data-derived personas** (`守夜观星人`, `逐晨行者`, `踏风远行者`, `丈量大地的人`, `深海好眠家`, `静水守心人`, `四季律动者`, `初光记录者`) + local PNG poster & PDF print |

### Three Ways to Open

```bash
# CLI: terminal summary or standalone offline HTML
mi-fitness-mcp annual --demo --open                         # Current year-to-date synthetic demo
mi-fitness-mcp annual --year 2026 --open                    # Open your own 2026 annual report
mi-fitness-mcp annual --year 2026 --theme paper -o 2026.html # Export Dawn Paper single-file HTML
mi-fitness-mcp annual --year 2026 --json                    # Structured JSON output
```

- **Web Dashboard**: Open the **Insights** page card, pick a year and theme, and click **沉浸预览** (Preview) or **保存离线版** (Download); backed by read-only `GET /api/annual-report` and `GET /api/annual-report/html`.
- **MCP**: Full mode exposes `get_annual_report` (`detail="summary"` returns metrics, evidence, and chapter leads without flooding context; pass `save_html=true` to write a local file and return its path, replacing existing files of the same name). In read-only `--agent` mode, the `annual_review` prompt automatically uses `get_period_report` and monthly `query_metric_series` without writing files.

<details>
<summary><strong>Expand: Statistical semantics, zero vs. missing distinctions, and demo dataset note</strong></summary>

- **Coverage & steps**: The opening coverage ring counts days with any recorded metric divided by elapsed days — not a health score and not proof every metric is complete. Monthly bars show `0` for confirmed zero-step days and `—` for missing days; selecting a month distinguishes unrecorded vs. future dates.
- **Sleep**: All-day net sleep includes naps and unknown-classification segments; longest night, average main sleep, and ≥7h streaks use wake-date deduplicated main sleep. Bedtime/wake-time clocks and scores reflect the main session contributing the most net sleep; bedtime distribution covers local `18:00–06:59`. Stage coverage is staged duration divided by recorded sleep duration.
- **Workouts, vitals & weight**: Zero workouts require confirmed sync coverage; unconfirmed months return `null`. Workout distance/calorie coverage appears under `evidence.workouts.fields`. All-sample HR and SpO₂ are sample-weighted; resting HR uses measured `sample_type=resting` samples weighted equally by observed day. First/last weight follows actual timestamps across timezones.
- **Demo database difference**: CLI `annual --demo` uses a dedicated full-year synthetic database, while `dashboard --demo` and `serve --demo` default to the 90-day demo database. Review any exported HTML or PNG before sharing personal health figures.

</details>

---

## Single-Port Web Dashboard & REST API (`8321`)

Both the web dashboard (locally vendored `Chart.js`, zero external CDN) and the REST API run in **one FastAPI process on port `8321`**:

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="Dashboard Overview" width="265">
  <img src="docs/images/dashboard-sleep.jpg" alt="Dashboard Sleep Hypnogram" width="265">
  <img src="docs/images/dashboard-insights.jpg" alt="Dashboard Insights & Annual Report" width="265">
</p>

```bash
mi-fitness-mcp dashboard       # Starts http://127.0.0.1:8321 and opens your browser
```

| Surface | URL |
| --- | --- |
| Web Dashboard (incl. Insights → Annual Report) | `http://127.0.0.1:8321/` |
| REST API (direct SQLite reads) | `http://127.0.0.1:8321/api/overview`, `/api/activity-samples`, `/api/annual-report`, `/api/report`, `/api/export`, `/api/sync` |
| Interactive OpenAPI Docs | `http://127.0.0.1:8321/docs` |

<details>
<summary><strong>Expand: Metric semantics, intraday activity, smart gap-fill, SQLite v14 maintenance & upgrade notes</strong></summary>

- **Display vs. comparable changes**: Charts retain today's live readings, while period-over-period `%` deltas compare aligned closed days only (workouts also exclude upload grace days). Gaps stay blank; recorded zeros remain `0`.
- **Intraday steps & calories ([#17](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/17))**: Syncing `daily_activity` deduplicates multi-device (`sid`) records per 30-minute bucket and stores minute-level rows in `activity_samples` (per-field aggregation, no extra cloud requests). Query via `GET /api/activity-samples?granularity=30m|hour|minute`, MCP `query_activity_samples`, or stream via `export --type activity_samples`.
- **Daily history but no minute records?** Upgrading cannot reconstruct samples. Compare `daily_activity` and `activity_samples` in `get_data_coverage` with explicit dates. A daily-only record no longer proves intraday coverage. After backing up, opt in to a targeted refresh with `mi-fitness-mcp sync --type daily_activity --start-date YYYY-MM-DD --end-date YYYY-MM-DD`. Gap-fill only checks whole missing days; cloud retention varies.
- **Workout charts**: A few confirmed rest days cannot prove a zero for an entire week or month. Fully confirmed empty intervals and measured zeros remain visible.
- **Dual sleep scope & weighting**: Main sleep anchors bedtime/wake analysis by wake date; all-day total sleep merges main sleep, naps, and unknown segments with cross-device deduplication. Weekly/monthly sleep trends default to equal-day averages (`aggregation="sum"` for totals). Resting HR uses measured resting samples only (equal-day weighted).
- **Smart gap-fill (`gaps_only: true`)**: Preview missing days in Insights or call `POST /api/sync` with `gaps_only: true` (1–90 days across core 5 types) to backfill only whole missing days without moving incremental cursors.
- **Offline database tools** (supports schema `v7–v14`; copies health rows and cursors without API keys or credentials):
  ```bash
  mi-fitness-mcp database check   --source health.db
  mi-fitness-mcp database backup  --source health.db --output backup.db
  mi-fitness-mcp database restore --source backup.db --output restored.db
  ```
- **SQLite v14 upgrade**: Stop old clients, take a full snapshot (DB, uncheckpointed WAL, config, secret vault) and allow space to rebuild both activity tables and their indexes. A health-only backup is not a rollback image. Check the path with `mi-fitness-mcp doctor --offline`. The first writable open migrates atomically offline. Check the version again before restarting read-only agents. Neither doctor nor read-only queries migrate. Restore the original snapshot before downgrading to a version without v14 support. Legacy keys from ≤v11 still migrate to read-only.
- **Activity evidence**: Legacy zero distances and active calories could be defaults. Migration treats them as unknown (SQL NULL) in daily and minute rows, retaining positive values, step provenance, rows and cursors. No network backfill. New explicit zeros count; absent fields do not. Only measured values contribute; no values means no total or percentage change. No calorie device identity is inferred for old mixed-source rows.
- **Sync and queries**: A failed refresh keeps prior records but suspends proof of empty workout days until a successful retry. Coverage reports `partial` with `failed_days`. Both sleep stage distributions exclude conflicting minutes. Full and agent MCP modes reject undeclared arguments (`invalid_argument`); use `start_date` / `end_date`.

</details>

---

## Connect Your Xiaomi Account

### 1. Install

```bash
# Recommended: uv tool global install
uv tool install --force "mi-fitness-mcp[all]==1.1.8"

# Or pip
pip install -U "mi-fitness-mcp[all]"

# Or from source
git clone https://github.com/HUAYUE1024/mi-fitness-mcp-cn.git
cd mi-fitness-mcp-cn && pip install -e ".[all]"
```

> Omit `[all]` if you only need the MCP server, CLI, and Annual Report (skips FastAPI / Uvicorn). Requires Python ≥ 3.11.

### 2. Sign In

#### Terminal QR Login (Recommended)

No web server, no admin key, and no third-party QR website (prefix with `uv run --locked` inside a source checkout):

```bash
mi-fitness-mcp --version              # Verify installed version
mi-fitness-mcp setup                  # Enter: QR scan, 2: password, 3: existing credentials
mi-fitness-mcp setup --qr --region cn # Direct QR login (cn is the CLI/Web default)
```

1. Run in a private UTF-8 / ANSI interactive terminal (`ssh -t` over SSH). On headless Linux servers, configure `MI_FITNESS_SECRET_KEY_FILE` first (see [Reverse Proxy & Headless Vault](#reverse-proxy-403-troubleshooting--headless-vault)); never overwrite an existing master key.
2. Scan from **Settings → Xiaomi Account** on your phone. Xiaomi's QR PNG is rendered locally in memory via Pillow; piped/redirected I/O and `TERM=dumb` are rejected.
3. Only after verifying the Mi Fitness session and account match does `setup --qr` replace your local default login (no API key issued, no auto-sync, existing database preserved). Restart existing MCP sessions afterward.
4. `--region` matches your account region, not your proxy exit. Use `--allow-unconfirmed-region` only for unknown routing hints (e.g., `dc=ak`); explicit region conflicts are always rejected.

#### Other Sign-In Options

- **One-click local dashboard unlock**: Run `mi-fitness-mcp dashboard` on a single-user loopback machine without static keys — it opens and unlocks the browser with a per-launch secret (or enter the terminal unlock code on Access when using `--no-browser`; valid up to 24h, cleared on restart).
- **Password login**: `mi-fitness-mcp login --region cn` (phone / email / Xiaomi ID; passwords are never persisted or logged; supports official Xiaomi 2FA verification handoff).
- **Existing `user_id` & `passToken`**: Run `mi-fitness-mcp setup` and choose option `3`.

<details>
<summary><strong>Expand: Static-key mode, external key scopes, 2FA, proxy QR, and transport boundaries</strong></summary>

- **Static-key mode**: Non-loopback binds (including Docker) and reverse-proxy deployments require distinct high-entropy `MI_FITNESS_API_KEY` and `MI_FITNESS_ADMIN_KEY` (setting only the admin key never opens admin/QR routes). Disable local session unlock explicitly with `MI_FITNESS_DASHBOARD_NO_SESSION=1`.
- **Read-only external keys by default**: Unauthenticated QR/password logins mint `["read"]` unless `grant_sync=true` is explicitly checked (`["read", "sync"]`); unlocked local sessions use `issue_key=false` to update the default account directly.
- **Status & rate limiting**: `GET /api/status` defaults to `deep=false` (local state only); `?deep=true` requires `sync` scope for DB-issued keys. `rate_limit_rpm` is enforced per key in a rolling 60s window per worker process.
- **SOCKS & proxy-compatible QR**: Built-in [HTTPX SOCKS](https://www.python-httpx.org/advanced/proxies/) fails closed on invalid proxy URLs. For unconfirmed ticket hints, pass `allow_unconfirmed_region=true` (verified post-scan against the Mi Fitness session). Pending tickets are released via `POST /api/auth/qr/cancel`.
- **Transport scope**: Port `8321` serves the Web dashboard and REST API, not Streamable HTTP MCP (MCP runs over local stdio via `mi-fitness-mcp serve`). Library defaults retain `region="ru"` for compatibility while CLI/Web QR default to `"cn"`.

</details>

### 3. Sync & Diagnose

```bash
mi-fitness-mcp doctor                                # Check proxy, credentials & Mi Fitness session
mi-fitness-mcp sync                                  # Incremental sync (--start-date / --end-date / --type)
mi-fitness-mcp status                                # Inspect local record coverage (offline)
mi-fitness-mcp doctor --diagnose sleep --days 14     # Privacy-safe read-only sleep diagnostic (--offline / --json)
```

> **Timezone configuration**: Reports use `MI_FITNESS_TIMEZONE`, then `config.json` → `timezone`, defaulting to `UTC` (Docker Compose defaults to `Asia/Shanghai`). Set `MI_FITNESS_TIMEZONE=Asia/Shanghai` (or your IANA zone) consistently for CLI and MCP hosts and restart. Changing timezone never rewrites historical rows; overlapping naive/aware sleep records deduplicate conservatively with `overlap_uncertain`.

---

## AI Clients & Personal Agents

### What Can You Ask Your AI?

- *"How was my week compared with last week?"* *(Read-only & Full)* → `get_period_report` / `get_health_context`
- *"Have any metrics deviated significantly from my 30-day baseline?"* *(Read-only & Full)* → `get_anomalies` / `get_personal_insights`
- *"Plot my resting heart rate and sleep trend over the past 6 months."* *(Read-only & Full)* → `query_metric_series`
- *"Review my 2026 health year."* *(Read-only & Full)* → built-in `annual_review` prompt (adapts to period/monthly tools in `--agent`)
- *"Generate my 2026 annual health report and save an offline HTML file."* *(Full mode)* → `get_annual_report(year=2026, save_html=true)`
- *"Which days are missing data this month, and what's my all-time step record?"* *(Full mode)* → `find_data_gaps` / `get_personal_records`

### Choose a Profile

| Profile / Client | Capabilities | Best For |
| --- | --- | --- |
| **Read-Only Agent** `serve --agent` *(Recommended)* | **6** read-only tools + **5** prompts; SQLite `mode=ro`, zero cloud credentials (opt-in `--allow-recent-sync` adds bounded 7th tool `sync_recent`) | Everyday queries in Claude Desktop, Cursor, Codex |
| **Full MCP** `serve` | **26** tools (incl. `query_activity_samples`, `get_annual_report` HTML export, raw records, gaps & sync) + **5** prompts | Querying intraday activity details, generating annual HTML via AI, or authorizing full queries/sync (do not mount alongside `--agent`) |
| **Cloud Agents** (Dot / Muse / Grok Bot) | `mi-fitness-mcp brief` or Web **Insights → 给 Agent** | Reviewing and pasting curated summaries into cloud-hosted chats (`127.0.0.1:8321` is not a remote MCP endpoint) |

### Personal agent instructions

- **Local MCP:** restart the server and reconnect the client. The initialization `instructions` match read-only, opt-in recent sync, full or demo mode. Hosts decide whether to use them. They neither change global client settings nor grant permissions.
- **Chat-only clients (Dot, Muse, Grok Bot):** in **Insights → 给 Agent**, choose **系统提示词** and click **复制提示词**. Paste the data-free instructions into your agent's custom instructions or at the start of a chat. Switch back to text or JSON and separately review and share only the metrics you select.

Try “How many nights have sleep records in the last seven days? Are there enough stage records to discuss deep sleep?” The `sleep_audit` prompt requests only sleep, through yesterday. If today's date differs from your phone, check the report's `timezone`. Set the MCP process's `MI_FITNESS_TIMEZONE` to your IANA zone and restart if necessary. Generation time is not the last measurement date.

### MCP Configuration

Merge into your client's `mcpServers` (see [mcp-server-config.example.json](mcp-server-config.example.json) and [mcp-server-config.local.example.json](mcp-server-config.local.example.json); GUI hosts without shell `PATH` can invoke `uvx` with `["mi-fitness-mcp", "serve", "--agent"]`):

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "mi-fitness-mcp",
      "args": ["serve", "--agent"]
    }
  }
}
```

For full mode (26 tools incl. `query_activity_samples` and `get_annual_report`), use `"args": ["serve"]`.

- **Local Codex**: `codex mcp add mi-fitness -- <absolute Python path> -I -m mi_fitness_mcp serve --agent` (remove via `codex mcp remove mi-fitness`).
- **CLI Briefs**:
  ```bash
  mi-fitness-mcp brief --demo --morning                              # Morning brief + 30-day baselines
  mi-fitness-mcp brief --days 7 --metrics steps sleep                # Compact 7-day JSON
  mi-fitness-mcp brief --days 7 --metrics sleep --sleep-scope total  # All-day total sleep
  ```

<details>
<summary><strong>Expand: 6 read-only tools, 5 built-in prompts, anomaly thresholds, and <code>sync_recent</code> limits</strong></summary>

| Read-Only Tool | Purpose |
| --- | --- |
| `get_health_context` | One-call multi-metric bundle with period stats, previous-period deltas, and 30/90-day baselines (`compare="none"`, `sleep_scope="total"`) |
| `get_data_coverage` | Coverage bounds, daily sync proof (`complete`/`partial`/`unknown`/`future`), non-null counts & `runtime.build_commit` |
| `get_period_report` | Custom date span vs. equal preceding period (Agent charts capped at 31 days; supports `compare="none"`) |
| `query_metric_series` | 16 metrics by day/week/month (Agent caps: 31d / 104w / 60m; use `detail="summary"` for long ranges) |
| `get_personal_insights` | Target date vs. prior 30/90-day baseline and descriptive paired-day correlations (not causal) |
| `get_anomalies` | 1–31 day deviations vs. prior 30-day baseline (non-clinical: steps −40%, main sleep ±20% & ≥45m, resting HR +8% or +5 bpm, SpO₂ −2pp, stress +10, weight ±2%) |

- **5 built-in MCP Prompts** (exposed in both full and `--agent` modes): `morning_brief`, `weekly_review`, `sleep_audit`, `training_load_check`, and `annual_review` (in `--agent`, `annual_review` uses `get_period_report` + monthly `query_metric_series`).
- **Read-only guard & JSON compatibility**: `--agent` opens prepared `v14` databases with `mode=ro` and returns `not_configured` if missing or incompatible (never creates or migrates DBs). Set `MI_FITNESS_MCP_TEXT=json` for legacy hosts that parse only text JSON rather than `structuredContent`.
- **Optional `sync_recent`**: `--allow-recent-sync` syncs 1–7 days including today with cross-process cooldowns persisted in SQLite (1h after success, 60s after failure, honoring upstream `Retry-After` up to a 30-day cap with `retry_after_truncated`).

</details>

---

## Data Ownership, Self-Hosting & Security

### Own Your Data Permanently

Xiaomi's cloud protocol is unofficial and can change at any time. Your history stays permanently on your machine:

1. **Offline-first SQLite archive**: All 8 categories (activity, per-minute heart rate, sleep stages, workouts, body measurements, SpO₂, stress, abnormal heart beat) live in `mi_fitness.db`. Annual reports, MCP queries, dashboard charts, and exports keep working completely offline.
2. **Constant-memory streaming export**: Export 500k+ heart-rate rows or minute-level intraday activity samples to UTF-8 BOM CSV (Excel-safe) or JSON anytime:
   ```bash
   mi-fitness-mcp export --type heart_rate --start-date 2026-01-01 -o heart_rate.csv
   mi-fitness-mcp export --type activity_samples --start-date 2026-12-01 -o steps_min.csv
   mi-fitness-mcp export --type sleep --format json -o sleep.json
   ```
3. **API change reporting**: Report regional protocol changes safely via the [Xiaomi Cloud API Change template](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/new?template=api_change.yml).

### Self-Hosted Docker & Headless Linux

Without an OS keyring, set `MI_FITNESS_SECRET_KEY` or `MI_FITNESS_SECRET_KEY_FILE` to enable the built-in **AES-256-GCM + Scrypt encrypted vault** (`secrets.enc`, mode `0600`). Clone this repository (or uncomment `image: ghcr.io/huayue1024/mi-fitness-mcp-cn:latest` in [docker-compose.yml](docker-compose.yml) to pull the prebuilt image):

```bash
cat <<'EOF' > .env
MI_FITNESS_SECRET_KEY=replace-with-strong-random-master-key
MI_FITNESS_API_KEY=replace-with-access-key
EOF

docker compose run --rm mi-fitness mi-fitness-mcp login --region cn
docker compose run --rm mi-fitness mi-fitness-mcp sync
docker compose up -d
```

### Reverse Proxy, 403 Troubleshooting & Headless Vault

If QR login behind an HTTPS domain returns **`403 Origin not allowed`** ([#15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)), origin verification blocked the request before contacting Xiaomi. Use the **Access → HTTPS Reverse-Proxy Guide** in the dashboard or configure:

```bash
export MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,fitness.example.org
export MI_FITNESS_ADMIN_VIA_PROXY=1
export MI_FITNESS_ADMIN_PROXY_IPS=127.0.0.1
export MI_FITNESS_PUBLIC_ORIGIN=https://fitness.example.org:8443
uv run --locked --extra all mi-fitness-mcp dashboard --no-browser
```

<details>
<summary><strong>Expand: Nginx snippet, <code>--env-file</code>, and headless <code>keyrings.alt</code> vault setup</strong></summary>

1. **Private env file**: Save the variables above without `export ` outside the repo (e.g., `~/.config/mi-fitness-mcp/dashboard.env`, mode `0600`) and run `uv run --locked --extra all --env-file ~/.config/mi-fitness-mcp/dashboard.env mi-fitness-mcp dashboard --no-browser`.
2. **Headless Linux (`keyrings.alt`)**: Web, terminal QR, MCP, and non-interactive `brief` skip interactive/plaintext `keyrings.alt` file backends. Generate a one-time master key `(umask 077; set -C; openssl rand -hex 32 > "$HOME/.mi-fitness-master")` and set `MI_FITNESS_SECRET_KEY_FILE` (back it up separately from `/data`; never overwrite an existing key).
3. **Isolated HTTPS Nginx upstream** (bind the app to a port reachable only by the proxy; **never** enable `MI_FITNESS_TRUST_LOOPBACK=1`; see [.env.example](.env.example)):
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8321;
       proxy_set_header Host $http_host;
       proxy_set_header X-Forwarded-Proto https;
   }
   ```
   The proxy must **overwrite** a single `X-Forwarded-Proto: https` value and `MI_FITNESS_ADMIN_PROXY_IPS` must match the actual proxy socket peer IP.

</details>

### Security, Privacy & Technical Docs

- **Zero third-party outbound traffic**: Outbound requests contact only official Xiaomi domains (`*.xiaomi.com`, `*.io.mi.com`); zero telemetry, zero external fonts/CDNs, and local-only Annual Report HTML/PNG rendering. See [docs/PRIVACY.md](docs/PRIVACY.md).
- **Vulnerability reporting**: See [SECURITY.md](SECURITY.md) (GitHub Private Vulnerability Reporting).
- **Local development**:
  ```bash
  uv sync --locked --extra all --extra dev
  uv run --locked --extra all --extra dev python -m pytest -q
  ```
- **Further reading**: [Architecture & Performance](docs/ARCHITECTURE.md) · [Privacy & Outbound Audit](docs/PRIVACY.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

---

<p align="center">
  <sub>Not affiliated with Xiaomi Corporation. Cloud APIs are community reverse-engineered; use only to access and analyze your own personal health data.</sub><br>
  <sub><a href="LICENSE">MIT License</a> · Originally derived from <a href="https://github.com/kubulashvili/mi-fitness-mcp">kubulashvili/mi-fitness-mcp</a>; independently evolved and actively maintained by <a href="https://github.com/HUAYUE1024">@HUAYUE1024</a>.</sub>
</p>
