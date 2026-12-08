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
├── services/
│   ├── sync_service.py  # Bounded-concurrency chunked sync with atomic cursor progression
│   ├── query_service.py # Column-projected readers & metric time series
│   ├── analytics.py     # Period reports, sleep regularity, HR zones, personal records, gap detection
│   └── export.py        # Shared streaming CSV/JSON serializers (CLI + REST)
├── storage/
│   ├── schema.py        # Declarative 8-table specs, covering indexes, compiled row encoders
│   ├── migrations.py    # Atomic schema creation and upgrades through v7
│   ├── queries.py       # Projected reads, streaming snapshots, skip-scan day queries
│   └── __init__.py      # Thread-local WAL SQLite and atomic chunk writes
└── web_assets/
    ├── templates/       # CSP-strict HTML shell
    └── static/
        ├── vendor/      # Locally vendored Chart.js 4.x (MIT, zero CDN)
        ├── js/          # ES Modules: lib/ (api, charts, dom, format, ui) + views/ (7 pages)
        └── css/         # Design tokens, responsive layout, component & chart styles
```

## MCP Tools Reference (20 Tools)

All 20 tools expose English descriptions and JSON schemas for universal MCP directory compatibility; LLMs respond naturally in the user's language.

| Category | Tool Name | Purpose |
|---|---|---|
| Connection & Sync | `get_connection_status` | Check cloud connectivity, region, last sync time, active sync flag |
| | `sync_data` | Incremental or ranged cloud sync into local SQLite (foreground or `background=true`) |
| | `get_sync_status` | Poll background sync job progress |
| | `get_profile` | Account ID and configured timezone |
| Raw Data | `get_daily_summary` | Daily steps, distance, active calories |
| | `query_metric_series` | Time series across 14 metrics (`day`/`week`/`month`) |
| | `query_heart_rate` | Raw heart rate samples (default cap 500; prefer `get_heart_rate_summary`) |
| | `query_body_measurements` | Weight & body composition records (`latest_only` supported) |
| | `query_sleep` | Sleep sessions with compact or raw stages |
| | `query_workouts` | Workouts filtered by type, duration, distance |
| | `query_spo2` | Raw SpO2 samples (default cap 500) |
| | `query_stress` | Raw stress samples (default cap 500) |
| | `query_abnormal_heart_beat` | Abnormal heart beat events |
| | `get_data_coverage` | First/last dates, populated day counts, record totals |
| Analytics | `get_health_overview` | Single-day snapshot + last night's sleep + 7-day baseline |
| | `get_period_report` | Weekly/monthly report with previous-period `%` deltas & coverage flags |
| | `get_sleep_summary` | Average sleep, bedtime/wake time, regularity, stage shares, `<6h` nights |
| | `get_heart_rate_summary` | Daily resting/min/avg/max BPM + intensity zone distribution |
| | `get_personal_records` | All-time highs/lows & step-goal streaks |
| | `find_data_gaps` | Contiguous missing-data date intervals |

## Environment Tuning

See [.env.example](../.env.example) for the full list:

- `MI_FITNESS_SYNC_CONCURRENCY` (default `3`, range `1–8`): Cloud sync semaphore cap.
- `MI_FITNESS_CACHE_ENABLED` (default `1`): Set `0` to disable in-memory TTL caches.
- `MI_FITNESS_HISTORY_CACHE_TTL` / `MI_FITNESS_TODAY_CACHE_TTL` / `MI_FITNESS_HEALTH_CHECK_TTL`: Cache TTL tiers (defaults `3600` / `120` / `60` seconds).
- `MI_FITNESS_DEFAULT_SAMPLE_LIMIT` (default `500`, `0` = unlimited): Default safety cap on high-frequency sample MCP tools.
- `MI_FITNESS_SECRET_KEY` / `MI_FITNESS_SECRET_KEY_FILE`: Master passphrase for the AES-256-GCM encrypted vault on headless Linux/Docker.

`api_keys.key` is a revocable local API credential, stored in SQLite (mode `0600` for new databases on Unix-like systems). It does not contain the Xiaomi `passToken`.

### Custom storage and sync cursors

Implement `upsert_with_cursor(data_type, records, user_id, last_record_ts)` to commit the whole chunk and its cursor in one transaction, as the built-in SQLite store does. Without it, the compatibility path writes records and then updates the cursor in a separate operation. An interruption between them can leave stored rows ahead of the checkpoint and cause the next sync to replay that chunk; atomic rollback of both writes is not available on that path. Implement idempotent upserts even when transactions are supported.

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
2. Update `pyproject.toml`, `src/mi_fitness_mcp/__init__.py`, `CHANGELOG.md`, and `README*.md`.
3. Verify `ruff check`, `pytest -q`, `python -m build`, and `docs/PRIVACY.md` outbound URL checks pass.
4. Push annotated tag `vX.Y.Z` and publish a GitHub Release — `.github/workflows/publish.yml` automatically publishes to PyPI (via OIDC Trusted Publishing) and pushes multi-arch images to GHCR.
