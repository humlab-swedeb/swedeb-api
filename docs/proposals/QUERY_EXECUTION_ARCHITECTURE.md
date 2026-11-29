# Query Execution Architecture for KWIC and N-Gram

## Status

- Proposed feature / change request
- Scope: how KWIC and N-gram queries are admitted, executed, reused and measured
- Goal: make query cost predictable and bounded, so that one user's query cannot degrade the service for others, without relying only on worker limits

Related documents:

- [Isolate and Bound N-Gram Ticket Execution](./NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md): short-term containment. This proposal assumes it ships first.
- [Multiuser Usage Assessment](./done/MULTIUSER_USAGE_ASSESSMENT.md): ticket-state and multi-process correctness work, already done.
- [Internal Ticket Diagnostics Endpoint](./future/TICKET_DIAGNOSTICS_ENDPOINT.md): related diagnostics work.

## Summary

The containment proposal stops one N-gram ticket from blocking KWIC. It does not change the underlying model: every query is computed from scratch with CQP and pandas, with no estimate of its cost, no reuse of identical results, and no shared CPU budget. As long as that model stays, the service's capacity depends on which words users happen to search for.

Recommendation:

1. Record the cost of every query, so later decisions use data.
2. Admit queries by estimated cost, and send them to cheap or expensive execution accordingly.
3. Reuse results for identical queries.
4. Set one CPU and process budget for the host.
5. Choose a new N-gram execution method, based on a measured spike that compares three options.
6. Run the production execution path in development and tests.

KWIC stays on on-demand CQP. N-gram is the tool whose execution method changes.

## Problem

These facts were verified against the code at commit `28fb750`, unless they are marked as assumptions.

**No cost model.** A query's cost is unknown until it has run. `/kwic/estimate` and `/ngrams/estimate` return DTM-based hit estimates, but only the frontend reads them. The server admits every query, and `max_pending_jobs: 8` limits how many tickets are pending, not how expensive they are.

**N-gram counting is done in pandas.** For each year range, an N-gram ticket:

- runs a CQP query;
- dumps the full concordance;
- splits each window with `DataFrame.iterrows()`;
- groups, joins and re-splits comma-separated document-ID strings;
- merges each shard into the whole running aggregate and writes the whole aggregate to feather again.

Cost grows with hit count, and again with shard count. For frequent words the result is the same every time, but it is computed again for every request.

**No result reuse.** `ResultStore.create_ticket` creates a new ticket for every submission. Nothing looks up an existing ready, or still running, ticket for the same query and corpus version. Two users who search for the same word each pay the full cost.

**No overall resource budget.** Parallelism is configured at three independent levels:

- the API: one uvicorn process, with blocking work inside `async def` handlers;
- Celery workers: concurrency 4 on the default queue and 1 on `multiprocessing`;
- per-ticket process pools: all CPUs for N-gram, `kwic.num_processes` (default 8) for KWIC.

No single setting says how many cores each tool may use, so overload depends on which tickets happen to run together.

**Development and tests do not run the production path.** `development.celery_enabled` switches between a single-process path inside the API and a multiprocess path inside a worker. `tests/config.yml` sets it to `false`, and no test imports `api_swedeb/core/n_grams/multiprocess.py`. The code that failed in production on 2026-11-12 has no direct test coverage.

**No query-level measurements.** No record is kept of query terms, hit counts, durations, shard timings or repeat rates. The incident analysis could not tell whether the stuck job was computing or hung, and nothing shows which queries are expensive or how often they repeat.

## Scope

- Recording per-query cost.
- Cost-based admission and routing.
- Reuse of identical query results, and sharing of identical queries that are still running.
- One host resource budget for API, KWIC, N-gram and default workers.
- Choosing the N-gram execution method.
- One execution path for development, tests and production.

## Non-Goals

- Short-term containment (queue split, process caps, time limits, pool-failure handling), which is covered by [the containment proposal](./NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md).
- Changing what results mean. N-gram windows, modes, counts and document lists stay the same.
- Multi-container scaling, which is covered by [the multi-container proposal](./future/MULTIUSER_PHASE3_MULTI_CONTAINER_SCALING.md).
- Replacing Celery, Redis or CWB.
- Changing how ticket state is stored. Using Redis, feather files and the Celery result backend together is a cost, but a separate decision.
- Frontend redesign beyond showing admission responses.

## Proposed Design

### 1. Query cost records

When each KWIC and N-gram ticket finishes, write one structured record containing:

- tool, normalized query and filters, and corpus version;
- DTM estimate and actual hit count;
- shard count and process count;
- queue wait, execution time and slowest shard;
- result row count and artifact size;
- outcome (ready, error, time limit, rejected).

Store the records so they can be aggregated, for example as JSON log lines or a Redis stream. Choose the destination during planning. This comes first, because the thresholds and options below depend on it.

### 2. Cost-based admission and routing

Use the existing DTM estimate at submit time to place each query in a cost class:

- **cheap**: run on demand as now;
- **expensive**: run on demand on a bounded expensive lane, or from precomputed data if option B below is adopted;
- **too expensive**: reject with a client error that explains how to narrow the query.

