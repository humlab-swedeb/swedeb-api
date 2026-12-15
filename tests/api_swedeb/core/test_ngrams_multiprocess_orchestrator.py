"""Tests for how ``execute_ngrams_multiprocess`` drives ``run_shards``.

``run_shards`` is replaced by a fake, so no processes start and no corpus is read.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd

from api_swedeb.core.cwb.utility import CorpusCreateOpts
from api_swedeb.core.n_grams import multiprocess as module

_CORPUS = CorpusCreateOpts(registry_dir="/nonexistent", corpus_name="TEST")
_OPTS = [{"target": "word", "value": "x"}]


def _shard(ngrams: list[str], counts: list[int], documents: list[str]) -> pd.DataFrame:
    return pd.DataFrame({"ngram": ngrams, "window_count": counts, "documents": documents})


def _run(config: dict[str, Any], **kwargs: Any) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Run the orchestrator with a fake ``run_shards``; return the result and what the fake received."""
    received: dict[str, Any] = {}

    def fake_run_shards(worker, worker_args, **run_kwargs):
        received.update(worker=worker, worker_args=list(worker_args), **run_kwargs)
        yield 1, _shard(["a b", "c d"], [2, 1], ["i-2", "i-3"])
        yield 0, _shard(["a b"], [3], ["i-1"])

    def config_value(key: str, default: Any = None) -> MagicMock:
        return MagicMock(resolve=MagicMock(return_value=config.get(key, default)))

    with (
        patch.object(module, "run_shards", side_effect=fake_run_shards),
        patch.object(module, "ConfigValue", side_effect=config_value),
    ):
        result = module.execute_ngrams_multiprocess(_CORPUS, _OPTS, n=2, p_show="word", mode="sliding", **kwargs)
    return result, received


def test_passes_process_count_shards_and_limits_to_run_shards():
    config = {
        "kwic.default_min_year": 1900,
        "kwic.default_max_year": 2019,
        "ngrams.stall_timeout_seconds": 600,
        "ngrams.max_runtime_seconds": 7200,
    }

    _, received = _run(config, num_processes=8, num_shards=32)

    assert received["worker"] is module.ngrams_worker
    assert received["num_processes"] == 8
    assert len(received["worker_args"]) == 32
    assert [args[0] for args in received["worker_args"]] == list(range(32))
    assert received["stall_timeout_s"] == 600
    assert received["max_runtime_s"] == 7200


def test_uses_configured_stall_timeout_and_ceiling():
    config = {"ngrams.stall_timeout_seconds": 30, "ngrams.max_runtime_seconds": 90}

    _, received = _run(config, num_processes=2, num_shards=2)

    assert received["stall_timeout_s"] == 30
    assert received["max_runtime_s"] == 90


def test_returns_finalized_aggregate_of_all_shards():
    on_shard_complete = MagicMock()

    result, _ = _run({}, num_processes=2, num_shards=2, on_shard_complete=on_shard_complete)

    assert result.to_dict(orient="list") == {
        "ngram": ["a b", "c d"],
        "window_count": [5, 1],
        "documents": ["i-1,i-2", "i-3"],
    }
    assert [c.args[0] for c in on_shard_complete.call_args_list] == [1, 0]


def test_callback_reads_the_aggregate_of_all_completed_shards():
    seen: list[dict[str, list[Any]]] = []

    def on_shard_complete(_shard_index: int, get_aggregate) -> None:
        seen.append(get_aggregate().to_dict(orient="list"))

    _run({}, num_processes=2, num_shards=2, on_shard_complete=on_shard_complete)

    assert seen == [
        {"ngram": ["a b", "c d"], "window_count": [2, 1], "documents": ["i-2", "i-3"]},
        {"ngram": ["a b", "c d"], "window_count": [5, 1], "documents": ["i-2,i-1", "i-3"]},
    ]


def test_aggregate_is_not_built_for_shards_whose_callback_does_not_read_it():
    merged_into_aggregate: list[int] = []
    original_merge = module._merge_ngrams_aggregate

    def spy(current: pd.DataFrame, new_shard: pd.DataFrame) -> pd.DataFrame:
        merged_into_aggregate.append(len(current))
        return original_merge(current, new_shard)

    with patch.object(module, "_merge_ngrams_aggregate", side_effect=spy):
        result, _ = _run({}, num_processes=2, num_shards=2, on_shard_complete=MagicMock())

    # The two shards are combined with each other, then merged once into the empty aggregate.
    assert merged_into_aggregate == [2, 0]
    assert result["window_count"].tolist() == [5, 1]
