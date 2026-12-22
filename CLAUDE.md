# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
pip install -e '.[all,dev]'          # all extras (FastAPI + Uvicorn) + dev tools
ruff check src tests hatch_build.py tools
pytest -q                            # whole suite, fully offline
pytest tests/test_storage.py::test_legacy_database_is_migrated_without_data_loss   # one test
python -m build                      # sdist + wheel
twine check --strict dist/*          # verify metadata & README rendering

mi-fitness-mcp dashboard --demo      # unified API + web UI on :8321 with synthetic data
mi-fitness-mcp overview --demo       # any read-only CLI command takes --demo / --json
python -m mi_fitness_mcp --version   # module entry point
```

`asyncio_mode = "auto"` in `pyproject.toml`, so `async def test_*` needs no marker. Tests never touch the network or the real keyring; use `--demo` / `generate_demo_data` for fixtures instead of mocking the cloud.

## Architecture

One local SQLite database sits between a Xiaomi cloud adapter (write side) and four front-ends (read side): MCP server, REST API, CLI, web dashboard. Front-ends never talk to Xiaomi except to sync.

- **`constants.py`** holds zero-dependency domain constants (`DATA_TYPES`, `SERIES_METRICS`, `GRANULARITIES`, `AGGREGATIONS`, `HEART_RATE_ZONES`, `OPTIONAL_BODY_FIELDS`) so CLI/MCP startup avoids eager Pydantic/httpx imports.
- **`cache.py`** provides observable LRU + TTL caching (`TTLCache`, optional byte-budget & max-entry-size caps) and event-loop-safe async Singleflight coalescing (including opt-in `coalesce_refresh` for concurrent `force_refresh` reads on an immutable DB snapshot), with immutable-history vs near-real-time TTL tiers, `MI_FITNESS_CACHE_ENABLED` switch, and `force_refresh` bypass.
- **`storage/schema.py`** is the single source of truth for the eight data tables (`TABLES`) and their composite indexes. It generates DDL, the upsert column list, the date-range filter and coverage queries. Adding a data type means adding one `_table(...)` entry here plus a model, an adapter `iter_*` method, and an entry in `constants.DATA_TYPES` and `sync_service.ADAPTER_ITERATORS`.
- **`storage/__init__.py` & `storage/queries.py`** (`Database` / `StorageQueries`) handle thread-local persistent WAL connections, `PRAGMA user_version` startup fast-path, column projection, zero-OFFSET keyset cursor pagination, single-scan aggregates, skip-scan date gaps, and `cache_token()` (`write_seq` + `PRAGMA data_version`). `upsert()` / `upsert_with_cursor()` are the write paths (one transaction, accurate `added/updated/skipped`). Primary key is `(user_id, id)`; `storage/migrations.py` upgrades databases up to schema v11 automatically (adding persistent `sync_failures` atomically). Time columns hold local-offset ISO strings, so date ranges use index-friendly `>= start` and `< day after end` — never wrap time columns in `substr()`/`date()` inside `WHERE`.
- **`services/sync_service.py`** chunks a date range (default 7 days), upserts each chunk + cursor atomically (offloaded to a worker thread when large), supports `gaps_only` and `preview_only`, and runs data types concurrently under a bounded `Semaphore` (default `3`, `MI_FITNESS_SYNC_CONCURRENCY`). Overlapping syncs are rejected via in-process and cross-process file locks (`Database.sync_lock`).
- **`services/query_service.py` -> `analytics.py`**: `QueryService` handles strict parameter validation, cursor-paginated sample queries, and time series (`SERIES_METRICS`); `AnalyticsService` subclasses it with reports, personal insights, multi-metric `get_health_context`, personal records, sleep summary, and gap detection. `services/__init__.py` uses PEP 562 lazy attribute loading to keep cold-start fast.
- **`adapters/mi_fitness_cloud.py`** is the reverse-engineered Xiaomi protocol (passToken login, RC4 + SHA signatures, paginated `get_fitness_data_by_time`). Record IDs are deterministic (`mi_fitness_hr_<ts>`), making re-syncing idempotent.
- **`server.py` & `mcp_queries.py`** implement the MCP SDK v2 (`mcp>=2.0.0,<3`) stdio server (24 full tools / 6–7 `--agent` read-only tools + 4 built-in MCP Prompts + `ToolAnnotations` on every tool) with lazy cloud-adapter & credential loading, unified `isError` + structured error codes (`error_code`, `retryable`), strict argument validation, cursor pagination + truncation signals, `detail`/`fields` token modes, `get_health_context`, `cancel_sync`, and structured `outputSchema` analytics tools. Tool schemas are registered in `TOOLS` and must stay 100% English.
- **`api/` & `web.py`**: Unified single-stack FastAPI app (`api/__init__.py`, `_context.py`, `_auth.py`, `_sync.py`, `_queries.py`) on port `8321` serving the REST API, streaming CSV/JSON exports, and the static web dashboard (`GZipMiddleware`, strict CSP `script-src 'self'`, layered `Cache-Control`). `web.py` delegates to `api.app`. Auth: `_gate` (`X-API-Key`), `_require_admin` (`X-Admin-Key`), per-key `UserContext` with keyring/encrypted-vault secrets (`security.py`).
- **`web_assets/`**: Framework-free ES modules (`js/app.js` lazy-loads `views/*.js`, `js/lib/api.js` provides auth-scoped GET caching + in-flight dedup, `js/lib/charts.js` wraps locally vendored Chart.js 4.x with zero CDN requests). Never add inline `<script>`, inline event handlers, emoji, or Unicode arrows anywhere in `web_assets/`.
- **`demo.py`** writes deterministic synthetic data through the real `Database.upsert` into an isolated `demo.db`. `MI_FITNESS_DEMO=1` makes the API/CLI/MCP use it.

## Conventions worth knowing

- Security defaults are deliberate (loopback bind, Host allowlist, restrictive CORS, constant-time key compare, keyring / AES-256-GCM vault for secrets). See `docs/PRIVACY.md` before changing anything that adds an outbound request or stores a secret.
- Missing data is not zero. Analytics return `None`/empty for absent data, distinguish explicit zero steps from unknown, and attach structured `evidence` so callers can tell "not worn / not synced" from "value 0".
- Package version is single-sourced in `src/mi_fitness_mcp/__init__.py` via Hatchling `dynamic = ["version"]`.
- User-facing strings (CLI, errors, README) are Chinese; MCP tool descriptions/schemas, code, and identifiers are English.