Set the class thresholds from the query cost records. The estimate counts single tokens only, so phrase queries need a rule, for example the rarest token as an upper bound. The containment proposal adds a single hit limit. This design replaces it with classes.

### 3. Result reuse

Give each query a key: tool, normalized request, filters and corpus version.

- If a ready ticket with the same key exists, serve its artifact. Do not compute again.
- If a ticket with the same key is still pending, attach the new request to it instead of starting a second computation.

This needs a key-to-ticket index in the shared ticket state and a rule for how long reused artifacts live. The current ticket TTL rules, including `max_absolute_lifetime_seconds: 3600`, set the starting point.

### 4. Host resource budget

Add one configuration section that splits the host's cores between the API, the default worker, KWIC and N-gram. Derive each worker's Celery concurrency and per-ticket pool size from it, and fail at startup if the configured values add up to more than the budget. Deployment files must state the budget they assume.

### 5. N-gram execution method

Run a time-boxed spike that compares three options on the production corpus. The spike must record size, build time and query time for each option.

- **A. Optimized on-demand pandas.** Keep the CQP dump, but vectorize the n-gram split, merge the shards once at the end, and split shards by token volume rather than by equal numbers of years. Smallest change. Cost still grows with hit count.
- **B. Precomputed N-gram tables.** Build N-gram counts with per-document or per-year breakdowns offline in `api_swedeb/workflows/`, the same way the DTM and bootstrap corpus are built. At query time, look up the keyword and filter by metadata. This would make most queries a lookup, but table size for the supported widths is unknown and could be very large.
- **C. Native CWB counting.** Count N-grams with `cwb-scan-corpus` (included in CWB 3.5) instead of dumping concordances into pandas. Its cost is one full corpus scan per keyword offset, whatever the word's frequency. See the results below.

Recommendation: adopt A in any case, because it is cheap and bounds the worst cost of the current code. Adopt B or C only if the spike shows that it fits storage and build-time limits and returns the same results as the current code for a reference query set. They are alternatives, not combined.

#### Option C: first results (2026-11-28)

[`scripts/spike_ngram_scan_corpus.py`](../../scripts/spike_ngram_scan_corpus.py) builds `cwb-scan-corpus` keys from the same CQP options that the N-gram ticket service uses:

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

- `ccc` does not break the context at speech boundaries, so the current n-grams can cross from one speech into the next. The scan reproduces this by running without `-w speech`. With `-w speech`, it would keep each n-gram within one speech, if that change is wanted.
- The year filter (`?year_year` constraint) and the party and gender filters (`?speech_*` constraints) gave the same results as CQP's criteria.

**Frequent word (`och`, n=2, sliding, no filters).** This is the case option C is meant for. The query has 20.8 million keyword windows and gives 683,845 n-grams.

| | Time | Result |
|---|---|---|
| Current code, one process, full year range | 329 s | reference |
| Scan, two offsets in parallel | 184 s | identical, except 6 n-grams involving `. . .` |

Peak memory for the whole run was 9.6 GB.

What this shows:

- **For the most frequent word, the scan is only about 1.8 times faster.** That is too small a gain on its own to justify a second execution path.
- **One process on the full corpus finishes in minutes, not hours.** The current per-shard compute alone does not explain the hours-long run in the 2026-11-12 incident. The multiprocess path adds overhead: one shard per CPU, a full aggregate merge and a full feather write after every shard. A hung pool is also possible (see [the containment proposal](./NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md)). Both are more likely causes than the n-gram computation itself. This is an inference from one run on a development machine, not a measurement of production.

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
- **The path took minutes, not hours,** on a development machine with 32 CPUs. The production outages are not caused by computation. Their cause has since been confirmed: an exception inside the pool block makes `pool.terminate()` wait forever for children that swallow SIGTERM through Celery's inherited handler. See Root cause in [the containment proposal](./NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md#root-cause-confirmed-2026-11-28).

**Not yet measured:**

- wider n-grams (n=3 to n=5) for frequent words;
- peak memory per pool child for frequent words, compared with the production container limits;
- scans limited with `-R`, or split with `-s` and `-e`.

On this evidence, option C should not be pursued for now. Option A should start with the merge: collect the shard results and merge them once, or merge them in a tree, instead of merging every shard into the whole running aggregate. Write partial aggregates less often. These two changes address 91 % of the measured multiprocess time.

KWIC stays on on-demand CQP. It returns individual hits, which do not need aggregating and are already paged. Admission and reuse cover its expensive cases.

### 6. One execution path

Remove the single-process N-gram and KWIC paths behind `development.celery_enabled`. Development and tests run the same ticket pipeline as production, either through Celery eager mode or through an in-process executor that calls the same service code and multiprocess helpers. Tests cover shard splitting, merging, partial aggregates and failure handling.

## Alternatives Considered

### Scale out instead of changing the model

More hosts or workers raise capacity, but expensive queries still cost the same and can still use up any fixed capacity. Scaling is also out of scope here.

### Containment only

