"""Shard and callback functions for the pool regression scenarios.

They live in an importable module because shard children are started by a fork server
and load the shard function by module path; a function defined in a ``python -c`` script
cannot be found there.
"""

from __future__ import annotations

import time

import pandas as pd


def busy_shard(args: tuple) -> tuple[int, pd.DataFrame]:
    """Returns at once for shard 0 and after 2 s for the others, with a result too large for the pipe buffer."""
    shard_index = args[0]
    if shard_index > 0:
        time.sleep(2)
    rows = 1 if shard_index == 0 else 200_000
    return shard_index, pd.DataFrame({"ngram": ["x"] * rows, "window_count": [1] * rows, "documents": ["d"] * rows})


def failing_callback(shard_index: int, df: pd.DataFrame) -> None:
    """Raises on the first completed shard, while the other shards are still running."""
    raise RuntimeError("callback failed")
