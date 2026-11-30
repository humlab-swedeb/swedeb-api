"""Process pools for running KWIC and n-gram shards in parallel."""

from __future__ import annotations

import multiprocessing as mp
import signal
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from typing import Any, TypeVar

from loguru import logger

R = TypeVar("R")

_RESET_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)

# Shard children are forked from a fork server, not from the Celery worker. They do not
# inherit its threads, locks or signal handlers. The shard modules are imported once in the
# fork server, so each child starts with pandas and ccc already loaded.
_MP_CONTEXT = mp.get_context("forkserver")
_MP_CONTEXT.set_forkserver_preload(["api_swedeb.core.n_grams.multiprocess", "api_swedeb.core.kwic.multiprocess"])

_TERMINATE_JOIN_SECONDS = 5


class ShardTimeoutError(RuntimeError):
    """Raised when no shard finishes within the stall timeout, or the shards run past the ceiling."""


def reset_signal_handlers() -> None:
    """Restores the default handling of SIGTERM, SIGINT and SIGQUIT in the current process.

    Used as the pool initializer. Celery's SIGTERM handler only sets a shutdown flag and
    returns, so a child that has it ignores the SIGTERM sent when the pool is stopped. With
    the default handling, SIGTERM stops the child.
    """
    for sig in _RESET_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)


def run_shards(
    worker: Callable[[Any], R],
    worker_args: Iterable[Any],
    *,
    num_processes: int,
    stall_timeout_s: float,
    max_runtime_s: float,
) -> Iterator[R]:
    """Runs ``worker(arg)`` for each argument in a process pool and yields the results as they finish.

    Raises ``BrokenProcessPool`` when a child dies, and ``ShardTimeoutError`` when no shard
    finishes within ``stall_timeout_s`` or the shards run past ``max_runtime_s``. Time the
    caller spends between two results does not count toward the stall timeout, because
    each wait starts when the generator resumes. On any error, and when the caller stops
    iterating early, the remaining shards are cancelled and every child is terminated.

    ``worker`` must be importable by module path and its arguments and results picklable.
    """
    executor = ProcessPoolExecutor(max_workers=num_processes, mp_context=_MP_CONTEXT, initializer=reset_signal_handlers)
    completed = False
    try:
        pending: set[Future[R]] = {executor.submit(worker, arg) for arg in worker_args}
        deadline: float = time.monotonic() + max_runtime_s
        while pending:
            remaining: float = deadline - time.monotonic()
            timeout: float = max(0.0, min(stall_timeout_s, remaining))
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            if not done:
                if remaining <= stall_timeout_s:
                    raise ShardTimeoutError(f"shards ran past the {max_runtime_s:g} s ceiling")
                raise ShardTimeoutError(f"no shard finished within the {stall_timeout_s:g} s stall timeout")
            for future in done:
                yield future.result()
        completed = True
    except Exception as exc:  # pylint: disable=broad-except
        logger.error(f"shard run failed: {type(exc).__name__}: {exc}")
        raise
    finally:
        if completed:
            executor.shutdown(wait=True)
        else:
            _stop_executor(executor)


def _stop_executor(executor: ProcessPoolExecutor) -> None:
    """Cancels pending shards and terminates the children, including busy ones."""
    # Python 3.13 has no public way to stop busy children; use executor.terminate_workers() on 3.14.
    processes = list((executor._processes or {}).values())  # pylint: disable=protected-access
    executor.shutdown(wait=False, cancel_futures=True)
    for process in processes:
        if process.is_alive():
            process.terminate()
    for process in processes:
        process.join(timeout=_TERMINATE_JOIN_SECONDS)
