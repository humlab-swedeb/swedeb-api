# Phase Plan: Isolate and Bound N-Gram Ticket Execution

- Source proposal: [NGRAM_KWIC_WORKER_ISOLATION.md](./NGRAM_KWIC_WORKER_ISOLATION.md)
- Evidence: [Investigation Notes](./NGRAM_KWIC_WORKER_ISOLATION_INVESTIGATION.md)
- Task plans: [Phase 1: Containment](./NGRAM_KWIC_WORKER_ISOLATION_PHASE_1_TASK_PLAN.md)

## Summary

This plan delivers the short-term containment in the proposal in three phases. Phase 1 ships everything the proposal approves as one change except the hit limit: separate queues and workers, a prefetch of one, an N-gram process cap, task time limits, pool-failure handling, blocking handlers moved off the event loop, diagnostics and documentation. Phase 2 adds the submit-time hit limit once its threshold and phrase rule are decided. Phase 3 measures the contained system and decides whether a fair N-gram scheduler is needed.

The hang fix (#405, `P-AC-0`) is already done and is not a phase here. If Phase 3 approves the scheduler, its implementation is added to this plan as a new phase at that point.

## Problem

The confirmed hang is fixed, but the system can still block KWIC and the API. KWIC and N-gram share one solo worker slot, nothing ends a task that runs too long or loses a child, nothing rejects very large N-gram queries, and blocking work runs on the API's only event loop.

## Scope

This plan covers backend and deployment changes for `P-AC-1` to `P-AC-8`, and the measurement and decision for `P-AC-9`.

It does not cover the scheduler implementation, N-gram compute optimization, frontend changes beyond handling the new rejection, extra uvicorn workers, or multi-host scaling.

## Current Position

Verified at commit `ef6d79c`:

- `api_swedeb/celery_app.py` routes `execute_kwic_ticket` and `execute_ngrams_ticket` to the `multiprocessing` queue, and the KWIC and N-gram routers dispatch there through `get_multiprocessing_queue_name()`. `config/config.yml` has `celery.default_queue` and `celery.multiprocessing_queue`; there is no N-gram queue key.
- `docker/quadlets/multiprocessing-worker.container` runs one worker with `--pool=solo --concurrency=1 --queues=multiprocessing`. No prefetch multiplier, time limit or `acks_late` is set.
- `create_shard_pool` (`api_swedeb/core/process_pool.py`) returns `mp.Pool(..., initializer=reset_signal_handlers)`, forked from the worker. `NGramsTicketService` passes `num_processes=None`, so N-gram uses one child per CPU (32 in production). KWIC reads `kwic.num_processes` (8).
- Every handler in `kwic_router.py`, `ngrams_router.py` and `word_trends_router.py` is `async def`, including the page, estimate and word-trends endpoints that do blocking work.
- `/ngrams/estimate` exists, counts single tokens only, and is not called at submit time.
- `docs/DESIGN.md`, `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md` and `docs/DIAGRAMS.md` describe the queues; the proposal reports that the design and development guides do not match the routing.
- The pool-terminate regression test from #405 exists in `tests/regression/test_pool_terminate_regression.py`.
- No handler in the KWIC, N-gram or word-trends routers runs CQP in the API process in production; ticket submits dispatch to Celery. CQP runs in the API process in two places: the deprecated `/kwic` and `/ngrams` endpoints in `deprecated_endpoints.py`, through `get_cwb_corpus` with the shared `/tmp/ccc-*` data directory, and the development-mode `BackgroundTasks` fallback when Celery is not used.
- A large N-gram ticket slows down as it runs, because each merge rewrites the whole running aggregate. A wall-clock limit would end such legitimate queries.
- Production run on 2026-11-29, from a diagnostics capture (`scripts/capture_stuck_worker.sh`) and the worker log:
  - `och` (32 processes) succeeded in 1079 s with 8,444,696 rows. No container restarted and no OOM flag was set.
  - The next N-gram ticket waited behind it for about 18 minutes, then ran in 3.4 s. Users saw this as a stuck queue, but it was queueing, not a hang.
  - The API container used 14 GB, against 4.4 GB for the default worker. The result store's in-memory artifact cache (`cache.artifact_cache_max_entries`, 16) keys entries by ticket and shards completed, so each partial version of a large aggregate can be cached separately. Not verified as the cause.
  - About 150 zombie `sh` processes had piled up in the multiprocessing worker, because Celery ran as PID 1. Fixed separately with `RunInit=true` in the worker quadlets.
- [#416](https://github.com/humlab-swedeb/swedeb-api/issues/416) proposes a cheaper shard merge and throttled partial writes. It is independent of this plan and can ship before Phase 1.

## Phase Plan

### Phase 1: Containment

**Goal**

A running or failing N-gram ticket can no longer block KWIC tickets or other API requests, and every N-gram or KWIC ticket ends within a bounded time.

**Focus**

- N-gram queue (`celery.ngrams_queue`) in Celery routing and API dispatch; KWIC stays on `multiprocessing`.
- A dedicated N-gram worker quadlet with Celery concurrency 1, on the same broker and ticket-artifact volume as the API.
- `worker_prefetch_multiplier=1` for both ticket workers.
- `ngrams.num_processes`, default 8, passed to `execute_ngrams_multiprocess`.
- A stall timeout on N-gram and KWIC ticket tasks: the ticket fails when no shard result arrives within the timeout. Time the parent spends merging and writing does not count. Add a generous hard ceiling on total task time as a backstop only. No soft wall-clock limit, so slow but progressing tickets keep running. If `--pool=solo` does not enforce Celery's hard limit, enforce the ceiling inside the task.
- Initial values: stall timeout 10 minutes, hard ceiling 2 hours. Both are configuration and are tuned in Phase 3.
- `ProcessPoolExecutor` for N-gram execution, so a dead child raises `BrokenProcessPool` and fails the ticket.
- `spawn` or `forkserver` start method for pool children, chosen from measured startup cost.
- Blocking KWIC, N-gram and word-trends handlers changed to plain `def`, after checking that the shared state they touch is thread-safe.
- Diagnostics: `py-spy` in the worker image or documented attach steps, start and end log lines with shard count, process count and elapsed time, the pre-restart capture checklist, journal retention and journald rate-limit check.
- Runtime and development documentation for the deployed queues, workers and limits.

**Depends On**

- The hang fix (#405), already deployed.

**Outputs**

- KWIC and N-gram on separate queues and workers, each prefetching one message.
- Configurable N-gram process cap, stall timeout and hard ceiling.
- Tickets that fail instead of hanging when a child dies or a limit expires.
- An event loop that stays responsive during blocking handler work.
- Per-ticket duration and process logs, which Phase 2 and Phase 3 use.
- Updated runtime and development documentation.

**Acceptance Criteria**

- `PH1-AC-1` (from `P-AC-1`) Celery routing and API dispatch send N-gram tickets to the configured N-gram queue and KWIC tickets to `multiprocessing`, and each queue has its own worker in the quadlets.
- `PH1-AC-2` (from `P-AC-2`) An N-gram ticket never starts more children than `ngrams.num_processes`, and the N-gram worker runs at most one ticket at a time.
- `PH1-AC-3` (from `P-AC-3`) While a long N-gram ticket runs, a submitted KWIC ticket starts and completes.
- `PH1-AC-4` (from `P-AC-4`) An N-gram ticket whose child is killed reaches error status promptly and frees the worker.
- `PH1-AC-5` (from `P-AC-4`) An N-gram or KWIC ticket that receives no shard result within the stall timeout, or that runs past the hard ceiling, reaches error status and frees the worker. A ticket that keeps completing shards is not stopped by the stall timeout.
- `PH1-AC-6` (from `P-AC-6`) While a blocking N-gram page, KWIC page, estimate or word-trends request runs, a concurrent KWIC status request returns promptly.
- `PH1-AC-7` (from `P-AC-7`) Partial and final N-gram results and the ticket API contracts are unchanged for queries under the limits.
- `PH1-AC-8` (from `P-AC-8`) Runtime and development documentation describe the queues, workers, process cap, stall timeout, hard ceiling, prefetch setting and the capture checklist.

**Validation Milestones**

- `VM-1` Routing and dispatch tests show the queue split and configured queue names. Covers `PH1-AC-1`.
- `VM-2` A test shows that `ngrams.num_processes` reaches the executor and bounds the child count. Covers `PH1-AC-2`.
- `VM-3` Failure tests: a killed child, a stalled shard and an expired hard ceiling each produce error status within a bounded time; a slow ticket whose shards keep completing finishes; the #405 regression test still passes. Covers `PH1-AC-4`, `PH1-AC-5`.
- `VM-4` A worker-backed integration run completes a KWIC ticket while a long N-gram ticket runs. Covers `PH1-AC-3`.
- `VM-5` A concurrency test shows a KWIC status request returning promptly during each converted blocking handler. Covers `PH1-AC-6`.
- `VM-6` Existing N-gram and KWIC ticket tests and N-gram result comparisons pass unchanged. Covers `PH1-AC-7`.
- `VM-7` Documentation review against the deployed quadlets and configuration. Covers `PH1-AC-8`.

**Task-Plan Handoff**

- Source criteria: `P-AC-1` to `P-AC-4`, `P-AC-6` to `P-AC-8`.
- Fixed decisions: separate queues and workers; Celery concurrency 1 per N-gram worker; prefetch of one; `ngrams.num_processes` 8; a stall timeout (10 minutes) and a hard ceiling (2 hours) instead of a soft wall-clock limit; `ProcessPoolExecutor` for N-gram; a non-fork start method; plain `def` for blocking handlers in the KWIC, N-gram and word-trends routers; no extra uvicorn workers; ticket contracts and aggregate semantics unchanged.
- Out of scope: the deprecated endpoints keep `async def`. They run CQP with the shared `cwb-ccc` data directory, so moving them to the thread pool would need a per-call `data_dir` or a lock first.
- Constraints: new configuration keys go in `config/config.yml`, `tests/templates/config.yml.jinja` and `tests/config.yml`; the API and workers share the broker and the ticket-artifact volume; the process cap must leave room for the API, the KWIC pool and the default worker; the stall timeout must exceed the longest single-shard run at the chosen shard count.
- N-gram shard count currently defaults to the process count. With a cap of 8, check whether to keep 8 larger shards or set the shard count separately, as KWIC does with `kwic.num_shards`, and record per-shard memory for the choice.
- Resolve inside the phase by measurement or inspection, recording the result in the task plan:
  - whether `--pool=solo` enforces Celery's hard time limit;
  - `spawn` versus `forkserver`, from measured startup cost (open question 3);
  - which router handlers do blocking work, and whether the non-CQP state they touch, such as the result-store caches, is thread-safe (open question 4);
  - whether the result store's in-memory artifact cache is bounded by memory or only by entry count, given the 14 GB API container seen on 2026-11-29. If it is bounded only by count, bound it before running page handlers in parallel threads.

**Readiness**

Implemented: Areas 1 to 3 in #423, #427, #431 and #435, documentation in Area 4; see the [Phase 1 task plan](./NGRAM_KWIC_WORKER_ISOLATION_PHASE_1_TASK_PLAN.md) for the validation evidence and the in-phase results (`forkserver`, the blocking handlers and the artifact cache bound). The deployment checks (`V-15` in the task plan: KWIC during a long N-gram ticket, a queued N-gram ticket, a killed child, paging a partial ticket) passed on the production host on 2026-11-30. Phase 1 is complete.

### Phase 2: Submit-Time Hit Limit

**Goal**

The API rejects N-gram queries above a configured hit limit before a ticket is created.

**Focus**

- A configurable hit limit checked at submit time with the existing DTM estimate.
- A client error that tells the user to narrow the query.
- The agreed rule for phrase queries.
- Documentation of the limit.

**Depends On**

- Phase 1 duration logs, as data for the threshold.
- Decision: the initial hit limit (open question 1).
- Decision: how the limit treats phrase queries, given the single-token estimate (open question 2).

**Outputs**

- Oversized N-gram queries rejected with a client error, with no pending ticket left behind.

**Acceptance Criteria**

- `PH2-AC-1` (from `P-AC-5`) An N-gram query above the configured hit limit is rejected at submit time with a client error that tells the user to narrow the query, and no ticket is created or left pending.
- `PH2-AC-2` (from `P-AC-5`) Phrase queries follow the decided rule.
- `PH2-AC-3` (from `P-AC-7`) Queries under the limit are accepted and return the same results as before.
- `PH2-AC-4` (from `P-AC-8`) The limit and the rejection response are documented.

**Validation Milestones**

- `VM-8` Submit tests for a query above the limit, a query below it and a phrase query. Covers `PH2-AC-1`, `PH2-AC-2`, `PH2-AC-3`.
- `VM-9` Documentation review against the configuration and the generated OpenAPI definition. Covers `PH2-AC-4`.

**Task-Plan Handoff**

- Source criteria: `P-AC-5`, `P-AC-7`, `P-AC-8`.
- Fixed decisions: reject at submit time; use the existing DTM estimate; return a client error through `HTTPException`.
- Constraint: the rejection is the only API contract change; existing clients need no change beyond handling it.
- Blocking questions: open questions 1 (hit limit value) and 2 (phrase rule).

**Readiness**

Requires decisions on the hit limit value and the phrase-query rule.

### Phase 3: Measure and Decide on Bounded Scheduling

**Goal**

Decide, from measurements of the contained system, whether a fair N-gram scheduler is needed and which mechanism it should use.

**Focus**

- Queue wait, task duration, CPU, memory and process counts under representative load.
- Review of the initial process cap, stall timeout and hard ceiling against those measurements.
- A recorded decision on the scheduler, and on its mechanism if approved.

**Depends On**

- Phase 1 deployed, with its diagnostics.
- Phase 2 deployed, so measurements reflect the final limits. Measurement can start before Phase 2 if Phase 2 is delayed; the decision must then state which limits were in place.

**Outputs**

- A measurement record and a scheduler decision. If approved, a new phase for the scheduler is added to this plan, sourced from `P-AC-9`.

**Acceptance Criteria**

- `PH3-AC-1` (from `P-AC-9`) Measurements of N-gram queue wait, task duration, CPU, memory and process counts are recorded for a representative load.
- `PH3-AC-2` (from `P-AC-9`) The scheduler decision is recorded with the measurements that support it, and, if approved, names the mechanism.
- `PH3-AC-3` (from `P-AC-2`) The process cap, stall timeout and hard ceiling are confirmed or changed based on the measurements.

**Validation Milestones**

- `VM-10` The measurement record covers each listed metric. Covers `PH3-AC-1`.
- `VM-11` The decision is recorded in the proposal or this plan and cites the measurements. Covers `PH3-AC-2`, `PH3-AC-3`.

**Task-Plan Handoff**

- Source criteria: `P-AC-9`, `P-AC-2`.
- Fixed decision: do not raise Celery concurrency without counting each task's child processes.
- Known input: after Phase 1, N-gram tickets still run one at a time on the N-gram worker. On 2026-11-29 a 3-second N-gram ticket waited about 18 minutes behind a 1079-second one. Measure how often this happens, and measure again after #416.
- Blocking question: what counts as representative load. Define it before measuring.

**Readiness**

Requires Phase 1 in production and a definition of representative load.

## Cross-Phase Rules

- Keep KWIC and N-gram ticket contracts, status values, partial-aggregate updates and final result shapes unchanged; the Phase 2 rejection is the only contract change.
- Choose limit values from measured data where it exists, and record where an initial value is a guess.
- Keep queue names in the quadlets aligned with `config/config.yml`.
- Update documentation in the same change as the behavior it describes.
- Add the scheduler only through a new phase after the Phase 3 decision.

## Validation Strategy

- Unit tests for routing, dispatch, configuration reaching the executor, and the submit-time rejection.
- Failure tests that kill a child, stall a shard, expire the hard ceiling and raise from a shard or callback, each ending in error status within a bounded time, plus a slow but progressing ticket that completes.
- A worker-backed integration run for KWIC completion during a long N-gram ticket.
- A concurrency test for event-loop responsiveness during each converted handler.
- Existing ticket tests and N-gram result comparisons as the parity measure for `P-AC-7`.
- Production measurements for Phase 3.

Exact commands, test files and fixtures belong in each phase task plan.
