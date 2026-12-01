"""Compare and profile compile_n_grams against the earlier pandas implementation.

The corpus query and window aggregation run before profiling. The report therefore
shows the n-gram compilation stage, not CQP execution or corpus setup. Both
implementations receive the same windows, and their outputs must match.

Usage::

    make profile-ngrams-pyinstrument

    # Use a narrower CQP query or the test corpus
    uv run python tests/profiling/profile_n_grams.py \
        --config tests/config.yml \
        --query '"information"' \
        --output tests/output/profile_n_grams.html
"""

from __future__ import annotations

import argparse
import statistics
import tempfile
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Literal

import ccc
import pandas as pd
from pandas.testing import assert_frame_equal
from pyinstrument import Profiler

from api_swedeb.core.configuration.inject import ConfigValue, get_config_store
from api_swedeb.core.n_grams.compute import compile_n_grams, query_keyword_windows, to_n_grams


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare and profile compile_n_grams against the earlier pandas implementation."
    )
    parser.add_argument("--config", default="config/config.yml", help="Config YAML path.")
    parser.add_argument("--query", default='"information"', help="Raw CQP query (default: '\"information\"').")
    parser.add_argument("--width", type=int, default=2, help="N-gram width (default: 2).")
    parser.add_argument("--target", choices=["word", "lemma"], default="word", help="Displayed token type.")
    parser.add_argument(
        "--mode",
        choices=["sliding", "left-aligned", "right-aligned"],
        default="sliding",
        help="N-gram mode (default: sliding).",
    )
    parser.add_argument("--threshold", type=int, default=None, help="Optional minimum n-gram count.")
    parser.add_argument("--repeat", type=int, default=5, help="Timed runs per implementation (default: 5).")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("tests/output/profile_n_grams.html"),
        help="Base HTML profile path; pandas and current reports are written separately.",
    )
    args = parser.parse_args()
    if args.width < 1:
        parser.error("--width must be at least 1")
    return args


def _context_size(width: int, mode: str) -> int | tuple[int, int]:
    if mode == "left-aligned":
        return (0, width - 1)
    if mode == "right-aligned":
        return (width - 1, 0)
    return width


def _compile_n_grams_pandas(
    windows: pd.DataFrame,
    *,
    n: int = 2,
    threshold: int | None = None,
    mode: Literal["sliding", "locked"] = "sliding",
) -> pd.DataFrame:
    """The earlier merge/groupby implementation of compile_n_grams, kept as a reference."""
    if mode == "locked":
        return compile_n_grams(windows, n=n, threshold=threshold, mode=mode)

    rows = [(index, ngram) for index, text in windows["window"].items() for ngram in to_n_grams(text, n)]
    n_grams = (
        pd.DataFrame(rows, columns=["segment", "ngram"])
        .merge(windows[["count", "documents"]], left_on="segment", right_index=True)
        .groupby("ngram")
        .agg(window_count=("count", "sum"), documents=("documents", ",".join))
    )
    n_grams["documents"] = n_grams.documents.map(lambda x: ",".join(sorted(set(x.split(",")))))
    if threshold:
        n_grams = n_grams[n_grams.window_count >= threshold]
    return n_grams


def _profile(
    implementation: Callable[..., pd.DataFrame],
    windows: pd.DataFrame,
    *,
    n: int,
    threshold: int | None,
    mode: Literal["sliding", "locked"],
) -> tuple[pd.DataFrame, float, Profiler]:
    profiler = Profiler(interval=0.001)
    started = perf_counter()
    profiler.start()
    try:
        result = implementation(windows, n=n, threshold=threshold, mode=mode)
    finally:
        profiler.stop()
    return result, perf_counter() - started, profiler


def _measure(
    implementation: Callable[..., pd.DataFrame],
    windows: pd.DataFrame,
    *,
    repeat: int,
    **kwargs,
) -> tuple[float, float]:
    """Return the median wall time over `repeat` runs and the tracemalloc peak (MiB) of one run."""
    timings: list[float] = []
    for _ in range(repeat):
        started = perf_counter()
        implementation(windows, **kwargs)
        timings.append(perf_counter() - started)

    tracemalloc.start()
    try:
        implementation(windows, **kwargs)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return statistics.median(timings), peak / 1_048_576


def _profile_path(base_path: Path, label: str) -> Path:
    return base_path.with_name(f"{base_path.stem}_{label}{base_path.suffix}")


def main() -> None:
    args = _parse_args()
    get_config_store().configure_context(source=args.config)

    registry_dir: str = ConfigValue("cwb.registry_dir").resolve()
    corpus_name: str = ConfigValue("cwb.corpus_name").resolve()
    display_target: Literal["word", "lemma"] = args.target
    context_size = _context_size(args.width, args.mode)
    compile_mode: Literal["sliding", "locked"] = "locked" if args.mode.endswith("aligned") else "sliding"

    print(f"# Profile compile_n_grams: query={args.query!r}, width={args.width}, mode={args.mode}", flush=True)
    print(f"  corpus={corpus_name}, target={display_target}", flush=True)
    print("Querying and grouping corpus windows (outside the profile)…", flush=True)

    with tempfile.TemporaryDirectory(prefix="ccc-profile-ngrams-") as data_dir:
        corpus = ccc.Corpora(registry_dir=registry_dir).corpus(corpus_name=corpus_name, data_dir=data_dir)
        windows = query_keyword_windows(
            corpus,
            args.query,
            context_size=context_size,
            p_show=display_target,
        )
        if windows.empty:
            raise RuntimeError("The query returned no windows; choose a query that matches the corpus.")

        input_mb = windows.memory_usage(index=True, deep=True).sum() / 1_048_576
        print(
            f"  {len(windows):,} distinct windows, {int(windows['count'].sum()):,} matches, "
            f"{input_mb:.1f} MiB input",
            flush=True,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        results: dict[str, pd.DataFrame] = {}
        for label, implementation in (
            ("pandas", _compile_n_grams_pandas),
            ("current", compile_n_grams),
        ):
            print(f"\nProfiling {label} implementation…", flush=True)
            result, elapsed, profiler = _profile(
                implementation,
                windows,
                n=args.width,
                threshold=args.threshold,
                mode=compile_mode,
            )
            output_path = _profile_path(args.output, label)
            output_path.write_text(profiler.output_html(), encoding="utf-8")
            results[label] = result
            result_mb = result.memory_usage(index=True, deep=True).sum() / 1_048_576
            print(f"  {elapsed:.3f}s profiled, {len(result):,} n-grams, {result_mb:.1f} MiB", flush=True)
            median, peak_mb = _measure(
                implementation, windows, repeat=args.repeat, n=args.width, threshold=args.threshold, mode=compile_mode
            )
            print(f"  median of {args.repeat} runs: {median:.3f}s, tracemalloc peak: {peak_mb:.1f} MiB", flush=True)
            print(profiler.output_text(unicode=True, color=False, show_all=True), flush=True)
            print(f"  HTML profile: {output_path}", flush=True)

    assert_frame_equal(results["pandas"], results["current"])
    print("Output comparison: identical", flush=True)


if __name__ == "__main__":
    main()
