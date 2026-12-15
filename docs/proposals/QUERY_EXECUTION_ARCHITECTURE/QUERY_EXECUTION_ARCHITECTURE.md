# Query Execution Architecture for KWIC and N-Gram

## Status

- Proposed feature / change request
- Scope: how KWIC and N-gram queries are admitted, executed, scheduled, reused and measured
- Goal: make query cost predictable and bounded, so that one user's query cannot degrade the service for others, without relying only on worker limits
- This is the only open proposal for query execution. It takes over the work that [Isolate and Bound N-Gram Ticket Execution](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md) left open: measuring the contained system and deciding on fair N-gram scheduling (section 7).

Related documents:

- [Isolate and Bound N-Gram Ticket Execution](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md): the hang fix and the short-term containment, both deployed. Its [investigation notes](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION_INVESTIGATION.md) hold the incident evidence.
- [Multiuser Usage Assessment](../done/MULTIUSER_USAGE_ASSESSMENT.md): ticket-state and multi-process correctness work, already done.
- [Internal Ticket Diagnostics Endpoint](../future/TICKET_DIAGNOSTICS_ENDPOINT.md): related diagnostics work.

## Summary

The containment work stops one N-gram ticket from blocking KWIC, and it is deployed. It does not change the underlying model: every query is computed from scratch with CQP and pandas, with no estimate of its cost, no reuse of identical results, and no shared CPU budget. N-gram tickets also still run one at a time, so a long one delays every N-gram ticket behind it. As long as that model stays, the service's capacity depends on which words users happen to search for.

Recommendation:

1. Measure where the time goes, starting with targeted profiling of the N-gram path, now a separate proposal, [Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md). Record per-query costs service-wide only once a narrower design is agreed.
2. Admit queries by estimated cost, and send them to cheap or expensive execution accordingly. This is now a separate proposal, [Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md).
3. Share one computation between identical queries submitted close together, such as a user resubmitting or a class searching for the same word.
4. Set one CPU and process budget for the host.
5. Choose the N-gram execution method from measurements, starting with the remaining costs of the current pandas path.
6. Run the production execution path in development and tests.
7. Measure N-gram queue waits under representative load, and decide from them whether a fair N-gram scheduler is needed.

KWIC stays on on-demand CQP. N-gram is the tool whose execution method changes.

## Problem

These facts were verified against the code at commit `28fb750`, unless they are marked as assumptions. Changes delivered since then are listed at the end of this section.

**No cost model.** A query's cost is unknown until it has run. `/kwic/estimate` and `/ngrams/estimate` return DTM-based hit estimates, but only the frontend reads them. The server admits every query, and `max_pending_jobs: 8` limits how many tickets are pending, not how expensive they are.

**N-gram counting is done in pandas.** For each year range, an N-gram ticket:

- runs a CQP query;
- dumps the full concordance;
- splits each window with `DataFrame.iterrows()`;
- groups, joins and re-splits comma-separated document-ID strings;
- merges each shard into the whole running aggregate and writes the whole aggregate to feather again.

Cost grows with hit count, and again with shard count. For frequent words the result is the same every time, but it is computed again for every request.

**No result reuse.** `ResultStore.create_ticket` creates a new ticket for every submission. Nothing looks up an existing ready, or still running, ticket for the same query and corpus version. A user who submits the same search twice, or a class that searches for the same word, pays the full cost each time.

**No overall resource budget.** Parallelism is configured at three independent levels:

- the API: one uvicorn process, with blocking work inside `async def` handlers;
- Celery workers: concurrency 4 on the default queue and 1 on `multiprocessing`;
- per-ticket process pools: all CPUs for N-gram, `kwic.num_processes` (default 8) for KWIC.

No single setting says how many cores each tool may use, so overload depends on which tickets happen to run together.

**Development and tests do not run the production path.** `development.celery_enabled` switches between a single-process path inside the API and a multiprocess path inside a worker. `tests/config.yml` sets it to `false`, and no test imports `api_swedeb/core/n_grams/multiprocess.py`. The code that failed in production on 2026-11-12 has no direct test coverage.

**No query-level measurements.** No record is kept of query terms, hit counts, durations, shard timings or repeat rates. The incident analysis could not tell whether the stuck job was computing or hung, and nothing shows which queries are expensive or how often they repeat.

**N-gram tickets still run one at a time.** Containment gave N-gram its own worker with Celery concurrency 1. On 2026-11-29, before containment, a 3-second N-gram ticket waited about 18 minutes behind a 1079-second one. How often this happens on the contained system has not been measured.

