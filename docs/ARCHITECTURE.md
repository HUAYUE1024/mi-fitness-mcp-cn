# Architecture, MCP Tools & Performance Guide

This document holds the developer-facing architecture, tool reference, environment tuning knobs, and benchmark instructions (kept separate from the user-focused [README.md](../README.md)).

## System Architecture

```mermaid
flowchart LR
    A[Xiaomi Band / Watch] -->|Bluetooth| B[Mi Fitness App]
    B --> C[Mi Fitness Cloud]
    C -->|RC4 + Signed Nonce| D[SyncService<br/>7d Chunks · Semaphore · Incremental Cursors]
    D -->|Multi-row UPSERT| E[(Local SQLite WAL<br/>Covering Indexes · mmap)]
    E --> F[AnalyticsService + TTLCache]
    F --> G[MCP Server v2<br/>stdio · 2-worker read pool]
    F --> H[Unified FastAPI :8321<br/>Dashboard + REST + Streaming Export]
    F --> I[CLI]
```

## Module Layout

```text
src/mi_fitness_mcp/
├── main.py              # CLI entrypoint (subcommand lazy imports, unified port 8321)
├── constants.py         # Zero-dependency domain constants (DATA_TYPES, SERIES_METRICS)
├── cache.py             # Observable LRU + TTL cache & async Singleflight coalescing
├── security.py          # Host allowlist, CORS, Xiaomi URL guard, OS keyring + AES-256-GCM vault
├── auth/                # Credential storage facade (keyring on desktop, encrypted vault on Linux/Docker)
├── server.py            # MCP server lifecycle, cache, connection, sync, and registry
├── mcp_queries.py       # The query and analytics tools registered on the MCP server
├── api/                 # FastAPI assembly, shared account state, auth/sync/query routers
├── web.py               # Compatibility launcher delegating to unified FastAPI app
├── demo.py              # Deterministic synthetic demo dataset generator (isolated demo.db)
├── adapters/            # Cloud connection/paging plus separate activity, sleep, sample and measurement parsers
├── annual/              # Modular Annual Health Report engine (metrics, persona, narrative, Liquid Glass HTML renderer)
├── services/
│   ├── sync_service.py  # Bounded-concurrency chunked sync with atomic cursor progression
│   ├── query_service.py # Column-projected readers & metric time series
│   ├── analytics.py     # Period reports, sleep regularity, HR zones, personal records, gap detection
│   ├── diagnostics.py   # Read-only, privacy-safe metric & Issue #9 sleep sync diagnostics
│   └── export.py        # Shared streaming CSV/JSON serializers (CLI + REST)
├── storage/
│   ├── schema.py        # Declarative 9-table specs (incl. intraday activity_samples), covering indexes, compiled encoders
│   ├── migrations.py    # Atomic schema creation and upgrades through v13 (activity_samples + sleep start_at index + scoped api_keys)
│   ├── queries.py       # Projected reads, streaming snapshots, skip-scan day queries, 30m/hour intraday bucketing
│   └── __init__.py      # Thread-local WAL SQLite, multi-row upserts, atomic chunk & activity bundle writes
└── web_assets/
    ├── templates/       # CSP-strict HTML shell
    └── static/
        ├── vendor/      # Locally vendored Chart.js 4.x (MIT, zero CDN)
        ├── js/          # ES Modules: lib/ (api, charts, dom, format, ui) + views/ (7 nav pages, 8 modules incl. report.js)
        └── css/         # Design tokens, responsive layout, component & chart styles
```

## MCP Tools & Prompts Reference (26 Full Tools + Optional `sync_recent`, 5 Prompts)

Full mode exposes **26 tools** (**13** return MCP `structuredContent` alongside compatible JSON text with per-metric `evidence`, including `get_annual_report`); `serve --agent --allow-recent-sync` adds `sync_recent` as a 7th bounded Agent tool (**27** registered / **14** structured in total). Both full mode and `--agent` expose **5 built-in MCP Prompts**: `morning_brief`, `weekly_review`, `sleep_audit`, `training_load_check`, and `annual_review` (in `--agent` mode, `annual_review` adapts to `get_period_report` + monthly `query_metric_series` without writing files). Every tool maps invalid arguments, incomplete syncs, and errors to `isError=true` with structured `error_code`/`retryable` while valid empty datasets stay `isError=false`.

