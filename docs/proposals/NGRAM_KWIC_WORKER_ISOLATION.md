# Isolate and Bound N-Gram Ticket Execution

## Status

- Proposed feature / change request
- Scope: production execution, failure handling and resource limits for ticketed N-gram and KWIC jobs, and blocking work in API route handlers
- Goal: one expensive or stuck N-gram request must not block KWIC, block other API requests, or occupy N-gram capacity indefinitely

## Summary

A single N-gram search can block KWIC for days. On 2026-11-28 the production worker had been stuck for 8.5 days, with 66 tickets waiting behind it.

The cause of the hang is now confirmed and reproduced. An exception inside `with multiprocessing.Pool(...)`, raised by a shard or a result callback, makes the pool call `terminate()`. The pool children inherited Celery's SIGTERM handler, which does not exit the process, so `terminate()` waits forever. See Root cause below. A small code fix for this was merged into `dev` in #405, and should be deployed ahead of the rest of this proposal.

The code also shows four causes that turn this hang, or any long task, into an outage:

- KWIC and N-gram share one sequential worker slot.
- Nothing ends a task that runs too long or hangs.
- Nothing rejects very large N-gram queries before they run.
- The API runs blocking work on its only event loop.

After the immediate fix, address all four in a short-term containment phase:

- Give N-gram its own queue and worker.
- Cap its processes.
- Add task time limits and reserve one message at a time per worker.
- Make a dead pool child fail the ticket instead of hanging it.
- Reject oversized queries.
- Run blocking route handlers in the thread pool.

Then measure, and decide whether a fair N-gram scheduler is still needed.

## Problem

The problem recurs. The team has received reports of slow or blocked KWIC searches over several weeks. The worker logs since 2026-11-12 can show how often it happens: task run times, tasks that never finished, and restarts. The timeline from the log is below.

### Root cause (confirmed 2026-11-28)

Several facts together explain the hang:

1. **Celery's SIGTERM handler does not stop the process.** It prints `worker: Warm shutdown (MainProcess)`, sets a flag and returns (`celery/apps/worker.py`, `_shutdown_handler`). It decides whether it runs in the main process by using billiard's process name. A child forked by the standard-library pool keeps that name, so the handler also prints and swallows SIGTERM in pool children.
2. **The pool children inherit this handler.** `execute_ngrams_multiprocess` and `execute_kwic_multiprocess` create `multiprocessing.Pool` with the default `fork` start method, inside the Celery worker process.
3. **The result-store callback runs inside the `with mp.Pool(...)` block** (`core/n_grams/multiprocess.py`, `core/kwic/multiprocess.py`). If it raises, or if a shard raises, the block's `__exit__` calls `pool.terminate()`. That sends SIGTERM to every child and then waits for each one to exit.
4. **Children that swallow SIGTERM never exit,** so the parent waits forever. The exception never reaches the ticket service, and nothing is logged. The worker task never ends, and the solo worker takes no further messages.

**What raised the exception in production is not known.** The hang happened before the exception could reach the ticket service's `logger.exception`, so it was never logged. Two candidates were ruled out:

- **An expired ticket.** `execute_ticket_task` calls `ResultStore.adopt_ticket`, which re-creates a ticket that is missing from the store, so an expired ticket does not by itself make the callback raise.
- **The query itself.** The stuck query, `reglerad invandring`, runs without errors on the local copy of the same corpus version (v1.4.1), with 32 processes, in all three modes and for widths 2–5.

That leaves something specific to the production environment, such as the result-store write, the Redis ticket state, or a CQP call. With the fix, the exception reaches the service and is logged, so the next occurrence will name it.

**The hang does not depend on the trigger.** Any exception in a shard or a result callback, while other children are still busy, has the same effect. After a successful run every child is idle when `terminate()` runs, and each one exits when the pool tells it to stop. So normal tickets finish and only failing ones hang. Children that were busy when SIGTERM arrived ignore it, finish their shard, and then block forever trying to return a result that no one reads. On 2026-11-20 the worker became ready at 11:49:37 CET, received the queued ticket `eb35c36b-…`, and hung within a second.

**Evidence from production (2026-11-28):**

