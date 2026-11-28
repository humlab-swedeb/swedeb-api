# `tests/` — Agent Guide

> Shared rules are in the root [`AGENTS.md`](../AGENTS.md). Rules for writing tests are in [`test-writing.instructions.md`](../.github/instructions/test-writing.instructions.md); read it before changing a test.

## Run commands

```bash
uv run pytest tests/                       # full suite (benchmarks skipped)
uv run pytest tests/api_swedeb/api -q      # one folder
uv run pytest tests/integration -m integration
```

## Where tests go

| Folder | What it tests |
|---|---|
| `api_swedeb/` | Unit tests for active code, mirroring `api_swedeb/` (`api/`, `core/`, `dtm/`, `mappers/`, `schemas/`, `workflows/`), plus Celery tests |
| `integration/` | Endpoints and CWB, KWIC, n-gram and speech flows against `test_data/` |
| `regression/` | Fixed bugs that must not come back |
| `legacy/` | Remaining codec integration test from the archived runtime; do not add new tests here |
| `benchmarks/`, `profiling/` | Performance measurements; not part of the default run |
| `scripts/` | Tests for repository scripts in `scripts/` |
| `test_data/`, `templates/` | Test corpus and the config template the session config is rendered from |
