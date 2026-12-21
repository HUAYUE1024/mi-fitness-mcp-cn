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

## Try in 10 Seconds (No Xiaomi Account Required)

Launch the local web dashboard with synthetic demo health data — zero network calls, zero setup:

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

Once connected to a local MCP client (23 tools in full mode; five in the optional agent profile):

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

**[Upgrade to 1.0.1](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.1)**: Stop old processes and back up the database, configuration and credential vault first. Run `uv tool upgrade mi-fitness-mcp` or `python -m pip install -U "mi-fitness-mcp[all]==1.0.1"` in the original environment. Check `mi-fitness-mcp --version` and configure the required keys before restarting the dashboard and MCP client. The first database open upgrades to schema v9 offline.

```bash
uv tool install "mi-fitness-mcp[all]"   # or: pip install "mi-fitness-mcp[all]"
mi-fitness-mcp dashboard                # Open http://127.0.0.1:8321 -> Access -> QR Login
```

**Upgrade:** Set a separate random `MI_FITNESS_ADMIN_KEY` before starting the server and enter it in Access for QR, password login or key management, even on localhost. CLI login does not require it. Non-loopback binds (including Docker) require `MI_FITNESS_API_KEY`. Admin requests require direct loopback or HTTPS at the ASGI app, not HTTP behind a forwarding proxy.

After confirming the QR login, use the issued key in this browser, check the connection, and choose a date range (the previous seven days including today are prefilled). Sync only starts when you confirm. A successful sync opens the first chart with data; empty or incomplete results stay on the sync page. Demo mode never signs in or syncs with Xiaomi.

Alternatively, choose password login on your own local dashboard, or use the CLI. Enter your phone number, email or Xiaomi ID and type the password at the hidden terminal prompt. The app exchanges it for credentials without storing the password. If challenged, complete verification on Xiaomi's page or choose QR login. A new browser key does not replace an existing default CLI/MCP account. Restart the MCP server after changing the default.

```bash
mi-fitness-mcp login --region cn        # Choose the region used by your account
mi-fitness-mcp doctor                   # Verify connectivity
mi-fitness-mcp sync --start-date 2026-01-01 -v
```

---

## Personal agents: dot, Muse, Grok Bot and Gorkbot

**1.0.1 source checkout:** `uv sync --locked --extra all --extra dev`. Stop older processes and back up the DB and vault before the offline schema v9 upgrade. Legacy keys retain their vault addresses but SQLite now stores a prefix and digest, not a bearer. A successful empty day advances sync without adding samples. No historical proof is inferred. Roll back with the matching pre-upgrade backup. QR login uses Settings → Xiaomi Account; if the ticket region conflicts, try password login. SOCKS support is installed; invalid proxy settings fail closed.

For cloud agents, preview **Insights → 给 Agent** and copy only the selected aggregate, or run `mi-fitness-mcp brief --demo --days 7 --metrics steps sleep`. Remove `--demo` to read the default local account. Review the JSON before sharing. It contains dates, values, units and coverage, not account IDs or raw rows. Do not give agents login credentials or expose your local REST port as a remote MCP server.

Ask for specific `metrics` and use `start_date` or `days`, never both. For current-only data pass `compare="none"`; use `include_baseline=true` independently to compare with the 30/90 days before the start. Ongoing and future days are not missing or in the coverage denominator. Week/month labels are not the actual bounds; read each point's `start_date` and `end_date`. Agent daily series and charts are limited to 31 days per window. Prefer `structuredContent`; in agent mode text is a short summary unless `MI_FITNESS_MCP_TEXT=json`. Keep one stdio process alive.

For a client that can spawn local stdio processes, use the [agent example](mcp-server-config.example.json) with your installed Python's absolute path. Start in demo mode. `serve --agent` only exposes coverage, health context, period reports, personal insights and metric series, and checks the same allowlist on direct calls. This is a tool boundary, not an OS sandbox. These workflows are not certified native integrations.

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

