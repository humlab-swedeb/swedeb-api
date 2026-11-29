# Isolate and Bound N-Gram Ticket Execution

## Status

- Proposed feature / change request. The immediate fix (#405) is deployed. A cheaper shard merge (#417) is merged into `dev` but not deployed. The containment work is not started.
- Scope: production execution, failure handling and resource limits for ticketed N-gram and KWIC jobs, and blocking work in API route handlers
- Goal: one expensive or stuck N-gram request must not block KWIC, block other API requests, or occupy N-gram capacity indefinitely
- Evidence: the incidents, the reproduction and the memory analysis are in [Investigation Notes](./NGRAM_KWIC_WORKER_ISOLATION_INVESTIGATION.md).
- Delivery: [Phase Plan](./NGRAM_KWIC_WORKER_ISOLATION_PHASE_PLAN.md).

## Summary

A single N-gram search could block KWIC for days. On 2026-11-28 the production worker had been stuck for 8.5 days, with 66 tickets waiting behind it.

The cause of the hang is confirmed and fixed. An exception inside `with multiprocessing.Pool(...)` made the pool call `terminate()`, and pool children that had inherited Celery's SIGTERM handler never exited, so `terminate()` waited forever. The fix (#405) has run in production since 2026-11-29.

The code also shows four causes that turn a hang, or any long task, into an outage:

- KWIC and N-gram share one sequential worker slot.
- Nothing ends a task that runs too long or hangs.
- Nothing rejects very large N-gram queries before they run.
- The API runs blocking work on its only event loop.

Address all four in a short-term containment phase:

- Give N-gram its own queue and worker.
- Cap its processes.
- Fail tasks that stop making progress, and reserve one message at a time per worker.
- Make a dead pool child fail the ticket instead of hanging it.
- Reject oversized queries.
- Run blocking route handlers in the thread pool.

Then measure, and decide whether a fair N-gram scheduler is still needed.

## Problem

The problem recurred over several weeks: users reported slow or blocked KWIC searches, and the worker had to be restarted by hand. Users see two kinds of slowness:

1. **Worker-level blocking.** KWIC tickets wait behind any N-gram ticket, with no time limit.
2. **API-level blocking.** Every request waits while one handler does synchronous file, pandas or DTM work. KWIC status polls are among the requests that wait.

### Root cause (confirmed 2026-11-28)

1. Celery's SIGTERM handler prints `worker: Warm shutdown (MainProcess)` and returns without stopping the process. It also runs in children forked by the standard-library pool.
2. `execute_ngrams_multiprocess` and `execute_kwic_multiprocess` forked their pool children from the Celery worker, so the children inherited that handler.
3. When a shard or the result-store callback raised inside the `with mp.Pool(...)` block, `__exit__` called `pool.terminate()`, which sends SIGTERM and waits for every child.
4. Busy children ignored SIGTERM, so the parent waited forever, the exception was never logged, and the solo worker took no further messages.

What raised the exception in production is not known. With the fix, the next occurrence is logged and fails its ticket. The hang did not depend on query size: the stuck query, `reglerad invandring`, was rare and its shards finished within a second.

The fix removes this hang, but not the causes in the Summary. A child killed by the OOM killer or a CQP crash still makes `imap_unordered` wait forever, and a long N-gram ticket still holds the only worker slot.

## Scope

- Separate queues and workers for KWIC and N-gram tickets.
- Configurable limits on N-gram child processes and concurrent N-gram tickets.
- A stall timeout, a hard ceiling, reservation settings and pool-failure handling, so a stuck task ends and its ticket is marked as failed.
- A server-side size limit on N-gram queries.
- Running blocking work in API route handlers off the event loop.
- Diagnostics for the next stuck task.
- A later decision on bounded, fair N-gram scheduling, based on measurements.

## Non-Goals

- Changing CQP query or N-gram aggregation semantics.
- Redesigning frontend polling or result presentation.
- Horizontal multi-host scaling.
- Replacing Celery or Redis.
- Optimizing N-gram compute, such as the `iterrows()` walk over each concordance. That belongs in a separate performance proposal. The aggregate merge was made cheaper separately, in #417. Neither removes the need for limits.

## Current Behavior

These facts were verified against the code at commit `28fb750`, plus the pool fix from #405. The aggregate merge has since changed in #417; the N-gram process use section describes both.

**Queues and workers**

- `celery_app.py` routes `execute_kwic_ticket` and `execute_ngrams_ticket` to the `multiprocessing` queue. `kwic_router.py` and `ngrams_router.py` also dispatch to it explicitly.
- The only consumer of that queue is the `multiprocessing-worker` quadlet: `--pool=solo --concurrency=1 --queues=multiprocessing`. One task runs at a time.
- No `worker_prefetch_multiplier` is set, so Celery uses its default of 4. A blocked worker keeps up to 4 messages reserved, and those wait behind the running task even if another consumer of the same queue is added.

**N-gram process use**

- `NGramsTicketService.execute_ticket` calls `execute_ngrams_multiprocess(..., num_processes=None)`. `None` becomes `mp.cpu_count()`, and the shard count defaults to the same number.
- KWIC reads its limit from `kwic.num_processes` (default 8). N-gram has no equivalent setting.
- Both pools are created by `create_shard_pool` (`core/process_pool.py`), which forks children from the Celery worker and resets SIGTERM, SIGINT and SIGQUIT to their defaults in each child.

**Failure handling**

- No `task_time_limit`, `task_soft_time_limit`, `acks_late` or `worker_max_tasks_per_child` is set in `api_swedeb/` or `config/`.
- `multiprocessing.Pool.imap_unordered` waits forever when a child process dies, for example from an OOM kill or a CQP crash, because the lost shard never returns. This is standard library behavior.
- Each pool child creates its own CWB data directory under `/tmp`. In the quadlets, `/tmp` is a 1 GB tmpfs.

**Query size**

- There is no hit-count check before an N-gram query runs. `/ngrams/estimate` exists, but only the frontend reads it.
- For each shard, the code builds a full concordance and walks it with `DataFrame.iterrows()` (`core/n_grams/compute.py`).
- Before #417, each time a shard completed, `_merge_ngrams_aggregate` split, de-duplicated and re-joined the document-ID strings of the whole running aggregate, and the service wrote the whole aggregate to feather. The cost grew with shard count times aggregate size.
- Since #417 (on `dev`, not deployed), the merge joins on `ngram`, adds counts and concatenates document strings, which is safe because shards cover disjoint year ranges. Documents are sorted and de-duplicated once, in the final result, so final results are unchanged. The partial aggregate is written after the first shard and then at most once per `ngrams.partial_write_interval_seconds` (5). In a synthetic run of 32 shards with 150,000 n-grams each, the merge took 8.8 s instead of 141 s. Each merge and each partial write still costs time in proportion to the aggregate size.

**API process**

- `docker/entrypoint.sh` starts one uvicorn process without `--workers`.
- All routes in `kwic_router.py`, `ngrams_router.py` and `word_trends_router.py` are `async def`. Several call blocking code directly: the KWIC and N-gram page endpoints load and sort the result artifact, and word trends and both estimate endpoints run DTM work. While one of these runs, the event loop handles no other request.

**Production capacity** (read on the server on 2026-11-28)

| | Value |
|---|---|
| CPUs (`nproc`) | 32 |
| RAM | 62 GB total; at the time of reading, 36 GB available |
| Swap | 7 GB, unused |
| Container limits | None for memory, CPU or PIDs (`MemoryMax=infinity`); only the 1 GB `/tmp` tmpfs |
| `config.yml` | `kwic.num_processes: 8`, `kwic.num_shards: 24`; no N-gram process count, so every N-gram ticket starts 32 children |

Memory per N-gram shard (`och`, n=2, one process, development machine):

| Shard | Peak memory | `/tmp` cache |
|---|---|---|
| 1867–1871 | 400 MB | 2.4 MB |
| 2017–2021 | 766 MB | 7.8 MB |

A full pool of 32 children plus a parent holding the aggregate (9.2 GB peak in the measured run) needs well over 10 GB, against about 36 GB available on the host. The `/tmp` cache is too small to fill the tmpfs.

**Diagrams**

KWIC and N-gram share one sequential worker:

```mermaid
flowchart LR
    UI[Frontend] --> API[API<br/>1 uvicorn process]
    API -->|n-gram ticket| Q[(Redis queue<br/>multiprocessing)]
    API -->|KWIC ticket| Q
    Q --> W[Worker<br/>solo, concurrency 1]
    W -->|running| NG[N-gram task]
    W -.->|prefetched, waiting| K1[KWIC ticket]
    W -.->|prefetched, waiting| K2[KWIC ticket]
    NG --> P[Process pool<br/>1 child per CPU]
    P --> C1[Shard 1867–1871]
    P --> C2[Shard …]
    P --> C3[Shard 2022–2026]

    classDef api fill:#e8eef7,stroke:#5b7db1,color:#1f2d3d;
    classDef queue fill:#f3efe6,stroke:#a08c5b,color:#3a3122;
    classDef busy fill:#fff7d6,stroke:#d6a300,color:#2b2b2b;
    classDef blocked fill:#ffe0e0,stroke:#d64545,color:#4a1f1f;
    class UI,API api;
    class Q queue;
    class W,NG,P,C1,C2,C3 busy;
    class K1,K2 blocked;
```

One N-gram ticket on the multiprocess path:

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker (parent)
    participant P as Pool children (×CPU count)
    participant F as Feather file
    participant K as Queued KWIC ticket

    W->>P: One year range per child
    loop For each finished shard, in any order
        P-->>W: Shard result (pickled DataFrame)
        W->>W: Merge into the whole running aggregate
        W->>F: Rewrite the full aggregate (lz4)
    end
    Note over W,F: Before #417, measured for och, n=2, 32 processes:<br/>merge 81 %, write 10 % of 210 s.<br/>Since #417: cheaper merge, write at most every 5 s
    alt A child dies (OOM, CQP crash)
        P--xW: Its shard never returns
        Note over W: imap_unordered waits forever<br/>No time limit is set
    end
    K->>W: Still waiting for the worker slot
```

**Documentation**

- The design guide places N-grams on the default queue, and the development guide describes the multiprocessing queue as KWIC-only. Neither matches the routing above.

## Proposed Design

### Immediate fix for the hang (done)

Merged into `dev` in #405 and promoted to `staging` in #410. Deployed to production on 2026-11-29 from an image built on the host from backend `staging` (`caba09e`), not through `main`.

1. **Default signal handling in pool children.** `create_shard_pool` (`core/process_pool.py`) creates the pool with an `initializer` that resets SIGTERM, SIGINT and SIGQUIT to their defaults. `terminate()` now stops busy children, and the exception reaches the ticket service, which logs it and marks the ticket as failed. Starting children with `spawn` or `forkserver` (step 8 below) also prevents the inheritance, and is the longer-term form of this fix.
2. **Regression tests.** `tests/regression/test_pool_terminate_regression.py` installs a SIGTERM handler that swallows the signal, as Celery's does, and raises from `on_shard_complete` while other shards are still busy, for both N-gram and KWIC. Each case must raise within 60 s.

### Short-term containment

**Isolation**

1. Add a configurable N-gram queue, `celery.ngrams_queue`, and route N-gram tasks to it, both in Celery configuration and in the API dispatch call. Keep KWIC on `multiprocessing`.
2. Run a dedicated N-gram worker that consumes only that queue. It must use the same Redis broker and ticket-artifact volume as the API. Keep Celery concurrency at one per N-gram worker.
3. Set `worker_prefetch_multiplier=1` for both ticket workers, so a blocked worker does not hold queued messages.

**Resource limits**

4. Add `ngrams.num_processes` and pass it to `execute_ngrams_multiprocess`. Choose the default from the production capacity above, leaving room for the API, the KWIC worker (up to `kwic.num_processes` children) and the default worker.
5. Reject N-gram queries above a configurable hit limit at submit time, using the existing DTM estimate. Return a client error that tells the user to narrow the query. The estimate counts only single tokens, so the rule for phrase queries is an open question.

**Failure handling**

6. Fail N-gram and KWIC ticket tasks that stop making progress, not tasks that are slow:
    - **Stall timeout:** the ticket fails when no shard result arrives within the timeout. Time the parent spends merging and writing does not count. Mark the ticket as failed and let the existing error status reach the client.
    - **Hard ceiling:** a generous limit on total task time, as a backstop only. Celery enforces its hard time limit in the prefork pool; whether `--pool=solo` does has to be checked, and if not, enforce the ceiling inside the task.
    - **No soft wall-clock limit.** A large N-gram ticket slows down as it runs but keeps completing shards: on 2026-11-29, `och` took 1079 s and finished. A wall-clock limit would end such legitimate queries.
7. Replace `multiprocessing.Pool` with `concurrent.futures.ProcessPoolExecutor` for N-gram execution. When a child dies, it raises `BrokenProcessPool` instead of hanging, and the ticket fails right away.
8. Start pool children with the `spawn` or `forkserver` start method, not by forking a Celery process that already runs threads and has installed signal handlers. Measure the extra startup cost.

**API event loop**

9. Declare the route handlers that do blocking work as plain `def`, so FastAPI runs them in its thread pool. Keep `async def` for handlers that only await or do trivial work. Adding uvicorn `--workers` is a separate decision, because each worker loads the corpus into its own memory.

**Diagnostics**

10. Make the next stuck task diagnosable before anyone restarts the worker:
    - Add `py-spy` to the worker image, or document how to attach it.
    - Log the shard count, process count and elapsed time when each N-gram ticket starts and ends.
    - Document a capture checklist to run before any restart or reboot:
      - `podman stats --no-stream`;
      - the process tree with memory use, for example `podman top swedeb-multiprocessing-worker pid ppid rss etime args`;
      - `py-spy dump` for the parent and the children;
      - the worker log, read as the service user: `journalctl --user CONTAINER_NAME=swedeb-multiprocessing-worker`;
      - `sudo journalctl -k --since -6h | grep -iE "oom|killed process"`.
    - Keep the journal long enough to cover the time between an incident and its analysis. It kept about two weeks in November 2026.
    - Check that Celery's task log lines reach the journal, for example that journald rate limiting does not drop them. Most were missing during the November incidents.

All existing ticket endpoints, status values, partial-aggregate updates and final result shapes stay the same, apart from the new rejection response for oversized queries.

### Long-term bounded scheduling

Containment bounds how long one ticket can hold the N-gram worker, but tickets still run one after another. If measurements show that N-gram queue wait time is still too long, replace the per-ticket process pool with a scheduler that:

- enforces global and per-ticket work limits;
- lets other tickets make progress while a large ticket runs;
- keeps per-ticket shard progress and merges aggregate updates safely;
- supports deadlines, cancellation and cleanup; and
- applies backpressure when capacity is full.

The mechanism, for example separately scheduled shard tasks, is chosen during phase planning. Do not raise Celery concurrency without counting each task's child processes.

## Alternatives Considered

### Keep one shared queue and increase worker concurrency

This does not isolate KWIC. Each concurrent N-gram task would start its own CPU-sized pool, which oversubscribes the host.

### Rely on restarts or time limits alone

Restarting restores service but interrupts the active task, and someone has to notice first. Time limits alone still let one N-gram ticket block KWIC until the limit fires. Time limits are part of the recommendation, not a replacement for isolation.

### Add uvicorn workers instead of fixing handlers

More workers let requests run in parallel, but each one costs a full corpus load in memory, and each worker's event loop still blocks the requests it holds. Moving blocking handlers to the thread pool is cheaper and should come first.

### Optimize N-gram compute first

Faster compute makes long tasks less common but does not bound them. A frequent word can still produce millions of windows. #417 made merging much cheaper, but a ticket like `och` still holds the N-gram worker for minutes, and a dead child still hangs it. Limits come first, and further optimization is a separate proposal.

## Risks And Tradeoffs

- A separate worker removes queue blocking, but it shares host CPU and memory. The process cap must leave room for the API and KWIC.
- A new worker repeats some process and corpus startup cost.
- The hit limit rejects some queries that succeed today. Its threshold needs real query data, and the error message must tell users how to narrow the query.
- The stall timeout must exceed the longest single-shard run at the chosen shard count, or it ends legitimate queries. The hard ceiling ends any query that runs longer, however steadily it progresses. Tune both from measured durations.
- `spawn` or `forkserver` adds startup time to each child. Measure it before choosing.
- Running handlers in the thread pool lets them run at the same time. Shared state they touch, such as the result-store caches, must be safe across threads. CQP access is a known case: `cwb-ccc` caches results in a `shelve` (dbm) file in the corpus `data_dir`, and dbm files do not support concurrent writers. A `Corpus` created without an explicit `data_dir` uses the shared `/tmp/ccc-<version>-<user>` (`core/cwb/utility.py`), so concurrent CQP queries from threads or processes in the API can fail or corrupt the cache. The pool workers already avoid this by giving each child its own temporary `data_dir`.
- A fair scheduler adds coordination complexity. Concurrent shard completions must not corrupt or lose aggregate updates.

## Testing And Validation

- With a SIGTERM handler that swallows the signal, as Celery's does, check that an exception in a shard or in `on_shard_complete` makes N-gram and KWIC execution raise within a bounded time, and that the ticket reaches error status.
- Test that KWIC and N-gram tasks are routed and dispatched to their own queues.
- Test that `ngrams.num_processes` reaches the executor and that a ticket never starts more children than that.
- Test that a query above the hit limit is rejected at submit time, and that no ticket is left pending.
- Kill an N-gram child during a run and check that the ticket fails promptly instead of staying pending.
- Stall a shard past the stall timeout, and run a task past the hard ceiling, and check that each ticket fails with an error status. Check that a slow ticket whose shards keep completing is not stopped.
- In a worker-backed integration test, keep a long N-gram ticket running and check that a KWIC ticket starts and completes.
- While a large N-gram page request or word-trends request runs, check that a concurrent KWIC status request returns promptly.
- Check that partial and final N-gram results are unchanged for queries under the limits.
- For the long-term scheduler, submit several N-gram tickets, one of them deliberately slow, and check bounded resource use and progress for the others.

## Acceptance Criteria

- `P-AC-0`: An exception in a shard or in a result callback ends the N-gram or KWIC task with an error within a bounded time, even when the worker has installed Celery's signal handlers. No task waits forever in `pool.terminate()`. Met by #405.
- `P-AC-1`: KWIC and N-gram ticket tasks are dispatched to separate queues, and each queue is consumed by its own worker.
- `P-AC-2`: N-gram child processes per ticket and concurrent N-gram tickets are limited by explicit configuration.
- `P-AC-3`: A running N-gram ticket does not stop a submitted KWIC ticket from starting and completing.
- `P-AC-4`: An N-gram ticket whose child process dies, that receives no shard result within the stall timeout, or that runs past the hard ceiling reaches error status within a bounded time and frees its worker.
- `P-AC-5`: N-gram queries above the configured hit limit are rejected at submit time with a client error.
- `P-AC-6`: Blocking work in KWIC, N-gram and word-trends handlers does not run on the event loop. A concurrent lightweight request returns promptly while one of them runs.
- `P-AC-7`: Existing N-gram partial and final result semantics and ticket API contracts stay compatible, apart from the new rejection in `P-AC-5`.
- `P-AC-8`: Runtime and development documentation describe the deployed queues, workers and limits.
- `P-AC-9`: If the long-term scheduler is approved, it bounds global and per-ticket N-gram work, and other accepted N-gram tickets keep making progress while a large ticket runs.

## Planning Handoff

- **Confirmed decisions:** separate KWIC and N-gram queues and workers; cap N-gram child processes; add a stall timeout and a hard ceiling instead of a soft wall-clock limit, and a prefetch of one; fail tickets when the pool breaks instead of hanging; reject oversized queries at submit time; move blocking handlers off the event loop; keep ticket contracts and aggregate semantics. The hang fix is done.
- **Rejected for now:** a shared queue with more concurrency; restarts or time limits as the only fix; extra uvicorn workers before the handler fix; compute optimization as a substitute for limits.
- **Constraints to preserve:** the API and workers share the broker and the ticket-artifact volume; aggregate updates stay correct across shard completions; existing clients need no changes beyond handling the new rejection.
- **Expected validation:** KWIC completes during a long N-gram run; process bounds hold; killed children and expired limits fail the ticket; N-gram results are unchanged under the limits; event-loop responsiveness under a blocking request.
- **Open questions:** see Open Questions. The phase plan resolves 3 and 4 inside the containment phase, and 1 and 2 before the hit limit. Resolve 5 after measurement.

## Recommended Delivery Order

1. Immediate fix: default signal handling in pool children, and regression tests. Done (#405, deployed 2026-11-29).
   - Cheaper shard merge and throttled partial writes, outside this proposal's scope. Merged into `dev` (#417), not deployed.
2. Containment: separate queues and workers, prefetch of one, process cap, stall timeout and hard ceiling, `ProcessPoolExecutor`, the handler change and the diagnostics.
3. Hit limit at submit time, once the threshold is chosen.
4. Measure queue wait, task duration, CPU, memory and process counts under representative load.
5. Decide on the long-term scheduler from those measurements.

## Open Questions

1. What is the initial hit limit? It needs real query data. Resolved in the [Phase Plan](./NGRAM_KWIC_WORKER_ISOLATION_PHASE_PLAN.md): `ngrams.num_processes` 8, the same as KWIC; a stall timeout of 10 minutes and a hard ceiling of 2 hours, both tuned after measurement.
2. How should the hit limit treat phrase queries, given that the DTM estimate counts single tokens only?
3. Should the start method be `spawn` or `forkserver`, given measured startup cost?
4. Which handlers, besides the ones named here, do blocking work on the event loop, and is the shared state they touch safe across threads? In particular, does any handler or in-process background task run CQP queries? If so, it needs its own `data_dir` per call, or a lock around the `cwb-ccc` cache, before it can run in the thread pool.
5. After containment, is N-gram queue wait time still bad enough to need a fair scheduler, and which mechanism should it use?

## Final Recommendation

Approve the short-term containment as one change: isolation, process cap, a stall timeout with a hard ceiling, pool-failure handling, a size limit, moving blocking handlers off the event loop, and diagnostics. The hang fix removed the confirmed cause of the multi-day outages, but a dead child or a long N-gram ticket can still block KWIC. Isolation alone would protect KWIC but still leave N-gram tickets that never finish, and it would not help API requests that wait on the event loop. Decide on fair N-gram scheduling after measuring the contained system.