### Delivered since `28fb750`

- **Hang fix and containment** ([isolation proposal](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md)): #405, then #423, #427, #431 and #435, validated in production on 2026-11-30. KWIC and N-gram have separate queues and workers with a prefetch of one, `ngrams.num_processes: 8` and `ngrams.num_shards: 32` cap each N-gram ticket, a stall timeout and a hard ceiling end stuck tickets, `ProcessPoolExecutor` with `forkserver` fails a ticket when a child dies, and blocking route handlers run in the thread pool.
- **Cheaper N-gram merging:** #417 merges shards without re-splitting document lists and throttles partial writes to `ngrams.partial_write_interval_seconds` (5). #464 merges only when the aggregate is written.
- **Cheaper counting:** #456 replaced the pandas sliding n-gram compilation with dictionary aggregation. The `iterrows()` walk described above is gone.
- **Even year shards:** #461 spreads leftover years over the first shards. Before, the last of 32 shards covered 1991–2022 alone.
- **Serving large results:** #467 runs the ticket cleanup off the event loop and reads n-gram artifacts with Arrow-backed strings. #471 lets page requests leave out speech IDs; the first page of `och` went from 21.9 MB to about 1 KB.

For `och` (width 3, all years, 8,444,696 n-grams) on production, the ticket took 276.6 s before #461, 208.2 s after it and about 110 s after #464. The shard loop now takes about 85 s of that. A local breakdown after #464 still puts about 47 s in merging, 21 s in reading the aggregate for partial writes, 13 s in writing and 9 s in the final merge, all in the parent process ([#463](https://github.com/humlab-swedeb/swedeb-api/issues/463)).

## Scope

- Recording per-query cost.
- Reuse of identical query results, and sharing of identical queries that are still running.
- One host resource budget for API, KWIC, N-gram and default workers.
- Choosing the N-gram execution method.
- One execution path for development, tests and production.
- Measuring N-gram queue waits and deciding on fair N-gram scheduling.

## Non-Goals

- The containment already delivered (queue split, process caps, time limits, pool-failure handling), described in [the isolation proposal](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md).
- Changing what results mean. N-gram windows, modes, counts and document lists stay the same.
- Multi-container scaling, which is covered by [the multi-container proposal](../future/MULTIUSER_PHASE3_MULTI_CONTAINER_SCALING.md).
- Replacing Celery, Redis or CWB.
- Changing how ticket state is stored. Using Redis, feather files and the Celery result backend together is a cost, but a separate decision.
- Profiling scripts for the critical paths, proposed separately in [Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md).
- Cost-based admission and routing, proposed separately in [Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md).
- Frontend redesign.

## Proposed Design

### 1. Query cost records

When each KWIC and N-gram ticket finishes, write one structured record containing:

- tool, normalized query and filters, and corpus version;
- DTM estimate and actual hit count;
- shard count and process count;
- queue wait, execution time and slowest shard;
- result row count and artifact size;
- outcome (ready, error, time limit, rejected).

Store the records so they can be aggregated, for example as JSON log lines or a Redis stream. Choose the destination during planning.