Worker limits and time limits stop one query from blocking others, but expensive queries then fail or wait instead of completing, and repeated queries still pay the full cost. Containment is necessary but not enough.

### Precompute everything without measuring

Committing to precomputed tables before the spike risks building a large offline pipeline for queries that turn out to be rare. The spike and cost records decide.

## Risks And Tradeoffs

- Cost classes reject or delay some queries that succeed today. Users need a clear message and a way to narrow the query.
- Result reuse adds cache invalidation rules. Keys must include the corpus and metadata versions.
- Option B adds an offline build step, storage, and version coupling with the corpus. Its tables must be rebuilt for every corpus release.
- Option C scans the whole corpus for every query, so it costs tens of seconds to minutes even for rare words. It only pays off for frequent words, and it needs routing by cost class. For frequent words, the per-speech output can be millions of rows, so the `documents` lists in the API result may cost more than the counting does.
- Removing the single-process path makes local development need either Celery or the in-process executor, which is a small setup cost.
- Query cost records contain search terms. Retention and access must follow the project's privacy rules. Who owns these rules is TBD.

## Testing And Validation

- Cost records exist for every finished, failed and rejected ticket, and contain the listed fields.
- Admission tests: queries just below and above each threshold land in the expected class. Phrase queries follow the agreed rule.
- Reuse tests: a second identical query returns the first ticket's result without running a new computation. A query submitted while an identical one runs attaches to it.
- Budget tests: startup fails when the configured concurrency and pool sizes add up to more than the budget.
- Results under any new N-gram method match the current code for a reference query set that covers widths, modes, filters and frequent and rare words.
- The test suite runs the multiprocess N-gram and KWIC paths.
- A load test with a recorded query mix shows bounded CPU and process use, and acceptable KWIC latency, while expensive N-gram queries run.

## Acceptance Criteria

- `P-AC-1`: Every KWIC and N-gram ticket produces one cost record with the fields listed in the design.
- `P-AC-2`: Queries are assigned a cost class at submit time, and too-expensive queries are rejected with a client error before any computation starts.
- `P-AC-3`: An identical query, by key, returns an existing ready result or attaches to a pending one, without starting a second computation.
- `P-AC-4`: Worker concurrency and pool sizes are derived from one budget setting, and startup fails when they exceed it.
- `P-AC-5`: The N-gram execution method is chosen from the spike, using measured size, build time and query time, and returns the same results as the current code for the reference query set.
- `P-AC-6`: Development and tests run the same multiprocess execution path as production, and the test suite covers it.
- `P-AC-7`: Under the recorded query mix, KWIC latency and host CPU and process use stay within targets set in planning, while expensive N-gram queries run.

## Planning Handoff

- **Confirmed decisions:** cost records come first; the server performs admission using the DTM estimate; results are reused by query key; one host budget is configured; KWIC stays on on-demand CQP; option A is adopted; B or C is adopted only after the spike; one execution path for all environments.
- **Rejected for now:** scaling out as the fix; containment as the whole fix; precomputing without measurements.
- **Constraints to preserve:** result semantics and ticket API contracts, apart from new admission responses; the separation between offline builds in `workflows/` and runtime code; the corpus and metadata version rules in `config/config.yml`.
- **Expected validation:** reference-query result parity for N-gram changes; reuse without recomputation; budget enforcement at startup; load test against a recorded query mix.
- **Open questions:** see Open Questions, each with the phase that must resolve it.

## Recommended Delivery Order

1. Prerequisite: [containment](./NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION.md) ships.
2. Query cost records, then collect a few weeks of data.
3. Result reuse and the host budget. Neither depends on the data.
4. Option A for N-gram, together with one execution path and tests.
5. Spike on options B and C, then decide.
6. Cost classes, with thresholds set from the recorded data.
7. Option B or C, if the spike chose one.

## Open Questions

1. Where should cost records be stored, and how long should they be kept, given that they contain search terms? Resolve before step 2.
2. What are the cost class thresholds, and what rule applies to phrase queries? Resolve from recorded data before step 6.
3. How long should reused results live, and does reuse extend ticket lifetime? Resolve before step 3.
4. Which N-gram widths and modes must precomputed data support, and what storage and build-time limits apply? Resolve before the spike in step 5.
5. How much memory does each pool child use for frequent and wide queries, and does that fit the production container limits? This would confirm or rule out OOM kills as the cause of the hours-long run. The split between computing and merging is already measured: 81 % of the multiprocess time is the serial merge (see Option C: first results). Resolve in the spike.
6. What KWIC latency and host-use targets apply under load? Resolve before the load test.
7. Should n-grams stay able to cross speech boundaries, as the current code allows, or be limited to one speech? Should multi-word tokens such as `. . .` be kept whole? Resolve before option A or C changes the results.

## Final Recommendation

Treat query cost as a design input, not something only measured after an incident. Start by recording query costs and reusing identical results. Fix the worst costs of the current N-gram code with option A. Let measured data decide on cost classes and on whether N-gram moves to precomputed data or native CWB counting. Ship the containment proposal first, because none of this protects KWIC in the meantime.