| Category | Tool Name | Purpose |
|---|---|---|
| Connection & Sync | `get_connection_status` | Check cloud connectivity, local snapshot readability/`data_through`, region, last sync time (UTC), active sync flag |
| | `sync_data` | Incremental, ranged, `gaps_only`, or `preview_only` cloud sync into local SQLite (foreground or `background=true`) |
| | `sync_recent` | Opt-in bounded 1–7 day sync for `--agent --allow-recent-sync` (1/hour per account on success, 60s failure cooldown) |
| | `get_sync_status` | Poll background sync job progress, chunk status, and privacy-safe diagnostics |
| | `cancel_sync` | Request cancellation of an active background sync job |
| | `get_profile` | Account ID and configured timezone (local-readable without live cloud session) |
| Raw Data | `get_daily_summary` | Daily steps, distance, active calories (supports `detail` / `fields`) |
| | `query_activity_samples` | Intraday steps, distance & active calories at `30m`, `hour`, or keyset-paginated `minute` resolution |
| | `query_metric_series` | Time series across 16 metrics (`day`/`week`/`month`, `detail`=`summary`/`compact`/`full`) |
| | `query_heart_rate` | Keyset cursor-paginated raw heart rate samples (`cursor`, `truncated`/`has_more`/`total_available`) |
| | `query_body_measurements` | Weight & body composition records (`latest_only` & `fields` supported) |
| | `query_sleep` | Sleep sessions with compact or raw stages (`detail` / `fields`) |
| | `query_workouts` | Workouts filtered by type, duration, distance (`detail` / `fields`) |
| | `query_spo2` | Keyset cursor-paginated raw SpO2 samples |
| | `query_stress` | Keyset cursor-paginated raw stress samples |
| | `query_abnormal_heart_beat` | Keyset cursor-paginated abnormal heart beat events |
| | `get_data_coverage` | First/last dates, populated day counts, record totals, and running build commit |
| Analytics | `get_health_context` | One-call multi-metric health bundle (period stats, previous-period deltas, personal baseline, coverage & gaps) |
| | `get_health_overview` | Single-day snapshot + last night's sleep + 7-day baseline |
| | `get_period_report` | Weekly/monthly report with previous-period `%` deltas & per-metric structured `evidence` |
| | `get_personal_insights` | Prior 30/90-day baseline, current deviations and descriptive paired-day correlations |
| | `get_anomalies` | Recent 1–31 day deviation detection against disjoint 30-day personal baseline |
| | `get_sleep_summary` | Average sleep, bedtime/wake time, regularity, stage shares, `<6h` nights + `evidence` |
| | `get_heart_rate_summary` | Daily resting/min/avg/max BPM + intensity zone distribution + `evidence` |
| | `get_personal_records` | All-time highs/lows & step-goal streaks + `evidence` |
| | `find_data_gaps` | Contiguous missing-data date intervals + `evidence` |
| | `get_annual_report` | Full-year health retrospective, real-data persona derivation & optional zero-network Liquid Glass HTML export |

## Environment Tuning

See [.env.example](../.env.example) for the full list:

- `MI_FITNESS_SYNC_CONCURRENCY` (default `3`, range `1–8`): Cloud sync semaphore cap.
- `MI_FITNESS_CACHE_ENABLED` (default `1`): Set `0` to disable in-memory TTL caches.
- `MI_FITNESS_HISTORY_CACHE_TTL` / `MI_FITNESS_TODAY_CACHE_TTL` / `MI_FITNESS_HEALTH_CHECK_TTL`: Cache TTL tiers (defaults `3600` / `120` / `60` seconds).
- `MI_FITNESS_DEFAULT_SAMPLE_LIMIT` (default `500`, `0` = unlimited): Default safety cap on high-frequency sample MCP tools.
- `MI_FITNESS_QUERY_TIMEOUT_SECONDS` (default `30`, `0` = disabled): Per-call MCP query timeout guard.
- `MI_FITNESS_SECRET_KEY` / `MI_FITNESS_SECRET_KEY_FILE`: Master passphrase for the AES-256-GCM encrypted vault on headless Linux/Docker.

`api_keys.key` stores only a **16-character display prefix plus SHA-256 digest** of each revocable local API credential in SQLite (mode `0600` for new databases on Unix-like systems); raw bearer keys and Xiaomi `passToken` secrets are never stored in plaintext in SQLite.

### Custom storage and sync cursors

Implement `upsert_with_cursor(data_type, records, user_id, last_record_ts, *, completed=..., clear_failures=...)` to commit the whole chunk and its cursor in one transaction, as the built-in SQLite store does. Without it, the compatibility path writes records and then updates the cursor in a separate operation. An interruption between them can leave stored rows ahead of the checkpoint and cause the next sync to replay that chunk; atomic rollback of both writes is not available on that path. Implement idempotent upserts even when transactions are supported.

For an outbound dependency audit, use the commands in [PRIVACY.md](PRIVACY.md). They check network URLs and telemetry imports without counting the loopback dashboard URL or the local analytics service.

## Running Tests & Benchmarks

```bash
pip install -e ".[all,dev]"
ruff check src tests tools/benchmark.py tools/benchmark_extended.py
pytest -q
python -m build

# Reproducible offline benchmarks (365d / 525,965 HR rows)
python tools/benchmark.py --mode mock
python tools/benchmark.py --mode mock --extended
```

## Release Process (SemVer)

1. Follow strict semantic versioning (`MAJOR.MINOR.PATCH` — no skipped version numbers).
2. Update `src/mi_fitness_mcp/__init__.py` (single source of truth via Hatchling dynamic version), `CHANGELOG.md`, and `README*.md`.
3. Verify `ruff check`, `pytest -q`, `python -m build`, `twine check --strict dist/*`, and `docs/PRIVACY.md` outbound URL checks pass.
4. Push annotated tag `vX.Y.Z` and publish a GitHub Release — `.github/workflows/publish.yml` automatically publishes to PyPI (via OIDC Trusted Publishing) and pushes multi-arch images to GHCR.
