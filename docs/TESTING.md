# Testing Guide

## Purpose

Use this guide to choose and run the checks that cover a Swedeb API change, and to understand what those checks verify before merge or promotion.

## Table of Contents

- [Purpose](#purpose)
- [Audience and Scope](#audience-and-scope)
- [Testing Goals](#testing-goals)
- [Test Levels and Responsibilities](#test-levels-and-responsibilities)
- [Test Environment and Prerequisites](#test-environment-and-prerequisites)
- [Test Data, Fixtures, and Mocking Strategy](#test-data-fixtures-and-mocking-strategy)
- [Common Test Commands](#common-test-commands)
- [Validation Before Merge](#validation-before-merge)
- [Manual Smoke Testing](#manual-smoke-testing)
- [CI Test Execution](#ci-test-execution)
- [Troubleshooting and Common Pitfalls](#troubleshooting-and-common-pitfalls)
- [Related Documents](#related-documents)

## Audience and Scope

This guide is for backend contributors and maintainers. See [DEVELOPMENT.md](./DEVELOPMENT.md) for local setup and [OPERATIONS.md](./OPERATIONS.md) for deployment and runtime procedures. Treat `docs/archive/` as historical reference.

## Testing Goals

- Keep logic and API wiring testable with small fixtures and service doubles.
- Use local corpus fixtures to check real CWB queries and the data returned through the API.
- Pin down behavior that has regressed before, including output formatting and ticket handling.
- Measure performance separately so routine test runs stay focused on correctness.

## Test Levels and Responsibilities

### Unit and component tests

[`tests/api_swedeb/`](../tests/api_swedeb/) mirrors the runtime package. Use it for app and router wiring, service logic, core helpers, schemas, mappers, and offline corpus build helpers. Prefer small fixtures when the behavior doesn't depend on the real corpus. A directory-wide run is not data-free: some component tests use corpus fixtures.

Celery checks also live here. The `celery`-marked tests use mocks, eager in-process execution, and `fakeredis` to check ticket state and task behavior without a live Redis broker or Celery worker. Repository tooling tests live in [`tests/scripts/`](../tests/scripts/).

### Integration tests

[`tests/integration/`](../tests/integration/) checks how routes, services, configuration, and corpus data work together. Data-backed checks cover CWB queries, KWIC, n-grams, metadata, and speech lookup. HTTP checks use FastAPI's `TestClient` to exercise API wiring and response shapes. The multi-worker ticket tests start a two-worker Uvicorn subprocess on loopback with a test app to check cross-worker ticket access and shared pending limits.

There is no separate contract-test suite or automated end-to-end suite against a deployed stack in this repository. For a running build, use the [manual smoke checklist](#manual-smoke-testing).

### Regression tests

[`tests/regression/`](../tests/regression/) covers previously observed bugs and behavior that can drift during refactors, such as document naming and output formatting. Some checks are skipped or depend on specific data. Check the skip reasons before relying on a regression run.

### Legacy compatibility tests

[`tests/legacy/`](../tests/legacy/) retains codec compatibility coverage. The old fallback runtime was removed. Don't add new tests here.

### Benchmarks and profiling

Use [`tests/benchmarks/`](../tests/benchmarks/) for `pytest-benchmark` measurements and [`tests/profiling/`](../tests/profiling/) or the [standalone KWIC profiler](../tests/profile_kwic.py) to investigate slow paths. Performance measurements are opt-in; consider them for changes to large queries or exports.

## Test Environment and Prerequisites

Run commands from the repository root in the [development environment](./DEVELOPMENT.md#prerequisites): Python 3.13 or later, `uv`, and the `dev` extra. Data-backed tests also need Corpus Workbench (`cqp` on `PATH`) and local assets under `tests/test_data/`. Those assets are ignored by Git and aren't supplied by a fresh checkout. Test-data provisioning instructions: TBD.

[tests/conftest.py](../tests/conftest.py) loads [tests/test.env](../tests/test.env), which sets `CORPUS_VERSION=v1.4.1` and `METADATA_VERSION=v1.1.3` unless those variables are already set in the shell. Keep those versions aligned with the local assets.

The session renders `tests/output/config.yml` and `tests/output/registry/riksprot_corpus` from the [config](../tests/templates/config.yml.jinja) and [registry](../tests/templates/registry.jinja) templates. The checked-in [tests/config.yml](../tests/config.yml) is the default for the [ticket load-test script](../scripts/loadtest_ticket_deployments.py), not the pytest session config.

[pyproject.toml](../pyproject.toml) enables strict markers, skip reporting (`-ra`), and duration reporting. The default selector, `-m 'not benchmark'`, deselects tests marked `benchmark`; it does not restrict the run to unit tests. Most tests in `tests/integration/` have no `integration` marker, so selecting that marker does not run the whole directory.

## Test Data, Fixtures, and Mocking Strategy

### Local test data

Use `tests/test_data/` when the behavior depends on real data. The templates expect CWB files, tagged frames, DTM files, and a prebuilt speech corpus under `tests/test_data/<corpus-version>/`, plus a versioned SQLite database under `tests/test_data/metadata/`. Keep these inputs separate from generated output.

### Shared pytest fixtures

The session-scoped `configure_config_store` fixture runs automatically and initializes the shared store from the generated YAML. Use `corpus` for CWB queries with a temporary working directory, `corpus_loader` to build services against real test data, and `fastapi_client` when the test needs the app's wiring and lifespan. Use `speech_index` or `person_codecs` if a test needs to modify those objects: they return a copy or clone for each test.

The session setup deletes and recreates `tests/output/`. Save any reports you want to keep before rerunning pytest, and avoid overlapping runs in the same checkout.

### Mocking and configuration policy

For isolated endpoint tests, replace the service through `app.dependency_overrides[get_*_service]` rather than patching its internals. Use small in-memory inputs for core logic and mock at the service or client boundary. Use the shared fixtures when the test needs real config, corpus data, or app wiring.

To isolate configuration, patch `api_swedeb.core.configuration.inject.get_config_store` and configure the replacement store before creating a `CorpusLoader` or any object that calls `ConfigValue.resolve()`. If a fixture needs the replacement store, declare that fixture dependency so setup runs in order. Don't patch the module-level `configure_context` alias; it was bound at import time.

## Common Test Commands

| Run | Command |
|---|---|
| Default suite, excluding tests marked `benchmark` | `uv run pytest tests/` or `make test` |
| Active unit and component tests | `uv run pytest tests/api_swedeb` |
| All integration tests, including unmarked tests | `uv run pytest tests/integration` |
| Celery-marked tests | `uv run pytest tests/api_swedeb -m celery` |
| Regression or legacy checks | `uv run pytest tests/regression` or `uv run pytest tests/legacy` |
| One service test file | `uv run pytest tests/api_swedeb/api/services/test_search_service.py` |
| KWIC cases in the endpoint integration tests | `uv run pytest tests/integration/test_endpoints.py -k kwic` |
| XML and HTML coverage reports | `make coverage` |
| Benchmarks only | `uv run pytest tests/benchmarks -m benchmark --benchmark-only -v` |
| KWIC HTML profile | `uv run make profile-kwic-pyinstrument` |

`make coverage` suppresses pytest's exit status with `|| true`. Use a direct pytest run to tell whether the suite passed. `uv run make profile-kwic-pyinstrument` puts `pyinstrument` on `PATH`; the profiler reads `config/config.yml` by default, not the pytest config, so it needs the data paths from that file to work. It writes the report under `tests/output/`.

## Validation Before Merge

1. Start with the closest test file or package. For example, test a router or mapper change under `tests/api_swedeb/` first.
2. Run the affected integration tests when behavior crosses router, service, config, or corpus boundaries. For a codec compatibility change, include `tests/legacy/`. For a query or export change that could affect performance, consider a benchmark or profile.
3. Check the pytest summary and note any relevant tests you couldn't run and why. A passing run doesn't cover skipped or deselected tests.
4. Run `make tidy` before committing. See [code quality checks](./DEVELOPMENT.md#code-quality-checks) for the broader checks. Update this guide if the change alters how contributors should test.

## Manual Smoke Testing

Before handing a deployed or locally staged build to testers, run the [manual smoke-test checklist](./checklists/SMOKE_TEST_CHECKLIST.md) against that build. It checks startup, API docs, queries, tickets, downloads, and basic errors. Check Redis and the worker where Celery is enabled; the eager tests don't cover a live worker.

## CI Test Execution

Pull requests run the [AI Instructions Check](../.github/workflows/instructions-check.yml). It checks that generated Claude rules match their sources and that paths referenced in instruction files exist. Run the same checks locally with `make check-claude-rules check-instruction-refs`.

[test.yml](../.github/workflows/test.yml) and [staging.yml](../.github/workflows/staging.yml) build and push images. [release.yml](../.github/workflows/release.yml) runs semantic-release and builds a production image if a release is published. Despite its filename, `test.yml` is an image-build workflow for the `test` branch. None of these workflows runs the pytest suite, so run the relevant tests locally before merge or promotion.

## Troubleshooting and Common Pitfalls

- **Missing corpus or metadata:** Check `tests/output/config.yml` and the registry entry's `HOME` path. Confirm the selected versions exist in `tests/test_data/` and that `cqp` is on `PATH`.
- **Unexpected config values:** Check the shell's version variables and `PYRIKSPROT_` overrides, then check whether the test initialized its replacement `ConfigStore` before resolving values.
- **Fewer tests than expected:** Check the `-k` and `-m` selectors and the skip summary. Use the directory without `-m integration` to run all integration checks.
- **Stale local artifacts:** `make clean-dev` removes generated files, including pytest caches, coverage reports, and `tests/output/`. Save anything you need first, then rerun the narrowest failing target.

## Related Documents

- [DEVELOPMENT.md](./DEVELOPMENT.md)
- [DESIGN.md](./DESIGN.md)
- [SMOKE_TEST_CHECKLIST.md](./checklists/SMOKE_TEST_CHECKLIST.md)
- [OPERATIONS.md](./OPERATIONS.md)
- [AGENTS.md](../AGENTS.md)
- [Test writing rules](../.github/instructions/test-writing.instructions.md)
- [pyproject.toml](../pyproject.toml)
