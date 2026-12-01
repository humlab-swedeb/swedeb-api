"""N-gram multiprocessing worker and orchestrator.

Pattern mirrors ``api_swedeb/core/kwic/multiprocess.py``, with one key
difference: because n-gram shards for the same *ngram* string must be
*merged* (window_count summed, documents unioned) rather than simply
concatenated, this module does *not* return independent shard files.
Instead each worker returns its per-shard aggregate and the orchestrator
maintains a *running aggregate*. The ``on_shard_complete`` callback receives a
function that returns it; the ticket service calls that function only when it
writes ``current_aggregate.feather``.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from typing import Any, Literal

import ccc
import pandas as pd
from loguru import logger

from api_swedeb.core.configuration.inject import ConfigValue
from api_swedeb.core.cwb.utility import CorpusCreateOpts
from api_swedeb.core.kwic.utility import create_year_chunks, extract_year_range, inject_year_filter
from api_swedeb.core.process_pool import run_shards

from .compute import n_grams as _compute_n_grams

# ---------------------------------------------------------------------------
# Internal helper: merge two shard DataFrames into a running aggregate
# ---------------------------------------------------------------------------


AGGREGATE_COLUMNS: list[str] = ["ngram", "window_count", "documents"]


def _empty_aggregate() -> pd.DataFrame:
    """Return an empty running aggregate indexed by ``ngram``."""
    return pd.DataFrame(
        {"window_count": pd.Series(dtype="int64"), "documents": pd.Series(dtype="object")},
        index=pd.Index([], name="ngram", dtype="object"),
    )


def _index_shard(shard: pd.DataFrame) -> pd.DataFrame:
    """Index a flat shard result (``[ngram, window_count, documents]``) by ``ngram``.

    Shard results from ``compute.n_grams`` have one row per n-gram. Rows that repeat an
    n-gram are combined first, so the merge can rely on a unique index.
    """
    indexed: pd.DataFrame = shard.set_index("ngram")[["window_count", "documents"]]
    if not indexed.index.is_unique:
        indexed = indexed.groupby(level=0, sort=False).agg(
            window_count=("window_count", "sum"), documents=("documents", ",".join)
        )
    return indexed


def _merge_ngrams_aggregate(current: pd.DataFrame, new_shard: pd.DataFrame) -> pd.DataFrame:
    """Merge *new_shard* into *current*: sum ``window_count`` and join ``documents``.

    Both frames are indexed by ``ngram`` (see ``_index_shard``). Shards cover disjoint
    year ranges and a speech has one date, so a speech ID never occurs in two shards.
    Document strings are therefore joined with a comma instead of being split,
    de-duplicated and sorted on every merge. ``_finalize_ngrams_aggregate`` sorts and
    de-duplicates them once, at the end.
    """
    if current.empty:
        return new_shard
    if new_shard.empty:
        return current

    joined: pd.DataFrame = current.join(new_shard, how="outer", lsuffix="_current", rsuffix="_new")

    docs_current: pd.Series = joined["documents_current"]
    docs_new: pd.Series = joined["documents_new"]
    documents: pd.Series = docs_current.fillna(docs_new)
    in_both: pd.Series = docs_current.notna() & docs_new.notna()
    if in_both.any():
        documents.loc[in_both] = docs_current[in_both] + "," + docs_new[in_both]

    window_count: pd.Series = (
        joined["window_count_current"].fillna(0).add(joined["window_count_new"].fillna(0)).astype("int64")
    )

    merged = pd.DataFrame({"window_count": window_count, "documents": documents})
    if not merged.index.is_monotonic_increasing:
        merged = merged.sort_index()
    return merged


class _RunningAggregate:
    """Running aggregate that merges finished shards into the full aggregate only when it is read.

    Each merge into the full aggregate costs time in proportion to its size, almost regardless
    of how small the new shard is. Finished shards are therefore first combined with each other
    in a small pending frame, and that frame is merged into the full aggregate when ``flat`` or
    ``finalize`` is called. Pending shards stay in memory only until the next read.
    """

    def __init__(self) -> None:
        self._aggregate: pd.DataFrame = _empty_aggregate()
        self._pending: pd.DataFrame | None = None

    def add(self, shard: pd.DataFrame) -> None:
        """Add a finished shard, indexed by ``ngram`` (see ``_index_shard``)."""
        self._pending = shard if self._pending is None else _merge_ngrams_aggregate(self._pending, shard)

    def _consolidate(self) -> pd.DataFrame:
        if self._pending is not None:
            self._aggregate = _merge_ngrams_aggregate(self._aggregate, self._pending)
            self._pending = None
        return self._aggregate

    def flat(self) -> pd.DataFrame:
        """Return the aggregate of all shards added so far as a flat ``[ngram, window_count, documents]`` frame."""
        return self._consolidate().reset_index()[AGGREGATE_COLUMNS]

    def finalize(self) -> pd.DataFrame:
        """Return the final result of all shards added so far (see ``_finalize_ngrams_aggregate``)."""
        return _finalize_ngrams_aggregate(self._consolidate())


def _finalize_ngrams_aggregate(aggregate: pd.DataFrame) -> pd.DataFrame:
    """Return the final flat aggregate, sorted by ``ngram``, with sorted unique documents per row.

    The result matches what the earlier per-merge union produced: rows sorted by
    ``ngram`` and each ``documents`` value as ``",".join(sorted(set(ids)))``. Only rows
    with more than one document need work.
    """
    if not aggregate.index.is_monotonic_increasing:
        aggregate = aggregate.sort_index()

    documents: pd.Series = aggregate["documents"]
    if len(documents) > 0:
        has_many: pd.Series = documents.str.contains(",", regex=False)
        if has_many.any():
            documents = documents.copy()
            documents.loc[has_many] = documents[has_many].map(lambda ids: ",".join(sorted(set(ids.split(",")))))

    return aggregate.assign(documents=documents).reset_index()[AGGREGATE_COLUMNS]


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


def ngrams_worker(args: tuple) -> tuple[int, pd.DataFrame]:
    """Worker function for multiprocessing n-gram queries.

    Run in a shard child by ``run_shards``.  Each
    worker creates its own isolated temporary directory to avoid GDBM
    file-locking conflicts between concurrent processes.

    Args:
        args: Tuple of
            ``(shard_index, corpus_opts, opts, year_range, n, p_show, mode)``

    Returns:
        ``(shard_index, DataFrame)`` where the DataFrame has columns
        ``[ngram, window_count, documents]`` (``ngram`` as a plain column,
        not as the index).
    """
    shard_index, corpus_opts, opts, year_range, n, p_show, mode = args

    opts_with_year: list[dict[str, Any]] = inject_year_filter(opts, year_range)

    process_id = os.getpid()
    unique_data_dir = tempfile.mkdtemp(
        prefix=f"ccc-{ccc.__version__}-swedeb-ngrams-worker-{process_id}-",
        dir=tempfile.gettempdir(),
    )

    corpus_opts_isolated = CorpusCreateOpts(
        registry_dir=corpus_opts.registry_dir,
        corpus_name=corpus_opts.corpus_name,
        data_dir=unique_data_dir,
    )

    corpus: ccc.Corpus = corpus_opts_isolated.create_corpus()

    try:
        result: pd.DataFrame = _compute_n_grams(
            corpus,
            opts_with_year,
            n=n,
            p_show=p_show,
            threshold=None,
            mode=mode,
        )
        # compile_n_grams returns ngram as the index; reset so callers always
        # receive a flat DataFrame with ngram as a plain column.
        return shard_index, result.reset_index()
    finally:
        try:
            shutil.rmtree(unique_data_dir, ignore_errors=True)
        except Exception:  # pylint: disable=broad-except
            pass


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def execute_ngrams_multiprocess(
    corpus: ccc.Corpus | CorpusCreateOpts,
    opts: dict[str, Any] | list[dict[str, Any]],
    *,
    n: int,
    p_show: Literal["word", "lemma"],
    mode: Literal["sliding", "left-aligned", "right-aligned"],
    num_processes: int | None,
    num_shards: int | None = None,
    on_shards_total: Callable[[int], None] | None = None,
    on_shard_complete: Callable[[int, Callable[[], pd.DataFrame]], None] | None = None,
) -> pd.DataFrame:
    """Execute an n-gram query using multiprocessing with year-based partitioning.

    Each shard covers a disjoint year range.  Shard results are added to a
    running aggregate (summed counts, unioned documents) as they arrive from
    ``run_shards``, in completion order.  They are merged into the full aggregate
    only when the callback reads it and at the end (see ``_RunningAggregate``).  The run fails with ``ShardTimeoutError``
    when no shard finishes within ``ngrams.stall_timeout_seconds`` or the shards run
    past ``ngrams.max_runtime_seconds``, and with ``BrokenProcessPool`` when a child dies.

    Args:
        corpus: CWB corpus object or ``CorpusCreateOpts``.
        opts: CQP query options (dict or list of dicts).
        n: N-gram width.
        p_show: Positional attribute to display (``"word"`` or ``"lemma"``).
        mode: N-gram extraction mode (``"sliding"``, ``"left-aligned"``,
              ``"right-aligned"``).
        num_processes: Pool size.  ``None`` → CPU count.
        num_shards: Year-range partition count.  ``None`` → ``num_processes``.
        on_shards_total: Optional callback invoked once with the total shard
                         count before the pool starts (used by the ticket
                         service to initialise shard tracking).
        on_shard_complete: Optional callback invoked per completed shard with
                           ``(shard_index, get_aggregate)`` in completion order.
                           ``get_aggregate()`` returns the flat aggregate of all
                           shards completed so far; call it only when the
                           aggregate is needed, since building it is the costly part.

    Returns:
        Fully merged aggregate DataFrame with columns
        ``[ngram, window_count, documents]``.
    """
    if num_processes is None:
        num_processes = mp.cpu_count()

    effective_num_shards: int = num_shards if num_shards is not None else num_processes

    corpus_opts: CorpusCreateOpts = CorpusCreateOpts.to_opts(corpus)

    default_min: int = ConfigValue("kwic.default_min_year", default=1867).resolve()
    default_max: int = ConfigValue("kwic.default_max_year", default=datetime.now().year).resolve()

    min_year, max_year = extract_year_range(opts, default_min=default_min, default_max=default_max)
    year_chunks: list[tuple[int, int]] = create_year_chunks(min_year, max_year, effective_num_shards)

    if on_shards_total is not None:
        on_shards_total(len(year_chunks))

    worker_args: list[tuple[Any, ...]] = [
        (i, corpus_opts, opts, year_range, n, p_show, mode) for i, year_range in enumerate(year_chunks)
    ]

    stall_timeout_s: float = ConfigValue("ngrams.stall_timeout_seconds", default=600).resolve()
    max_runtime_s: float = ConfigValue("ngrams.max_runtime_seconds", default=3300).resolve()

    aggregate = _RunningAggregate()

    logger.info(
        f"n-gram shards starting: {len(worker_args)} shards, {num_processes} processes, years {min_year}-{max_year}"
    )
    started: float = time.monotonic()
    shards_done: int = 0
    try:
        with closing(
            run_shards(
                ngrams_worker,
                worker_args,
                num_processes=num_processes,
                stall_timeout_s=stall_timeout_s,
                max_runtime_s=max_runtime_s,
            )
        ) as shard_results:
            for shard_index, shard_df in shard_results:
                aggregate.add(_index_shard(shard_df))
                shards_done += 1
                if on_shard_complete is not None:
                    on_shard_complete(shard_index, aggregate.flat)
    except Exception:
        logger.warning(
            f"n-gram shards failed after {time.monotonic() - started:.1f} s: {shards_done} of {len(worker_args)} done"
        )
        raise
    logger.info(f"n-gram shards finished in {time.monotonic() - started:.1f} s: {shards_done} shards")

    return aggregate.finalize()
