---
description: "Use for Python, FastAPI, service, mapper, config, CWB and data-loading work in api_swedeb."
name: "Python Backend"
applyTo: "api_swedeb/**/*.py,main.py"
---
# Python Backend

Shared architecture and configuration rules are in the root `AGENTS.md`. This file adds where code goes and how the data paths work. Test rules are in `test-writing.instructions.md`.

## Where changes belong

| Change | Location |
|---|---|
| Route | A router in `api_swedeb/api/v1/endpoints/`. Tool routes go in the matching `kwic_router.py`, `word_trends_router.py`, `ngrams_router.py` or `speeches_router.py`, which `tool_router.py` includes. |
| Shared query parameters | `api_swedeb/api/params.py` |
| Service | `api_swedeb/api/services/` |
| Service wiring | `AppContainer` in `api_swedeb/api/container.py` and a `get_*_service` function in `api_swedeb/api/dependencies.py` |
| Mapper | `api_swedeb/mappers/` |
| API schema | `api_swedeb/schemas/` |
| CWB query building | `api_swedeb/core/cwb/compiler.py` |
| Speech index and DTM loading | `api_swedeb/core/load.py` |
| Speech retrieval | `api_swedeb/core/speech_store.py`, `api_swedeb/core/speech_repository.py` |
| Ticketed (Celery) work | `api_swedeb/celery_tasks.py` and the `*_ticket_service.py` services |
| Offline corpus build | `api_swedeb/workflows/prebuilt_speech_index/` |

## Service and API patterns

- Keep response models explicit and typed.
- Keep `/docs` and `/redoc` accurate: update schemas in `api_swedeb/schemas/` in the same change as the endpoint.
- A new endpoint follows this order: schema → service method → container entry and dependency (if new) → router → tests.

## Data loading

- `load.py::load_speech_index` reads the feather cache and falls back to CSV.gz when `is_invalidated(source, target)` says the cache is out of date. Keep that check when changing load paths.
- Document-term matrices use `api_swedeb.core.dtm.VectorizedCorpus` with its token2id vocabulary.
- Prefer feather or Arrow files for large DataFrames.

## CWB and performance

- Respect the KWIC multiprocessing model: each worker opens its own `ccc.Corpus`.
- Keep temporary `ccc` folders (`/tmp/ccc-*`) separate per process and per test.
- Watch memory around KWIC and the speech index. Do not keep large intermediate DataFrames longer than needed. `load.py::_memory_usage()` and `api_swedeb/api/services/diagnostics.py` measure memory.
- Performance work: profile first (`make profile-kwic-pyinstrument`, output in `tests/output/`), then change the query or load path, then re-test.