- The worker's main process had run for 203 hours with no task finished. `celery inspect active` got an answer only from the other worker, which means the multiprocessing worker was busy. 66 messages were waiting in the `multiprocessing` queue.
- The stuck ticket searched for the rare phrase `reglerad invandring`. Its shards finished within a second, with 0 to 458 matches each. So the hang does not depend on query size or cost.
- Exactly 14 lines of `worker: Warm shutdown (MainProcess)` were logged at 11:49:38, and exactly 14 pool children were still alive (state `S`, about 660 MB each, most of it shared with the parent). The other 17 children had exited and were never reaped (state `Z`), together with dozens of exited `sh` processes from CQP.
- On 2026-11-12 at 14:40:18, the same line was logged 29 times in one second, which fits the same pattern.

**Reproduced locally:**

- With a plain script, an exception inside `with mp.Pool(...)` reaches the parent when the default SIGTERM handler is in place. When a handler that swallows SIGTERM is installed before the fork, the parent hangs. Even `timeout`'s SIGTERM is swallowed, and only SIGKILL ends it.
- The same happens with the real `execute_ngrams_multiprocess` and a callback that raises `ResultStoreNotFound`. It returns with the default handler, and hangs with the Celery-style handler.

The incident below is the best-documented earlier case.

In the production incident on 2026-11-12, an N-gram task was received and had not completed in a later log snapshot. The worker had 889 PIDs and used about 2.5 GB of memory. After the worker was restarted at about 14:38, the next KWIC search returned within seconds. The time zone of the incident notes is not recorded; container log times are in UTC. The host was not rebooted that day: the worker's log process kept the same PID from 2026-11-12 until the reboot on 2026-11-19. The journal's oldest kept entries are from 14:39:47 CET on 2026-11-12. That is where retention starts, not a boot. So the kernel log and the worker log from before the incident are gone, apart from the snapshot quoted above.

At 14:40:18 CET on 2026-11-12, the worker logged `worker: Warm shutdown (MainProcess)` 29 times in the same second. Pool children forked from the Celery process inherit its SIGTERM handler, so each child that is stopped prints this line. The 29 lines most likely show a pool of about 29 children being stopped together. That matches an N-gram pool, and the time matches the recovery. This is an interpretation of the log, not a confirmed fact.

A timeline of the worker log from 2026-11-12 to 2026-11-28 (extracted on 2026-11-28) shows:

- **Host reboot on 2026-11-19,** between 16:12 and 16:21 CET (`uptime` confirms the boot at 16:21). The worker logged one clean stop beforehand, with no pool running. The kernel log from 12:00 until the reboot shows no OOM kills and no hung-task warnings.
- **Worker stop and start on 2026-11-20.** A clean stop at 10:34:21 CET, then a new container at 11:49:29 CET (10:49:29 UTC in the container log).
- **One N-gram ticket that never finished.** `eb35c36b-…` was received at 11:49:37 CET on 2026-11-20, the moment the new worker became ready, so it had been waiting in the queue. The worker was still stuck on it on 2026-11-28 (see Root cause).
- **No other task received or finished** after that, because the stuck task blocked the worker.

The code explains why KWIC waited, and why the wait had no upper bound (see Current Behavior). It does not tell us whether the N-gram task was still computing or had hung. A full-size pool that is still alive fits the PID count either way: podman counts threads, and each pool child runs a CQP process and library threads.