Use `["mi-fitness-mcp", "serve", "--demo"]` to try MCP immediately with synthetic data. See [mcp-server-config.example.json](mcp-server-config.example.json) for absolute-path examples.

---

## Unified Single-Port Dashboard & REST API (`8321`)

Both the web dashboard (powered by locally vendored `Chart.js`, zero external CDN) and the REST API run in **one FastAPI process on port `8321`**:

- Dashboard UI: `http://127.0.0.1:8321/`
- REST API: `http://127.0.0.1:8321/api/overview`, `/api/report`, `/api/export`, `/api/sync`, etc.
- Interactive OpenAPI docs: `http://127.0.0.1:8321/docs`

### Dashboard and personal baselines (source checkout)

The activity ring uses the selected end date and an 8,000-step goal. A missing reading is not 0%. Latest seven-day readings need not be from that day. Change charts locally, open metric cards for details, or apply a custom date pair. The floating navigation moves to the bottom on mobile. The dashboard respects reduced motion and supports light and dark modes.

`GET /api/personal-insights?end_date=2026-04-12&window=30` and MCP `get_personal_insights` compare one day to the **previous** 30 or 90 days. Means require seven observed days. Pair sleep or steps with same-day stress, and exercise with next-day sleep, within that historical window. Sleep uses mean main-session minutes per wake date, excluding naps. Only fully synced closed days can prove zero logged workouts. Descriptive Pearson r requires at least 14 pairs and variation in both series. Associations are descriptive, not causal.

Preview missing dates in Insights. `POST /api/sync` with `gaps_only: true` requires explicit dates (1–90 days), an explicit subset of daily activity, heart rate, sleep, SpO2 or stress and no full-sync flag. It checks again under the sync reservation, fetches only whole days missing that type and preserves the incremental cursor. Use normal date-range sync for partial days. Legitimately empty days can remain missing.

```sh
mi-fitness-mcp database check --source health.db
mi-fitness-mcp database backup --source health.db --output backup.db
mi-fitness-mcp database restore --source backup.db --output restored.db
```

Offline v7 only. Checks SQLite integrity and reports possible duplicate groups (same account and exact sleep/workout interval); never deletes rows. Both copy operations create a verified new database with **all accounts’** health data and cursors, without API keys or credentials. Protect this unencrypted file. Non-Windows targets require hard links. Check the restored file, stop services, then manually switch the database path; keep the original for rollback.

### Trends (source checkout)

`GET /api/dashboard?start_date=2026-04-06&end_date=2026-04-12&compact=true` returns the end-date overview, five daily series and their evidence in one authenticated request. The dashboard requests just the observed-day step average, minimum SpO₂, average stress and personal step baseline. Omit `compact` for the full report and personal insights. This is not a transaction across all reads; refresh after an active sync completes.

Long, overlapping heart rate, SpO₂ and stress queries can reuse monthly statistics. Means are weighted by sample count. This process-local cache is invalidated by writes, manual clears or expiry. Disabling caching or missing the time index skips partitioning. No database upgrade is required.

Weekly and monthly views can show totals or observed-day averages for steps, distance, active calories, sleep minutes, workout minutes and workout calories. Each bucket excludes missing days. The chart-level average weights displayed buckets equally. Daily charts leave gaps; ranges longer than 3,660 days collapse each gap into a single marker.

`/api/metric-series` keeps its `data` array and adds MCP-style `evidence.<metric>` with day coverage, unit and last observed date. Resting HR uses only measured resting samples. With none, the series is empty (`source=none`), never substituted from `avg_heart_rate` (all samples). A daily resting trend now defaults to the mean; request `aggregation=min` for the measured minimum. The separate heart-rate summary keeps `resting_bpm` as the daily resting minimum.

