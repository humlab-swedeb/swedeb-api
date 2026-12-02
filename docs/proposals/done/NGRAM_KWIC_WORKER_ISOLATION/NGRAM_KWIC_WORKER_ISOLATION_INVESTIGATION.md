# N-Gram Worker Hang: Investigation Notes

## Purpose

This document records the evidence behind [Isolate and Bound N-Gram Ticket Execution](./NGRAM_KWIC_WORKER_ISOLATION.md): the production incidents, how the root cause was found and reproduced, the memory analysis, and the recovery on 2026-11-29. The proposal holds the decisions and the work. Read this when you need to check a claim the proposal makes, or when you investigate the next incident.

## Root Cause Evidence

The mechanism is summarized in the proposal's [Root cause](./NGRAM_KWIC_WORKER_ISOLATION.md#root-cause-confirmed-2026-11-28). In more detail:

1. **Celery's SIGTERM handler does not stop the process.** It prints `worker: Warm shutdown (MainProcess)`, sets a flag and returns (`celery/apps/worker.py`, `_shutdown_handler`). It decides whether it runs in the main process by using billiard's process name. A child forked by the standard-library pool keeps that name, so the handler also prints and swallows SIGTERM in pool children.
2. **The pool children inherit this handler.** `execute_ngrams_multiprocess` and `execute_kwic_multiprocess` created `multiprocessing.Pool` with the default `fork` start method, inside the Celery worker process.
3. **The result-store callback runs inside the `with mp.Pool(...)` block** (`core/n_grams/multiprocess.py`, `core/kwic/multiprocess.py`). If it raises, or if a shard raises, the block's `__exit__` calls `pool.terminate()`. That sends SIGTERM to every child and then waits for each one to exit.
4. **Children that swallow SIGTERM never exit,** so the parent waits forever. The exception never reaches the ticket service, and nothing is logged. The worker task never ends, and the solo worker takes no further messages.

**The hang does not depend on the trigger.** Any exception in a shard or a result callback, while other children are still busy, has the same effect. After a successful run every child is idle when `terminate()` runs, and each one exits when the pool tells it to stop. So normal tickets finish and only failing ones hang. Children that were busy when SIGTERM arrived ignore it, finish their shard, and then block forever trying to return a result that no one reads.

### What raised the exception

This is not known. The hang happened before the exception could reach the ticket service's `logger.exception`, so it was never logged. Two candidates were ruled out:

- **An expired ticket.** `execute_ticket_task` calls `ResultStore.adopt_ticket`, which re-creates a ticket that is missing from the store, so an expired ticket does not by itself make the callback raise.
- **The query itself.** The stuck query, `reglerad invandring`, runs without errors on the local copy of the same corpus version (v1.4.1), with 32 processes, in all three modes and for widths 2–5.

That leaves something specific to the production environment, such as the result-store write, the Redis ticket state, or a CQP call. With the fix, the exception reaches the service and is logged, so the next occurrence will name it.

### Production evidence (2026-11-28)

- The worker's main process had run for 203 hours with no task finished. `celery inspect active` got an answer only from the other worker, which means the multiprocessing worker was busy. 66 messages were waiting in the `multiprocessing` queue.
- The stuck ticket searched for the rare phrase `reglerad invandring`. Its shards finished within a second, with 0 to 458 matches each. So the hang does not depend on query size or cost.
- Exactly 14 lines of `worker: Warm shutdown (MainProcess)` were logged at 11:49:38 CET on 2026-11-20, and exactly 14 pool children were still alive (state `S`, about 660 MB each, most of it shared with the parent). The other 17 children had exited and were never reaped (state `Z`), together with dozens of exited `sh` processes from CQP.
- On 2026-11-12 at 14:40:18 CET, the same line was logged 29 times in one second, which fits the same pattern.

### Reproduction