The paragraphs below were written before the root cause was found. The root cause does not need an OOM kill. They remain relevant to choosing the process cap. A measurement on a development machine (32 CPUs, ample memory, 2026-11-28) made a hang the more likely explanation. The heaviest realistic query, `och` with n=2 over the full corpus, finished on the multiprocess path in 210 s with 32 processes. 81 % of that time was the serial merge in the parent process. The details are in [Query Execution Architecture](./QUERY_EXECUTION_ARCHITECTURE.md#option-c-first-results-2026-11-28). The production memory limits and the per-child memory use have not been compared, so an OOM-killed child, followed by a pool that waits forever, is a hypothesis to confirm.

**Memory limits.** Neither the repository quadlets nor the production quadlets copied from the server on 2026-11-28 set a memory, CPU or PID limit. The production units are `swedeb-api`, `swedeb-multiprocessing-worker`, `swedeb-celery-worker` and `swedeb-redis`. The only limit is the 1 GB `/tmp` tmpfs in each container, which runs with a read-only root filesystem.

The units are rootless quadlets, so any memory limit comes from the host: the user's systemd slice, or podman's `containers.conf`. Podman's default PID limit per container is 2048, unless `containers.conf` changes it. The incident's 889 PIDs are below that.

**Production host** (read on the server on 2026-11-28):

| | Value |
|---|---|
| CPUs (`nproc`) | 32 |
| RAM | 62 GB total. At the time of reading: 25 GB used, 36 GB available, 36 GB page cache. |
| Swap | 7 GB, unused |
| `MemoryMax` of `swedeb-multiprocessing-worker` | `infinity` |
| Oldest kept journal entry | 14:39:47 CET on 2026-11-12. Older entries have been removed. |

The production `config.yml` sets `development.celery_enabled: true` and `kwic.num_processes: 8` with `kwic.num_shards: 24`. It sets no N-gram process count, so every N-gram ticket starts 32 children.

With no memory limit, only the host-wide OOM killer can stop a process for using too much memory. A heavy query can come close to that point: 32 children at 0.4–0.8 GB each, plus a parent holding several GB, plus up to 8 KWIC children, against about 36 GB available. Wider n-grams need more. How an OOM kill would play out depends on which process it hits:

- **Killing a pool child** leaves `imap_unordered` waiting forever, and the worker stays up and blocked. This matches the incident, where the worker had to be restarted by hand.
- **Killing the parent** would end the Celery worker. `Restart=always` would then restart it without anyone stepping in, which does not match the incident.

The 2.5 GB in the incident snapshot is far below what a busy pool on a heavy query uses. It fits a pool whose children sat mostly idle while the parent waited: an idle forked child measured 125 MB on the development machine. It also fits a lighter query. The kernel log cannot settle this. Its oldest kept entry is from 14:39:47 CET on 2026-11-12, and it shows no OOM kill from then until the end of that day. The OOM explanation therefore stays an inference, and the next occurrence must be inspected before any restart (see the diagnostics step in Proposed Design).

**Memory use per shard** (`och`, n=2, one process, development machine):

| Shard | Peak memory | `/tmp` cache |
|---|---|---|
| 1867–1871 | 400 MB | 2.4 MB |
| 2017–2021 | 766 MB | 7.8 MB |

A full pool of 32 children, plus a parent holding an aggregate of several GB (9.2 GB peak in the measured run), needs well over 10 GB. The `/tmp` cache is too small to fill the tmpfs. The incident snapshot showed only about 2.5 GB. That is too little for a pool that was busy with a heavy query, and fits a pool that had stopped working, or a much lighter query. This is an inference: the query that was running is not known.

Users see two kinds of slowness:

1. **Worker-level blocking.** KWIC tickets wait behind any N-gram ticket, with no time limit.
2. **API-level blocking.** Every request waits while one handler does synchronous file, pandas or DTM work. KWIC status polls are among the requests that wait.

## Scope

- Separate queues and workers for KWIC and N-gram tickets.
- Configurable limits on N-gram child processes and concurrent N-gram tickets.
- Time limits, reservation settings and pool-failure handling, so a stuck task ends and its ticket is marked as failed.
- A server-side size limit on N-gram queries.
- Running blocking work in API route handlers off the event loop.
- A later decision on bounded, fair N-gram scheduling, based on measurements.

## Non-Goals

- Changing CQP query or N-gram aggregation semantics.
- Redesigning frontend polling or result presentation.
- Horizontal multi-host scaling.
- Replacing Celery or Redis.
- Optimizing N-gram compute (`iterrows()`, aggregate merging). Those changes are useful, but they belong in a separate performance proposal. They do not remove the need for limits.

## Current Behavior

These facts were verified against the code at commit `28fb750`.

**Queues and workers**

- `celery_app.py` routes `execute_kwic_ticket` and `execute_ngrams_ticket` to the `multiprocessing` queue. `kwic_router.py` and `ngrams_router.py` also dispatch to it explicitly.
- The only consumer of that queue is the `multiprocessing-worker` quadlet: `--pool=solo --concurrency=1 --queues=multiprocessing`. One task runs at a time.
- No `worker_prefetch_multiplier` is set, so Celery uses its default of 4. A blocked worker keeps up to 4 messages reserved, and those wait behind the running task even if another consumer of the same queue is added.

**N-gram process use**

- `NGramsTicketService.execute_ticket` calls `execute_ngrams_multiprocess(..., num_processes=None)`. `None` becomes `mp.cpu_count()`, and the shard count defaults to the same number.
- KWIC reads its limit from `kwic.num_processes` (default 8). N-gram has no equivalent setting.
- N-gram uses `multiprocessing.Pool` with the platform start method (fork on Linux), started from inside the Celery worker process.

**Failure handling**

- No `task_time_limit`, `task_soft_time_limit`, `acks_late` or `worker_max_tasks_per_child` is set in `api_swedeb/` or `config/`.
- `multiprocessing.Pool.imap_unordered` waits forever when a child process dies, for example from an OOM kill or a CQP crash, because the lost shard never returns. This is standard library behavior.
- Each pool child creates its own CWB data directory under `/tmp`. In the quadlets, `/tmp` is a 1 GB tmpfs.

**Query size**

- There is no hit-count check before an N-gram query runs. `/ngrams/estimate` exists, but only the frontend reads it.
- For each shard, the code builds a full concordance and walks it with `DataFrame.iterrows()` (`core/n_grams/compute.py`).
- Each time a shard completes, `_merge_ngrams_aggregate` splits and re-joins the document-ID strings of the whole running aggregate, and the service writes the whole aggregate to feather. The cost grows with shard count times aggregate size.

**API process**

- `docker/entrypoint.sh` starts one uvicorn process without `--workers`.
- All routes in `kwic_router.py`, `ngrams_router.py` and `word_trends_router.py` are `async def`. Several call blocking code directly: the KWIC and N-gram page endpoints load and sort the result artifact, and word trends and both estimate endpoints run DTM work. While one of these runs, the event loop handles no other request.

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
    Note over W,F: Measured for och, n=2, 32 processes:<br/>merge 81 %, write 10 % of 210 s
    alt A child dies (OOM, CQP crash)
        P--xW: Its shard never returns
        Note over W: imap_unordered waits forever<br/>No time limit is set
    end
    K->>W: Still waiting for the worker slot
```

**Documentation**

- The design guide places N-grams on the default queue, and the development guide describes the multiprocessing queue as KWIC-only. Neither matches the routing above.

## Proposed Design

### Immediate fix for the hang

Status: merged into `dev` in #405 on 2026-11-29. Not yet deployed to production; it reaches production through the `test`, `staging` and `main` promotions. It does not depend on the containment work.

1. **Restore default signal handling in pool children.** `api_swedeb/core/process_pool.py` adds `create_shard_pool`, which creates the pool with an `initializer` that resets SIGTERM, SIGINT and SIGQUIT to their defaults. `execute_ngrams_multiprocess` and `execute_kwic_multiprocess` use it. `terminate()` now stops busy children, and the exception reaches the ticket service, which logs it and marks the ticket as failed. Starting children with `spawn` or `forkserver` (step 8 below) also prevents the inheritance, and is the longer-term form of this fix.
2. **Regression tests.** `tests/regression/test_pool_terminate_regression.py` installs a SIGTERM handler that swallows the signal, as Celery's does. It then raises from `on_shard_complete` while other shards are still busy, for both N-gram and KWIC, and checks that the call raises within 60 s. Without the fix, both cases hang until the timeout. With it, each finishes in about 1 s.

An expired-ticket check before the pool starts was considered and dropped, because `adopt_ticket` re-creates missing tickets.

**Production recovery (operations, not code).** Restart `swedeb-multiprocessing-worker` to free the worker. Until the fix is deployed, any queued ticket whose shard or callback raises will hang it again. Deciding whether to clear the `multiprocessing` queue (`redis-cli del multiprocessing`) is up to the operator. It drops every waiting job and cannot be undone.

### Short-term containment

**Isolation**

1. Add a configurable N-gram queue, `celery.ngrams_queue`, and route N-gram tasks to it, both in Celery configuration and in the API dispatch call. Keep KWIC on `multiprocessing`.
2. Run a dedicated N-gram worker that consumes only that queue. It must use the same Redis broker and ticket-artifact volume as the API. Keep Celery concurrency at one per N-gram worker.
3. Set `worker_prefetch_multiplier=1` for both ticket workers, so a blocked worker does not hold queued messages.

**Resource limits**

4. Add `ngrams.num_processes` and pass it to `execute_ngrams_multiprocess`. Choose the default against production CPU and memory, leaving room for the API, the KWIC worker (up to `kwic.num_processes` children) and the default worker.
5. Reject N-gram queries above a configurable hit limit at submit time, using the existing DTM estimate. Return a client error that tells the user to narrow the query. The estimate counts only single tokens, so the rule for phrase queries is an open question.

**Failure handling**

6. Set a soft and a hard time limit on N-gram and KWIC ticket tasks. When the soft limit is reached, mark the ticket as failed and let the existing error status reach the client. Celery enforces task time limits in its prefork pool. Whether `--pool=solo` enforces them has to be checked; if it does not, enforce a deadline inside the task, for example with a timeout on each shard result.
7. Replace `multiprocessing.Pool` with `concurrent.futures.ProcessPoolExecutor` for N-gram execution. When a child dies, it raises `BrokenProcessPool` instead of hanging, and the ticket fails right away.
8. Start pool children with the `spawn` or `forkserver` start method, not by forking a Celery process that already runs threads and has installed signal handlers. Measure the extra startup cost.

**API event loop**

9. Declare the route handlers that do blocking work as plain `def`, so FastAPI runs them in its thread pool. Keep `async def` for handlers that only await or do trivial work. Adding uvicorn `--workers` is a separate decision, because each worker loads the corpus into its own memory.

**Diagnostics**

10. Add `py-spy` to the worker image, or document how to attach it, so the next stuck task can be inspected before a restart. Log the shard count, process count and elapsed time when each N-gram ticket starts and ends. Document a capture checklist to run before any restart or reboot:
    - `podman stats --no-stream`;
    - the process tree with memory use, for example `podman top swedeb-multiprocessing-worker pid ppid rss etime args`;
    - `py-spy dump` for the parent and the children;
    - `sudo journalctl -k --since -6h | grep -iE "oom|killed process"`.

    The 2026-11-12 incident could not be diagnosed afterwards, because the journal no longer held entries from before 14:39:47 CET that day.

    Worker logs must also survive a container restart and a host reboot. Production uses podman's `journald` log driver, and the journal is stored on disk (`/var/log/journal/<machine-id>` exists). Rootless containers write to the service user's journal, so read them as `swedeb_production`, for example with `journalctl --user CONTAINER_NAME=swedeb-multiprocessing-worker`. Put that command in the capture checklist. On 2026-11-28, that journal went back only to 14:40:15 on 2026-11-12, so it keeps about two weeks. Retention must cover the time between an incident and its analysis. It survived the 2026-11-19 reboot. Most task lines are missing from it (see Problem), so check that Celery's task log lines reach the journal, for example that journald rate limiting does not drop them.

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

Faster compute makes long tasks less common but does not bound them. A frequent word can still produce millions of windows. Limits come first, and optimization is a separate proposal.

## Risks And Tradeoffs

- A separate worker removes queue blocking, but it shares host CPU and memory. The process cap must leave room for the API and KWIC.
- A new worker repeats some process and corpus startup cost.
- The hit limit rejects some queries that succeed today. Its threshold needs real query data, and the error message must tell users how to narrow the query.
- Time limits end some legitimate long queries. Choose the limits from measured task durations, not guesses.
- `spawn` or `forkserver` adds startup time to each child. Measure it before choosing.
- Running handlers in the thread pool lets them run at the same time. Shared state they touch, such as the result-store caches, must be safe across threads. CQP access is a known case: `cwb-ccc` caches results in a `shelve` (dbm) file in the corpus `data_dir`, and dbm files do not support concurrent writers. A `Corpus` created without an explicit `data_dir` uses the shared `/tmp/ccc-<version>-<user>` (`core/cwb/utility.py`), so concurrent CQP queries from threads or processes in the API can fail or corrupt the cache. The pool workers already avoid this by giving each child its own temporary `data_dir`.
- A fair scheduler adds coordination complexity. Concurrent shard completions must not corrupt or lose aggregate updates.

## Testing And Validation

- With a SIGTERM handler that swallows the signal, as Celery's does, check that an exception in a shard or in `on_shard_complete` makes N-gram and KWIC execution raise within a bounded time, and that the ticket reaches error status.
- Test that KWIC and N-gram tasks are routed and dispatched to their own queues.
- Test that `ngrams.num_processes` reaches the executor and that a ticket never starts more children than that.
- Test that a query above the hit limit is rejected at submit time, and that no ticket is left pending.
- Kill an N-gram child during a run and check that the ticket fails promptly instead of staying pending.
- Run a task past its soft limit and check that its ticket fails with an error status.
- In a worker-backed integration test, keep a long N-gram ticket running and check that a KWIC ticket starts and completes.
- While a large N-gram page request or word-trends request runs, check that a concurrent KWIC status request returns promptly.
- Check that partial and final N-gram results are unchanged for queries under the limits.
- For the long-term scheduler, submit several N-gram tickets, one of them deliberately slow, and check bounded resource use and progress for the others.

## Acceptance Criteria

- `P-AC-0`: An exception in a shard or in a result callback ends the N-gram or KWIC task with an error within a bounded time, even when the worker has installed Celery's signal handlers. No task waits forever in `pool.terminate()`.
- `P-AC-1`: KWIC and N-gram ticket tasks are dispatched to separate queues, and each queue is consumed by its own worker.
- `P-AC-2`: N-gram child processes per ticket and concurrent N-gram tickets are limited by explicit configuration.
- `P-AC-3`: A running N-gram ticket does not stop a submitted KWIC ticket from starting and completing.
- `P-AC-4`: An N-gram ticket whose child process dies, or which runs past its time limit, reaches error status within a bounded time and frees its worker.
- `P-AC-5`: N-gram queries above the configured hit limit are rejected at submit time with a client error.
- `P-AC-6`: Blocking work in KWIC, N-gram and word-trends handlers does not run on the event loop. A concurrent lightweight request returns promptly while one of them runs.
- `P-AC-7`: Existing N-gram partial and final result semantics and ticket API contracts stay compatible, apart from the new rejection in `P-AC-5`.
- `P-AC-8`: Runtime and development documentation describe the deployed queues, workers and limits.
- `P-AC-9`: If the long-term scheduler is approved, it bounds global and per-ticket N-gram work, and other accepted N-gram tickets keep making progress while a large ticket runs.

## Planning Handoff

- **Confirmed decisions:** ship the hang fix first (default signal handling in pool children, regression tests); separate KWIC and N-gram queues and workers; cap N-gram child processes; add task time limits and a prefetch of one; fail tickets when the pool breaks instead of hanging; reject oversized queries at submit time; move blocking handlers off the event loop; keep ticket contracts and aggregate semantics.
- **Rejected for now:** a shared queue with more concurrency; restarts or time limits as the only fix; extra uvicorn workers before the handler fix; compute optimization as a substitute for limits.
- **Constraints to preserve:** the API and workers share the broker and the ticket-artifact volume; aggregate updates stay correct across shard completions; existing clients need no changes beyond handling the new rejection.
- **Expected validation:** KWIC completes during a long N-gram run; process bounds hold; killed children and expired limits fail the ticket; N-gram results are unchanged under the limits; event-loop responsiveness under a blocking request.
- **Open questions:** see Open Questions. Resolve 1–4 and 6 before the containment phase is implemented. Resolve 5 after measurement.

## Recommended Delivery Order

1. Immediate fix: default signal handling in pool children, and regression tests (merged into `dev` in #405). Promote and deploy it, then restart the production worker.
2. Containment: separate queues and workers, prefetch of one, process cap, time limits, `ProcessPoolExecutor`, and the handler change.
3. Hit limit at submit time, once the threshold is chosen.
4. Measure queue wait, task duration, CPU, memory and process counts under representative load.
5. Decide on the long-term scheduler from those measurements.

## Open Questions

1. What are the initial values for `ngrams.num_processes`, the soft and hard time limits, and the hit limit? These depend on production host capacity and task durations, which this proposal does not record.
2. How should the hit limit treat phrase queries, given that the DTM estimate counts single tokens only?
3. Should the start method be `spawn` or `forkserver`, given measured startup cost?
4. Which handlers, besides the ones named here, do blocking work on the event loop, and is the shared state they touch safe across threads? In particular, does any handler or in-process background task run CQP queries? If so, it needs its own `data_dir` per call, or a lock around the `cwb-ccc` cache, before it can run in the thread pool.
5. After containment, is N-gram queue wait time still bad enough to need a fair scheduler, and which mechanism should it use?
6. What value should `ngrams.num_processes` start at? Whether the incident was an OOM kill can no longer be checked, because the journal's oldest kept entries are from 14:39:47 CET on 2026-11-12. Choose the value from the host's measured capacity instead (32 CPUs, about 36 GB available). A starting point of 8, the same as KWIC, leaves room for the parent's aggregate and the KWIC pool.

## Final Recommendation

Deploy the hang fix (#405, merged into `dev`) now. It removes the confirmed cause of the multi-day outages. Then approve the short-term containment as one change: isolation, process cap, time limits, pool-failure handling, a size limit, and moving blocking handlers off the event loop. Isolation alone would protect KWIC but still leave N-gram tickets that never finish, and it would not help API requests that wait on the event loop. Decide on fair N-gram scheduling after measuring the contained system.
