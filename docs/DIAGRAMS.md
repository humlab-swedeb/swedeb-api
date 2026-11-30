# Design Diagrams

These diagrams show how the Swedeb API serves searches, pages results, and prepares downloads. They describe the current runtime, including compatibility routes where marked. See [DESIGN.md](DESIGN.md) for design rationale and [OPERATIONS.md](OPERATIONS.md) for deployment details.

- **Search**: [Progressive KWIC](#progressive-kwic-loading), [Word Trends](#synchronous-word-trends-flow), [speeches](#ticketed-speeches-flow), [speech text](#speech-text-on-demand), [n-grams](#n-grams-flow)
- **Downloads**: [KWIC results](#kwic-async-archive-export), [speech archives](#ticket-based-bulk-archive-generation-speeches--word-trend-speeches), [n-gram exports](#n-gram-results-and-speech-exports), [retrieval page](#download-retrieval-page--four-states)
- **Runtime**: [startup](#application-startup-and-component-wiring), [ticket states](#ticket-status-lifecycle), [dispatch](#production-vs-development-execution-mode), [worker isolation](#celery-worker-isolation), [storage](#resultstore-artifact-layout)

---

## KWIC Async Archive Export

`KWICArchiveService` exports the completed KWIC table, not full speech text. It runs in a FastAPI background task even when Celery is enabled. See [the archive service](../api_swedeb/api/services/kwic_archive_service.py) and [the KWIC router](../api_swedeb/api/v1/endpoints/kwic_router.py).

### Sequence: Async archive preparation and retrieval

```mermaid
sequenceDiagram
    title KWIC Async Archive Export

    actor User
    participant Frontend as kwicDataStore
    participant API as KWIC router
    participant Archive as KWICArchiveService
    participant Store as ResultStore
    participant Downloads as Downloads router

    User->>Frontend: Export the KWIC table
    Frontend->>API: POST /v1/tools/kwic/archive/{ticket_id}?archive_format=xlsx
    API->>Archive: prepare(source_ticket_id, archive_format)
    Archive->>Store: Require ready source and create archive ticket
    API-->>Frontend: 202 ArchivePrepareResponse

    par FastAPI background task
        API->>Archive: execute_archive_task(archive_ticket_id)
        Archive->>Store: Load source artifact
        Store-->>Archive: KWIC rows
        Archive->>Archive: Write the selected format to disk
        Archive->>Store: store_archive_ready()
    and Inline polling
        loop Until ready or error
            Frontend->>Downloads: GET /v1/downloads/{archive_ticket_id}
            Downloads-->>Frontend: Archive status
        end
    end

    opt Archive ready
        Frontend->>Downloads: GET /v1/downloads/{archive_ticket_id}/download
        Downloads-->>Frontend: File response
        Frontend-->>User: Save file
    end
```

---

## Ticket-Based Bulk Archive Generation (Speeches / Word-Trend Speeches)

[`ArchiveTicketService`](../api_swedeb/api/services/archive_ticket_service.py) reads full speech text for the speech IDs attached to a completed query. The same flow also serves full-text exports from KWIC via the speeches route. The two preparation routes are:
- `POST /v1/tools/speeches/archive/{ticket_id}`
- `POST /v1/tools/word_trend_speeches/archive/{ticket_id}`

### Sequence: Async bulk archive preparation and retrieval

```mermaid
sequenceDiagram
    title Ticket-Based Bulk Archive Generation (Speeches / Word-Trend Speeches)

    actor User
    participant Frontend as Tool store
    participant API as API
    participant Job as ArchiveTicketService job
    participant Search as SearchService
    participant Store as ResultStore

    User->>Frontend: Export full speech text
    Frontend->>API: POST /v1/tools/speeches/archive/{ticket_id}?archive_format=zip
    API->>Store: Validate source and create archive ticket
    API->>Job: Dispatch via Celery or BackgroundTasks
    API-->>Frontend: 202 ArchivePrepareResponse

    par Write archive
        Job->>Store: Read source ticket
        Store-->>Job: Speech IDs and query metadata
        Job->>Search: Fetch speech text in batches
        Search-->>Job: Full speech text
        Job->>Job: Write ZIP, CSV.GZ, or JSONL.GZ
        Job->>Store: store_archive_ready()
    and Poll status
        loop Until ready or error
            Frontend->>API: GET archive status
            API-->>Frontend: Archive status
        end
    end

    opt Archive ready
        Frontend->>API: GET archive file
        API-->>Frontend: File response
        Frontend-->>User: Save file
    end
```

The speeches and word-trend stores use their tool-specific archive status and download routes inline. The KWIC store and the standalone retrieval page use `/v1/downloads`.

---

## Download Retrieval Page — Four States

The Vue route `/download/:archiveTicketId` (`DownloadRetrievalPage.vue`) polls [the downloads router](../api_swedeb/api/v1/endpoints/downloads_router.py). The frontend builds this shareable page URL from the archive ticket ID. It differs from the API `retrieval_url`, which points to the status endpoint.

Copying a link from a tool calls `POST /v1/downloads/{archive_ticket_id}/copy-link`. This extends archive retention and attempts to retain the source ticket using `cache.copied_retrieval_url_ttl_seconds`. A missing source is allowed once the archive is ready.

### State: ticket lifecycle and retrieval-page rendering

```mermaid
stateDiagram-v2
    direction LR

    [*] --> Pending : Open retrieval page
    Pending --> Ready : Status is ready
    Pending --> Failed : Status is error or request fails
    Pending --> Expired : Status request returns 404
    Ready --> Expired : Download returns 404 or 410
    Ready --> Failed : Other download failure

    note right of Pending
        Poll immediately, then every 5 seconds
        while the archive is pending.
    end note

    note right of Ready
        Stop polling. Show format, expiry,
        and the download button.
    end note

    note right of Expired
        Link or file is unavailable.
        User can re-run the query.
    end note

    classDef pending fill:#f9f2df,stroke:#9b8653,color:#28241b;
    classDef ready fill:#e7f2e9,stroke:#678a72,color:#203327;
    classDef failed fill:#f5e8e8,stroke:#a27777,color:#392828;
    classDef expired fill:#efefef,stroke:#888888,color:#333333;

    class Pending pending;
    class Ready ready;
    class Failed failed;
    class Expired expired;
```

---

## Progressive KWIC Loading

The [KWIC router](../api_swedeb/api/v1/endpoints/kwic_router.py) serves a DTM-backed estimate separately from the CQP search. With `kwic.use_multiprocessing` enabled, eligible searches can return pages before all shards finish. The second diagram shows that path, not the single-process fallback.

### Sequence: Pre-search estimate

```mermaid
sequenceDiagram
    title KWIC Pre-Search Estimate

    actor User
    participant Frontend as Frontend<br/>(kwicDataStore)
    participant API as KWIC router
    participant WTS as WordTrendsService

    User->>Frontend: Type a word or change a filter
    Frontend->>API: GET /v1/tools/kwic/estimate
    API->>WTS: estimate_hits(word, filter_opts)
    WTS-->>API: Filtered DTM column sum, or no match
    API-->>Frontend: estimated_hits, in_vocabulary

    alt In vocabulary
        Frontend-->>User: Show estimate and warn for large counts
    else Not in vocabulary
        Frontend-->>User: Hide estimate
    end

    Note over Frontend,WTS: The estimate does not run CQP or block the search
```

### Sequence: Progressive KWIC shard delivery (production mode)

```mermaid
sequenceDiagram
    title Progressive KWIC Loading — Shard Delivery (Production Mode)

    actor User
    participant Frontend as Frontend<br/>(kwicDataStore)
    participant API as KWIC router
    participant Celery as KWIC worker
    participant Pool as run_shards<br/>(forkserver children)
    participant ResultStore as ResultStore<br/>(disk + TicketStateStore)

    User->>Frontend: click Sök (search)
    Frontend->>API: POST /v1/tools/kwic/query {word, filters}
    API->>ResultStore: Create pending ticket
    API->>Celery: Queue execute_kwic_ticket
    API-->>Frontend: 202 KWICTicketAccepted

    Celery->>ResultStore: set_shards_total() marks ticket partial
    Celery->>Pool: Run year-range shards

    par Worker publishes shards
        loop As each shard completes
            Pool-->>Celery: Shard index and rows
            Celery->>ResultStore: Write shard file and advance shards_complete
        end
        Celery->>ResultStore: Merge shards into final artifact and mark ready
    and Frontend waits for the final result
        loop Poll until ready
            Frontend->>API: GET /v1/tools/kwic/status/{ticket_id}
            API-->>Frontend: Ticket status and shard progress
            opt First partial status or more shards available
                Frontend->>API: GET /v1/tools/kwic/results/{ticket_id}
                API->>ResultStore: Read and concatenate available shard files
                API-->>Frontend: Page of partial rows
                Frontend-->>User: Render rows and shard progress
            end
        end
    end

    Frontend->>API: GET /v1/tools/kwic/results/{ticket_id}
    API-->>Frontend: Page from final artifact
```

---

## Application Startup and Component Wiring

[`create_app()`](../api_swedeb/app.py) registers the routers and optional SPA mount. Its lifespan hook starts the app-scoped services and the result store. The diagram groups services by responsibility rather than showing every `Depends()` binding.

### Component: service graph built by AppContainer

```mermaid
flowchart LR
    app["create_app()"] --> routes["CORS and routers"]
    app --> static["SPA mount<br/>when static_dir is set"]
    app --> start["FastAPI lifespan"]

    start -->|If enabled| celery["Configure Celery"]
    start --> container["AppContainer<br/>app.state.container"]
    start --> store["ResultStore<br/>app.state.result_store"]

    routes -->|Depends| container
    routes -->|Depends| store
    container --> corpus["Metadata, Word Trends,<br/>Search and KWIC services"]
    container --> jobs["Ticket and export services"]
    container --> ngrams["NGramsService"]
    corpus --> loader["CorpusLoader"]
    loader --> data["Speech index and repository<br/>DTM and metadata codecs"]

    classDef service fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef storage fill:#e7f2e9,stroke:#678a72,color:#203327;
    class container,corpus,jobs,ngrams,loader service;
    class store,data storage;
```

[`AppContainer.build()`](../api_swedeb/api/container.py) passes `CorpusLoader` to the four corpus-backed services shown above. The loader reads data lazily unless `startup.preload` is enabled. The API lifespan also starts periodic result cleanup when configured and stops it on shutdown.

---

## Ticket Status Lifecycle

Query and archive tickets share four stored statuses. **Unavailable** is an outcome of removing a ticket, not a stored status. See [`ResultStore`](../api_swedeb/api/services/result_store.py).

### State: ticket status transitions

```mermaid
stateDiagram-v2
    direction LR

    [*] --> Pending : Create ticket
    Pending --> Partial : Shard progress available
    Partial --> Ready : Publish final artifact
    Pending --> Ready : Publish final artifact
    Pending --> Error : Job fails
    Partial --> Error : Job fails

    Pending --> Unavailable : TTL elapsed
    Partial --> Unavailable : TTL elapsed
    Ready --> Unavailable : TTL elapsed or evicted
    Error --> Unavailable : TTL elapsed

    note right of Pending
        Normal expiry starts at creation.
        Pending status responses include Retry-After.
    end note

    note right of Partial
        Sharded KWIC and n-gram queries only.
        Pages can use the published shard files
        or the latest running aggregate.
    end note

    note right of Ready
        Final query artifact or archive is available.
        Publishing a result refreshes its expiry.
    end note

    note right of Unavailable
        ResultStore removes metadata and files.
        Status requests return 404.
    end note

    classDef pending fill:#f9f2df,stroke:#9b8653,color:#28241b;
    classDef partial fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef ready fill:#e7f2e9,stroke:#678a72,color:#203327;
    classDef failed fill:#f5e8e8,stroke:#a27777,color:#392828;
    classDef expired fill:#efefef,stroke:#888888,color:#333333;

    class Pending pending;
    class Partial partial;
    class Ready ready;
    class Error failed;
    class Unavailable expired;
```

Page and archive-file requests can refresh the sliding TTL up to `cache.max_absolute_lifetime_seconds`. Repeated status reads do not extend it. Explicit copied-link retention can extend past that cap and protects retained ready tickets from capacity eviction.

---

## Production vs Development Execution Mode

`development.celery_enabled` selects where query jobs and speech archive jobs run. KWIC and n-gram **table** exports always run through `BackgroundTasks`.

### Flowchart: ticket execution path selection

```mermaid
flowchart LR
    submit["Create pending ticket"] --> localOnly{"KWIC or n-gram<br/>table export?"}
    localOnly -->|Yes| local["FastAPI BackgroundTasks"]
    localOnly -->|No| enabled{"Celery enabled?"}
    enabled -->|No| local
    enabled -->|Yes| worker["Celery queue"]
    worker -->|Submission error on query route| reject["Delete ticket and return 503"]
    worker -->|Queued| accepted["202 with ticket ID"]
    local -->|Scheduled| accepted

    classDef service fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef inline fill:#f9f2df,stroke:#9b8653,color:#28241b;
    classDef failed fill:#f5e8e8,stroke:#a27777,color:#392828;
    class worker service;
    class local inline;
    class reject failed;
```

With Celery off, the n-gram query runs without shards. KWIC multiprocessing has its own `kwic.use_multiprocessing` setting, disabled by `debug.config.yml`. An explicit Redis ticket-state backend can still be configured with Celery off.

---

## Celery Worker Isolation

The [standalone Quadlets](../docker/quadlets/) bind KWIC, n-grams, and speech jobs to separate queues. The API and workers share ticket metadata through Redis and read and write artifacts on the shared cache volume. Redis also serves as the broker and Celery result backend in the checked-in [configuration](../config/config.yml).

### Component: broker, workers, and shared storage

```mermaid
flowchart LR
    api["FastAPI"] -->|Dispatch| redis["Redis"]
    redis -->|multiprocessing| kwic["KWIC worker<br/>solo pool"]
    redis -->|ngrams| ngrams["N-gram worker<br/>solo pool"]
    redis -->|celery| speeches["Speech queries and<br/>speech archive worker"]

    kwic --> kwicPool["KWIC shard pool"]
    ngrams --> ngramsPool["N-gram shard pool"]

    api --- cache["Shared artifact volume"]
    kwic --- cache
    ngrams --- cache
    speeches --- cache

    classDef service fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef storage fill:#e7f2e9,stroke:#678a72,color:#203327;
    class api,kwic,ngrams,speeches,kwicPool,ngramsPool service;
    class redis,cache storage;
```

### Flowchart: shard failure and cleanup

[`run_shards()`](../api_swedeb/core/process_pool.py) starts children from a forkserver rather than forking the Celery worker. It limits each wait by the stall timeout and the remaining run time. The ticket service can shorten the run ceiling to leave time to record the outcome before the ticket's lifetime limit.

```mermaid
flowchart LR
    start["Start forkserver pool"] --> wait["Wait for shard results"]
    wait -->|Shard finishes| publish["Yield result to ticket service"]
    publish -->|More shards| wait
    publish -->|All shards finished| ready["Shut down pool<br/>and finalize result"]

    wait -->|Child fails, stalls, or hits ceiling| stop["Cancel pending shards<br/>and terminate children"]
    stop --> alive{"Children still alive<br/>after join?"}
    alive -->|Yes| kill["Kill survivors and join"]
    alive -->|No| fail["Raise to ticket service"]
    kill --> fail
    fail --> error["Record error if ticket still exists"]

    classDef service fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef failed fill:#f5e8e8,stroke:#a27777,color:#392828;
    class start,wait,publish,ready service;
    class stop,alive,kill,fail,error failed;
```

---

## Synchronous Word Trends Flow

The chart request aggregates the DTM synchronously without running CQP. The frontend submits the speeches request in parallel and renders each result when its own request finishes.

### Sequence: word trends chart

```mermaid
sequenceDiagram
    title Synchronous Word Trends

    actor User
    participant Frontend as wordTrendsDataStore
    participant API as Word Trends router
    participant WTS as WordTrendsService
    participant DTM as VectorizedCorpus<br/>(DTM, in-memory)

    User->>Frontend: enter search terms + filters, click Sök
    Frontend->>API: GET /v1/tools/word_trends/{search}?from_year=…&party_id=…&normalize=false

    API->>WTS: get_word_trend_results(terms, filter_opts, normalize)
    WTS->>DTM: filter corpus by party / gender / chamber / year
    DTM-->>WTS: filtered document slice
    WTS->>DTM: sum token counts per year for each term
    DTM-->>WTS: yearly count DataFrame

    WTS-->>API: DataFrame (year × term counts)
    API->>API: word_trends_to_api_model(df)
    API-->>Frontend: 200 WordTrendsResult

    Frontend-->>User: render frequency chart

    Note over Frontend,API: In parallel, the frontend submits<br/>the word-trend speeches ticket
```

---

## Ticketed Speeches Flow

**Status**: Active runtime. Used by the ANFÖRANDEN tool.

### Sequence: speeches query, paging, and download

```mermaid
sequenceDiagram
    title Ticketed Speeches Flow

    actor User
    participant Frontend as speechesDataStore
    participant API as Speeches router
    participant STS as SpeechesTicketService
    participant Worker as Celery / BackgroundTasks
    participant SS as SearchService
    participant ResultStore as ResultStore<br/>(disk)

    User->>Frontend: set filters, click Sök
    Frontend->>API: POST /v1/tools/speeches/query with query-string filters

    API->>STS: submit_query(selections, result_store)
    STS->>ResultStore: create_ticket() → ticket_id (PENDING)
    STS-->>API: SpeechesTicketAccepted {ticket_id}

    API->>Worker: dispatch execute_speeches_ticket(ticket_id, selections)
    API-->>Frontend: 202 {ticket_id}

    activate Worker
    Worker->>SS: get_speeches(filter_opts)
    SS-->>Worker: speech DataFrame
    Worker->>ResultStore: store_ready(ticket_id, df) → READY
    deactivate Worker

    loop Poll until ready or error
        Frontend->>API: GET /v1/tools/speeches/status/{ticket_id}
        API-->>Frontend: Ticket status
    end

    opt Query ready
        Frontend->>API: GET /v1/tools/speeches/page/{ticket_id}
        API->>STS: Load and page results
        STS->>ResultStore: Read artifact and sorted positions
        API-->>Frontend: 200 SpeechesPageResult
        Frontend-->>User: Render speech table
    end

    opt Download speeches ZIP
        User->>Frontend: click Ladda ner
        Frontend->>API: POST /v1/tools/speeches/archive/{ticket_id}?archive_format=zip
        API-->>Frontend: 202 {archive_ticket_id, retrieval_url, expires_at}
        Note over Frontend,API: archive preparation follows bulk archive flow
    end
```

---

## Ticketed Word-Trend Speeches Flow

This ticket supplies matching speeches for the Word Trends tab. It runs independently of the chart request.

### Sequence: word-trend speeches query and paging

```mermaid
sequenceDiagram
    title Ticketed Word-Trend Speeches Flow

    actor User
    participant Frontend as wordTrendsDataStore
    participant API as Word Trends router
    participant WTSTS as WordTrendSpeechesTicketService
    participant Worker as Celery / BackgroundTasks
    participant WTS as WordTrendsService
    participant ResultStore as ResultStore<br/>(disk)

    User->>Frontend: enter terms + filters, click Sök
    Frontend->>API: POST /v1/tools/word_trend_speeches/query {search, filters}

    API->>WTSTS: submit_query(request, result_store)
    WTSTS->>ResultStore: create_ticket() → ticket_id (PENDING)
    WTSTS-->>API: WordTrendSpeechesTicketAccepted {ticket_id}

    API->>Worker: dispatch execute_word_trend_speeches_ticket
    API-->>Frontend: 202 {ticket_id}

    activate Worker
    Worker->>WTS: get_speeches_for_word_trends(search, filters)
    WTS-->>Worker: Matching speech rows with metadata
    Worker->>ResultStore: store_ready() with rows and speech IDs
    deactivate Worker

    loop Poll until ready or error
        Frontend->>API: GET /v1/tools/word_trend_speeches/status/{ticket_id}
        API-->>Frontend: Ticket status
    end

    opt Query ready
        Frontend->>API: GET /v1/tools/word_trend_speeches/page/{ticket_id}
        API->>WTSTS: Load and page results
        WTSTS->>ResultStore: Read artifact and sorted positions
        API-->>Frontend: 200 WordTrendSpeechesPageResult
        Frontend-->>User: Render speeches tab
    end
```

---

## Speech Text on Demand

Opening a speech row fetches its full text by `speech_id`. This read uses the speech repository, not the query ticket or CQP. See [the speeches router](../api_swedeb/api/v1/endpoints/speeches_router.py) and [SearchService](../api_swedeb/api/services/search_service.py).

```mermaid
sequenceDiagram
    actor User
    participant Row as Expanded speech row
    participant API as Speeches router
    participant Search as SearchService
    participant Repository as SpeechRepository

    User->>Row: Expand speech
    Row->>API: GET /v1/tools/speeches/{speech_id}
    API->>Search: get_speech(speech_id)
    Search->>Repository: Look up speech in prebuilt corpus
    Repository-->>Search: Speech
    Search-->>API: Speech
    API-->>Row: speech_text, speaker_note, page_number
    Row-->>User: Display speech text
```

---

## N-grams Flow

The [n-gram router](../api_swedeb/api/v1/endpoints/ngrams_router.py) estimates single-token input using the DTM. The ticketed search uses CWB/CQP and supports phrases. With Celery enabled it publishes snapshots of a running aggregate while shards finish.

### Sequence: N-gram pre-search estimate

```mermaid
sequenceDiagram
    title N-gram Pre-Search Estimate

    actor User
    participant Frontend as Frontend<br/>(nGramDataStore)
    participant API as N-gram router
    participant WTS as WordTrendsService

    User->>Frontend: Change search text or filters
    Frontend->>API: GET /v1/tools/ngrams/estimate
    alt Exactly one token
        API->>WTS: estimate_hits(token, filter_opts)
        WTS-->>API: Filtered DTM column sum, or no match
        API-->>Frontend: estimated_hits, in_vocabulary
        Frontend-->>User: Show estimate or vocabulary message
    else Not exactly one token
        API-->>Frontend: estimated_hits and in_vocabulary are null
        Frontend-->>User: Hide estimate
    end

    Note over Frontend,WTS: The estimate does not run CQP or block the search
```

### Sequence: Async n-gram ticket flow — progressive running aggregate (production mode)

```mermaid
sequenceDiagram
    title Async N-gram Ticket Flow — Progressive Running Aggregate (Production Mode)

    actor User
    participant Frontend as Frontend<br/>(nGramDataStore)
    participant API as N-gram router
    participant Celery as N-gram worker
    participant Pool as run_shards<br/>(forkserver children)
    participant ResultStore as ResultStore<br/>(disk + TicketStateStore)

    User->>Frontend: enter term + width + mode + filters, click Sök
    Frontend->>API: POST /v1/tools/ngrams/query {search, width, mode, filters}
    API->>ResultStore: Create pending ticket
    API->>Celery: Queue execute_ngrams_ticket
    API-->>Frontend: 202 NGramsTicketAccepted

    par Worker builds running aggregate
        Celery->>ResultStore: Record total shard count
        Celery->>Pool: Run year-range shards
        loop As each shard completes
            Pool-->>Celery: Shard counts and speech IDs
            Celery->>Celery: Merge by ngram and sum counts
            Celery->>ResultStore: Advance shard progress
            opt First snapshot or write interval elapsed
                Celery->>ResultStore: Replace current_aggregate.feather
                Celery->>ResultStore: Advance aggregate_version in Redis
            end
        end
        Celery->>ResultStore: store_ready() writes final aggregate
    and Frontend waits for the final result
        loop Poll until ready
            Frontend->>API: GET /v1/tools/ngrams/status/{ticket_id}
            API-->>Frontend: Ticket status, progress, and aggregate_version
            opt First partial status or newer snapshot available
                Frontend->>API: GET /v1/tools/ngrams/page/{ticket_id}
                API->>ResultStore: Read published aggregate
                API-->>Frontend: Page of partial rows
                Frontend-->>User: Update table and mark counts approximate
            end
        end
    end

    Frontend->>API: GET /v1/tools/ngrams/page/{ticket_id}
    API-->>Frontend: Page from final artifact
    Frontend-->>User: Show final counts
```

[`NGramsTicketService`](../api_swedeb/api/services/ngrams_ticket_service.py) uses `ngrams.partial_write_interval_seconds` to limit snapshot writes. Progress can advance without a new snapshot. The final result is written separately, even if the last snapshot is recent. With Celery disabled, the query skips partial delivery and writes the final artifact directly.

### Sequence: Synchronous n-gram query (deprecated)

**Status**: Deprecated. Moved to `deprecated_endpoints.py`. Use `POST /v1/tools/ngrams/query` instead.

```mermaid
sequenceDiagram
    title N-grams Flow — Synchronous (Deprecated)

    actor Client
    participant API as API<br/>(deprecated_endpoints)
    participant NGS as NGramsService
    participant Mapper as mappers
    participant CWB as CWB Corpus<br/>(ccc / CQP)

    Client->>API: GET /v1/tools/ngrams/{search}

    API->>API: get_cwb_corpus() → ccc.Corpus instance
    API->>NGS: get_ngrams() with search options and corpus

    NGS->>Mapper: query_params_to_CQP_opts(commons, word_targets)
    Mapper-->>NGS: CQP opts list

    NGS->>CWB: execute CQP query via ccc
    Note over CWB: Full-text index query, no DTM involved
    CWB-->>NGS: concordance / frequency data

    NGS->>NGS: Compute n-gram frequencies
    NGS-->>API: NGramResult schema

    API-->>Client: 200 NGramResult
```

---

## N-gram Results and Speech Exports

A ready n-gram ticket supports two exports: the result table or the full text of every speech referenced by that table. The [n-gram router](../api_swedeb/api/v1/endpoints/ngrams_router.py) prepares a separate archive ticket for either one; both use the same downloads API.

```mermaid
flowchart LR
    ticket["Ready n-gram ticket"] --> table["Export result table"]
    ticket --> speech["Export referenced speeches"]

    table --> rows["Read final n-gram rows"]
    rows --> tableJob["Write table archive<br/>FastAPI background task"]

    speech --> ids["Deduplicate IDs from documents<br/>in first-seen order"]
    ids -->|None| empty["Return 422"]
    ids -->|IDs found| textJob["Write full-text archive<br/>Celery or BackgroundTasks"]

    tableJob --> ready["Ready archive ticket"]
    textJob --> ready
    ready --> download["Generic download API"]

    classDef service fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef storage fill:#e7f2e9,stroke:#678a72,color:#203327;
    classDef failed fill:#f5e8e8,stroke:#a27777,color:#392828;
    class table,speech,rows,ids,tableJob,textJob service;
    class ticket,ready,download storage;
    class empty failed;
```

`POST /v1/tools/ngrams/archive/{ticket_id}` exports the table. `POST /v1/tools/ngrams/speeches/archive/{ticket_id}` stores the deduplicated IDs on the new archive ticket and reuses the [speech archive job](#ticket-based-bulk-archive-generation-speeches--word-trend-speeches). The job still reads the source ticket for metadata.

---

## Metadata Bootstrap and Filter Hydration

`App.vue` starts metadata requests before mounting. As the responses arrive, `metaDataStore` populates filter options and initializes the selected year range.

### Sequence: app boot metadata hydration

```mermaid
sequenceDiagram
    title Frontend Metadata Bootstrap

    actor User
    participant App as App.vue
    participant MetaStore as metaDataStore
    participant API as Metadata router

    User->>App: Open application
    App->>MetaStore: fetchAllMetaData()

    par Year bounds
        MetaStore->>API: GET /v1/metadata/start_year
        API-->>MetaStore: First year
        MetaStore->>API: GET /v1/metadata/end_year
        API-->>MetaStore: Last year
        MetaStore->>MetaStore: Set year options and defaults
    and Filter lookups
        MetaStore->>API: Fetch parties, genders, chambers, and offices
        API-->>MetaStore: Metadata lists
        MetaStore->>MetaStore: Update filter options
    and Speakers
        MetaStore->>API: GET /v1/metadata/speakers
        API-->>MetaStore: Speaker list
        MetaStore->>MetaStore: Update speaker options
    end
```

The [metadata router](../api_swedeb/api/v1/endpoints/metadata_router.py) gets year bounds from `CorpusLoader`, filter lists from `MetadataService`, and speakers from `SearchService`.

---

## Synchronous KWIC Flow (Deprecated)

**Status**: Deprecated compatibility route. Use `POST /v1/tools/kwic/query` for ticketed results.

### Sequence: synchronous KWIC (single request, cut-off enforced)

```mermaid
sequenceDiagram
    title Synchronous KWIC Flow (Deprecated)

    actor Client
    participant API as API<br/>(deprecated_endpoints)
    participant KS as KWICService
    participant Mapper as mappers
    participant CWB as CWB Corpus<br/>(ccc / CQP)
    participant SpeechIndex as Prebuilt Speech Index<br/>(CorpusLoader)

    Client->>API: GET /v1/tools/kwic/{search}

    API->>API: get_cwb_corpus() → ccc.Corpus instance
    API->>KS: get_kwic(corpus, commons, keywords, lemmatized, cut_off=200000)

    KS->>Mapper: kwic_request_to_CQP_opts(commons, keywords, lemmatized)
    Mapper-->>KS: CQP opts

    KS->>CWB: execute CQP query
    CWB-->>KS: concordance DataFrame

    KS->>SpeechIndex: Join speech metadata by speech_id
    SpeechIndex-->>KS: enriched KWIC DataFrame

    KS-->>API: KWIC DataFrame
    API->>Mapper: kwic_to_api_model(df)
    Mapper-->>API: KeywordInContextResult schema
    API-->>Client: 200 KeywordInContextResult

    Note over API,KS: The route passes cut_off to the service<br/>and returns the result in one response
```

---

## ResultStore Artifact Layout

[`ResultStore`](../api_swedeb/api/services/result_store.py) keeps query and archive files under `cache.root_dir`. Ticket metadata lives in Redis when configured, or in memory otherwise. DataFrame and sorted-position caches are local to each process and keyed by artifact version.

### Component: ResultStore storage structure

```mermaid
flowchart LR
    store["ResultStore"] --> state{"Ticket metadata"}
    state -->|Backend configured| redis["TicketStateStore in Redis"]
    state -->|Otherwise| memory["In-process ticket map"]
    store --> cache["Local page caches"]
    store --> disk["cache.root_dir"]

    disk -->|KWIC partial| shards["{ticket_id}/shard_NNNN.feather"]
    disk -->|N-gram snapshot| aggregate["{ticket_id}/current_aggregate.feather"]
    disk -->|Final query| result["{ticket_id}.feather"]
    disk -->|Completed export| archive["archives/{archive_ticket_id}.{suffix}"]

    classDef service fill:#e8eff7,stroke:#70889f,color:#243447;
    classDef storage fill:#e7f2e9,stroke:#678a72,color:#203327;
    class store,state,cache service;
    class redis,memory,disk,shards,aggregate,result,archive storage;
```

Final query files are published by replacing a temporary file. KWIC removes its shard directory after merging. N-grams write the final result separately; the snapshot directory is removed during ticket cleanup.

---

## Frontend Store Dependencies

Arrows point from the Pinia store that calls a dependency to the store or module it uses. The labels group API calls by purpose rather than listing every route.

### Component: Pinia store graph and API ownership

```mermaid
flowchart LR
    subgraph Shared["Shared / cross-cutting"]
        metaStore["metaDataStore<br/>Metadata and selected filters"]
        ticketPolling["ticketPolling<br/>Polling and backoff helpers"]
        downloadStore["downloadDataStore<br/>File saving and speech ZIP helpers"]
    end

    subgraph Tools["Tool stores"]
        kwicStore["kwicDataStore<br/>KWIC tickets and exports"]
        speechesStore["speechesDataStore<br/>Speech tickets, text, and exports"]
        wtStore["wordTrendsDataStore<br/>Chart and speech tickets"]
        ngramStore["nGramDataStore<br/>N-gram tickets and exports"]
        innerStore["innerNGramDataStore<br/>KWIC drill-down and speech export"]
    end

    kwicStore & speechesStore & wtStore & ngramStore & innerStore --> metaStore
    kwicStore & speechesStore & wtStore & ngramStore & innerStore --> downloadStore
    kwicStore & speechesStore & wtStore & ngramStore & innerStore --> ticketPolling
    downloadStore --> metaStore
    downloadStore --> ticketPolling

    classDef shared fill:#e7f2e9,stroke:#678a72,color:#203327;
    classDef tool fill:#e8eff7,stroke:#70889f,color:#243447;
    class metaStore,ticketPolling,downloadStore shared;
    class kwicStore,speechesStore,wtStore,ngramStore,innerStore tool;
```

`DownloadRetrievalPage.vue` calls `/v1/downloads` directly and uses `downloadDataStore` to save the response. It does not depend on the originating tool store.
