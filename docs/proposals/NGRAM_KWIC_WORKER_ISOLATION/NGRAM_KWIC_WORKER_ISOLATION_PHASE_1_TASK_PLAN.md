# Phase 1 Task Plan: Containment

## Phase Summary

- **Phase:** Phase 1, Containment, from the [Phase Plan](./NGRAM_KWIC_WORKER_ISOLATION_PHASE_PLAN.md). Source proposal: [NGRAM_KWIC_WORKER_ISOLATION.md](./NGRAM_KWIC_WORKER_ISOLATION.md).
- **Goal:** a running or failing N-gram ticket can no longer block KWIC tickets or other API requests, and every N-gram or KWIC ticket ends within a bounded time.
- **Readiness:** Validated. The phase is marked ready in the phase plan, and the in-phase questions it lists are settled in Repository Findings below.
- **Dependencies:** the hang fix (#405) and the cheaper merge (#417) are on `dev`. #418 (`RunInit=true`) and #420 (quadlet rename) are on `dev`; the new worker quadlet follows them.
- **Constraints:** ticket endpoints, status values, partial-aggregate updates and final result shapes stay the same. The API and all workers share the Redis broker and the `swedeb-kwic-cache` ticket volume. New configuration keys go in `config/config.yml`, `tests/templates/config.yml.jinja` and `tests/config.yml`.

Acceptance criteria:

1. `PH1-AC-1` (from `P-AC-1`) Celery routing and API dispatch send N-gram tickets to the configured N-gram queue and KWIC tickets to `multiprocessing`, and each queue has its own worker in the quadlets.
2. `PH1-AC-2` (from `P-AC-2`) An N-gram ticket never starts more children than `ngrams.num_processes`, and the N-gram worker runs at most one ticket at a time.
3. `PH1-AC-3` (from `P-AC-3`) While a long N-gram ticket runs, a submitted KWIC ticket starts and completes.
4. `PH1-AC-4` (from `P-AC-4`) An N-gram ticket whose child is killed reaches error status promptly and frees the worker.
5. `PH1-AC-5` (from `P-AC-4`) An N-gram or KWIC ticket that receives no shard result within the stall timeout, or that runs past the hard ceiling, reaches error status and frees the worker. A ticket that keeps completing shards is not stopped by the stall timeout.
6. `PH1-AC-6` (from `P-AC-6`) While a blocking N-gram page, KWIC page, estimate or word-trends request runs, a concurrent KWIC status request returns promptly.
7. `PH1-AC-7` (from `P-AC-7`) Partial and final N-gram results and the ticket API contracts are unchanged for queries under the limits.
8. `PH1-AC-8` (from `P-AC-8`) Runtime and development documentation describe the queues, workers, process cap, stall timeout, hard ceiling, prefetch setting and the capture checklist.

**Implementation handoff:** if the repository state conflicts with a finding below, stop and report the evidence. Do not invent a replacement design or widen the scope.

## Repository Findings

**Repository basis:** branch `dev` at `518a03e`, planned 2026-11-29, clean worktree. Baselines in Validation And Testing were run on this commit. Updated for #423 (`dev` at `c6730a9`, promoted to `staging` in #424), which shipped `T3.3` and the two result-page handlers of `T3.1` ahead of the rest of the phase. The rest of `T3.1`, `T3.2`, `T3.4` and `T3.5` were done on branch `refactor/run-remaining-tool-handlers-in-thread-pool` from `dev` at `e04b82f` (#427). Area 1 was done on `feat/isolate-ngram-tickets-on-own-queue` from `dev` at `966ea87` (#431). Area 2 was done on `feat/bound-shard-execution` from `dev` at `7a58931` (#435). Area 4 was done on `docs/ngram-kwic-worker-isolation` from `dev` at `3be56c5`.

| Evidence | Finding | Planning implication |
| --- | --- | --- |
| `api_swedeb/celery_app.py::_build_queue_config`, `configure_celery` | Two queues (`celery.default_queue`, `celery.multiprocessing_queue`); `execute_kwic_ticket` and `execute_ngrams_ticket` both route to the multiprocessing queue. No prefetch setting. | Add an N-gram queue parameter and route; add prefetch settings in the same config dict. |
| `api_swedeb/api/v1/endpoints/ngrams_router.py::submit_ngrams_query` | Dispatches with `queue=get_multiprocessing_queue_name()`. | Dispatch with a new `get_ngrams_queue_name()`. |
| Celery 5.6.3 (`celery.app.defaults.NAMESPACES`) | `worker_prefetch_multiplier` and `worker_disable_prefetch` exist. With early acknowledgement, a prefetch multiplier of 1 alone still lets a busy solo worker reserve the next message. | Set `worker_prefetch_multiplier=1` and `worker_disable_prefetch=True`. Do not use `task_acks_late`: with a 2-hour ceiling it would exceed Redis's default 1-hour visibility timeout and redeliver running tickets. |
| `api_swedeb/celery_tasks.py::_is_kwic_only_worker`, `_on_worker_init` | Detects `--queues=multiprocessing` in `sys.argv`; any other worker runs the full `CorpusLoader.preload()`. | The N-gram path (`ngrams_ticket_service._get_worker_ngrams_service`, `_get_worker_result_store`) uses no `CorpusLoader`, so an N-gram-only worker must skip the preload. |
| `docker/quadlets/multiprocessing-worker.container` | Solo worker, `--concurrency=1 --queues=multiprocessing`, `RunInit=true`, shared volumes. | Model the N-gram worker quadlet on it. |
| `api_swedeb/core/process_pool.py::create_shard_pool` | `mp.Pool` with the default `fork` start method and `reset_signal_handlers` as initializer. Used by `core/kwic/multiprocess.py::execute_kwic_multiprocess` and `core/n_grams/multiprocess.py::execute_ngrams_multiprocess` through `imap_unordered`. | Replace with one helper that both orchestrators use. `imap_unordered` waits forever when a child dies. |
| Python 3.13.3 (`pyproject.toml` `requires-python = ">=3.13"`) | `ProcessPoolExecutor` has no `terminate_workers()` or `kill_workers()` (added in 3.14). `shutdown(cancel_futures=True)` does not stop running children. | Terminate live children through `executor._processes` on error, with a comment to switch to `terminate_workers()` on Python 3.14. |
| `kwic_worker`, `ngrams_worker`, `core/kwic/singleprocess.py`, `core/n_grams/compute.py` | Shard workers are module-level and read no `ConfigValue`; only the orchestrators read configuration. Arguments and results are already pickled for `mp.Pool`. | A `forkserver` start method needs no worker changes. Children no longer inherit Celery's signal handlers. |
| `tests/regression/test_pool_terminate_regression.py` | Scenarios run in `python -c` subprocesses and replace `module.ngrams_worker` / `module.kwic_worker` with functions defined in that script. | Under `forkserver`, children import workers by module path, so the fake shard functions must move to an importable module. `tests/__init__.py` and `tests/regression/__init__.py` exist. |
| `api_swedeb/api/services/ngrams_ticket_service.py::NGramsTicketService.execute_ticket` | Calls `execute_ngrams_multiprocess(..., num_processes=None)`; `None` means `mp.cpu_count()` (32 in production) and the shard count defaults to the process count. Exceptions are caught and stored with `store_error(..., "Failed to generate n-gram results")`. | Read `ngrams.num_processes` and `ngrams.num_shards`. A stall, ceiling or broken-pool exception reaches the existing error path unchanged. |
| Production memory (proposal, Current Behavior) | One N-gram shard of 5 years peaks at 400–766 MB. | Keep shards at the current production size: `ngrams.num_shards: 32` with `ngrams.num_processes: 8`. Eight 20-year shards could need several GB per child. |
| `api_swedeb/api/services/kwic_ticket_service.py::execute_ticket` | Same catch-all error path (`"Failed to generate KWIC results"`). KWIC reads `kwic.num_processes` (8) and `kwic.num_shards` (24). | KWIC gets the stall timeout and ceiling from the shared helper; its limits do not change. |
| `kwic_router.py`, `ngrams_router.py`, `word_trends_router.py` | All handlers were `async def`; #423 made `get_kwic_ticket_results` and `get_ngrams_ticket_page` plain `def`. Only `download_kwic_ticket` awaits (`KWICTicketService.get_full_artifact`, which polls with `asyncio.sleep`); the rest call blocking code: Redis, feather reads and sorts, DTM sums. | Convert the remaining non-awaiting handlers in the three routers to `def`. Keep `download_kwic_ticket` async and move its feather read and serialization to a thread. |
| Router tests | `test_kwic_router.py`, `test_ngrams_ticket.py`, `test_word_trends_router.py`, `test_tool_router.py`, `test_kwic_archive_endpoints.py`, `test_archive_endpoints.py`, `test_downloads_router.py` call handlers with `asyncio.run(handler(...))`. #423 changed the calls to the two result-page handlers. | Calls to the remaining converted handlers must become direct calls. |
| `api_swedeb/core/utility.py::Lazy.value` | `CorpusLoader` loads the vectorized corpus, person codecs, repository and speech index through `Lazy`, and `startup.preload` is `false` in `config/config.yml`. Without a lock, 8 concurrent first reads ran the factory 8 times. #423 added the lock. | Done (`T3.3`). |
| `api_swedeb/api/services/result_store.py::_cache_artifact_locked` | The artifact cache is guarded by a `threading.Lock` but bounded only by `cache.artifact_cache_max_entries` (16), keyed by `(ticket_id, shards_complete)`. The API container used 14 GB on 2026-11-29. | Evict superseded versions of the same ticket and add a byte bound. The other result-store state is already lock-protected. |
| `docs/DESIGN.md`, `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/DIAGRAMS.md` | Describe two queues; `DESIGN.md` says N-gram tickets go to `queue="celery"`, which was already wrong. | Update all four. |
| `scripts/capture_stuck_worker.sh` | On `dev`; captures OOM kills, process tree, `py-spy` (from PATH or a wheel), logs, Redis queues. | Use it as the capture checklist and the documented `py-spy` attach method; no image change. |
| `tests/api_swedeb/test_celery_integration.py` | Uses fakeredis; there is no live-worker test harness. | The KWIC-during-N-gram check and the killed-child check on a deployment are manual (`V-15`). |

Settled in-phase questions from the phase plan:

- **`--pool=solo` and Celery time limits:** not needed. The ceiling is enforced in the shard helper for both pools (`T2.1`). It covers the shard phase, where every unbounded wait happens; the steps after it (final merge, storing the result) do bounded CPU and disk work.
- **Start method:** `forkserver`, with the shard modules preloaded in the fork server. `spawn` re-imports pandas and `ccc` in every child. Startup cost is measured in `V-16` and recorded; `spawn` is the fallback only if `forkserver` fails in the container.
- **Blocking handlers and shared state:** see the router, `Lazy` and result-store rows above. No handler in the three routers runs CQP in the API process.
- **Artifact cache:** bounded by count only; bound it in `T3.4`.
- **N-gram shard count:** set separately as `ngrams.num_shards: 32`.

Initial values (all configuration, tuned in Phase 3): `ngrams.num_processes: 8`, `ngrams.num_shards: 32`, stall timeout 600 s and hard ceiling 7200 s for both N-gram and KWIC, `cache.artifact_cache_max_bytes: 4294967296` (4 GiB).

## Scope

**In scope**

- N-gram queue, routing, dispatch, worker start-up and quadlet.
- Prefetch settings for all Celery workers.
- One shard-execution helper with `ProcessPoolExecutor`, `forkserver`, stall timeout, hard ceiling and dead-child detection, used by N-gram and KWIC.
- N-gram process cap and shard count.
- Plain `def` for blocking handlers in the KWIC, N-gram and word-trends routers; a lock in `Lazy`; artifact-cache bounds.
- Start and end log lines for shard execution.
- Documentation of queues, workers, limits, prefetch and the capture checklist.

**Out of scope**

- The submit-time hit limit (Phase 2) and the scheduler decision (Phase 3).
- The deprecated endpoints, which keep `async def` and the shared `cwb-ccc` data directory.
- Uvicorn access-log timestamps and request-duration logging (deferred by the user on 2026-11-29).
- Extra uvicorn workers, `task_acks_late`, Celery-level time limits, and a `py-spy` install in the image.
- Changes to the staging Makefile targets.

**Affected layers:** Celery configuration and tasks, quadlets, `core/process_pool.py`, both multiprocess orchestrators, N-gram and KWIC ticket services, three routers, `core/utility.py`, `ResultStore`, configuration files, tests and four documents.

## Work Breakdown

### Area 1: Isolate N-gram tickets on their own queue and worker

**Objective:** N-gram tickets go to the `ngrams` queue, consumed only by a dedicated solo worker that holds no queued message while busy.

**Affected code:** `api_swedeb/celery_app.py`, `api_swedeb/celery_tasks.py`, `api_swedeb/api/v1/endpoints/ngrams_router.py::submit_ngrams_query`, `config/config.yml`, `config/debug.config.yml`, `tests/templates/config.yml.jinja`, `tests/config.yml`, `docker/quadlets/ngrams-worker.container` (NEW).

**Dependencies:** none.

**Tasks:**

* [x] `T1.1` **Change:** Route N-gram tickets to a configurable N-gram queue.
  * **Target:** `api_swedeb/celery_app.py::_build_queue_config`, `configure_celery`, new `get_ngrams_queue_name`, new constant `DEFAULT_NGRAMS_QUEUE = "ngrams"`.
  * **Current → required:** two queues, N-gram routed to `multiprocessing` → three queues, `api_swedeb.execute_ngrams_ticket` routed to the N-gram queue, which `celery_app.conf.ngrams_queue` exposes.
  * **Implementation:** add an `ngrams_queue` parameter to `_build_queue_config`; add it to `task_queues` when it differs from the others; read `celery.ngrams_queue` (default `"ngrams"`) in `configure_celery`; add `get_ngrams_queue_name()` mirroring `get_multiprocessing_queue_name()`.
  * **Constraints:** KWIC stays on `multiprocessing`; speeches and word-trend speeches stay on the default queue.
  * **Validation:** `V-1`.
* [x] `T1.2` **Change:** Stop busy workers from reserving queued messages.
  * **Target:** `api_swedeb/celery_app.py`, the `celery_app.conf.update(...)` call at import and in `configure_celery`.
  * **Current → required:** default prefetch (multiplier 4) → `worker_prefetch_multiplier=1` and `worker_disable_prefetch=True`.
  * **Constraints:** no `task_acks_late` (see Repository Findings).
  * **Validation:** `V-1`; queued-message check in `V-15`.
* [x] `T1.3` **Change:** Dispatch N-gram tickets to the N-gram queue.
  * **Target:** `api_swedeb/api/v1/endpoints/ngrams_router.py::submit_ngrams_query`.
  * **Current → required:** `queue=get_multiprocessing_queue_name()` → `queue=get_ngrams_queue_name()`.
  * **Validation:** `V-2`.
* [x] `T1.4` **Change:** Skip `CorpusLoader` preload on an N-gram-only worker.
  * **Target:** `api_swedeb/celery_tasks.py::_is_kwic_only_worker`, `_on_worker_init`.
  * **Current → required:** only `--queues=multiprocessing` is detected → replace `_is_kwic_only_worker` with `_worker_queues() -> set[str]` that parses `--queues=a,b` and `--queues a,b` from `sys.argv`. Compare against `get_multiprocessing_queue_name()` and `get_ngrams_queue_name()` after `configure_celery()`: KWIC-only keeps the slim speech-index warm-up, N-gram-only loads nothing, any other worker calls `preload()`.
  * **Validation:** `V-3`.
  * **Progress:** `_worker_queues` also accepts `-Q a,b` and `-Qa,b`. The `_on_worker_init` docstring named a `preload_kwic()` method that does not exist; it now describes the three cases.
* [x] `T1.5` **Change:** Add the N-gram queue key to configuration.
  * **Target:** `celery.ngrams_queue: ngrams` in `config/config.yml`, `config/debug.config.yml`, `tests/templates/config.yml.jinja` and `tests/config.yml`, next to `multiprocessing_queue`.
  * **Validation:** `V-1`, `V-12`.
  * **Progress:** `tests/templates/config.yml.jinja` had no `celery:` section, so the key went into a new `celery:` section that holds only `ngrams_queue`; the other Celery keys there keep their code defaults.
* [x] `T1.6` **Change:** Add the N-gram worker quadlet.
  * **Target:** `docker/quadlets/ngrams-worker.container` (NEW).
  * **Implementation:** copy `multiprocessing-worker.container`; set `Description=Swedeb N-gram Worker`, `ContainerName=swedeb-ngrams-worker`, `Exec=celery -A api_swedeb.celery_tasks worker --loglevel=info --pool=solo --concurrency=1 --queues=ngrams`, and the comment that the queue name must match `celery.ngrams_queue`. Keep the same image, network, volumes, tmpfs, environment, hardening, `RunInit=true` and `[Service]` and `[Install]` sections.
  * **Validation:** `V-14`.

**Completion evidence:** `V-1`, `V-2`, `V-3` and `V-14` pass.

### Area 2: Bound shard execution and cap N-gram processes

**Objective:** N-gram and KWIC shards run in a `forkserver` `ProcessPoolExecutor`. A dead child, a stall or an expired ceiling raises at once and the children are stopped. N-gram tickets use at most `ngrams.num_processes` children.

**Affected code:** `api_swedeb/core/process_pool.py`, `api_swedeb/core/n_grams/multiprocess.py::execute_ngrams_multiprocess`, `api_swedeb/core/kwic/multiprocess.py::execute_kwic_multiprocess`, `api_swedeb/api/services/ngrams_ticket_service.py::NGramsTicketService.execute_ticket`, configuration files, `tests/regression/test_pool_terminate_regression.py`, `tests/regression/pool_scenarios.py` (NEW), `tests/api_swedeb/core/test_process_pool.py` (NEW), `tests/api_swedeb/core/test_ngrams_multiprocess_orchestrator.py` (NEW), `tests/api_swedeb/api/services/test_ngrams_ticket_failures.py` (NEW), `tests/api_swedeb/api/services/test_kwic_ticket_service.py`.

**Dependencies:** none. Independent of Area 1.

**Tasks:**

* [x] `T2.1` **Change:** Add a bounded shard runner.
  * **Target:** `api_swedeb/core/process_pool.py`: new `ShardTimeoutError(RuntimeError)` and `run_shards(worker, worker_args, *, num_processes, stall_timeout_s, max_runtime_s) -> Iterator[R]`. Remove `create_shard_pool` once both orchestrators use `run_shards`; keep `reset_signal_handlers`.
  * **Current → required:** `mp.Pool` with `fork` and no timeouts → a generator that yields each worker result in completion order and raises on a dead child, a stall or the ceiling.
  * **Implementation:**
    1. Create `ProcessPoolExecutor(max_workers=num_processes, mp_context=ctx, initializer=reset_signal_handlers)`, where `ctx = mp.get_context("forkserver")` and `ctx.set_forkserver_preload(["api_swedeb.core.n_grams.multiprocess", "api_swedeb.core.kwic.multiprocess"])` is called once at module level.
    2. Submit every argument tuple. Record `deadline = time.monotonic() + max_runtime_s`.
    3. Loop while futures are pending: `concurrent.futures.wait(pending, timeout=min(stall_timeout_s, deadline - now), return_when=FIRST_COMPLETED)`. If nothing finished, raise `ShardTimeoutError`, naming the stall timeout or the ceiling, whichever ran out. Otherwise yield `future.result()` for each finished future; a dead child raises `BrokenProcessPool` here. Time spent by the caller between yields is not counted, because each wait starts when the generator resumes.
    4. In `finally`: on normal completion call `shutdown(wait=True)`. On any exception or `GeneratorExit`, call `shutdown(wait=False, cancel_futures=True)`, then `terminate()` and `join(timeout=5)` every process in `executor._processes.values()`, with a `# pylint: disable=protected-access` and a comment to use `terminate_workers()` on Python 3.14.
  * **Constraints:** results and arguments must stay picklable, as today. Log the error with `loguru.logger` before re-raising.
  * **Validation:** `V-4`, `V-16`.
  * **Progress:** done. `shutdown()` sets `executor._processes` to `None` on Python 3.13, so `_stop_executor` copies the process list before calling it. Both orchestrators wrap the generator in `contextlib.closing`, so the children are stopped as soon as a shard callback raises, not when the generator is garbage-collected.
* [x] `T2.2` **Change:** Use `run_shards` for N-gram shards and add N-gram limits.
  * **Target:** `api_swedeb/core/n_grams/multiprocess.py::execute_ngrams_multiprocess`; `api_swedeb/api/services/ngrams_ticket_service.py::NGramsTicketService.execute_ticket`.
  * **Current → required:** `create_shard_pool` + `imap_unordered`, `num_processes=None` → `run_shards(ngrams_worker, worker_args, num_processes=..., stall_timeout_s=..., max_runtime_s=...)`. The service passes `num_processes=ConfigValue("ngrams.num_processes", default=8)` and `num_shards=ConfigValue("ngrams.num_shards", default=32)`. The orchestrator reads `ngrams.stall_timeout_seconds` (default 600) and `ngrams.max_runtime_seconds` (default 7200), as it already reads `kwic.default_min_year`.
  * **Implementation:** log one line before the shards start (ticket-independent: shard count, process count, year range) and one after they finish or fail (elapsed seconds, shards completed). Merge and callback logic from #417 stays unchanged.
  * **Constraints:** `ShardTimeoutError` and `BrokenProcessPool` propagate to `execute_ticket`, which already stores the error status.
  * **Validation:** `V-6`, `V-7`, `V-12`.
* [x] `T2.3` **Change:** Use `run_shards` for KWIC shards.
  * **Target:** `api_swedeb/core/kwic/multiprocess.py::execute_kwic_multiprocess`.
  * **Current → required:** `create_shard_pool` + `imap_unordered` → `run_shards(kwic_worker, ...)` with `kwic.stall_timeout_seconds` (default 600) and `kwic.max_runtime_seconds` (default 7200). Keep `kwic.num_processes` and `kwic.num_shards`, the result ordering and the cut-off logic. Add the same start and end log lines as `T2.2`.
  * **Validation:** `V-7`, `V-12`.
* [x] `T2.4` **Change:** Add the limit keys to configuration.
  * **Target:** `config/config.yml`, `tests/templates/config.yml.jinja`, `tests/config.yml`.
  * **Implementation:** under `ngrams:` add `num_processes: 8`, `num_shards: 32`, `stall_timeout_seconds: 600`, `max_runtime_seconds: 7200`; under `kwic:` add `stall_timeout_seconds: 600`, `max_runtime_seconds: 7200`. Keep `partial_write_interval_seconds` and the test template's value of `0`.
  * **Validation:** `V-12`.
* [x] `T2.5` **Change:** Make the pool regression test work with `forkserver` children.
  * **Target:** `tests/regression/pool_scenarios.py` (NEW); `tests/regression/test_pool_terminate_regression.py`.
  * **Current → required:** fake shard functions defined in the `python -c` script → `busy_shard` and `failing_callback` defined in `tests/regression/pool_scenarios.py`, imported by the scenarios, so `forkserver` children can import them by module path. Run the subprocess with the repository root as working directory. Keep the swallowing SIGTERM handler in the parent and the 60 s scenario timeout.
  * **Validation:** `V-5`.

**Completion evidence:** `V-4` to `V-7`, `V-12` and `V-16` pass or are recorded.

### Area 3: Keep the API event loop free

**Objective:** blocking work in the KWIC, N-gram and word-trends routers runs in FastAPI's thread pool, and the state it shares is safe across threads.

**Affected code:** `api_swedeb/api/v1/endpoints/kwic_router.py`, `ngrams_router.py`, `word_trends_router.py`, `api_swedeb/api/services/kwic_ticket_service.py::get_full_artifact`, `api_swedeb/core/utility.py::Lazy`, `api_swedeb/api/services/result_store.py`, configuration files, the router tests listed in Repository Findings, `tests/api_swedeb/core/test_utility_core.py`, `tests/api_swedeb/api/services/test_result_store.py`, `tests/api_swedeb/api/endpoints/test_event_loop_responsiveness.py` (added in #423).

**Dependencies:** `T3.3` before `T3.1` is deployed (done in #423). `T3.4` before the remaining `T3.1` handlers are deployed; #423 shipped the two page handlers without it, because only one large result is loaded at a time in production today.

**Tasks:**

* [x] `T3.1` **Change:** Convert non-awaiting handlers to `def`.
  * **Progress:** `get_kwic_ticket_results` and `get_ngrams_ticket_page` done in #423, with their tests. The other 19 handlers in the three routers converted on `refactor/run-remaining-tool-handlers-in-thread-pool`; `download_kwic_ticket` is the only `async def` left in them. 52 `asyncio.run` calls in `test_tool_router.py`, `test_word_trends_router.py`, `test_ngrams_ticket.py` and `test_kwic_router.py` became direct calls; `test_kwic_archive_endpoints.py`, `test_archive_endpoints.py` and `test_downloads_router.py` call no converted handler.
  * **Target:** every remaining `async def` route handler in `kwic_router.py`, `ngrams_router.py` and `word_trends_router.py` except `download_kwic_ticket`.
  * **Current → required:** blocking calls on the event loop → FastAPI runs the handlers in its thread pool.
  * **Implementation:** change `async def` to `def`; no other changes. Update every test that calls a converted handler as `asyncio.run(handler(...))` to call it directly; keep `asyncio.run` for `download_kwic_ticket` and for streaming-response helpers.
  * **Validation:** `V-8`, `V-9`.
* [x] `T3.2` **Change:** Move blocking work in the KWIC download off the event loop.
  * **Progress:** done on `refactor/run-remaining-tool-handlers-in-thread-pool`. Serialization is in `kwic_router.py::_serialize_kwic_download`, run with `asyncio.to_thread`. The local (non-Celery) branch of `get_full_artifact` also runs `result_store.load_artifact` in a thread, since it reads the same feather file.
  * **Target:** `kwic_router.py::download_kwic_ticket`; `kwic_ticket_service.py::KWICTicketService.get_full_artifact`.
  * **Current → required:** `pd.read_feather` and `to_csv` / `to_json` run on the event loop → `await asyncio.to_thread(pd.read_feather, artifact_path)` in `get_full_artifact`, and the serialization in the handler wrapped in `await asyncio.to_thread(...)`. The polling with `asyncio.sleep` stays.
  * **Validation:** `V-9`.
* [x] `T3.3` **Change:** Make `Lazy` thread-safe. Done in #423.
  * **Target:** `api_swedeb/core/utility.py::Lazy`.
  * **Current → required:** concurrent first access runs the factory more than once → a `threading.Lock` per instance with double-checked initialization in `value`; `is_initialized` unchanged.
  * **Validation:** `V-10`.
* [x] `T3.4` **Change:** Bound the artifact cache by memory and drop superseded versions.
  * **Progress:** done on `refactor/run-remaining-tool-handlers-in-thread-pool`. Sizes are kept in `_artifact_cache_sizes`; `_drop_cached_artifact_locked` and `_clear_artifact_cache_locked` keep both in step where entries were popped or cleared before.
  * **Target:** `api_swedeb/api/services/result_store.py::ResultStore.__init__`, `from_config`, `_cache_artifact_locked`.
  * **Current → required:** up to 16 entries of any size, one per `(ticket_id, shards_complete)` → caching a new version of a ticket removes its older versions, and entries are evicted oldest first while the total exceeds `cache.artifact_cache_max_bytes` (default 4 GiB). Size each entry once on insert with `artifact.memory_usage(deep=True).sum()`; keep the sizes next to the entries; an artifact larger than the limit is not cached.
  * **Constraints:** keep `cache.artifact_cache_max_entries` and the existing lock discipline (`*_locked` methods run under `self._lock`).
  * **Validation:** `V-11`.
* [x] `T3.5` **Change:** Add `cache.artifact_cache_max_bytes: 4294967296` to `config/config.yml`, `tests/templates/config.yml.jinja` and `tests/config.yml`.
  * **Validation:** `V-11`, `V-12`.

**Completion evidence:** `V-8` to `V-11` pass.

### Area 4: Document the deployment and diagnostics

**Objective:** operators and developers can see the three queues and workers, the limits and the capture procedure.

**Affected code:** `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/DESIGN.md`, `docs/DIAGRAMS.md`, the phase plan.

**Dependencies:** Areas 1–3.

**Tasks:**

* [x] `T4.1` **Change:** Update `docs/OPERATIONS.md`: the `celery` key list (`ngrams_queue`), the `kwic` and new `ngrams` key lists (limits, shard count, partial-write interval), `cache.artifact_cache_max_bytes`, the quadlet list and worker commands (`ngrams-worker.container`), the service order and restart commands, prefetch behavior, and a "Stuck worker" section: run `scripts/capture_stuck_worker.sh` before any restart, how it finds `py-spy`, what to send for analysis, journal retention (keep at least the time between an incident and its analysis) and a check that Celery task lines reach the journal.
  * **Validation:** `V-17`.
* [x] `T4.2` **Change:** Update `docs/DEVELOPMENT.md` (worker commands, the mode table at the KWIC and N-gram rows), `docs/DESIGN.md` (ticket service descriptions, the KWIC dispatch steps, the N-gram dispatch step that says `queue="celery"`, the `multiprocessing.Pool` constraint) and `docs/DIAGRAMS.md` (the worker diagrams and the dispatch flowchart) to describe three queues, the `forkserver` executor and the limits.
  * **Validation:** `V-17`.
* [x] `T4.3` **Change:** Update the phase plan's Phase 1 status and link this task plan from it.
  * **Progress:** done. While checking the documented idle state, a local run showed that after its first ticket a pool worker keeps a fork server and a `multiprocessing` resource tracker. Outside the plan, `docker/standalone/Makefile` (`status`, `check-idle`) now counts shard children instead of processes, so an idle worker is not reported as busy.
  * **Target:** `docs/proposals/NGRAM_KWIC_WORKER_ISOLATION/NGRAM_KWIC_WORKER_ISOLATION_PHASE_PLAN.md`.
  * **Validation:** `V-17`.

**Completion evidence:** `V-17` passes.

## Acceptance-Criteria Coverage

| Criterion | Task IDs | Validation IDs | Expected evidence |
| --- | --- | --- | --- |
| `PH1-AC-1` | `T1.1`, `T1.3`, `T1.5`, `T1.6` | `V-1`, `V-2`, `V-14` | Routing and dispatch tests name the `ngrams` and `multiprocessing` queues; the quadlet dry-run shows one worker per queue |
| `PH1-AC-2` | `T1.2`, `T1.6`, `T2.1`, `T2.2`, `T2.4` | `V-4`, `V-6`, `V-14` | The executor is created with `max_workers` from `ngrams.num_processes`; the N-gram worker runs `--concurrency=1` |
| `PH1-AC-3` | `T1.1`–`T1.6` | `V-1`, `V-15` | On a deployment, a KWIC ticket submitted during a long N-gram ticket reaches `ready` first |
| `PH1-AC-4` | `T2.1`, `T2.2` | `V-4`, `V-7`, `V-15` | A killed child raises `BrokenProcessPool` within seconds, and the ticket reaches `error` |
| `PH1-AC-5` | `T2.1`–`T2.5` | `V-4`, `V-5`, `V-7` | A stalled shard and an expired ceiling raise `ShardTimeoutError` and the tickets reach `error`; a slow but progressing run completes |
| `PH1-AC-6` | `T3.1`–`T3.5` | `V-8`, `V-9`, `V-10`, `V-11` | A KWIC status request returns while a blocking handler runs; `Lazy` initializes once under concurrency; the cache stays under its byte limit |
| `PH1-AC-7` | `T2.2`, `T2.3`, `T3.1` | `V-9`, `V-12` | Existing ticket, router, merge and KWIC integration tests pass unchanged apart from the direct-call updates |
| `PH1-AC-8` | `T4.1`–`T4.3` | `V-17` | Documents match the committed quadlets and configuration |

## Validation And Testing

| ID | Check and target | Command or method | Covers | Expected result | Baseline |
| --- | --- | --- | --- | --- | --- |
| `V-1` | Celery routing and settings. Extend `tests/api_swedeb/test_celery_app.py`: `configure_celery` with a config that sets `celery.ngrams_queue` gives `task_routes["api_swedeb.execute_ngrams_ticket"]["queue"] == "ngrams"`, KWIC still on `multiprocessing`, three entries in `task_queues`, `get_ngrams_queue_name() == "ngrams"`, `worker_prefetch_multiplier == 1`, `worker_disable_prefetch is True` | `uv run pytest tests/api_swedeb/test_celery_app.py -q` | `PH1-AC-1`, `PH1-AC-3` | Pass | Pass (with `test_celery_tasks.py` and `test_celery_integration.py`: 19 passed). After Area 1: 67 passed with `test_ngrams_ticket.py`; `test_celery_app.py` fails to import against the old `celery_app.py` |
| `V-2` | N-gram dispatch queue. Extend `tests/api_swedeb/api/endpoints/test_ngrams_ticket.py`: with `development.celery_enabled` true and `celery_app.send_task` patched, `submit_ngrams_query` calls `send_task` with `queue="ngrams"` | `uv run pytest tests/api_swedeb/api/endpoints/test_ngrams_ticket.py -q` | `PH1-AC-1` | Pass | Pass (in the 195 endpoint tests). After Area 1: `test_sends_celery_task_to_ngrams_queue_when_enabled` passes, fails against the old router; endpoint tests 201 passed |
| `V-3` | Worker start-up. Extend `tests/api_swedeb/test_celery_tasks.py`: with `sys.argv` patched to `--queues=ngrams`, `_on_worker_init` does not call `get_worker_corpus_loader`; with `--queues=multiprocessing` it warms only the speech index; with `--queues=celery` it calls `preload()` | `uv run pytest tests/api_swedeb/test_celery_tasks.py -q` | `PH1-AC-1` | Pass | Pass. After Area 1: 6 passed; the 4 new tests fail against the old `celery_tasks.py` |
| `V-4` | `run_shards`. NEW `tests/api_swedeb/core/test_process_pool.py`, with worker functions defined at module level in the test file: all results yielded for 6 quick shards with `num_processes=2`; a shard that calls `os.kill(os.getpid(), signal.SIGKILL)` raises `BrokenProcessPool` within 10 s; a shard that sleeps past `stall_timeout_s=1` raises `ShardTimeoutError`; `max_runtime_s=2` with shards that each finish in 0.5 s but total 4 s raises `ShardTimeoutError`; shards that each finish in 0.5 s with `stall_timeout_s=1` and 4 s total complete; after each error, every child has exited: wrap `concurrent.futures.ProcessPoolExecutor` with `unittest.mock.patch` and a subclass that records its instance, snapshot `executor._processes` before the error, and assert each process has `exitcode is not None` within 5 s; the start method is `forkserver` (`mp_context.get_start_method() == "forkserver"`) | `uv run pytest tests/api_swedeb/core/test_process_pool.py -q` | `PH1-AC-2`, `PH1-AC-4`, `PH1-AC-5` | Pass, whole file under 60 s | Not run: file is NEW. After Area 2: 7 passed in 8.6 s (adds a check that the children stop when the caller stops iterating early) |
| `V-5` | Pool regression | `uv run pytest tests/regression/test_pool_terminate_regression.py -q` | `PH1-AC-5`, `P-AC-0` | Pass: both scenarios print `raised: callback failed` within 60 s | Pass (3 passed). After Area 2: 3 passed with `forkserver` children and `pool_scenarios.py` |
| `V-6` | N-gram limits reach the executor. NEW `tests/api_swedeb/core/test_ngrams_multiprocess_orchestrator.py`: patch `api_swedeb.core.n_grams.multiprocess.run_shards` with a fake that records its keyword arguments and yields two flat shard frames; `execute_ngrams_multiprocess(..., num_processes=8, num_shards=32)` passes `num_processes=8`, builds 32 worker argument tuples, passes the configured stall and ceiling values, and returns the finalized aggregate. Extend `tests/api_swedeb/api/services/test_ngrams_ticket_partial_writes.py::_run_ticket` overrides check: the fake `execute_ngrams_multiprocess` receives `num_processes=8, num_shards=32` | `uv run pytest tests/api_swedeb/core/test_ngrams_multiprocess_orchestrator.py tests/api_swedeb/api/services/test_ngrams_ticket_partial_writes.py -q` | `PH1-AC-2` | Pass | Partial: `test_ngrams_ticket_partial_writes.py` passes (in 57 service tests); orchestrator file NEW. After Area 2: 9 passed (3 orchestrator tests, and `test_execute_ticket_passes_configured_process_and_shard_counts`) |
| `V-7` | Ticket error status on failure. NEW `tests/api_swedeb/api/services/test_ngrams_ticket_failures.py`: with `execute_ngrams_multiprocess` patched to raise `ShardTimeoutError` and then `BrokenProcessPool`, `execute_ticket` calls `result_store.store_error` once with `"Failed to generate n-gram results"` and never `store_ready`. Extend `tests/api_swedeb/api/services/test_kwic_ticket_service.py` with the same for `ShardTimeoutError` from `kwic_service.get_kwic` (`"Failed to generate KWIC results"`) | `uv run pytest tests/api_swedeb/api/services/test_ngrams_ticket_failures.py tests/api_swedeb/api/services/test_kwic_ticket_service.py -q` | `PH1-AC-4`, `PH1-AC-5` | Pass | Pass for `test_kwic_ticket_service.py`; new file not run. After Area 2: 19 passed (stall, ceiling and dead child for N-gram; stall for KWIC) |
| `V-8` | Event-loop responsiveness. `tests/api_swedeb/api/endpoints/test_event_loop_responsiveness.py` (added in #423) covers the N-gram page and KWIC results endpoints; extend its parametrization with the estimate and word-trends endpoints below. The test builds a bare `FastAPI()` with `app.include_router(tool_router.router)`, as `tests/api_swedeb/api/endpoints/test_kwic_estimate_endpoint.py::_make_app` does, and override `get_ngrams_ticket_service`, `get_kwic_ticket_service`, `get_word_trends_service` and `get_result_store` (all in `api_swedeb/api/dependencies.py`) with fakes whose page, estimate and word-trends methods call `time.sleep(2)` and whose KWIC status returns at once. Use `httpx.AsyncClient(transport=httpx.ASGITransport(app=app))`; for each of `GET /v1/tools/ngrams/page/{id}`, `GET /v1/tools/kwic/results/{id}`, `GET /v1/tools/ngrams/estimate`, `GET /v1/tools/kwic/estimate` and `GET /v1/tools/word_trends/{search}`, start the slow request, then send `GET /v1/tools/kwic/status/{id}` and assert it completes in under 0.5 s while the slow request is still running | `uv run pytest tests/api_swedeb/api/endpoints/test_event_loop_responsiveness.py -q` | `PH1-AC-6` | Pass. Fails before `T3.1` | Pass for `ngrams-page` and `kwic-results` (#423; both fail with `async def` handlers); other endpoints not yet added. After `T3.1`: 5 passed; with the three routers reverted, `ngrams-estimate`, `kwic-estimate` and `word-trends` fail |
| `V-9` | Router regression after conversion | `uv run pytest tests/api_swedeb/api/endpoints -q` | `PH1-AC-6`, `PH1-AC-7` | Pass, same test count plus new tests | Pass (195 passed). After `T3.1`: 200 passed, against 197 on `e04b82f` (the 3 new `V-8` cases). After `T3.2`: 200 passed. No test calls `KWICTicketService.get_full_artifact` directly; a scratch run against a real `ResultStore` returned the artifact on both the Celery and the local branch |
| `V-10` | `Lazy` under concurrency. Extend `tests/api_swedeb/core/test_utility_core.py::TestLazy`: 8 threads read `value` of a `Lazy` whose factory sleeps 0.2 s and counts calls; the factory runs once and every thread gets the same object | `uv run pytest tests/api_swedeb/core/test_utility_core.py -q` | `PH1-AC-6` | Pass | Pass: test added in #423 (`test_lazy_factory_called_once_when_threads_read_value_concurrently`) |
| `V-11` | Artifact cache bounds. Extend `tests/api_swedeb/api/services/test_result_store.py`: caching `(t, 2)` removes `(t, 1)`; with `artifact_cache_max_bytes` set to just above two test frames, inserting a third evicts the oldest; a frame larger than the limit is not cached; the existing count-limit test still passes | `uv run pytest tests/api_swedeb/api/services/test_result_store.py -q` | `PH1-AC-6` | Pass | Pass (in 57 service tests). After `T3.4`/`T3.5`: 41 passed, 4 of them new (superseded versions, byte limit, oversized artifact, key read from config); the 4 fail against the old `result_store.py` |
| `V-12` | Parity and full unit suite: N-gram merge parity, ticket services, KWIC through the real executor on the test corpus | `uv run pytest tests/api_swedeb tests/regression -q` and `uv run pytest tests/integration/test_kwic_core.py -q` | `PH1-AC-7` | Pass; KWIC integration results unchanged | Pass (`tests/integration/test_kwic_core.py`: 46 passed; `tests/regression`: 3 passed; `tests/api_swedeb` passed with the #417 changes before merge). After `T3.1`, `T3.4` and `T3.5`: `tests/api_swedeb tests/regression` 1111 passed, 24 skipped; `tests/integration/test_kwic_core.py` 46 passed. After Area 1: 1118 passed, 24 skipped; KWIC integration 46 passed. After Area 2: `tests/api_swedeb` 1128 passed, 2 skipped; `tests/regression` 5 passed, 22 skipped; KWIC integration 46 passed through the real executor |
| `V-13` | Formatting and lint | `make tidy` then `make lint` | All | No changes left by `make tidy`; lint clean on changed files | Not run: full lint not run during planning. After Area 1: `make tidy` clean, `ruff check api_swedeb tests` clean, pylint 10.00 on the changed files, `make check-claude-rules check-instruction-refs` pass. On `dev` at `6b65997` (after #442–#445): `make tidy` left 220 files unchanged; `make lint` passes (ruff clean, pylint 10.00, Claude rules up to date, instruction links valid) |
| `V-14` | Quadlets | `QUADLET_UNIT_DIRS=$PWD/docker/quadlets /usr/libexec/podman/quadlet -dryrun -user` | `PH1-AC-1`, `PH1-AC-2` | Six units generate; `ngrams-worker.service` runs `--name=swedeb-ngrams-worker --init` with `--pool=solo --concurrency=1 --queues=ngrams` on `systemd-swedeb-app` | Pass for the five existing units on `dev`. After Area 1: six units generate; `ngrams-worker.service` runs `--name=swedeb-ngrams-worker --init` on `systemd-swedeb-app` with `localhost/swedeb-api:staging celery -A api_swedeb.celery_tasks worker --loglevel=info --pool=solo --concurrency=1 --queues=ngrams` |
| `V-15` | Deployment checks, manual, on staging or the production host after deploying | 1. Submit an N-gram query for `och` with the default filters. 2. While its status is `partial`, submit a KWIC query for `demokrati`; poll both statuses; record the time each reaches `ready`. 3. Submit a second N-gram query while the first runs; run `podman exec swedeb-redis redis-cli LLEN ngrams` and expect `1`. 4. Submit a third N-gram query; while it is `partial`, kill one pool child: `podman top swedeb-ngrams-worker pid ppid args`, then `podman exec swedeb-ngrams-worker kill -9 <child pid>`; poll its status. 5. `podman top swedeb-ngrams-worker pid args` shows podman's init (catatonit, listed as `/run/podman-init`) as PID 1 and at most 8 children during a run. `scripts/verify_ngram_isolation.sh` runs these steps with curl and podman, plus the #442 paging check; it kills a child of the first ticket instead of a third, and exits with the number of failed checks | `PH1-AC-2`, `PH1-AC-3`, `PH1-AC-4` | Step 2: KWIC `ready` before N-gram `ready`. Step 3: `1`. Step 4: status `error` within 30 s, and the worker takes the next queued ticket. Step 5: as stated | Not run before deployment. On the production host on 2026-11-30 (`scripts/verify_ngram_isolation.sh`, log `verify-ngram-isolation-20261130-173710.log`): all checks passed. #442: pages 1 and 2 of partial A at aggregate version 1 (4326 pages) are sorted and disjoint. Step 2: KWIC `ready` 8 s after submission while A was `partial`. Step 3: `LLEN ngrams` = 1 with B `pending`. Step 4: A reached `error` ("Failed to generate n-gram results") 2 s after a shard child was killed, and the worker started B. Step 5: PID 1 is `/run/podman-init`, at most 8 shard children. A first run the same day failed two checks because of script errors (pages read before the first aggregate; PID 1 matched only by the name `catatonit`); the deployment results were the same |
| `V-16` | `forkserver` startup cost | Run, from the repository root: `uv run python -c "import time; from api_swedeb.core.process_pool import run_shards; t=time.perf_counter(); list(run_shards(abs, list(range(8)), num_processes=8, stall_timeout_s=60, max_runtime_s=60)); print(f'{time.perf_counter()-t:.2f}s')"` and record the time in this plan's Progress Tracker notes. `abs` is a picklable built-in | `PH1-AC-5` | Startup recorded. Use `spawn` only if `forkserver` fails | Not run: helper is NEW. After Area 2: 1.03–1.10 s for the first run in a process (fork server start and preload); 0.02 s for later runs in the same process |
| `V-17` | Documentation review | Read the four documents against the committed `config/config.yml`, `celery_app.py` and quadlets; `make check-instruction-refs` | `PH1-AC-8` | Queue names, worker commands, keys and defaults match; check passes | Not run. After Area 4: every key in `config/config.yml` under `ngrams`, `kwic` (limits), `celery.ngrams_queue` and `cache.artifact_cache_*` is in `docs/OPERATIONS.md` with the same default; worker commands match the `Exec=` lines of the four quadlets; prefetch settings match `celery_app.py::PREFETCH_SETTINGS`; `make check-instruction-refs` passes |

Run the targeted checks for each area first, then `V-12` and `V-13` before handing off.

## Deliverables

| Deliverable | Target | Task IDs | Completion evidence |
| --- | --- | --- | --- |
| N-gram queue, routing and prefetch | `api_swedeb/celery_app.py` | `T1.1`, `T1.2` | `V-1` |
| N-gram dispatch | `api_swedeb/api/v1/endpoints/ngrams_router.py::submit_ngrams_query` | `T1.3` | `V-2` |
| Worker start-up by queue | `api_swedeb/celery_tasks.py` | `T1.4` | `V-3` |
| N-gram worker quadlet | `docker/quadlets/ngrams-worker.container` (NEW) | `T1.6` | `V-14` |
| Bounded shard runner | `api_swedeb/core/process_pool.py` | `T2.1` | `V-4`, `V-16` |
| N-gram limits and executor use | `api_swedeb/core/n_grams/multiprocess.py`, `api_swedeb/api/services/ngrams_ticket_service.py` | `T2.2` | `V-6`, `V-7` |
| KWIC executor use | `api_swedeb/core/kwic/multiprocess.py` | `T2.3` | `V-7`, `V-12` |
| Configuration keys | `config/config.yml`, `config/debug.config.yml` (queue key only), `tests/templates/config.yml.jinja`, `tests/config.yml` | `T1.5`, `T2.4`, `T3.5` | `V-1`, `V-11`, `V-12` |
| Regression test for `forkserver` | `tests/regression/pool_scenarios.py` (NEW), `tests/regression/test_pool_terminate_regression.py` | `T2.5` | `V-5` |
| Handlers in the thread pool | `kwic_router.py`, `ngrams_router.py`, `word_trends_router.py`, `kwic_ticket_service.py::get_full_artifact`, router tests | `T3.1`, `T3.2` | `V-8`, `V-9`; done |
| Thread-safe `Lazy` | `api_swedeb/core/utility.py::Lazy` | `T3.3` | `V-10`; done in #423 |
| Artifact cache bounds | `api_swedeb/api/services/result_store.py` | `T3.4` | `V-11`; done |
| New tests | `tests/api_swedeb/core/test_process_pool.py`, `tests/api_swedeb/core/test_ngrams_multiprocess_orchestrator.py`, `tests/api_swedeb/api/services/test_ngrams_ticket_failures.py` (all NEW); `tests/api_swedeb/api/endpoints/test_event_loop_responsiveness.py` (extend) | `T2.1`–`T3.4` | `V-4`, `V-6`, `V-7`, `V-8` |
| Documentation | `docs/OPERATIONS.md`, `docs/DEVELOPMENT.md`, `docs/DESIGN.md`, `docs/DIAGRAMS.md`, phase plan | `T4.1`–`T4.3` | `V-17` |

## Progress Tracker

| Area | Status | Dependencies | Notes |
| --- | --- | --- | --- |
| Area 1: Queue isolation | Done | None | `feat/isolate-ngram-tickets-on-own-queue`; `V-1`, `V-2`, `V-3` and `V-14` pass. Deploy needs the new quadlet on the host before the API runs this code, or N-gram tickets wait on a queue nobody reads; `celery.ngrams_queue` defaults to `ngrams`. Outside the plan, `docker/standalone/Makefile` now handles both pool workers (`status`, `check-idle`, `restart`, `verify`) and reports a missing quadlet in `quadlet-diff`. The `V-15` checks follow deployment |
| Area 2: Bounded shard execution | Done | None | `feat/bound-shard-execution`; `V-4` to `V-7` and `V-12` pass. `V-16`: about 1.1 s once per worker process for the fork server, 0.02 s per later ticket. The killed-child and stall checks in `V-15` follow deployment |
| Area 3: Event loop | Done | None | `T3.1`–`T3.5` done (#423 and `refactor/run-remaining-tool-handlers-in-thread-pool`); `V-8` to `V-11` pass |
| Area 4: Documentation | Done | Areas 1–3 | `docs/ngram-kwic-worker-isolation`; `V-17` passes |
| Review fixes (#441) | Done | Areas 1–4 | #441 reviewed the combined changes of #414–#439; its seven findings are fixed in #442–#445, merged into `dev` and promoted to `staging` in #446 (`cab4b97`). #442: a partial result is cached as one frame per version, and dropping a frame drops its sorted positions. #443: shard runs also stop 120 s before the ticket's absolute lifetime ends (`ResultStore.work_seconds_left`, `process_pool.shard_deadline`), `run_shards` checks the ceiling before each wait, children that ignore SIGTERM get SIGKILL, and `max_runtime_seconds` defaults to 3300. #444: `check-idle` also fails while a ticket is `pending` or `partial` in Redis or Redis cannot be read; `build-image` checks `EXPECT_COMMIT` against the commit it builds. #445: `celery[redis]>=5.6.0`. Full suite on `dev` after #442 and #443: 1428 passed, 34 skipped |
| Deployment checks (`V-15`) | Done | Areas 1–3 and the review fixes deployed | `staging` at `cab4b97` deployed on the production host; `V-15` passed on 2026-11-30 with `scripts/verify_ngram_isolation.sh`, including the #442 paging check |

## Definition Of Done

* [x] Every criterion `PH1-AC-1` to `PH1-AC-8` has implementation and validation evidence from the table above. `PH1-AC-2`, `PH1-AC-3` and `PH1-AC-4` have their deployment evidence from `V-15`.
* [x] All work areas and deliverables are complete: Areas 1–3 in #423, #427, #431 and #435, Area 4 in #439.
* [x] `V-1` to `V-14`, `V-16` and `V-17` pass or are recorded; `V-15` is run after deployment and recorded. `V-13` was rerun on `dev` at `6b65997`; `V-15` passed on the production host on 2026-11-30.
* [x] Ticket contracts, N-gram merge parity and KWIC results are regression-tested (`V-9`, `V-12`).
* [x] Configuration keys are in all three configuration files (`T1.5`, `T2.4`, `T3.5`); documents match the committed configuration and quadlets (`V-17`).
* [x] The phase plan links this task plan and records Phase 1's status (`T4.3`).
* [x] Deviations from this plan are recorded here:
  * #423 shipped the two page handlers of `T3.1` before `T3.4`; only one large result is loaded at a time in production, so the cache bound followed in a later change.
  * `V-4` has one more test than planned: the children stop when the caller stops iterating early.
  * Outside the plan, `docker/standalone/Makefile` handles both pool workers (`status`, `check-idle`, `restart`, `verify`), counts shard children rather than processes when checking for idle workers, and reports a missing quadlet in `quadlet-diff` (Area 1 notes, `T4.3`).
  * The review of the combined changes (#441) led to fixes #442–#445 (Progress Tracker). Three change what `T2.1`–`T2.4` planned: the shard ceiling defaults to 3300 s instead of 7200 s, each run is also capped at the ticket's remaining lifetime, and `_stop_executor` sends SIGKILL to children still alive after SIGTERM. `celery[redis]` now requires 5.6.0.
* [x] No unresolved question affects implementation, correctness or validation. The open risks below need no code change; `V-15` confirmed `worker_disable_prefetch` behavior (step 3) and the killed-child path (step 4).

## Risks And Open Questions

- **Private executor API.** Stopping children on Python 3.13 uses `ProcessPoolExecutor._processes`. A Python upgrade could change it; `V-4` fails if it does. Switch to `terminate_workers()` on Python 3.14.
- **`forkserver` memory and startup.** Children no longer share the parent's memory through copy-on-write. The workers do not use the parent's large objects (Repository Findings), so the expected cost is the import time measured in `V-16`.
- **Thread-pool concurrency in the API.** Up to 40 handlers can run at once (AnyIO's default). Two first requests for the same large artifact can still load it twice before it is cached; the byte limit bounds what stays in memory afterwards, not the peak.
- **`worker_disable_prefetch` behavior.** It is new in Celery 5.6; since #445 the dependency requires 5.6.0, so no install can resolve a Celery that ignores it. `V-15` step 3 confirmed on the production host that a second queued N-gram ticket stays in Redis.
- **Deployment order.** The N-gram worker must run before an API that dispatches to the `ngrams` queue is deployed, or N-gram tickets wait in Redis unconsumed. Deploy the quadlet and the image together, then restart the API.
