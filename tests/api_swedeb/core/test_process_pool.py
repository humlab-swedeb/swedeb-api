"""Tests for ``api_swedeb.core.process_pool.run_shards``.

The worker functions are module-level so that the fork-server children can import them.
"""

from __future__ import annotations

import os
import signal
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import closing
from unittest.mock import patch

import pytest

from api_swedeb.core import process_pool
from api_swedeb.core.process_pool import ShardTimeoutError, run_shards, shard_deadline
from api_swedeb.core.query_work import QueryWork, record_match_count

CHILD_EXIT_SECONDS = 5


def _square(value: int) -> int:
    return value * value


def _count_matches(value: int) -> int:
    record_match_count(value)
    return value * value


def _kill_first_shard(value: int) -> int:
    if value == 0:
        os.kill(os.getpid(), signal.SIGKILL)
    time.sleep(0.2)
    return value


def _sleep(seconds: float) -> float:
    time.sleep(seconds)
    return seconds


def _stop_self(_: int) -> int:
    os.kill(os.getpid(), signal.SIGSTOP)
    return 0


class _RecordingExecutor(ProcessPoolExecutor):
    """Records each instance and the children it has started, so tests can check them after an error."""

    instances: list["_RecordingExecutor"] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.children = []
        _RecordingExecutor.instances.append(self)

    def submit(self, fn, /, *args, **kwargs):
        future = super().submit(fn, *args, **kwargs)
        self.children = list(self._processes.values())
        return future


@pytest.fixture(name="recording_executor")
def _recording_executor():
    _RecordingExecutor.instances = []
    with patch.object(process_pool, "ProcessPoolExecutor", _RecordingExecutor):
        yield _RecordingExecutor


def _assert_children_exited(executor_class: type[_RecordingExecutor]) -> None:
    (executor,) = executor_class.instances
    assert executor.children, "no children were recorded"
    deadline = time.monotonic() + CHILD_EXIT_SECONDS
    for child in executor.children:
        child.join(timeout=max(0.0, deadline - time.monotonic()))
    assert all(child.exitcode is not None for child in executor.children), "a shard child is still running"


def test_run_shards_yields_every_result():
    results = run_shards(_square, range(6), num_processes=2, stall_timeout_s=30, max_runtime_s=60)

    assert sorted(results) == [0, 1, 4, 9, 16, 25]


def test_query_measurements_return_from_forkserver_children():
    work = QueryWork()
    with work.measure():
        results = sorted(run_shards(_count_matches, [0, 2, 3], num_processes=2, stall_timeout_s=30, max_runtime_s=60))

    assert results == [0, 4, 9]
    assert work.actual_hits == 5
    assert work.shard_count == 3
    assert work.process_count == 2
    assert work.slowest_shard_seconds is not None and work.slowest_shard_seconds > 0


def test_run_shards_uses_forkserver_children(recording_executor):
    list(run_shards(_square, range(2), num_processes=2, stall_timeout_s=30, max_runtime_s=60))

    (executor,) = recording_executor.instances
    assert executor._mp_context.get_start_method() == "forkserver"


def test_run_shards_raises_broken_pool_when_a_child_dies(recording_executor):
    started = time.monotonic()

    with pytest.raises(BrokenProcessPool):
        list(run_shards(_kill_first_shard, range(4), num_processes=2, stall_timeout_s=30, max_runtime_s=60))

    assert time.monotonic() - started < 10
    _assert_children_exited(recording_executor)


def test_run_shards_raises_when_no_shard_finishes_within_stall_timeout(recording_executor):
    with pytest.raises(ShardTimeoutError, match="stall timeout"):
        list(run_shards(_sleep, [30.0, 30.0], num_processes=2, stall_timeout_s=1, max_runtime_s=60))

    _assert_children_exited(recording_executor)


def test_run_shards_raises_when_shards_run_past_ceiling(recording_executor):
    with pytest.raises(ShardTimeoutError, match="ceiling"):
        list(run_shards(_sleep, [0.5] * 8, num_processes=1, stall_timeout_s=1, max_runtime_s=2))

    _assert_children_exited(recording_executor)


def test_run_shards_does_not_stop_shards_that_keep_finishing():
    results = list(run_shards(_sleep, [0.5] * 8, num_processes=1, stall_timeout_s=1, max_runtime_s=60))

    assert results == [0.5] * 8


def test_run_shards_stops_children_when_caller_stops_early(recording_executor):
    with closing(run_shards(_sleep, [0.1, 30.0], num_processes=2, stall_timeout_s=60, max_runtime_s=60)) as results:
        assert next(results) == 0.1

    _assert_children_exited(recording_executor)


def test_run_shards_raises_when_a_slow_caller_spans_the_ceiling(recording_executor):
    with closing(run_shards(_sleep, [0.1, 0.3], num_processes=2, stall_timeout_s=30, max_runtime_s=1)) as results:
        assert next(results) == 0.1
        time.sleep(1.5)  # the caller handles a result past the ceiling; the second shard is done by then
        with pytest.raises(ShardTimeoutError, match="ceiling"):
            next(results)

    _assert_children_exited(recording_executor)


def test_shard_deadline_caps_the_ceiling_of_run_shards(recording_executor):
    with shard_deadline(1), pytest.raises(ShardTimeoutError, match="ceiling"):
        list(run_shards(_sleep, [0.5] * 8, num_processes=1, stall_timeout_s=30, max_runtime_s=60))

    _assert_children_exited(recording_executor)


def test_shard_deadline_without_time_left_fails_before_shards_finish():
    with shard_deadline(0), pytest.raises(ShardTimeoutError, match="ceiling"):
        list(run_shards(_square, range(2), num_processes=1, stall_timeout_s=30, max_runtime_s=60))


def test_run_shards_kills_children_that_ignore_sigterm(recording_executor):
    with (
        patch.object(process_pool, "_TERMINATE_JOIN_SECONDS", 1),
        pytest.raises(ShardTimeoutError, match="stall timeout"),
    ):
        list(run_shards(_stop_self, range(2), num_processes=2, stall_timeout_s=1, max_runtime_s=60))

    _assert_children_exited(recording_executor)
