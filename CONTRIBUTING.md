# Contributing

Thanks for contributing.

## Local setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[all,dev]'
```

## Before opening a change

- keep local config, SQLite data, and captured cloud payloads out of git
- never commit real `userId` or `passToken` values
- keep README and examples aligned with actual supported data types

## Checks

```bash
ruff check src tests
pytest
python -m build
```

For read timing against a prepared local account, run `python tools/benchmark.py --mode live` from an editable install. This opens SQLite read-only, uses the reporting timezone, and does not check the cloud or migrate the database. Incompatible schemas and tool errors stop the benchmark. Use `--mode mock` for reproducible offline comparisons. Keep local benchmark output out of commits.

## Release cadence

Batch routine audit fixes into planned releases instead of publishing each one immediately. Keep fixes in focused commits so they can be reviewed or reverted independently. Ship urgent security or data-integrity fixes as standalone patches; use semantic versioning (fixes: patch, compatible features: minor, incompatible changes: major).

Before publishing:

- [ ] Package version, runtime version, release tag, and `CHANGELOG.md` agree; document known limits and any compatibility changes.
- [ ] Check that the version does not already exist on PyPI or as a release tag, and that the Docker tags (including `latest` for stable releases) are intended.
- [ ] Run the `publish.yml` manual preflight on the intended commit. Verify the Python 3.11–3.13 matrix and the installed-wheel demo Web/REST and stdio MCP smoke; dispatch alone does not publish.
- [ ] After publishing, verify the release, PyPI wheel and sdist, and both Docker platforms. Record any failed or skipped check rather than calling the release verified.

Live Xiaomi verification is separate from those checks: use an explicitly approved test account in an isolated local profile, run at least seven days of each supported data type, and record only the region, date range and per-type status. Never attach credentials, raw health data or original logs to an issue or a commit.
