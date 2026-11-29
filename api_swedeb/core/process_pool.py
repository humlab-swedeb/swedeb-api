"""Process pools for running KWIC and n-gram shards in parallel."""

from __future__ import annotations

import multiprocessing as mp
import signal
from multiprocessing.pool import Pool

_RESET_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)


def reset_signal_handlers() -> None:
    """Restores the default handling of SIGTERM, SIGINT and SIGQUIT in the current process.

    Used as the pool initializer. Pool children are forked from the Celery worker and
    inherit its signal handlers. Celery's SIGTERM handler only sets a shutdown flag and
    returns, so a child that has it ignores the SIGTERM that ``Pool.terminate()`` sends.
    When an exception leaves a ``with Pool(...)`` block while children are busy, the
    parent then waits for them forever. With the default handling, SIGTERM stops the child.
    """
    for sig in _RESET_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)


def create_shard_pool(num_processes: int) -> Pool:
    """Returns a process pool whose children use default signal handling.

    ``Pool.terminate()``, which ``with`` calls on exit, then stops busy children, so an
    exception raised by a shard or a result callback reaches the caller.
    """
    return mp.Pool(processes=num_processes, initializer=reset_signal_handlers)
