---
description: "Use when writing or changing Python tests under tests/: fixtures, ConfigStore isolation, mocking services and test placement."
name: "Test Writing"
applyTo: "tests/**/*.py"
---
# Test Writing

Rules for `docs/TESTING.md` itself are in `testing.instructions.md`. Where tests go is listed in `tests/AGENTS.md`.

## Configuration in tests

- `tests/conftest.py::configure_config_store` (session-scoped, `autouse=True`) configures the global store once per session from a config file rendered from `tests/templates/config.yml.jinja`, with `tests/test.env`.
- `ConfigValue("...").resolve()` calls `get_config_store()`, so patching `api_swedeb.core.configuration.inject.get_config_store` is enough to give a test its own store. Do not patch the module-level `configure_context` alias; it is bound at import time.
- A fixture that resolves configuration (for example by creating `CorpusLoader()`) must run after the store is configured. Take the store fixture as a parameter, or use matching scopes.

```python
from unittest.mock import patch

from api_swedeb.core.configuration.inject import ConfigStore


@pytest.fixture()
def config_store() -> Generator[ConfigStore, None, None]:
    store = ConfigStore()
    store.configure_context(source={"key": "value"}, env_prefix=None)
    with patch("api_swedeb.core.configuration.inject.get_config_store", return_value=store):
        yield store
```

## Fixtures

- `corpus_loader` (module scope) gives a `CorpusLoader` over `tests/test_data/`. Create services directly from it in tests.
- `speech_index` and `person_codecs` (function scope) return copies, so a test may change them.
- `fastapi_app` and `fastapi_client` (session scope) give the full app and a `TestClient`.

## Mocking

- Endpoint tests replace services with `app.dependency_overrides[get_*_service] = ...` rather than patching inside the service.
- Mock at the service or client boundary, not inside `api_swedeb/core/` logic.

## Markers

- Markers are declared in `pyproject.toml` and checked with `--strict-markers`. Use `integration`, `celery`, `benchmark`, `debug` or `manual` as declared; add a new marker there before using it.
- Benchmarks are skipped by default (`-m 'not benchmark'`).