- With a plain script, an exception inside `with mp.Pool(...)` reaches the parent when the default SIGTERM handler is in place. When a handler that swallows SIGTERM is installed before the fork, the parent hangs. Even `timeout`'s SIGTERM is swallowed, and only SIGKILL ends it.
- The same happens with the real `execute_ngrams_multiprocess` and a callback that raises `ResultStoreNotFound`. It returns with the default handler, and hangs with the Celery-style handler.
- `tests/regression/test_pool_terminate_regression.py` (#405) keeps this as a test for both N-gram and KWIC.

## Incident Timeline

### 2026-11-12

An N-gram task was received and had not completed in a later log snapshot. The worker had 889 PIDs and used about 2.5 GB of memory. After the worker was restarted at about 14:38, the next KWIC search returned within seconds. The time zone of the incident notes is not recorded; container log times are in UTC.

The host was not rebooted that day: the worker's log process kept the same PID from 2026-11-12 until the reboot on 2026-11-19. The journal's oldest kept entries are from 14:39:47 CET on 2026-11-12. That is where retention starts, not a boot. So the kernel log and the worker log from before the incident are gone, apart from the snapshot quoted above.

At 14:40:18 CET, the worker logged `worker: Warm shutdown (MainProcess)` 29 times in the same second. Each pool child that is stopped prints this line, so the 29 lines most likely show a pool of about 29 children being stopped together. That matches an N-gram pool, and the time matches the recovery. This is an interpretation of the log, not a confirmed fact.

### 2026-11-12 to 2026-11-28

From the worker log, extracted on 2026-11-28:

- **Host reboot on 2026-11-19,** between 16:12 and 16:21 CET (`uptime` confirms the boot at 16:21). The worker logged one clean stop beforehand, with no pool running. The kernel log from 12:00 until the reboot shows no OOM kills and no hung-task warnings.
- **Worker stop and start on 2026-11-20.** A clean stop at 10:34:21 CET, then a new container at 11:49:29 CET (10:49:29 UTC in the container log).
- **One N-gram ticket that never finished.** `eb35c36b-…` was received at 11:49:37 CET on 2026-11-20, the moment the new worker became ready, so it had been waiting in the queue. It hung within a second, and the worker was still stuck on it on 2026-11-28.
- **No other task received or finished** after that, because the stuck task blocked the worker.

A full-size pool that is still alive fits the 889 PIDs of the first incident whether the task was computing or hung: podman counts threads, and each pool child runs a CQP process and library threads.

### Recovery (2026-11-29)

1. The worker was stopped and the 66 waiting messages were deleted from the `multiprocessing` queue.
2. A first rebuild used an older `Containerfile` pinned to backend `v0.6.0`, which has no ticket code and no fix. It was not deployed.
3. The image was rebuilt on the host with `docker/standalone/build-image` (#412), from backend `staging` (`caba09e`, which contains #405) and frontend `staging` (`26307e1`), as `localhost/swedeb-api:staging`. The production quadlets were changed to run that tag.
4. The API container then failed to start with `PermissionError` on `/app/config/config.yml`. The file was `600` and its folders `700`, so the container's user (UID 1021, mapped to a different host UID by rootless podman) could not reach it. Changing them to `644` and `711` fixed it.
5. `/v1/metadata/start_year` returned `200`, and an N-gram ticket succeeded in 2.2 s.

## Memory Analysis

This analysis was written before the root cause was found, when an OOM-killed child was the leading hypothesis. The root cause does not need an OOM kill, but the numbers still matter for choosing `ngrams.num_processes`.

A measurement on a development machine (32 CPUs, ample memory, 2026-11-28) made a hang the more likely explanation. The heaviest realistic query, `och` with n=2 over the full corpus, finished on the multiprocess path in 210 s with 32 processes, and 81 % of that time was the serial merge in the parent process. See [Query Execution Architecture](../../QUERY_EXECUTION_ARCHITECTURE/QUERY_EXECUTION_ARCHITECTURE.md#option-c-first-results-2026-11-28).

With no memory limit on the containers, only the host-wide OOM killer can stop a process for using too much memory. A heavy query can come close to that point: 32 children at 0.4–0.8 GB each, plus a parent holding several GB (9.2 GB peak in the measured run), plus up to 8 KWIC children, against about 36 GB available. Wider n-grams need more. How an OOM kill would play out depends on which process it hits:

- **Killing a pool child** leaves `imap_unordered` waiting forever, and the worker stays up and blocked. This matches the incidents, where the worker had to be restarted by hand.
- **Killing the parent** would end the Celery worker. `Restart=always` would then restart it without anyone stepping in, which does not match the incidents.

The 2.5 GB in the 2026-11-12 snapshot is far below what a busy pool on a heavy query uses. It fits a pool whose children sat mostly idle while the parent waited (an idle forked child measured 125 MB on the development machine), or a lighter query. The kernel log cannot settle it: it shows no OOM kill from the start of retention, 14:39:47 CET on 2026-11-12, to the end of that day. The OOM explanation therefore stays an inference.

Podman's default PID limit per container is 2048, unless `containers.conf` changes it. The 889 PIDs of the first incident are below that.

## Logging Gaps

- The journal kept about two weeks: on 2026-11-28, the worker's journal went back to 14:40:15 on 2026-11-12. It survived the 2026-11-19 reboot.
- Most Celery task lines were missing from the journal for this period, so the timeline relies on the few lines that were kept. Why they are missing is not known; journald rate limiting is one possible cause.
- Rootless containers write to the service user's journal. Read them as `swedeb_production`, for example `journalctl --user CONTAINER_NAME=swedeb-multiprocessing-worker`.
