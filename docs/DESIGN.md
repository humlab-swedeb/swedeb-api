# Design Guide

## Purpose

This guide describes the current design of the Swedeb API backend. It focuses on system structure, component boundaries, key runtime flows, data/persistence design, cross-cutting concerns, and the design decisions that shape how the codebase works today.

It is not the main guide for local setup, contributor workflow, testing policy, or deployment operations. Those topics belong in [DEVELOPMENT.md](./DEVELOPMENT.md), [TESTING.md](./TESTING.md), and [OPERATIONS.md](./OPERATIONS.md).

## Table of Contents

- [Design Guide](#design-guide)
  - [Purpose](#purpose)
  - [Table of Contents](#table-of-contents)
  - [Audience and Scope](#audience-and-scope)
  - [System Context and Boundaries](#system-context-and-boundaries)
  - [High-Level Architecture](#high-level-architecture)
  - [Components and Responsibilities](#components-and-responsibilities)
    - [App and API layer](#app-and-api-layer)
    - [Dependency and service layer](#dependency-and-service-layer)
    - [Core runtime modules](#core-runtime-modules)
    - [Offline workflow layer](#offline-workflow-layer)
    - [Legacy boundary](#legacy-boundary)
  - [Key Flows and Interactions](#key-flows-and-interactions)
    - [1. Application startup](#1-application-startup)
    - [2. Metadata and speech-listing flow](#2-metadata-and-speech-listing-flow)
    - [3. Synchronous KWIC flow](#3-synchronous-kwic-flow)
    - [4. Ticketed KWIC flow](#4-ticketed-kwic-flow)
    - [5. Ticketed speeches flow](#5-ticketed-speeches-flow)
    - [6. Ticketed word-trend speeches flow](#6-ticketed-word-trend-speeches-flow)
    - [7. Speech download flow](#7-speech-download-flow)
    - [8. Bulk archive retrieval flow](#8-bulk-archive-retrieval-flow)
    - [9. Ticketed n-grams flow](#9-ticketed-n-grams-flow)
      - [N-gram computation algorithm](#n-gram-computation-algorithm)
  - [Data and Persistence Design](#data-and-persistence-design)
    - [Configuration](#configuration)
    - [Read-only runtime data](#read-only-runtime-data)
    - [Writable runtime state](#writable-runtime-state)
  - [Cross-Cutting Concerns](#cross-cutting-concerns)
    - [Validation and API contracts](#validation-and-api-contracts)
    - [Error handling](#error-handling)
    - [Logging](#logging)
    - [Performance](#performance)
    - [Security and access model](#security-and-access-model)
  - [Constraints and Assumptions](#constraints-and-assumptions)
  - [Spring 2026 Refactoring Design Decisions and Tradeoffs](#spring-2026-refactoring-design-decisions-and-tradeoffs)
  - [Known Limitations or Technical Debt](#known-limitations-or-technical-debt)
  - [Related Documents](#related-documents)

## Audience and Scope

This document is for developers and maintainers who need to understand how the backend is structured before changing it.

It covers:

- the current FastAPI application shape
- boundaries between routers, services, mappers, schemas, and core modules
- how corpus, metadata, and speech data flow through the runtime
- the offline/runtime split between corpus-building workflows and the live API
- design-level constraints and tradeoffs that matter when evolving the system

It does not cover:

- step-by-step local development setup
- deployment, rollback, observability, or incident procedures
- endpoint-by-endpoint request and response reference
- detailed unit-test catalogs or CI workflow commentary
- archived designs unless they still explain an active constraint

Treat `docs/archive/` and `docs/proposals/` as supporting context, not as the source of truth for the active runtime design.

## System Context and Boundaries

Swedeb API is a FastAPI backend that exposes Swedish parliamentary debate data through a small set of metadata and analysis endpoints.

At runtime, the backend depends on four main data sources:

- a CWB corpus for KWIC and n-gram queries
- a vectorized DTM corpus for word-trend and speech-index operations
- a SQLite metadata database for speaker, party, office, and related codec data
- a prebuilt `bootstrap_corpus` stored as Feather files for fast speech retrieval and metadata-enriched speech listings

In production mode (`development.celery_enabled: true`), the backend also depends on:

- Redis as the Celery broker and task-state backend for ticketed KWIC query execution

The public API surface is currently organized into four routers:

- tools router (active), mounted at `/v1/tools`, for analysis, retrieval, and download endpoints
- tools router (deprecated), also mounted at `/v1/tools`, for synchronous endpoints superseded by their ticketed equivalents
- metadata router, mounted at `/v1/metadata`, for metadata lists and speaker queries
- downloads router, mounted at `/v1/downloads`, for tool-agnostic archive retrieval by ticket ID

The backend can also mount static frontend assets at `/public` when `create_app()` is given a `static_dir`, but the primary responsibility of this repository remains the backend API and corpus-access layer.

## High-Level Architecture

The runtime follows a direct service-injection design.

```text
FastAPI app
  -> routers
  -> dependency factories
  -> focused services
  -> core corpus / config / storage modules
  -> pandas / pyarrow / cwb-ccc / SQLite-backed data sources
```

`api_swedeb.app.create_app()` is the composition root. It:

- initializes configuration from `SWEDEB_CONFIG_PATH` or `config/config.yml`
- builds the app-scoped `AppContainer` through the FastAPI lifespan hook
- creates and manages the `ResultStore` through the FastAPI lifespan hook
- configures CORS from `fastapi.origins`
- mounts `/public` when static assets are supplied
- registers the tools and metadata routers

The runtime does not use a large domain facade. Instead, routers depend directly on focused services through factories in `api_swedeb/api/dependencies.py`. Those factories read from an app-scoped `AppContainer` stored on `app.state`, so expensive loaders and metadata structures are reused across requests without relying on module-global singletons.

The main architectural layers are:

- routers: HTTP contract and request/response orchestration
- services: use-case logic
- mappers: DataFrame/domain result to API schema projection
- schemas: Pydantic request and response models
- core modules: configuration, CWB query compilation/execution, speech storage/retrieval, and data-loading utilities
- workflows: offline corpus-building processes that produce runtime artifacts

## Components and Responsibilities

### App and API layer

The entry point is [main.py](../main.py), which builds the app through [api_swedeb/app.py](../api_swedeb/app.py). Routers live in:

- [api_swedeb/api/v1/endpoints/tool_router.py](../api_swedeb/api/v1/endpoints/tool_router.py) — active analysis and download endpoints
- [api_swedeb/api/v1/endpoints/deprecated_endpoints.py](../api_swedeb/api/v1/endpoints/deprecated_endpoints.py) — backward-compat synchronous endpoints superseded by ticketed equivalents; isolated for easy future removal
- [api_swedeb/api/v1/endpoints/metadata_router.py](../api_swedeb/api/v1/endpoints/metadata_router.py)
- [api_swedeb/api/v1/endpoints/downloads_router.py](../api_swedeb/api/v1/endpoints/downloads_router.py) — tool-agnostic `GET /v1/downloads/{archive_ticket_id}` (status) and `GET /v1/downloads/{archive_ticket_id}/download` (file stream) endpoints used by the frontend retrieval page

`api_swedeb/api/params.py` defines shared query-parameter objects so filtering semantics are centralized rather than reimplemented per endpoint.

### Dependency and service layer

`api_swedeb/api/dependencies.py` wires the main services and a few lower-level objects:

- `CorpusLoader`
- `MetadataService`
- `SearchService`
- `WordTrendsService`
- `NGramsService`
- `NGramsTicketService`
- `NGramsArchiveService`
- `KWICService`
- `KWICTicketService`
- `SpeechesTicketService`
- `WordTrendSpeechesTicketService`
- `DownloadService`
- `KWICArchiveService`
- `ResultStore`
- `TicketStateStore`
- CWB corpus creation helpers

The key services are:

- `CorpusLoader`: lazy access to DTM corpus, prebuilt speech index, metadata codecs, and speech repository
- `MetadataService`: read-only metadata tables
- `SearchService`: speech listing, speaker lookup, single-speech retrieval, and batch speech access
- `WordTrendsService`: vocabulary filtering, time-series aggregation over the vectorized corpus, and pre-search hit estimation via `estimate_hits()` (called by `GET /v1/tools/kwic/estimate` and `GET /v1/tools/ngrams/estimate`)
- `NGramsService`: CWB-backed n-gram extraction
- `NGramsTicketService`: paged n-gram ticket lifecycle; dispatches to the Celery `ngrams` queue (production, multiprocess) or FastAPI `BackgroundTasks` (development, single-process) based on `development.celery_enabled`; in production mode runs `ngrams.num_shards` year-range shards with `ngrams.num_processes` children through `run_shards` and maintains a running aggregate per ticket (`current_aggregate.feather`), advancing through `PARTIAL` with `shards_complete`, `shards_total`, and `aggregate_version` before transitioning to `READY` (`merged.feather`); development mode skips `PARTIAL` and writes the full result directly
- `NGramsArchiveService`: bulk archive ticket lifecycle for n-gram results — validates the source n-gram ticket, creates an archive ticket, serializes the stored n-gram Feather artifact to CSV, JSONL, or Excel in a `BackgroundTasks` job, and writes the artifact atomically to `ResultStore`
- `KWICService`: synchronous KWIC query execution and metadata join
- `KWICTicketService`: paged KWIC ticket lifecycle; dispatches to Celery (production, multiprocessing) or FastAPI `BackgroundTasks` (development, singleprocessing) based on `development.celery_enabled`; in production mode the multiprocess executor runs year-range shards through `run_shards` to store results shard-by-shard and advance the ticket through `PARTIAL` status before transitioning to `READY`; status responses include `shards_complete` and `shards_total` during `PARTIAL`; the download endpoint block-polls until `READY` (timeout controlled by `kwic.download_wait_timeout_s`)
- `SpeechesTicketService`: paged speeches ticket lifecycle; dispatches to the default Celery queue (production) or FastAPI `BackgroundTasks` (development) and stores the resulting speech listing artifact in `ResultStore`
- `WordTrendSpeechesTicketService`: paged word-trend speeches ticket lifecycle; same dispatch model as `KWICTicketService`, storing results as Feather artifacts in `ResultStore`
- `DownloadService`: streamed archive generation for speech downloads
- `ArchiveTicketService`: bulk archive ticket lifecycle for speeches and word-trend speeches — creates archive tickets, dispatches execution to background tasks or Celery, and returns `ArchivePrepareResponse` (including `expires_at`); the calling router injects `retrieval_url` from `Request.base_url`
- `KWICArchiveService`: bulk archive ticket lifecycle for KWIC results — validates the source KWIC ticket, creates an archive ticket, serializes the stored KWIC Feather artifact to CSV, JSONL, or Excel (via `openpyxl`) in a `BackgroundTasks` job, and writes the artifact atomically to `ResultStore`; does not invoke `SearchService` (no speech text re-fetching)
- `ResultStore`: disk-backed storage for ticket result artifacts plus ticket lifecycle bookkeeping such as paging, expiry, and capacity enforcement
- `TicketStateStore`: shared ticket metadata and counters backed by `cache.ticket_state_backend_url` when configured, allowing ticket status, pending limits, and artifact accounting to survive process boundaries

### Core runtime modules

The main core subsystems are:

- `core/configuration/`: `Config`, `ConfigStore`, and `ConfigValue`
- `core/load.py`: DTM and speech-index loading, Feather invalidation checks, and index slimming
- `core/cwb/`: CQP expression compilation and CWB helpers
- `core/kwic/`: single-process and multiprocessing KWIC execution
- `core/n_grams/`: multiprocess n-gram execution with running-aggregate shard model
- `core/speech_store.py`: low-level Feather storage access for prebuilt speech data
- `core/speech_repository.py`: higher-level speech retrieval built on `SpeechStore`
- `core/speech_utility.py`: formatting and URL/link derivation used by API mappers
- `core/word_trends/` and `core/speech_index.py`: DTM-driven analysis helpers

### Offline workflow layer

`api_swedeb/workflows/prebuilt_speech_index/` builds the precomputed `bootstrap_corpus` used by the runtime. This is intentionally separated from the live API: the runtime reads prebuilt artifacts; it does not reconstruct them on demand.

### Legacy boundary

`api_swedeb/legacy/` contains archived fallback runtime code. It is preserved for rollback/forensics and matching legacy tests, but it is not the design center of the active application.

## Key Flows and Interactions

### 1. Application startup

At startup, the app configures the active `ConfigStore` context, builds the FastAPI application, creates an app-scoped `AppContainer`, and starts a `ResultStore` rooted at `cache.root_dir`. When `cache.ticket_state_backend_url` is configured, the store also connects a shared `TicketStateStore` so ticket metadata, pending counts, and artifact-byte accounting are no longer tied to a single API process.

### 2. Metadata and speech-listing flow

Metadata requests go from router -> service -> DataFrame -> Pydantic models. For speech listings, `SearchService` reads from the prebuilt speech index exposed by `CorpusLoader`, applies filter options, and then the mapper layer derives API-facing fields such as:

- formatted `speech_name`
- Wikidata links
- PDF links

This keeps HTTP formatting concerns out of the core storage and retrieval layer.

### 3. Synchronous KWIC flow

The synchronous `/v1/tools/kwic/{search}` path:

1. parses shared filter parameters
2. builds a CWB corpus via dependency helpers
3. turns request parameters into CQP options
4. executes KWIC through `core.kwic`
5. joins KWIC rows with the prebuilt speech index
6. maps the result to the public KWIC schema

The important design choice here is that speaker and speech metadata are joined from the prebuilt speech index rather than decoded on the fly from metadata codecs during every query.

### 4. Ticketed KWIC flow

The paged KWIC path is designed for larger or slower queries and operates in one of two modes controlled by `development.celery_enabled`.

**Pre-search estimate**: `GET /v1/tools/kwic/estimate` returns a DTM-based hit count (`estimated_hits`, `in_vocabulary`) via `WordTrendsService.estimate_hits()` without running a CQP query. The frontend debounces this call and shows colour-coded guidance near the search button. The endpoint is independent of the ticket pipeline.

**Production mode** (`celery_enabled: true`, default for `config/config.yml`):

1. the client submits a `KWICQueryRequest`
2. `KWICTicketService` creates a ticket through `ResultStore`
3. `celery_app.send_task("api_swedeb.execute_kwic_ticket", ..., queue="multiprocessing")` enqueues the task with the ticket ID as the Celery task ID
4. a dedicated Celery KWIC worker runs with `--pool=solo --queues=multiprocessing`, so the task process itself may start shard children (`kwic.use_multiprocessing: true`)
5. the executor runs `kwic.num_shards` year-range shards with `kwic.num_processes` children through `run_shards` (see the constraints below); as each shard completes, `ResultStore.store_shard(ticket_id, shard_index, df)` writes the shard atomically to `{cache_dir}/{ticket_id}/shard_NNNN.feather` and advances the ticket to `PARTIAL` status, propagating `shards_complete` and `shards_total` via `TicketStateStore` (Redis)
6. clients may poll ticket status and receive `partial` with `shards_complete`/`shards_total`; `get_page_result` serves available rows by concatenating completed shard files in index order during `PARTIAL`
7. after all shards are written, `ResultStore.store_shards_ready()` merges them into `merged.feather`, transitions the ticket to `READY`, and deletes the shard directory
8. the download endpoint block-polls until `READY` (controlled by `kwic.download_wait_timeout_s`), then streams `merged.feather` with no cut-off

**Development mode** (`celery_enabled: false`, default for `config/debug.config.yml`):

1–2. Same ticket creation.
3. `BackgroundTasks.add_task(execute_ticket, ...)` schedules in-process execution
4. single-process execution skips the `PARTIAL` phase; the full result DataFrame is serialized to Feather and `store_ready()` transitions the ticket directly to `READY`
5. clients poll ticket status (sourced from `ResultStore`) and fetch paged results

The important design constraint is that a process pool deadlocks when started from FastAPI's thread-pool-backed `BackgroundTasks`. Production mode avoids this by moving the query into a true separate process (Celery worker). Development mode disables multiprocessing and relies on `BackgroundTasks`, which enables native debugger support without a Redis dependency.

KWIC and n-gram shards both run through `api_swedeb/core/process_pool.py::run_shards`, which bounds every ticket:

- **Shard children.** `run_shards` uses a `ProcessPoolExecutor` whose children are forked from a fork server (`forkserver` start method), not from the Celery worker, so they inherit none of its threads, locks or signal handlers. The fork server preloads the KWIC and n-gram shard modules. Shard functions must be importable by module path, and their arguments and results picklable. The pool initializer also restores default handling of SIGTERM, SIGINT and SIGQUIT.
- **Failure.** A dead child raises `BrokenProcessPool`. When no shard finishes within `stall_timeout_seconds`, or the shards run past their ceiling, `run_shards` raises `ShardTimeoutError`. The ceiling is `max_runtime_seconds` (under `kwic` and `ngrams`) or, when that comes first, the time the ticket has left before its absolute lifetime ends, minus 120 seconds for writing the outcome; the ticket service sets the second with `shard_deadline`. The stall timeout only counts time waiting for a shard; a ticket that keeps finishing shards is stopped only by the ceiling, which is checked before each wait. Children that ignore SIGTERM get SIGKILL after 5 seconds. The ticket service catches the exception and marks the ticket as failed.
- **Cleanup.** On any error, and when the caller stops iterating, `run_shards` cancels pending shards and terminates every child. Python 3.13 has no public call for that, so it terminates the processes in the executor's private `_processes` table; Python 3.14's `terminate_workers()` replaces this.

Before this, pool children were forked from the Celery worker and inherited its SIGTERM handler, which does not stop the process, and `imap_unordered` waited forever for a dead child. `tests/regression/test_pool_terminate_regression.py` and `tests/api_swedeb/core/test_process_pool.py` cover these cases.

### 5. Ticketed speeches flow

The paged speeches path now uses the same ticket-service pattern as the other heavier async endpoints.

1. the client POSTs filter parameters to `/v1/tools/speeches/query`
2. `SpeechesTicketService` creates a ticket through `ResultStore`
3. the query is dispatched to the default Celery queue (production) or `BackgroundTasks` (development), executing `execute_speeches_ticket`
4. the worker uses `SearchService` and the prebuilt speech index to resolve the filtered speech listing and stores the result as Feather in `ResultStore`
5. clients poll `/v1/tools/speeches/status/{ticket_id}` and fetch pages from `/v1/tools/speeches/page/{ticket_id}`
6. the speeches download endpoints read the stored artifact and stream a ZIP-wrapped export so the full result can be fetched independently of the API process that accepted the original submit request

This flow closes the earlier design gap where `/speeches/query` still depended on API-local background execution in production mode.

### 6. Ticketed word-trend speeches flow

The paged word-trend speeches path mirrors the ticketed KWIC flow and uses the same `ResultStore`-backed artifact model.

1. the client POSTs a `WordTrendSpeechesQueryRequest` (search terms + optional metadata filters)
2. `WordTrendSpeechesTicketService` creates a ticket through `ResultStore`
3. the query is dispatched to the default Celery queue (production) or `BackgroundTasks` (development), executing `execute_word_trend_speeches_ticket`
4. the worker calls `WordTrendsService` to resolve matching speech IDs, then `SearchService` to join speaker and speech metadata, and stores the result as Feather in `ResultStore`
5. clients poll `/v1/tools/word_trend_speeches/status/{ticket_id}` and fetch pages from `/v1/tools/word_trend_speeches/page/{ticket_id}`
6. the `/v1/tools/word_trend_speeches/download/{ticket_id}` endpoint streams the full artifact as a ZIP-wrapped CSV or JSON export

The frontend fires the word-trend speeches ticket request in parallel with the synchronous word-trend chart request, so the chart and count-table tabs become interactive immediately while the speeches tab resolves asynchronously.

### 7. Speech download flow

Speech download requests either:

- derive speech IDs from current filter selections, or
- reuse the speech IDs already captured in a KWIC ticket manifest

`DownloadService` then batches text retrieval through `SearchService` and `SpeechRepository`, and streams the result as ZIP by default. The service also supports tar.gz and jsonl.gz strategies, but the public route currently serves ZIP responses.

This direct speech-archive flow is separate from the ticket-backed full-result export endpoints for speeches and word-trend speeches, which stream archived copies of stored ticket artifacts rather than re-running the underlying query.

### 8. Bulk archive retrieval flow

When a client submits a bulk-archive prepare request to any of `/v1/tools/kwic/archive/{ticket_id}`, `/v1/tools/speeches/archive/{ticket_id}`, or `/v1/tools/word_trend_speeches/archive/{ticket_id}`, the router:

1. calls `KWICArchiveService.prepare()` (KWIC) or `ArchiveTicketService.prepare()` (speeches / word-trend speeches), which creates an archive ticket in `ResultStore` and dispatches archive execution to the background
2. constructs a `retrieval_url` of the form `{base_url}/download/{archive_ticket_id}` using `Request.base_url`
3. returns a `202 ArchivePrepareResponse` containing `archive_ticket_id`, `retrieval_url`, and `expires_at`

The `retrieval_url` is a bearer link: a stable URL that requires no additional authentication. Any holder of the URL may poll the retrieval page or trigger a download while the ticket is valid.

The frontend renders this link as a copyable retrieval URL. Separately, the Vue frontend route `/download/:archiveTicketId` renders a four-state retrieval page (pending, ready, failed, expired) that calls:

- `GET /v1/downloads/{archive_ticket_id}` — returns `ArchiveTicketStatus` JSON; 404 for missing or expired tickets
- `GET /v1/downloads/{archive_ticket_id}/download` — streams the artifact file; 409 if not yet ready; 404 if missing

Polling the status endpoint never triggers re-execution of the archive job. The downloads router is tool-agnostic and reads any archive ticket from the shared `ResultStore`.

### 9. Ticketed n-grams flow

The n-gram ticket flow mirrors the ticketed KWIC flow and delivers three layered capabilities: a pre-search DTM estimate, a single-process ticket path (development mode), and a progressive multiprocess running-aggregate path (production mode).

**Pre-search estimate**: `GET /v1/tools/ngrams/estimate` returns a DTM-based hit count (`estimated_hits`, `in_vocabulary`) via `WordTrendsService.estimate_hits()` without running a CQP query. Estimates are only available for single-token inputs because the DTM estimator counts individual token columns; phrase inputs return `null` estimate fields and the frontend hides the estimate display. The frontend debounces this call and shows colour-coded guidance near the search button, consistent with the KWIC UX.

#### N-gram computation algorithm

The current n-gram computation is implemented in `api_swedeb/core/n_grams/compute.py` and is shared by the single-process development path and the per-shard production path.

1. The client submits `search`, `width`, `target`, `mode`, and metadata filters in a `NGramsQueryRequest`.
2. The service turns the search and filters into CQP options, then calls `n_grams()`.
3. `n_grams()` derives the extraction mode: `sliding` stays sliding, while `left-aligned` and `right-aligned` become locked-window extraction.
4. `n_grams()` computes CWB context. Sliding mode requests enough left and right context for every focus-token position in the requested width. For example, width 3 and a one-token query request context 2, allowing `left left focus`, `left focus right`, and `focus right right`. Aligned modes use explicit `(left, right)` context: left-aligned uses `(0, width - query_words)` and right-aligned uses `(width - query_words, 0)`.
5. `query_keyword_windows()` executes the CWB query and asks for simple concordance rows with the requested positional attribute (`word` or `lemma`) plus `speech_id`.
6. `query_keyword_windows()` groups identical concordance window strings into rows with `window`, `count`, and comma-separated unique `documents`.
7. `compile_n_grams()` converts grouped windows into final n-grams.
8. In sliding mode, each `window` string is split on whitespace, every contiguous `width`-token sequence is generated, and the generated n-grams are grouped by text. `window_count` is summed and `documents` are unioned and sorted.
9. In locked mode, the whole returned `window` is treated as the n-gram; `window` is renamed to `ngram` and `count` to `window_count`.
10. If a threshold is provided, rows with `window_count` below the threshold are removed.
11. The result is a DataFrame indexed by `ngram` with `window_count` and `documents`; ticket services reset the index before writing paged artifacts so `ngram` is a regular column in stored results.

The main current limitation is tokenization: `compile_n_grams()` uses whitespace splitting on the CWB display window, so delimiter or punctuation tokens count as ordinary n-gram tokens when they appear as separate space-delimited corpus tokens. Supporting "ignore delimiters for computation but preserve them for display" would require separating the compute key from the display form and preserving enough token-position information to generate display spans after delimiter filtering.

**Production mode** (`celery_enabled: true`):

1. the client POSTs a `NGramsQueryRequest` via `POST /v1/tools/ngrams/query`
2. `NGramsTicketService.submit_query()` creates a ticket through `ResultStore`
3. `celery_app.send_task("api_swedeb.execute_ngrams_ticket", ..., queue="ngrams")` enqueues the task on `celery.ngrams_queue`, which only the N-gram worker consumes, so a long n-gram ticket does not delay KWIC tickets
4. the N-gram worker (`--pool=solo --queues=ngrams`) runs `ngrams.num_shards` year-range shards with `ngrams.num_processes` children through `run_shards`; as each shard completes, it is merged into the running aggregate by an outer join on `ngram` that sums `window_count` and concatenates the `documents` strings, which are sorted and deduplicated once at the end. At most once per `ngrams.partial_write_interval_seconds` (and always after the first shard), `execute_ticket` atomically replaces `current_aggregate.feather` (write to `.tmp`, rename) and increments `shards_complete` and `aggregate_version` in `TicketStateStore` (Redis); the ticket advances to `PARTIAL` after the first shard
5. clients poll `GET /v1/tools/ngrams/status/{ticket_id}` and detect `aggregate_version` advances; when the version advances, the frontend silently re-fetches the current page — not page 1 — so the user continues browsing while aggregation is in progress
6. pages served during `PARTIAL` read `current_aggregate.feather`; total counts are approximate (counts only increase); sort-by-ngram is fully stable at all phases; sort-by-count is approximate and the frontend shows an "Approximate" badge on the count column
7. after all shards are merged, the worker renames `current_aggregate.feather` to `merged.feather` and transitions the ticket to `READY`
8. on `READY`, pages are served from `merged.feather`; the "Approximate" badge disappears and all sort options are fully consistent

**Development mode** (`celery_enabled: false`):

1–2. Same ticket creation.
3. `BackgroundTasks.add_task(execute_ticket, ...)` schedules in-process execution.
4. Single-process execution skips the `PARTIAL` phase; the full aggregated result is written directly via `store_ready()`.

The important design difference from KWIC is the **running-aggregate model**: KWIC accumulates N independent shard files that are concatenated on read during `PARTIAL` and merged once at `READY`. N-grams require summing `window_count` and unioning `documents` across shards because the same n-gram may appear in multiple year-range shards. A single running aggregate file is therefore maintained and updated atomically after each shard rather than collecting N shard files.

The synchronous `GET /v1/tools/ngrams/{search}` endpoint has been moved to `deprecated_endpoints.py` and is preserved for backwards compatibility only.

## Data and Persistence Design

### Configuration

Configuration is runtime-resolved through `ConfigValue(...).resolve()` against the active `ConfigStore`. The default app context comes from `SWEDEB_CONFIG_PATH` or `config/config.yml`.

This makes configuration a first-class runtime dependency rather than a loose collection of environment variables spread across modules.

### Read-only runtime data

The runtime is built around read-mostly analytical data:

- DTM/document index files loaded through `api_swedeb.core.dtm.VectorizedCorpus`
- CWB registry and data directories
- metadata tables from SQLite
- prebuilt Feather artifacts under `speech.bootstrap_corpus_folder`

The prebuilt speech corpus is especially important. It consists of:

- one Feather file per protocol
- `speech_lookup.feather` for lookup locations
- `speech_index.feather` for the full metadata-enriched speech index
- `manifest.json` for build provenance

The canonical identifier is `speech_id`. `document_name` remains an important historical/public identifier, but the active repository design treats `speech_id` as the stable lookup key for batch retrieval and ticket manifests.

### Writable runtime state

The main writable runtime persistence is `ResultStore`, which writes ticket artifacts as Feather files under `cache.root_dir`. This is ephemeral application state, not a long-lived source dataset.

In production mode, Redis holds a second layer of ephemeral state:

- task queue: pending Celery tasks waiting for worker pickup
- task execution state: PENDING → STARTED → SUCCESS/FAILURE
- small task return values: ticket ID and row count
- shared ticket metadata and counters keyed by `cache.ticket_state_prefix` when `cache.ticket_state_backend_url` is configured

Large DataFrames and exported ticket artifacts stay in `ResultStore` (filesystem), not in Redis, because the Redis-backed Celery state layer is only intended for small control-plane metadata.

## Cross-Cutting Concerns

### Validation and API contracts

Pydantic schemas define the public request and response contracts, and FastAPI exposes generated API documentation at `/docs` and `/redoc`.

Pending ticket responses also expose a `Retry-After` hint derived from `cache.ticket_poll_retry_after_seconds`, so clients can back off instead of polling at a fixed interval.

### Error handling

Routers translate service and store failures into HTTP errors such as:

- `400` for bad pagination or invalid parameter combinations
- `404` for missing tickets or resources
- `409` for ticket conflicts or failed async jobs
- `429` when the pending-ticket limit is exceeded

Lower-level storage and retrieval code often returns degraded results or logs errors instead of crashing the whole request path, especially in speech-retrieval code.

### Logging

The codebase uses Loguru for structured runtime logging. Logging appears in configuration-sensitive, storage-sensitive, and performance-sensitive areas such as CWB access, speech storage, and result-store behavior.

### Performance

Performance-related design choices are visible throughout the runtime:

- lazy loading in `CorpusLoader`
- singleton reuse of expensive services
- Feather/Arrow storage for fast columnar access
- precomputed speech metadata in the bootstrap corpus
- batched protocol reads in `SpeechStore`
- optional multiprocessing for KWIC and n-grams
- ticketed/paged KWIC and n-grams to avoid forcing large queries into synchronous responses

### Security and access model

The app currently configures CORS, but it does not implement built-in authentication or authorization. The current design assumes a trusted deployment boundary around the API rather than an internal auth subsystem in this repository.

Bulk archive retrieval URLs (`/v1/downloads/{archive_ticket_id}`) use a bearer-link model: the archive ticket ID is a UUID that has sufficient entropy to be unguessable. No session binding or signed URL is applied. If authentication is added in a future iteration, the retrieval endpoints should be revisited.

## Constraints and Assumptions

- Runtime configuration and mounted data paths must agree; the application does not dynamically discover corpus layout.
- The active runtime assumes the offline bootstrap-corpus workflow has already been run for the configured corpus version.
- CWB registry and data directories must be valid for query endpoints to work.
- `speech_id` must remain stable across the prebuilt speech index and any batch retrieval or ticket-manifest workflow.
- The filesystem-backed `ResultStore` is local to the running deployment unit; it is not a distributed job/result system.
- Multi-process correctness depends on both a shared `cache.root_dir` and a shared ticket-state backend when `cache.ticket_state_backend_url` is enabled.
- The active backend design centers on the prebuilt repository path, not the archived ZIP-based legacy runtime.

## Spring 2026 Refactoring Design Decisions and Tradeoffs

- Service dependency injection instead of a big monolithic facade: simpler routing and clearer ownership. Dependency lifecycle is handled through an explicit app-scoped container with a lifecycle aligned with FastAPI lifespan.
- Prebuilt speech corpus instead of runtime ZIP parsing: much faster speech retrieval and cleaner batch access, but it adds a required offline build artifact and version-alignment constraint.
- DataFrame-centric service boundaries: efficient for analytical operations and mapper projection, but it keeps much of the domain logic tied to pandas and Arrow-style structures.
- Celery + Redis for multiprocessing-capable ticket execution: moves heavyweight ticket queries into separate worker processes so they can start shard children safely. KWIC and n-gram tickets each have their own queue and solo worker, so one cannot queue behind the other, and workers do not prefetch, so a queued ticket is never held by a busy worker. Adds Redis and three worker containers to the deployment while keeping the default queue available for lighter jobs. A `development.celery_enabled` toggle preserves the simpler `BackgroundTasks` path for local development without Redis.
- Disk-backed ticket artifacts alongside Celery: Redis holds only small task metadata; large KWIC DataFrames remain in the filesystem `ResultStore`. This keeps Redis memory usage low and reuses the existing artifact lifecycle management.
- Shared ticket metadata alongside disk artifacts: `TicketStateStore` moves pending-job counting, artifact-byte accounting, and ticket status lookup out of process-local memory, which makes API multi-worker and worker-churn scenarios correct but adds a Redis-backed control-plane dependency in production.
- Archived legacy runtime kept in-repo: useful for compatibility and rollback analysis, but it creates a second code path that must be clearly excluded from new feature work.

## Known Limitations or Technical Debt

- `ResultStore` is still host-local and filesystem-backed, so ticket execution and artifact lookup are not designed for deployment shapes that do not share the same `cache.root_dir` volume.
- The current shared-state design assumes one Redis-reachable deployment container. It has been validated for multi-process and staged multi-worker setups, but not yet for a fully horizontally scaled multi-host artifact store.
- Multiprocessing-capable queries require Celery workers in production. Development mode (`celery_enabled: false`) disables multiprocessing to avoid deadlocking FastAPI's `BackgroundTasks` thread pool.
- There is no built-in authentication/authorization layer in the backend.
- The `/v1/tools/topics` endpoint is still a stub.
- The repository still carries compatibility-oriented code and archived legacy modules. Please avoid using them when working on core logic.

## Related Documents

- [DEVELOPMENT.md](./DEVELOPMENT.md)
- [TESTING.md](./TESTING.md)
- [OPERATIONS.md](./OPERATIONS.md)
- [README.md](../README.md)
- generated FastAPI docs at `/docs` and `/redoc`
