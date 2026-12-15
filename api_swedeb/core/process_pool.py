"""Process pools for running KWIC and n-gram shards in parallel."""

from __future__ import annotations

import multiprocessing as mp
import signal
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

from loguru import logger

from api_swedeb.core.query_work import QueryWork, current_query_work

R = TypeVar("R")

_RESET_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)

# Shard children are forked from a fork server, not from the Celery worker. They do not
# inherit its threads, locks or signal handlers. The shard modules are imported once in the
# fork server, so each child starts with pandas and ccc already loaded.
_MP_CONTEXT = mp.get_context("forkserver")
_MP_CONTEXT.set_forkserver_preload(["api_swedeb.core.n_grams.multiprocess", "api_swedeb.core.kwic.multiprocess"])

_TERMINATE_JOIN_SECONDS = 5

# Monotonic time by which every run_shards call in the current context must finish; see shard_deadline.
_SHARD_DEADLINE: ContextVar[float | None] = ContextVar("shard_deadline", default=None)


class ShardTimeoutError(RuntimeError):
    """Raised when no shard finishes within the stall timeout, or the shards run past the ceiling."""


@contextmanager
def shard_deadline(seconds: float) -> Iterator[None]:
    """Caps the ceiling of every ``run_shards`` call in this context at ``seconds`` from now.

    Ticket services use it to stop the shards while the ticket still exists, without passing the
    limit through every layer between the service and ``run_shards``. Nested calls keep the
    earlier of the two deadlines.
    """
    deadline: float = time.monotonic() + seconds
    outer: float | None = _SHARD_DEADLINE.get()
    token = _SHARD_DEADLINE.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _SHARD_DEADLINE.reset(token)


def reset_signal_handlers() -> None:
    """Restores the default handling of SIGTERM, SIGINT and SIGQUIT in the current process.

    Used as the pool initializer. Celery's SIGTERM handler only sets a shutdown flag and
    returns, so a child that has it ignores the SIGTERM sent when the pool is stopped. With
    the default handling, SIGTERM stops the child.
    """
    for sig in _RESET_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)


def _measure_shard(worker: Callable[[Any], R], arg: Any) -> tuple[R, int | None, float]:
    measurement = QueryWork()
    started = time.monotonic()
    with measurement.measure():
        result = worker(arg)
    return result, measurement.matches, time.monotonic() - started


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
    finishes within ``stall_timeout_s`` or the run passes its ceiling: ``max_runtime_s``, or
    the ``shard_deadline`` of the current context when that comes first. The ceiling is
    checked before each wait, so results that arrive after it are not yielded, including
    when the caller spends the time between two results. That time does not count toward
    the stall timeout, because each wait starts when the generator resumes. On any error,
    and when the caller stops iterating early, the remaining shards are cancelled and every
    child is stopped.

    ``worker`` must be importable by module path and its arguments and results picklable.
    """
    started: float = time.monotonic()
    deadline: float = started + max_runtime_s
    context_deadline: float | None = _SHARD_DEADLINE.get()
    if context_deadline is not None:
        deadline = min(deadline, context_deadline)
    ceiling_message: str = f"shards ran past the {max(0.0, deadline - started):.0f} s ceiling"
    executor = ProcessPoolExecutor(max_workers=num_processes, mp_context=_MP_CONTEXT, initializer=reset_signal_handlers)
    completed = False
    try:
        work = current_query_work.get()
        pending: set[Future[Any]]
        if work is None:
            pending = {executor.submit(worker, arg) for arg in worker_args}
        else:
            pending = {executor.submit(_measure_shard, worker, arg) for arg in worker_args}
            work.shard_count = len(pending)
            work.process_count = min(num_processes, len(pending))
        while pending:
            remaining: float = deadline - time.monotonic()
            if remaining <= 0:
                raise ShardTimeoutError(ceiling_message)
            done, pending = wait(pending, timeout=min(stall_timeout_s, remaining), return_when=FIRST_COMPLETED)
            if not done:
                if time.monotonic() >= deadline:
                    raise ShardTimeoutError(ceiling_message)
                raise ShardTimeoutError(f"no shard finished within the {stall_timeout_s:g} s stall timeout")
            for future in done:
                if work is None:
                    yield future.result()
                else:
                    result, count, seconds = future.result()
                    work.add_shard(count, seconds)
                    yield result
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
    """Cancels pending shards and stops the children, including busy ones.

    Children get SIGTERM first. A child still alive after ``_TERMINATE_JOIN_SECONDS``, for
    example one that is stopped and so cannot act on SIGTERM, gets SIGKILL.
    """
    # Python 3.13 has no public way to stop busy children; use executor.terminate_workers() on 3.14.
    processes = list((executor._processes or {}).values())  # pylint: disable=protected-access
    executor.shutdown(wait=False, cancel_futures=True)
    for process in processes:
        if process.is_alive():
            process.terminate()
    _join_all(processes)
    survivors = [process for process in processes if process.is_alive()]
    if not survivors:
        return
    logger.warning(f"shard children {[process.pid for process in survivors]} ignored SIGTERM; sending SIGKILL")
    for process in survivors:
        process.kill()
    _join_all(survivors)


def _join_all(processes: list[Any]) -> None:
    """Waits up to ``_TERMINATE_JOIN_SECONDS`` in total for the processes to exit."""
    join_deadline: float = time.monotonic() + _TERMINATE_JOIN_SECONDS
    for process in processes:
        process.join(timeout=max(0.0, join_deadline - time.monotonic()))
