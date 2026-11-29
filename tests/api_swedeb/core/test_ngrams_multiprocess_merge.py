"""Tests for merging n-gram shard results into the running aggregate (issue #416)."""

from __future__ import annotations

import random

import pandas as pd
import pytest

from api_swedeb.core.n_grams.multiprocess import (
    AGGREGATE_COLUMNS,
    _empty_aggregate,
    _finalize_ngrams_aggregate,
    _index_shard,
    _merge_ngrams_aggregate,
)


def _reference_merge(current: pd.DataFrame, new_shard: pd.DataFrame) -> pd.DataFrame:
    """The merge used before #416: re-unites and sorts all documents on every merge."""
    if current.empty:
        return new_shard.copy()
    if new_shard.empty:
        return current.copy()
    combined = pd.concat([current, new_shard], ignore_index=True)
    return (
        combined.groupby("ngram")
        .agg(
            window_count=("window_count", "sum"),
            documents=("documents", lambda x: ",".join(sorted(set(",".join(x).split(","))))),
        )
        .reset_index()
    )


def _merge_all(shards: list[pd.DataFrame]) -> tuple[pd.DataFrame, list[pd.DataFrame]]:
    """Merge shards with the new code; return the final frame and each partial frame."""
    aggregate = _empty_aggregate()
    partials: list[pd.DataFrame] = []
    for shard in shards:
        aggregate = _merge_ngrams_aggregate(aggregate, _index_shard(shard))
        partials.append(aggregate.reset_index()[AGGREGATE_COLUMNS])
    return _finalize_ngrams_aggregate(aggregate), partials


def _random_shards(seed: int, num_shards: int = 6) -> list[pd.DataFrame]:
    """Shards shaped like ``compute.n_grams`` output: unique, sorted n-grams and sorted
    unique documents per row, with speech IDs that never repeat across shards."""
    rng = random.Random(seed)
    vocabulary = [f"w{i}" for i in range(40)]
    shards: list[pd.DataFrame] = []
    for shard_index in range(num_shards):
        speech_ids = [f"i-{shard_index}-{k:03d}" for k in range(30)]
        ngrams = sorted({f"{rng.choice(vocabulary)} {rng.choice(vocabulary)}" for _ in range(rng.randint(0, 60))})
        rows = [
            {
                "ngram": ngram,
                "window_count": rng.randint(1, 50),
                "documents": ",".join(sorted(set(rng.sample(speech_ids, rng.randint(1, 5))))),
            }
            for ngram in ngrams
        ]
        shards.append(pd.DataFrame(rows, columns=AGGREGATE_COLUMNS))
    return shards


def _reference_all(shards: list[pd.DataFrame]) -> pd.DataFrame:
    aggregate = pd.DataFrame(columns=AGGREGATE_COLUMNS)
    for shard in shards:
        aggregate = _reference_merge(aggregate, shard)
    return aggregate


@pytest.mark.parametrize("seed", range(10))
def test_final_aggregate_matches_reference_merge(seed: int):
    shards = _random_shards(seed)
    arrival_order = shards[:]
    random.Random(seed + 100).shuffle(arrival_order)

    final, _ = _merge_all(arrival_order)
    expected = _reference_all(arrival_order)

    pd.testing.assert_frame_equal(
        final.reset_index(drop=True),
        expected.reset_index(drop=True).astype({"window_count": "int64"}),
        check_dtype=False,
    )


def test_partial_aggregates_have_reference_counts_and_document_sets():
    shards = _random_shards(seed=7)
    _, partials = _merge_all(shards)

    reference = pd.DataFrame(columns=AGGREGATE_COLUMNS)
    for shard, partial in zip(shards, partials):
        reference = _reference_merge(reference, shard)
        assert partial["ngram"].tolist() == reference["ngram"].tolist()
        assert partial["window_count"].tolist() == reference["window_count"].astype("int64").tolist()
        assert [set(d.split(",")) for d in partial["documents"]] == [set(d.split(",")) for d in reference["documents"]]


def test_empty_shards_are_ignored():
    shard = pd.DataFrame({"ngram": ["a b"], "window_count": [3], "documents": ["i-1"]})
    empty = pd.DataFrame(columns=AGGREGATE_COLUMNS)

    final, _ = _merge_all([empty, shard, empty])

    assert final.to_dict("records") == [{"ngram": "a b", "window_count": 3, "documents": "i-1"}]


def test_all_shards_empty_gives_empty_frame_with_columns():
    final, _ = _merge_all([pd.DataFrame(columns=AGGREGATE_COLUMNS)] * 3)

    assert final.empty
    assert list(final.columns) == AGGREGATE_COLUMNS


def test_repeated_ngram_within_a_shard_is_combined():
    shard = pd.DataFrame({"ngram": ["x", "x", "y"], "window_count": [1, 2, 5], "documents": ["i-2", "i-1", "i-3"]})

    final, _ = _merge_all([shard])

    assert final.to_dict("records") == [
        {"ngram": "x", "window_count": 3, "documents": "i-1,i-2"},
        {"ngram": "y", "window_count": 5, "documents": "i-3"},
    ]


def test_finalize_sorts_and_deduplicates_documents():
    first = pd.DataFrame({"ngram": ["a b"], "window_count": [1], "documents": ["i-9,i-5"]})
    second = pd.DataFrame({"ngram": ["a b"], "window_count": [2], "documents": ["i-5,i-1"]})

    final, partials = _merge_all([first, second])

    assert partials[-1].loc[0, "documents"] == "i-9,i-5,i-5,i-1"
    assert final.to_dict("records") == [{"ngram": "a b", "window_count": 3, "documents": "i-1,i-5,i-9"}]
