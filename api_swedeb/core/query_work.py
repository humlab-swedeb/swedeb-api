"""Collect CQP match counts and shard timings for a ticket execution."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class QueryWork:
    shard_count: int | None = None
    process_count: int | None = None
    slowest_shard_seconds: float | None = None
    matches: int | None = None
    counted_shards: int = 0

    @contextmanager
    def measure(self) -> Iterator[None]:
        token = current_query_work.set(self)
        try:
            yield
        finally:
            current_query_work.reset(token)

    def add_shard(self, matches: int | None, seconds: float) -> None:
        self.slowest_shard_seconds = max(self.slowest_shard_seconds or 0.0, seconds)
        if matches is not None:
            self.matches = (self.matches or 0) + matches
            self.counted_shards += 1

    @property
    def actual_hits(self) -> int | None:
        if self.shard_count is not None and self.counted_shards != self.shard_count:
            return None
        return self.matches


current_query_work: ContextVar[QueryWork | None] = ContextVar("current_query_work", default=None)


def record_match_count(count: int) -> None:
    work = current_query_work.get()
    if work is not None:
        work.process_count = 1
        work.matches = count