- **Weighting:** for 60, 60, 60 on day one and 100 on day two, reports and health context give 70 bpm (`weighting=sample`); weekly/monthly resting trends give 80 (`weighting=day`). `day_mean` and MCP trend summaries use unrounded daily values, not equally weighted weeks.
- **Workout energy:** one hour with no calorie reading is one session, 60 minutes and `null` kcal. Recorded zeros count. Partial sums include only measured sessions and cannot drive percentage comparisons. Read `evidence.workout_kcal.field_coverage` or `evidence.workouts.fields.workout_kcal.field_coverage` in health context: observed/total **records**, distinct from day coverage. Historical nulls are not backfilled.
- **No event vs unknown:** a verified empty day has a zero total but no latest session. `synced_empty_days` and `not_applicable_days` distinguish this from missing days. Full-profile `query_workouts` returns structured results alongside JSON text; `count` is matching rows only, not evidence of inactivity. The five-tool agent profile still excludes raw workouts.

### Trusted Sync

- Daily step averages include explicitly recorded zeros, not missing days. A seven-day range with 0 and 6,000 recorded steps averages 3,000 steps/day (2 observed days, 5 missing). Days with only calories do not count toward step coverage.
- Schema v7 adds nullable step provenance without rewriting historical rows or requiring a network connection. Legacy positive counts remain valid; a legacy zero is unknown until a sync provides explicit step evidence. Unknown steps are `null` in JSON and blank in CSV; real zeros are still `0`.
- Missing/repeated cursors or malformed successful responses mark the affected chunk `incomplete` (`incomplete_page`), with no row or cursor writes for it. Earlier successful chunks remain committed. The sync page shows any unattempted range and can continue from the failed chunk through the original end date. Retrying is idempotent. Explicitly empty results still succeed. Live Xiaomi responses across regions are not verified.
- `get_health_overview`, `get_period_report`, and `query_metric_series` expose structured output alongside the original JSON text. Evidence for step averages/totals and the selected series includes units, range, and coverage. `data_through` is the last observed local date within the range, not a sync checkpoint; valid empty output is not an error.
- Overnight sleep revisions may show up on different dates. Sync reconciles matching IDs or valid bedtimes within an account and retains the better-supported record. To reconcile existing duplicates, re-sync the affected range. This reconciliation requires no bulk rewrite.

---

## Self-Hosted Docker & Headless Linux

On headless Linux servers without an OS keyring, set `MI_FITNESS_SECRET_KEY` or `MI_FITNESS_SECRET_KEY_FILE` (Docker secret) to enable the built-in **AES-256-GCM + Scrypt encrypted vault** (`secrets.enc`, mode `0600`) — credentials are never stored in plaintext.

Demo mode needs no real credentials. A single-user loopback install can omit the vault key if the OS keyring works. Shared, network-facing, and persistent Docker deployments should use a strong, stable key backed up separately from the credential volume. See [SECURITY.md](SECURITY.md) for the storage and recovery behavior.

```bash
docker compose up -d
```

See [docker-compose.yml](docker-compose.yml) and [.env.example](.env.example).

---

## Security, Privacy & Technical Docs

- **Zero third-party outbound requests:** Outbound traffic contacts only official Xiaomi domains (`*.xiaomi.com`, `*.io.mi.com`) to pull your own data; zero telemetry, zero external fonts/CDNs. See [docs/PRIVACY.md](docs/PRIVACY.md).
- **Vulnerability reporting:** See [SECURITY.md](SECURITY.md) (GitHub Private Vulnerability Reporting).
- **Architecture, MCP tools & benchmarks:** See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- **Release history:** See [CHANGELOG.md](CHANGELOG.md).

## Disclaimer & License

Not affiliated with Xiaomi Corporation. Cloud APIs are community reverse-engineered; use only to access and analyze your own personal health data.

[MIT License](LICENSE) · Originally derived from [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp); actively maintained by [@HUAYUE1024](https://github.com/HUAYUE1024).
