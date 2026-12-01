# Development Guide

## Purpose

Use this guide to set up the Swedeb API locally, find the code you need to change, and validate your changes before opening a pull request.

## Table of Contents

- [Development Guide](#development-guide)
  - [Purpose](#purpose)
  - [Table of Contents](#table-of-contents)
  - [Audience and Scope](#audience-and-scope)
  - [Prerequisites](#prerequisites)
  - [Local Setup](#local-setup)
  - [Local Configuration](#local-configuration)
  - [Project Structure](#project-structure)
  - [Common Development Commands](#common-development-commands)
  - [Code Quality Checks](#code-quality-checks)
  - [Development Workflow](#development-workflow)
    - [Branch and PR flow](#branch-and-pr-flow)
    - [Commit conventions](#commit-conventions)
    - [Before opening a PR](#before-opening-a-pr)
  - [Database and Migration Workflow](#database-and-migration-workflow)
  - [Background Task Execution (Ticketed Endpoints)](#background-task-execution-ticketed-endpoints)
  - [Debugging and Troubleshooting](#debugging-and-troubleshooting)
    - [Local Debug Modes](#local-debug-modes)
  - [Development Best Practices](#development-best-practices)
  - [Related Documents](#related-documents)

## Audience and Scope

This guide is for repository contributors. Use [OPERATIONS.md](./OPERATIONS.md) for deployment, releases, and runtime operations. Treat `docs/archive/` as historical reference.

## Prerequisites

- Python 3.13 and `uv`. [pyproject.toml](../pyproject.toml) sets Python 3.13 as the minimum.
- Git and GNU Make for the contributor commands below.
- Corpus Workbench (CWB), including `cqp` on `PATH`, plus local corpus and metadata assets for data-backed queries and tests. The `cwb-ccc` Python dependency provides the `ccc` wrapper.
- Redis only for Redis-backed ticket state or Celery workers. Docker or Podman is optional for running Redis or testing containers.

## Local Setup

1. Clone the repository, install the development dependencies, and set up the Git hooks once:

   ```bash
   git clone https://github.com/humlab-swedeb/swedeb-api.git
   cd swedeb-api
   uv sync --extra dev
   make install-hooks
   ```

2. From the repository root, copy the debug config to the ignored `tmp/` directory:

   ```bash
   mkdir -p tmp
   cp config/debug.config.yml tmp/local.config.yml
   ```

   Set the data paths and, if running without Redis, clear the ticket-state URL as described in [Local Configuration](#local-configuration).

3. Start the API with reload enabled:

   ```bash
   SWEDEB_CONFIG_PATH=tmp/local.config.yml make run
   ```

   Open [Swagger UI](http://127.0.0.1:8000/docs) or [ReDoc](http://127.0.0.1:8000/redoc). For data-backed work, also run a query that uses the assets you configured. Loading the API docs alone does not check the corpus.

If you use graphify, `make install-graphify` installs it outside `.venv` and sets up its Git hooks. Those hooks rebuild the code graph after commits, checkouts, merges, and rebases. Use `make update-graphify` to rebuild it manually or `make status` for a read-only check. `make semantic-graphify` makes LLM calls to add document and community information; see the [script header](../scripts/dev/semantic-graphify.sh) for configuration.

## Local Configuration

`SWEDEB_CONFIG_PATH` selects the YAML file. Without it, the API loads [config/config.yml](../config/config.yml), which enables Celery and points at the container hostname `redis`. Start local runs from the repository root so the relative data paths resolve as intended.

- Set `metadata.filename`, `cwb.registry_dir`, `dtm.folder`, and `speech.bootstrap_corpus_folder` to match your local assets. Use the versions and paths in [config/debug.config.yml](../config/debug.config.yml) as a starting point. The [sample-data repository](https://github.com/humlab-swedeb/sample-data) produces the corpus assets; check that the CWB registry entry points at the local CWB files.
- The debug config disables Celery and KWIC multiprocessing, but the API still connects to Redis at startup for ticket state. To run one API process without Redis, keep `development.celery_enabled: false` and set `ticket_state_backend_url` to `""` under `cache` in your local YAML.
- Each local stack needs its own writable `cache.root_dir` and, if sharing a Redis instance, a distinct `cache.ticket_state_prefix`.

[tests/conftest.py](../tests/conftest.py) renders the pytest session config and CWB registry under `tests/output/`. Data-backed tests expect local assets in `tests/test_data/` at the versions in [tests/test.env](../tests/test.env); those assets are not in Git. Provisioning instructions for those test assets are TBD. The checked-in [tests/config.yml](../tests/config.yml) is separate from the generated session config and is the default for the ticket load-test script.

When adding a key, update `config/config.yml`, [tests/templates/config.yml.jinja](../tests/templates/config.yml.jinja), and `tests/config.yml`. Update the debug config if local runs need a different value. Initialize the store with `get_config_store().configure_context(...)` before reading through `ConfigValue("...").resolve()`. Avoid the module-level `configure_context` alias; it is bound at import time and bypasses patches to `api_swedeb.core.configuration.inject.get_config_store`.

## Project Structure

```text
api_swedeb/
  app.py               FastAPI factory and lifespan
  api/v1/endpoints/    API routes
  api/services/        services, including CorpusLoader and ResultStore
  api/container.py     app-scoped service construction
  api/dependencies.py  FastAPI dependency providers
  core/                configuration, CWB, and query logic
  mappers/             domain and DataFrame-to-schema transforms
  schemas/             request and response models
  workflows/           offline corpus builds
tests/
  api_swedeb/          tests mirroring the runtime package
  integration/         tests that exercise components together
  regression/          bug and parity checks
  legacy/              remaining legacy codec coverage
```

For a new service, add it to `AppContainer` and expose it through a `get_*_service` dependency. `api_swedeb/legacy/` contains only `__init__.py`; the old fallback runtime was removed.

## Common Development Commands

| Command | Use it to |
|---|---|
| `make run` or `uv run uvicorn main:app --reload` | Start the API with the active config. |
| `uv run pytest tests/api_swedeb/api/` | Check API-layer changes; narrow the path further when possible. |
| `uv run pytest tests/` or `make test` | Run the regular suite. Pytest excludes benchmarks by default. |
| `make coverage` | Generate XML and HTML coverage reports. This target suppresses pytest's exit status; run pytest separately to check for failures. |
| `uv run make profile-kwic-pyinstrument` | Put `pyinstrument` on `PATH` for the Make target and write a KWIC profile to `tests/output/`. The profiler uses `config/config.yml` by default. |

## Code Quality Checks

- `make tidy` formats `api_swedeb/` and `tests/` with Black and isort at 120 columns.
- `make lint` runs `tidy`, `ruff`, `pylint`, and both instruction checks. Ruff uses `--fix`, so review the changes after running it.
- `make notes` lists `FIXME`, `XXX`, and `TODO` markers.

```bash
make check-claude-rules check-instruction-refs
```

Both instruction checks are read-only. [Pre-commit](../.pre-commit-config.yaml) checks paths on every commit and checks generated rules when the relevant files change. The [AI Instructions Check workflow](../.github/workflows/instructions-check.yml) runs both checks on pull requests. After editing `.github/instructions/`, run `make claude-rules` and include the generated `.claude/rules/` changes.

[pyproject.toml](../pyproject.toml) configures Pyright and mypy. Standard repository-wide type-check command: TBD.

## Development Workflow

### Branch and PR flow

Branch from `dev` and open pull requests back to `dev`. The `staging` and `main` branches are for promotion, in order `dev` → `staging` → `main`; see [OPERATIONS.md](./OPERATIONS.md).

### Commit conventions

Use Conventional Commits, for example `fix(metadata): resolve speaker lookup` or `docs(dev): update local setup`. Use a `BREAKING CHANGE:` footer when needed; [semantic-release](../.releaserc.yml) reads it when determining the next version.

### Before opening a PR

1. Run targeted tests for the changed behavior. Widen the run if changes cross router, service, config, or corpus boundaries.
2. Run `make tidy` before committing. Use `make lint` for the broader quality checks.
3. Keep schemas, services, routes, and their tests in sync. Update this guide for local workflow changes and [OPERATIONS.md](./OPERATIONS.md) for deployment changes.

## Database and Migration Workflow

There is no application migration workflow. The API reads a versioned SQLite metadata database and prebuilt corpus files. Keep `metadata.version` and `provenance.corpus_version` consistent with their respective assets.

- Use `make sqlite-db` or `make sqlite-test-db` to inspect the local or test metadata database. Check that the database exists first; these targets open the file for the Makefile's `METADATA_VERSION`, not the active YAML config.
- Use `make build-test-speech-corpus` or `make build-speech-corpus` only when changing corpus build outputs. Both delete and rebuild their output directory. Review the paths and version variables in the [Makefile](../Makefile) first; the non-test target's defaults point to a machine-specific sample-data checkout.

## Background Task Execution (Ticketed Endpoints)

With `development.celery_enabled: false`, KWIC, n-gram, speeches, and word-trend speeches tickets run through FastAPI `BackgroundTasks`; use the API debugger. Keep `kwic.use_multiprocessing: false` to debug KWIC without shard child processes.

To exercise the worker-backed paths locally, start Redis (for example, `docker run --rm -p 127.0.0.1:6379:6379 redis:7-alpine`). In your local config, enable Celery and set `celery.broker_url`, `celery.result_backend`, and `cache.ticket_state_backend_url` to the local Redis URL. Use the same `SWEDEB_CONFIG_PATH` and artifact directory for the API and workers. Enable `kwic.use_multiprocessing` if testing KWIC sharding.

With the default queue names, run each worker you need in a separate terminal with that config exported:

```bash
uv run celery -A api_swedeb.celery_tasks worker --loglevel=info --pool=solo --concurrency=1 --queues=multiprocessing
uv run celery -A api_swedeb.celery_tasks worker --loglevel=info --pool=solo --concurrency=1 --queues=ngrams
uv run celery -A api_swedeb.celery_tasks worker --loglevel=info --concurrency=4 --queues=celery
```

The queues serve KWIC (`celery.multiprocessing_queue`), n-grams (`celery.ngrams_queue`), and speeches, word-trend speeches, and Celery archive tasks (`celery.default_queue`), respectively. If a ticket stays pending, check that a worker consumes its queue. [`run_shards`](../api_swedeb/core/process_pool.py) uses a fork server, so shard callables must be importable by module path and their arguments and results picklable. Set the limits with `stall_timeout_seconds` and `max_runtime_seconds` under `kwic` or `ngrams`.

When polling manually, follow the `Retry-After` hint on pending responses (`cache.ticket_poll_retry_after_seconds`). For worker-backed execution, attach to the worker you are testing rather than the API process.

## Debugging and Troubleshooting

- **API fails to start with a Redis error:** check the ticket-state URL in the active config. Disabling Celery does not disable a configured ticket-state backend.
- **Config-driven tests differ from local runs:** inspect the generated `tests/output/config.yml` and registry, not just `tests/config.yml`. For `ConfigValue` errors, check that the store is initialized before constructing the object that reads it.
- **Ticket state differs across processes:** start with the [shared ticket-state integration tests](../tests/integration/test_multi_process_ticket_validation.py). For a synthetic one- versus two-worker comparison, run `uv run python scripts/loadtest_ticket_deployments.py`. It uses file-backed test state, not Redis.
- **Stale local artifacts:** `make clean-dev` removes build and test artifacts, including `tests/output/`.

### Local Debug Modes

Choose a configuration in VS Code's **Run and Debug** panel and press F5. All four FastAPI entries in [.vscode/launch.json](../.vscode/launch.json) load `config/debug.config.yml`. Start Redis for that config as checked in, or point the launch entry at your Redis-free local YAML. The **(8053)** entries omit `--reload`; use them for breakpoints and restart after editing Python. The **with HMR** entries use port 8000 and `--reload`.

### Mode 1 — Backend with a separate frontend dev server

1. Start **FastAPI: backend only with HMR** to match the frontend's default API proxy on port 8000. If using **FastAPI: backend only (8053)** for breakpoints, change the existing proxy target in the frontend's `quasar.config.js` to `http://localhost:8053` for your session.
2. With the [frontend repository](https://github.com/humlab-swedeb/swedeb_frontend) checked out next to the API and its dependencies installed, run `pnpm dev` there. Open [localhost:8080](http://localhost:8080). Quasar already proxies `/v1` to the API unless `USE_API_PROXY` disables the proxy.

### Mode 2 — Backend serving a locally built frontend

1. Run `pnpm build` in the sibling `swedeb_frontend` checkout. It writes the bundle to `dist/spa/`.
2. Start **FastAPI: backend + static frontend (8053)** and open [localhost:8053](http://localhost:8053/). The **with HMR** variant serves [localhost:8000](http://localhost:8000/). Both pass the built assets through `STATIC_DIR`; FastAPI mounts the SPA at `/` after registering the API routes. `/public/index.html` redirects to `/`.

## Development Best Practices

- Keep routers thin: call a service, map its result, and return a schema. Keep business logic in services or `core/`, and keep mappers pure. Avoid utility wrappers that only forward a service call.
- Build CQP queries through [the compiler](../api_swedeb/core/cwb/compiler.py), not in routers or services. For performance changes, measure the affected path before and after the edit.

## Related Documents

- [README.md](../README.md) for project overview and quick start
- [DESIGN.md](./DESIGN.md) for architecture and design context
- [TESTING.md](./TESTING.md) for test selection and fixtures
- [OPERATIONS.md](./OPERATIONS.md) for deployment and runtime operations
- [AGENTS.md](../AGENTS.md) for repository-specific coding and testing expectations