**Status: on hold.** A draft implementation is in [#453](https://github.com/humlab-swedeb/swedeb-api/pull/453) for [#452](https://github.com/humlab-swedeb/swedeb-api/issues/452). It touches 21 files across both tools and is not merged: it collects broadly before we know which numbers decide anything. Targeted profiling of the N-gram path ([Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md)) comes first. Revisit the records afterwards, limited to the fields that the admission thresholds ([Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md)) and the scheduler decision (section 7) need. The N-gram worker already logs shard count, process count and elapsed time per ticket, and the API logs n-gram status and page requests slower than 5 s.

### 2. Cost-based admission and routing

Moved to its own proposal, [Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md), which also describes a bounded expensive lane for N-gram queries and replaces the single hit limit deferred to [#451](https://github.com/humlab-swedeb/swedeb-api/issues/451).

### 3. Result reuse

Two unrelated users rarely search for the same n-gram within the same few minutes, so a long-lived result cache is not worth its cost. Reuse targets two scenarios where identical searches arrive close together:

1. **The same user resubmits.** The search seems stuck or fails in the browser, so the user submits it again or reloads the page, which loses the ticket ID. Every resubmission starts another full computation behind the first, and both now compete for the same worker. The production log of 2026-12-01 shows two N-gram tickets with the same row count (3,200) submitted 9 s apart from one client, most likely the same search twice.
2. **A class searches together.** A teacher asks a class to search for the same word, for example `och`. Twenty identical expensive tickets arrive within a minute or two and queue behind each other.

In both, the identical search is still running or has just finished. So reuse only needs to cover tickets that still exist:

- Give each query a key: tool, normalized request, filters, and corpus and metadata versions.
- If a pending or partial ticket with the same key exists, return that ticket instead of starting a second computation. The client polls and pages it as usual.
- If a ready ticket with the same key exists, return it. Do not compute again.

For the first scenario, the frontend could also keep the ticket ID across a reload, for example in the URL. That helps, but it does not cover a second tab or a resubmitted search, so the server-side key is still needed.

This needs a key-to-ticket index in the shared ticket state, removed when the ticket expires. Reuse adds no lifetime of its own: a shared ticket lives under the current TTL rules, and each client's page requests extend it as they do now, up to `max_absolute_lifetime_seconds: 3600`.

Sharing also protects the expensive lane in [Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md): a class searching for `och` becomes one pending ticket instead of twenty. Shared tickets must not be cancelled or deleted on one client's behalf while others use them.

### 4. Host resource budget

Add one configuration section that splits the host's cores between the API, the default worker, KWIC and N-gram. Derive each worker's Celery concurrency and per-ticket pool size from it, and fail at startup if the configured values add up to more than the budget. Deployment files must state the budget they assume.

### 5. N-gram execution method

Run a time-boxed spike that compares the options on the production corpus. The spike must record query time and peak memory for each option.

- **A. Optimized on-demand pandas.** Keep the CQP dump, but vectorize the n-gram split, merge the shards once at the end, and split shards by token volume rather than by equal numbers of years. Smallest change. Cost still grows with hit count. Largely delivered (see Delivered since `28fb750`); what remains is the parent-process cost in [#463](https://github.com/humlab-swedeb/swedeb-api/issues/463) and balancing shards by token volume instead of years.
- **B. Precomputed N-gram tables.** Rejected; see [Alternatives Considered](#precomputed-n-gram-tables-option-b).
- **C. Native CWB counting.** Count N-grams with `cwb-scan-corpus` (included in CWB 3.5) instead of dumping concordances into pandas. Its cost is one full corpus scan per keyword offset, whatever the word's frequency. See the results below.

- **D. A closer look at `cwb-ccc`.** `query_keyword_windows` gets its windows through `ccc`'s CQP query and concordance, which writes results to disk and builds them as pandas frames before any counting starts. Profile that path for a frequent word ([Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md)). If formatting or transfer dominates, call CQP or the CWB tools more directly for the columns the n-gram path needs.
- **E. Counting and merging in Polars.** Polars runs group-bys and joins in parallel native code and could replace the pandas aggregation in the children and the merge in the parent. It is a larger change and a new dependency. Consider it once profiling shows that pandas work, not CQP, dominates the remaining cost.

Recommendation: finish A, guided by profiling, because it is cheap and bounds the worst cost of the current code. Profile the `ccc` path (D) before deciding where to go next. Adopt C or E only if measurements show that it fits memory limits and returns the same results as the current code for a reference query set. They are alternatives, not combined.

#### Option C: first results (2026-11-28)

These runs predate the changes listed under Delivered since `28fb750`. They explain why the merge was worth fixing, not where the current worker spends its time.

[`scripts/spike_ngram_scan_corpus.py`](../../../scripts/spike_ngram_scan_corpus.py) builds `cwb-scan-corpus` keys from the same CQP options that the N-gram ticket service uses:

- one scan per keyword offset, with the scans for one query run in parallel;
- the query tokens and the metadata filters as constraint keys;
- `speech_id` at the first query token.

It then compares each n-gram, its count and its document set with `compute.n_grams`. The run used the local `v1.4.1` corpus (503 million tokens) on a development machine with 32 CPUs. This was not a controlled benchmark.

**The scan can reproduce the current logic.** The reference set covered:

- all three modes;
- widths 2, 3 and 5;
- `word` and `lemma`;
- a two-word phrase;
- regex alternation;
- a year filter;
- a combined party and gender filter.

In 9 of the 10 cases, every n-gram, count and document set was identical. In the 10th (`rösträtt`, n=5), 10 of 69,120 n-grams differed. All of them involve the corpus token `. . .`, which contains spaces. The current code joins the window into a string and splits it again on whitespace, which breaks such tokens apart. The scan keeps them whole. This is a defect in the current code, not a limit of the scan.

**For the queries tested, the scan is much slower.** Each scan reads the whole corpus, so a query costs 20–213 s, depending on the number of offsets, the number of keys and how busy the machine is. The current code took 0.6–2.6 s for the same queries. Two earlier runs with a single scan each took 43 s for `demokrati` and 63 s for `och`, one of the most frequent words, so the scan cost grows little with word frequency.

**Two semantic points carry over.**

- `ccc` does not break the context at speech boundaries, so the current n-grams can cross from one speech into the next. The scan reproduces this by running without `-w speech`. With `-w speech`, it would keep each n-gram within one speech, if that change is wanted. Since #475 the current code keeps n-grams within one speech, so a scan would need `-w speech` to match it.
- The year filter (`?year_year` constraint) and the party and gender filters (`?speech_*` constraints) gave the same results as CQP's criteria.

**Frequent word (`och`, n=2, sliding, no filters).** This is the case option C is meant for. The query has 20.8 million keyword windows and gives 683,845 n-grams.

| | Time | Result |
|---|---|---|
| Current code, one process, full year range | 329 s | reference |
| Scan, two offsets in parallel | 184 s | identical, except 6 n-grams involving `. . .` |

Peak memory for the whole run was 9.6 GB.

What this shows:

- **For the most frequent word, the scan is only about 1.8 times faster.** That is too small a gain on its own to justify a second execution path.
- **One process on the full corpus finishes in minutes, not hours.** The current per-shard compute alone does not explain the hours-long run in the 2026-11-12 incident. The multiprocess path adds overhead: one shard per CPU, a full aggregate merge and a full feather write after every shard. A hung pool is also possible (see [the isolation proposal](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md)). Both are more likely causes than the n-gram computation itself. This is an inference from one run on a development machine, not a measurement of production.

**The multiprocess ticket path on the same query** (`execute_ngrams_multiprocess` with 32 processes). Its per-shard callback does what the ticket service does: it writes the full running aggregate as an lz4 feather file. The Redis ticket-state updates were left out.

| | Time |
|---|---|
| Single process (from above) | 321 s |
| Multiprocess, 32 processes, total | 210 s |
| of which: merging shard results in the parent | 169 s (81 %) |
| of which: writing the aggregate after each shard | 21 s (10 %) |

The result was identical to the single-process result.

- **The serial merge in the parent process is the bottleneck.** 32 processes give only a 1.5 times speed-up over one process. The first shard result arrived after 18 s. Near the end, results arrived about 12 s apart, which is the time it takes to merge one shard into an aggregate of about 600,000 rows and write it. The children had probably finished long before, and their results were waiting for the parent. The arrival times were recorded, but not when each child finished.
- **The equal-year shards are uneven.** The shards for recent decades arrived last. That fits the expectation that later years contain more text, but the time between a shard being sent and its result arriving also includes waiting for the parent.
- **The path took minutes, not hours,** on a development machine with 32 CPUs. The production outages are not caused by computation. Their cause has since been confirmed: an exception inside the pool block makes `pool.terminate()` wait forever for children that swallow SIGTERM through Celery's inherited handler. See Root cause in [the isolation proposal](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md#root-cause-confirmed-2026-11-28).

**Not yet measured:**

- wider n-grams (n=3 to n=5) for frequent words;
- peak memory per pool child for frequent words, compared with the production container limits;
- scans limited with `-R`, or split with `-s` and `-e`.

On this evidence, option C should not be pursued for now. Option A should start with the merge: collect the shard results and merge them once, or merge them in a tree, instead of merging every shard into the whole running aggregate. Write partial aggregates less often. These two changes address 91 % of the measured multiprocess time. Both have since been done in part (#417, #464).

KWIC stays on on-demand CQP. It returns individual hits, which do not need aggregating and are already paged. Reuse and [Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md) cover its expensive cases.

### 6. One execution path

Remove the single-process N-gram and KWIC paths behind `development.celery_enabled`. Development and tests run the same ticket pipeline as production, either through Celery eager mode or through an in-process executor that calls the same service code and multiprocess helpers. Tests cover shard splitting, merging, partial aggregates and failure handling. Unit tests now cover the N-gram orchestrator with a replaced shard executor; a worker-backed test through the real executor is still missing.

### 7. Fair N-gram scheduling

Containment bounds how long one ticket can hold the N-gram worker, but tickets still run one after another. Measure N-gram queue wait, task duration, CPU, memory and process counts under representative load, and review the process cap, stall timeout and hard ceiling against them. If queue waits are still too long, replace the per-ticket process pool with a scheduler that:

- enforces global and per-ticket work limits;
- lets other tickets make progress while a large ticket runs;
- keeps per-ticket shard progress and merges aggregate updates safely;
- supports deadlines, cancellation and cleanup; and
- applies backpressure when capacity is full.

Choose the mechanism, for example separately scheduled shard tasks, during planning. Do not raise Celery concurrency without counting each task's child processes. Faster execution (section 5) and result reuse (section 3) both shorten queue waits, so measure again after them before deciding.

## Alternatives Considered

### Scale out instead of changing the model

More hosts or workers raise capacity, but expensive queries still cost the same and can still use up any fixed capacity. Scaling is also out of scope here.

### Containment only

Worker limits and time limits stop one query from blocking others, but expensive queries then fail or wait instead of completing, and repeated queries still pay the full cost. Containment is necessary but not enough.

### Precomputed N-gram tables (option B)

Build N-gram counts with per-speech breakdowns offline in `api_swedeb/workflows/`, the same way the DTM and bootstrap corpus are built, and answer queries by looking up the keyword and filtering by metadata.

Rejected, because the tables would be about as large as the corpus for every width supported. Estimate from a random 4 % sample of `v1.4.1` speeches (41,218 speeches, 19.8 million tokens, split into words and punctuation as an approximation of CWB tokens), scaled to the full 503 million tokens:

| Width | Rows (n-gram, speech, count) | Rows per token | Distinct n-grams |
|---|---|---|---|
| 1 | ~232 M | 0.46 | ~2 M |
| 2 | ~440 M | 0.87 | ~36 M |
| 3 | ~485 M | 0.96 | ~152 M |
| 5 | ~497 M | 0.99 | ~408 M |
| 10 | ~494 M | 0.98 | about the row count |
| 20 | ~483 M | 0.96 | about the row count |

- **Little to aggregate.** From width 3 on, 96–99 % of the n-grams in a speech occur once in it, so a table holds about one row per token.
- **Size.** Uncompressed and for `word` only, one width needs about 12 GB at width 3 and 35 GB at width 5: the rows, the n-gram strings, and a keyword index that lists each n-gram under each of its words for sliding mode. The UI accepts widths 1 to 20, which comes to roughly 0.5–1 TB, twice that with `lemma`, rebuilt for every corpus release.
- **No gain for the expensive case.** CWB already finds a word's positions directly. For a frequent word the cost is the size of the result, which precomputing does not shrink: `och` at width 3 is still 8.4 million n-grams to merge and page.
- **Speech boundaries.** Per-speech tables would keep n-grams within one speech, which since #475 the current code also does.

A narrower variant, limited to the most frequent words at widths 2 and 3, would be on the order of the corpus rather than many times it (about 60 million rows for `och` at width 3). It is close to result reuse (section 3) keyed so that metadata filters still work, and should be considered as part of that if reuse alone is not enough.

## Risks And Tradeoffs

- Result reuse adds a key-to-ticket index that must stay in step with ticket expiry. Keys must include the corpus and metadata versions, and two requests must only share a key when their results would be identical.
- Option C scans the whole corpus for every query, so it costs tens of seconds to minutes even for rare words. It only pays off for frequent words, and it needs routing by cost ([Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md)). For frequent words, the per-speech output can be millions of rows, so the `documents` lists in the API result may cost more than the counting does.
- Removing the single-process path makes local development need either Celery or the in-process executor, which is a small setup cost.
- A fair scheduler adds coordination complexity. Concurrent shard completions must not corrupt or lose aggregate updates.
- CQP calls must not share a `cwb-ccc` data directory across threads or processes. `ccc` caches results in a `shelve` (dbm) file in the corpus `data_dir`, and dbm files do not support concurrent writers. Pool children get their own directory; the deprecated endpoints still use the shared one and stay `async def` for that reason. Any new CQP path (options D and E, a scheduler) must keep this rule.
- Query cost records contain search terms. Retention and access must follow the project's privacy rules. Who owns these rules is TBD.

## Testing And Validation

- Cost records exist for every finished, failed and rejected ticket, and contain the listed fields.
- Reuse tests: a query submitted while an identical one runs gets the running ticket; one submitted after it finished, while the ticket still exists, gets the ready ticket; neither starts a computation. After the ticket expires, the same query starts a new one. Queries that differ in any filter or in width get separate tickets.
- Budget tests: startup fails when the configured concurrency and pool sizes add up to more than the budget.
- Results under any new N-gram method match the current code for a reference query set that covers widths, modes, filters and frequent and rare words.
- The test suite runs the multiprocess N-gram and KWIC paths.
- A load test with a recorded query mix shows bounded CPU and process use, and acceptable KWIC latency, while expensive N-gram queries run.
- For a scheduler, submit several N-gram tickets, one of them deliberately slow, and check bounded resource use and progress for the others.

## Acceptance Criteria

- `P-AC-1`: Every KWIC and N-gram ticket produces one cost record with the fields agreed when the records are taken off hold.
- `P-AC-2`: Moved to [Cost-Based Admission and Routing](../QUERY_COST_ADMISSION.md).
- `P-AC-3`: An identical query, by key, returns an existing ready result or attaches to a pending one, without starting a second computation.
- `P-AC-4`: Worker concurrency and pool sizes are derived from one budget setting, and startup fails when they exceed it.
- `P-AC-5`: The N-gram execution method is chosen from the spike, using measured query time and peak memory, and returns the same results as the current code for the reference query set.
- `P-AC-6`: Development and tests run the same multiprocess execution path as production, and the test suite covers it.
- `P-AC-7`: Under the recorded query mix, KWIC latency and host CPU and process use stay within targets set in planning, while expensive N-gram queries run.
- `P-AC-8`: Moved to [Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md).
- `P-AC-9`: N-gram queue wait, task duration, CPU, memory and process counts are recorded under representative load, and a scheduler decision is recorded with those measurements. If a scheduler is approved, it bounds global and per-ticket N-gram work, and other accepted N-gram tickets keep making progress while a large ticket runs.

## Planning Handoff

- **Confirmed decisions:** targeted profiling ([Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md)) comes first and service-wide cost records are on hold; identical queries share a live ticket by query key; one host budget is configured; KWIC stays on on-demand CQP; option A is adopted and mostly delivered; C or E is adopted only after measurements; one execution path for all environments; the scheduler is decided from measured queue waits.
- **Rejected for now:** scaling out as the fix; containment as the whole fix; precomputed N-gram tables (option B); merging #453 as it stands; raising Celery concurrency without counting child processes.
- **Constraints to preserve:** result semantics and ticket API contracts; the separation between offline builds in `workflows/` and runtime code; the corpus and metadata version rules in `config/config.yml`.
- **Expected validation:** reference-query result parity for N-gram changes, with each change measured using the profiling scripts; reuse without recomputation; budget enforcement at startup; load test against a recorded query mix; measured queue waits before the scheduler decision.
- **Open questions:** see Open Questions, each with the phase that must resolve it.

## Recommended Delivery Order

1. Done: [containment](../done/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md), and most of option A.
2. Profile the N-gram ticket path, including the `ccc` concordance path (option D), with the scripts from [Reusable Profiling Scripts for Critical Query Paths](../PROFILING_CRITICAL_PATHS.md). Finish option A where the profile points, starting with [#463](https://github.com/humlab-swedeb/swedeb-api/issues/463).
3. One execution path and a worker-backed test.
4. Result reuse and the host budget. Neither depends on the data.
5. Measure N-gram queue waits under representative load, then decide on the scheduler.
6. Narrowed cost records, if the admission thresholds or the scheduler decision need them.
7. Option C or E, if measurements chose one.

## Open Questions

1. Which fields do cost records need, where should they be stored, and how long should they be kept, given that they contain search terms? Resolve before step 6.
2. How much memory does each pool child use for frequent and wide queries, and does that fit the production host? Resolve with the profiling in step 2.
3. What KWIC latency and host-use targets apply under load? Resolve before the load test.
4. Should multi-word tokens such as `. . .` be kept whole? Resolve before any change that alters results. (Whether n-grams may cross speech boundaries is decided: since #475 they stay within one speech.)
5. What query mix and submission rate represent production load? Resolve before step 5.

## Final Recommendation

Treat query cost as a design input, not something only measured after an incident. Containment is in place, so start by profiling the N-gram path and finishing the remaining parts of option A it points to. Keep #453 on hold until a narrower set of cost records is agreed. Let measurements decide on result reuse, fair scheduling, and whether N-gram moves to native CWB counting or Polars.
