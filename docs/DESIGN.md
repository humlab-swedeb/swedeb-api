# Design Guide

## Purpose

This guide explains how Swedeb API reads the parliamentary debate corpus, runs queries, and makes results available across requests and worker processes.

## Table of Contents

- [Purpose](#purpose)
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

This guide is for developers and maintainers changing the backend. It describes the active runtime and its dependency on offline corpus builds. See [Related Documents](#related-documents) for setup, tests, and deployment. Proposals and archived documents are not references for current behavior.

## System Context and Boundaries

Swedeb API serves Swedish parliamentary debate data to the frontend and other HTTP clients. It reads four prepared datasets:

- The Open Corpus Workbench (CWB) corpus supplies keyword-in-context (KWIC) and n-gram queries through `cwb-ccc`.
- The document-term matrix (DTM) supplies word trends, matching speeches, and pre-search estimates.
- SQLite supplies speaker, party, office, and other metadata and codecs.
- The Feather bootstrap corpus supplies speech text and a metadata-enriched speech index.

The API and Celery workers share a result volume. Redis serves as the Celery broker and result backend and, in the standard configuration, as the shared ticket-state backend. Speech links can point to Wikidata and the configured PDF service; those systems are not queried to compute results.

## High-Level Architecture

[create_app()](../api_swedeb/app.py) assembles the FastAPI application. Routers use [dependency factories](../api_swedeb/api/dependencies.py) to get focused services from the app-scoped [AppContainer](../api_swedeb/api/container.py). Services call corpus and storage code in `core/`; mappers project the results into API schemas. Ticketed work separates query submission from execution and lets clients page through stored results without repeating the query.

## Components and Responsibilities

### App and API layer

[main.py](../main.py) creates the app. Four routers are registered: [active tools](../api_swedeb/api/v1/endpoints/tool_router.py) and [deprecated tools](../api_swedeb/api/v1/endpoints/deprecated_endpoints.py) under `/v1/tools`, [metadata](../api_swedeb/api/v1/endpoints/metadata_router.py) under `/v1/metadata`, and [shared archive retrieval](../api_swedeb/api/v1/endpoints/downloads_router.py) under `/v1/downloads`. The active tools router groups the KWIC, n-grams, speeches, and word trends routers. If a static directory is supplied, the app mounts the frontend at `/` after registering the API routes and falls back to `index.html` for client-side routes.

### Dependency and service layer

- `CorpusLoader` lazily loads the DTM, speech index, metadata codecs, and speech repository. `MetadataService`, `SearchService`, and `WordTrendsService` use these resources for metadata, speech access, and DTM analysis.
- `KWICService` and `NGramsService` run corpus queries. The ticket services coordinate the corresponding query lifecycle, including status and paging.
- `DownloadService` streams speech text. `ArchiveTicketService` builds stored speech-text archives; `KWICArchiveService` and `NGramsArchiveService` export analytical rows. `NGramSpeechesArchiveService` turns n-gram results into inputs for the shared speech archive job.
- `ResultStore` manages result artifacts and ticket expiry, capacity, and paging. `TicketStateStore` shares ticket metadata and counters across processes.

### Core runtime modules

[`core/cwb/`](../api_swedeb/core/cwb/) compiles CQP queries; `core/kwic/` and `core/n_grams/` execute them. The DTM and word-trend modules handle term and document analysis. `SpeechRepository` resolves speech lookups through `SpeechStore`, which reads protocol Feather files in batches.

### Offline workflow layer

[`workflows/prebuilt_speech_index/`](../api_swedeb/workflows/prebuilt_speech_index/) produces the bootstrap corpus before deployment. The API reads those files; it does not rebuild them on demand.

### Legacy boundary

The ZIP-backed speech runtime has been removed. `api_swedeb/legacy/` contains only the package initializer. API compatibility is separate: deprecated routes still call active services.

## Key Flows and Interactions

### 1. Application startup

The app loads configuration and sets up CORS. Its lifespan configures Celery when enabled, builds the `AppContainer` and starts the `ResultStore`. `startup.preload` can warm the corpus resources at API startup; otherwise the loader opens them on first use.

### 2. Metadata and speech-listing flow

`MetadataService` reads metadata tables. `SearchService` filters the prebuilt speech index for speech listings. Mappers derive display fields such as speech names and PDF links without putting HTTP formatting into speech storage.

### 3. Synchronous KWIC flow

The deprecated synchronous route runs `KWICService` in the request. The service builds CQP options from the search and filters, queries CWB, and enriches concordance rows from the prebuilt speech index rather than decoding speaker metadata for every query. Both KWIC flows take the left and right context from the hit's own speech; near a speech boundary the context is shorter than requested.

### 4. Ticketed KWIC flow

The router creates a ticket and dispatches it to the `multiprocessing` queue when Celery is enabled. With `kwic.use_multiprocessing`, the worker partitions the years into shards. `ResultStore` makes partial results available by reading completed shard files in index order; it then concatenates them into a final Feather artifact and removes the shard files. Partial pages can change as new shards arrive. Even when partial pages are available, a direct result download can wait up to `kwic.download_wait_timeout_s` for the final artifact. It exports the stored rows without rerunning the query.

With the checked-in debug settings, `BackgroundTasks` runs KWIC without shard processes and writes the final result directly. Separately, `WordTrendsService.estimate_hits()` provides a DTM-based pre-search estimate for KWIC and n-grams without running CQP. The n-gram estimate is available only for single-token input.

Both KWIC and n-grams use [run_shards()](../api_swedeb/core/process_pool.py). It starts children from a fork server rather than forking the Celery worker with its threads and signal handlers. Shard functions must be importable by module path, and their arguments and results must be picklable. Each shard uses an isolated CWB working directory to avoid file-lock conflicts. The job fails if a child dies, if no shard finishes within the stall timeout, or if the run exceeds its ceiling. The ceiling is the earlier of the configured runtime deadline and 120 seconds before the latest allowed ticket expiry (the absolute lifetime or a later retention deadline). That margin leaves time to write the outcome. On failure or early exit, the pool cancels remaining work and stops its children.

### 5. Ticketed speeches flow

`SpeechesTicketService` runs a filtered listing via `SearchService` and stores a Feather result and speech IDs in `ResultStore`. The default Celery queue handles the query when enabled; otherwise it runs in `BackgroundTasks`. Paging and result export read the stored listing.

### 6. Ticketed word-trend speeches flow

The synchronous chart and the speech list are separate requests. `WordTrendSpeechesTicketService` uses `WordTrendsService` to select matching speeches from the DTM and decode their metadata, then stores the listing and speech IDs. It uses the same default-queue or `BackgroundTasks` path as the speech listing.

### 7. Speech download flow

`DownloadService` batches text retrieval through `SearchService` and streams ZIPs. It can select speeches from filters or explicit IDs, or reuse the IDs saved with a result ticket. This reads speech text from the repository, unlike result exports that serialize stored rows.

### 8. Bulk archive retrieval flow

Archive preparation creates a separate ticket from an existing query result. The job depends on what is being exported:

- **Analytical rows:** KWIC and n-gram exports serialize the stored result with `BackgroundTasks`, even when Celery is enabled. They do not fetch speech text.
- **Speech text:** Speech and word-trend listings supply saved speech IDs. For an n-gram speech archive, `NGramSpeechesArchiveService` reads the ready result's `documents` column, deduplicates speech IDs, and rejects an empty selection. The shared `ArchiveTicketService` job reads the source ticket and fetches the texts, on the default Celery queue when enabled or in `BackgroundTasks` otherwise. None of these jobs repeats the original search.

The API returns a retrieval URL under `/v1/downloads`. The shared downloads router looks up the archive ticket and serves the finished file without knowing which tool created it. Polling does not rerun the job. Explicit copied-link retention extends the archive's lifetime and also attempts to retain the source ticket, which can still be needed to finish the job.

### 9. Ticketed n-grams flow

With Celery enabled, the router dispatches n-grams to their own `ngrams` queue. Shards can contain the same n-gram, so the worker sums counts and combines speech IDs by n-gram instead of concatenating independent result rows. Completed shards are combined in memory, and merged into the full running aggregate only when the worker publishes `current_aggregate.feather`: atomically after the first shard and then no more often than `ngrams.partial_write_interval_seconds`. Each merge into the full aggregate costs time in proportion to its size, so this keeps large tickets from spending most of their time merging. Shard progress can advance between publishes; `aggregate_version` signals a new snapshot. Counts, ranks, and page membership can still change while the result is partial.

At completion, the worker deduplicates and sorts the speech IDs and writes a new final Feather artifact; it does not promote the partial file. With Celery disabled, the in-process job writes the final result directly without publishing partial snapshots. The synchronous n-gram route remains deprecated.

#### N-gram computation algorithm

[compute.py](../api_swedeb/core/n_grams/compute.py) requests CWB concordance windows using either word forms or lemmas. It groups identical windows with their counts and speech IDs. Windows end at the boundary of the match's speech, so an n-gram never combines words from two speeches. Sliding mode counts contiguous sequences of the requested width in each window, so a window cut short at a boundary yields fewer n-grams; left- and right-aligned modes keep the whole window, put the extra context on one side of the match, and drop windows cut short. The result holds a count and the contributing speech IDs for each n-gram.

## Data and Persistence Design

### Configuration

`ConfigStore` loads `SWEDEB_CONFIG_PATH` or `config/config.yml` by default. Services resolve settings through `ConfigValue`. Celery dispatch and KWIC multiprocessing are separate settings.

### Read-only runtime data

The bootstrap corpus has one Feather file per protocol, a `speech_lookup.feather` mapping IDs to row locations, a metadata-enriched `speech_index.feather`, and a provenance `manifest.json`. `speech_id` is the join and batch-retrieval key; `document_name` is still supported for lookup. Corpus and metadata versions are configured separately and must match the prepared artifacts.

### Writable runtime state

Under `cache.root_dir`, final query artifacts use `<ticket_id>.feather`, partial artifacts live in a ticket directory, and exports go under `archives/`. Redis holds Celery messages and small task results. `TicketStateStore` holds ticket metadata, including progress and capacity counters; when its URL is unset and Celery is enabled, it defaults to the Celery result backend. DataFrames, text, and archive files stay off Redis.

`ResultStore` expires tickets and enforces pending-job and artifact capacity limits. Normal touches extend a short TTL up to the absolute lifetime cap. Copied-link retention can extend beyond that cap. Lookups treat an expired ticket as missing; a periodic cleanup, run in a worker thread so that waiting for the store locks never blocks the event loop, deletes it and its files.

## Cross-Cutting Concerns

### Validation and API contracts

Pydantic defines the public contracts, and `CommonQueryParams` centralizes common filters. Use generated OpenAPI at `/docs` or `/redoc` for endpoint details. Pending status responses can include a `Retry-After` hint.

### Error handling

Routers distinguish missing or expired tickets, jobs that have not succeeded, and admission failures. Query submission deletes the new ticket if Celery dispatch fails. Job execution errors that are recorded on the ticket are visible to clients polling for results.

### Logging

Loguru records query, shard, storage, and worker failures. Ticket IDs in job logs help connect a request to background execution.

### Performance

The runtime reuses corpus loaders, reads precomputed metadata, and batches speech access by protocol. The KWIC-only worker warms a slim speech index; the n-gram-only worker does not preload a corpus loader. For paging, `ResultStore` bounds its in-process caches and reuses sorted row positions only with the cached DataFrame snapshot that produced them. N-gram results are read with Arrow-backed string columns, so reading, sizing and freeing multi-million-row results does not create or touch one Python object per value. N-gram status and page requests slower than 5 s are logged with the time spent waiting for locks, reading and sorting.

### Security and access model

The app configures CORS but has no built-in authentication or authorization. Archive tickets use bearer access: anyone with the UUID can check status or download an available archive. There is no session binding or signature.

## Constraints and Assumptions

- CWB paths and corpus versions must match the mounted datasets. `speech_id` must agree across the speech corpus, analytical datasets, and ticket manifests.
- API and Celery workers need the same result directory and shared ticket state. Queue names must agree between app settings and worker subscriptions.
- `BackgroundTasks` is the in-process debugging path; the checked-in debug configuration disables Celery and KWIC multiprocessing but still names a local Redis ticket-state backend.

## Spring 2026 Refactoring Design Decisions and Tradeoffs

- App-scoped dependency injection makes service ownership explicit. DataFrames are convenient for analysis and mapping but tie service boundaries to pandas and Arrow.
- The prebuilt speech corpus avoids runtime ZIP parsing at the cost of a required, version-aligned offline build.
- Separate solo workers let KWIC and n-grams start shard children and keep one tool's jobs from queuing behind the other's. They still share host resources. Celery 5.6 or newer disables prefetch here so a busy worker does not reserve the next ticket.
- Disk artifacts and Redis state keep large results out of the broker and make tickets visible across processes, at the cost of a shared volume and a state backend.

## Known Limitations or Technical Debt

- The result volume is host-local in the standard deployment; there is no distributed artifact store.
- Sliding n-gram extraction splits CWB display windows on whitespace. Punctuation counts toward the width when CWB returns it as a separate token.
- Deprecated routes remain for compatibility, including synchronous queries that can tie up a request while they run.

## Related Documents

- [DIAGRAMS.md](./DIAGRAMS.md) for runtime diagrams
- [DEVELOPMENT.md](./DEVELOPMENT.md) for local setup and development
- [TESTING.md](./TESTING.md) for the test strategy
- [OPERATIONS.md](./OPERATIONS.md) for deployment and runtime settings
- [README.md](../README.md) for the project overview
