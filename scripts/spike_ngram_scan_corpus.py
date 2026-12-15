"""Spike: compare current n-gram computation with counting by ``cwb-scan-corpus``.

Runs each reference query twice against the configured corpus:

1. **current**: ``api_swedeb.core.n_grams.compute.n_grams`` in one process, the same
   code that each multiprocess shard runs, on the full requested year range.
2. **scan**: ``cwb-scan-corpus`` with one scan per keyword offset, built from the same
   CQP options (``query_params_to_CQP_opts``). The scans for one query run in parallel.

Then compares the two results per n-gram: presence, ``window_count`` and the set of
speech IDs in ``documents``. Prints a summary and writes a JSON report.

With ``--multiprocess``, also runs the production ticket path,
``execute_ngrams_multiprocess``, with a callback that does what
``NGramsTicketService.execute_ticket`` does for each shard: it writes the full running
aggregate as an lz4 feather file and renames it into place. Ticket-state updates in Redis
are left out. The report records the time spent merging in the parent process, the time
spent writing the aggregate, and when each shard's result arrived. The multiprocess
result is compared with the single-process result. Use ``--skip-scan`` to leave out the scan.

How the scan reproduces the current logic
-----------------------------------------
- The current code finds every match of the keyword (or phrase) and takes a context
  window around it. ``ccc`` does not break the context at speech boundaries
  (``context_break=None``), so windows, and therefore n-grams, can cross speeches.
  The scan therefore runs without ``-w speech``. Pass ``--within-speech`` to measure
  how many n-grams that semantic change would affect.
- Sliding mode: every n-gram of the window contains the match, with the match at
  offsets ``0 .. n-k`` (``k`` = number of query tokens). One scan per offset, with
  constraint keys fixing the query tokens at that offset. Counts are summed over
  offsets, which matches the current per-match counting, including n-grams that
  contain the keyword twice.
- Left- and right-aligned modes: one scan, offset ``0`` or ``n-k``.
- ``documents``: the current code takes ``speech_id`` at the match, so the scan adds
  ``speech_id`` at the offset of the first query token.
- Metadata filters: the current CQP query attaches the criteria to the first query
  token (``a.year_year=...``). The scan adds them as constraint keys at the same offset.
- Case: CQP values use ``%c``; the scan uses the ``c`` regex flag.

Known differences that this spike does not try to reproduce:
- Windows clipped at the start or end of the corpus give shorter n-grams in the current
  code (``locked`` mode) or fewer n-grams (sliding mode).
- Overlapping phrase matches, if CQP's ``standard`` match strategy drops any.

Usage examples
--------------
# Default reference set
uv run python scripts/spike_ngram_scan_corpus.py --output tests/output/ngram_scan_spike.json

# List the reference cases, then run two of them
uv run python scripts/spike_ngram_scan_corpus.py --list
uv run python scripts/spike_ngram_scan_corpus.py --case demokrati-n3-sliding --case lemma-n2-sliding

# A custom query
uv run python scripts/spike_ngram_scan_corpus.py --word skatt --n 3 --mode sliding --from-year 1990 --to-year 2000

# The production multiprocess path against the single-process code, without the scan
uv run python scripts/spike_ngram_scan_corpus.py --word och --n 2 --skip-scan --multiprocess --processes 32
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from time import perf_counter
from typing import Any, Literal

import ccc
import pandas as pd
from loguru import logger

from api_swedeb.api.params import build_common_query_params
from api_swedeb.core.configuration.inject import ConfigValue, get_config_store
from api_swedeb.core.cwb.compiler import _to_value_expr
from api_swedeb.core.cwb.utility import CorpusCreateOpts
from api_swedeb.core.n_grams.compute import n_grams as current_n_grams
from api_swedeb.mappers import query_params_to_CQP_opts

Mode = Literal["sliding", "left-aligned", "right-aligned"]
Target = Literal["word", "lemma"]


@dataclass
class Case:
    """One reference query."""

    name: str
    search: str
    n: int = 3
    mode: Mode = "sliding"
    target: Target = "word"
    from_year: int | None = None
    to_year: int | None = None
    party_id: list[int] | None = None
    gender_id: list[int] | None = None


REFERENCE_CASES: list[Case] = [
    Case("demokrati-n3-sliding", "demokrati", n=3),
    Case("demokrati-n2-sliding", "demokrati", n=2),
    Case("demokrati-n3-left", "demokrati", n=3, mode="left-aligned"),
    Case("demokrati-n3-right", "demokrati", n=3, mode="right-aligned"),
    Case("rostratt-n5-sliding", "rösträtt", n=5),
    Case("lemma-n2-sliding", "demokrati", n=2, target="lemma"),
    Case("phrase-n3-sliding", "allmän rösträtt", n=3),
    Case("alternation-n2-sliding", "information|propaganda", n=2),
    Case("years-n3-sliding", "skatt", n=3, from_year=1990, to_year=2005),
    Case("party-gender-n2-sliding", "skatt", n=2, party_id=[6], gender_id=[2]),
]


@dataclass
class RunResult:
    """Result and timing for one implementation."""

    seconds: float
    rows: int
    frame: pd.DataFrame = field(repr=False)


# ---------------------------------------------------------------------------
# Query building
# ---------------------------------------------------------------------------


def build_opts(case: Case) -> list[dict[str, Any]]:
    """Return the CQP options the n-gram ticket service builds for this case."""
    commons = build_common_query_params(
        from_year=case.from_year,
        to_year=case.to_year,
        party_id=case.party_id,
        gender_id=case.gender_id,
    )
    keywords: list[str] = case.search.split()
    return query_params_to_CQP_opts(commons, word_targets=keywords, search_target=case.target)


def scan_offsets(n: int, k: int, mode: Mode) -> list[int]:
    """Return the offsets of the first query token inside the n-gram for each scan."""
    if k > n:
        raise ValueError(f"query has {k} tokens, more than the n-gram width {n}")
    if mode == "left-aligned":
        return [0]
    if mode == "right-aligned":
        return [n - k]
    return list(range(0, n - k + 1))


def _regex(value: Any) -> str:
    expr: str = _to_value_expr(value)
    if "/" in expr:
        raise ValueError(f"value contains '/', which cwb-scan-corpus cannot take inside /.../: {expr}")
    return expr


def build_scan_keys(opts: list[dict[str, Any]], *, n: int, p_show: Target, offset: int) -> list[str]:
    """Return cwb-scan-corpus key specifiers for one offset.

    Output columns are: the n display tokens, then ``speech_id`` at the first query token.
    """
    keys: list[str] = [f"{p_show}+{i}" for i in range(n)]

    for j, opt in enumerate(opts):
        flags: str = "c" if opt.get("ignore_case", True) else ""
        if opt.get("value") is not None:
            keys.append(f"?{opt['target']}+{offset + j}=/{_regex(opt['value'])}/{flags}")
        else:
            # Literal token pattern '"x"' matches the word attribute.
            keys.append(f"?word+{offset + j}=/{_regex(opt['target'])}/{flags}")

    criterias = opts[0].get("criterias") or []
    if isinstance(criterias, dict):
        criterias = [criterias]
    for criteria in criterias:
        attribute: str = criteria["key"].split(".", 1)[1]
        keys.append(f"?{attribute}+{offset}=/{_regex(criteria['values'])}/c")

    keys.append(f"speech_id+{offset}")
    return keys


# ---------------------------------------------------------------------------
# Implementations
# ---------------------------------------------------------------------------


def run_current(case: Case, corpus_opts: CorpusCreateOpts) -> RunResult:
    """Run the current n-gram code in this process with its own ccc data directory."""
    data_dir: str = tempfile.mkdtemp(prefix=f"ccc-{ccc.__version__}-ngram-spike-")
    try:
        corpus = CorpusCreateOpts(
            registry_dir=corpus_opts.registry_dir,
            corpus_name=corpus_opts.corpus_name,
            data_dir=data_dir,
        ).create_corpus()
        started: float = perf_counter()
        frame: pd.DataFrame = current_n_grams(
            corpus, build_opts(case), n=case.n, p_show=case.target, threshold=None, mode=case.mode
        ).reset_index()
        seconds: float = perf_counter() - started
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)

    frame = frame[["ngram", "window_count", "documents"]]
    return RunResult(seconds=seconds, rows=len(frame), frame=frame)


def run_multiprocess(
    case: Case, corpus_opts: CorpusCreateOpts, *, num_processes: int, write_aggregate: bool
) -> tuple[RunResult, dict[str, Any]]:
    """Run ``execute_ngrams_multiprocess`` as the ticket service does, and time its parts.

    The parent-process merge is timed by temporarily wrapping ``_merge_ngrams_aggregate``
    in the multiprocess module. The callback writes the running aggregate like
    ``ResultStore.store_ngrams_aggregate``: lz4 feather to a ``.tmp`` file, then rename.
    """
    from api_swedeb.core.kwic.utility import create_year_chunks, extract_year_range  # noqa: PLC0415
    from api_swedeb.core.n_grams import multiprocess as mp_module  # noqa: PLC0415

    opts: list[dict[str, Any]] = build_opts(case)
    out_dir: str = tempfile.mkdtemp(prefix="ngram-mp-spike-")
    agg_path: str = os.path.join(out_dir, "current_aggregate.feather")
    tmp_path: str = agg_path + ".tmp"

    stats: dict[str, Any] = {
        "processes": num_processes,
        "write_aggregate": write_aggregate,
        "merge_seconds": 0.0,
        "write_seconds": 0.0,
        "shards": [],
    }
    min_year, max_year = extract_year_range(
        opts,
        default_min=ConfigValue("kwic.default_min_year", default=1867).resolve(),
        default_max=ConfigValue("kwic.default_max_year", default=datetime.now().year).resolve(),
    )
    stats["year_chunks"] = create_year_chunks(min_year, max_year, num_processes)

    original_merge = mp_module._merge_ngrams_aggregate  # pylint: disable=protected-access

    def timed_merge(current: pd.DataFrame, new_shard: pd.DataFrame) -> pd.DataFrame:
        merge_started: float = perf_counter()
        merged: pd.DataFrame = original_merge(current, new_shard)
        stats["merge_seconds"] += perf_counter() - merge_started
        return merged

    def on_shard_complete(shard_index: int, aggregate: pd.DataFrame) -> None:
        arrived: float = perf_counter() - started
        write_seconds: float = 0.0
        if write_aggregate:
            write_started: float = perf_counter()
            aggregate.to_feather(tmp_path, compression="lz4")
            os.replace(tmp_path, agg_path)
            write_seconds = perf_counter() - write_started
            stats["write_seconds"] += write_seconds
        stats["shards"].append(
            {
                "shard": shard_index,
                "years": stats["year_chunks"][shard_index],
                "arrived_seconds": round(arrived, 2),
                "aggregate_rows": len(aggregate),
                "write_seconds": round(write_seconds, 3),
            }
        )
        logger.info(
            "shard {} {} arrived at {:.1f}s, aggregate {} rows",
            shard_index,
            stats["year_chunks"][shard_index],
            arrived,
            len(aggregate),
        )

    mp_module._merge_ngrams_aggregate = timed_merge  # pylint: disable=protected-access
    started: float = perf_counter()
    try:
        frame: pd.DataFrame = mp_module.execute_ngrams_multiprocess(
            corpus_opts,
            opts,
            n=case.n,
            p_show=case.target,
            mode=case.mode,
            num_processes=num_processes,
            on_shard_complete=on_shard_complete,
        )
        seconds: float = perf_counter() - started
    finally:
        mp_module._merge_ngrams_aggregate = original_merge  # pylint: disable=protected-access
        shutil.rmtree(out_dir, ignore_errors=True)

    stats["merge_seconds"] = round(stats["merge_seconds"], 2)
    stats["write_seconds"] = round(stats["write_seconds"], 2)
    frame = frame[["ngram", "window_count", "documents"]]
    return RunResult(seconds=seconds, rows=len(frame), frame=frame), stats


def run_scan(case: Case, corpus_opts: CorpusCreateOpts, *, within_speech: bool, scan_cmd: str) -> RunResult:
    """Count the same n-grams with one cwb-scan-corpus process per offset, run in parallel."""
    opts: list[dict[str, Any]] = build_opts(case)
    offsets: list[int] = scan_offsets(case.n, len(opts), case.mode)
    work_dir: str = tempfile.mkdtemp(prefix="ngram-scan-spike-")

    started: float = perf_counter()
    try:
        processes: list[tuple[subprocess.Popen, str, list[str]]] = []
        for offset in offsets:
            out_path: str = os.path.join(work_dir, f"offset-{offset}.tsv")
            keys: list[str] = build_scan_keys(opts, n=case.n, p_show=case.target, offset=offset)
            cmd: list[str] = [scan_cmd, "-q", "-r", corpus_opts.registry_dir, "-o", out_path]
            if within_speech:
                cmd += ["-w", "speech"]
            cmd += [corpus_opts.corpus_name, *keys]
            logger.debug("scan: {}", " ".join(cmd))
            processes.append((subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True), out_path, cmd))

        for process, _, cmd in processes:
            _, stderr = process.communicate()
            if process.returncode != 0:
                raise RuntimeError(f"cwb-scan-corpus failed ({process.returncode}): {' '.join(cmd)}\n{stderr}")

        columns: list[str] = ["f", *[f"t{i}" for i in range(case.n)], "speech_id"]
        parts: list[pd.DataFrame] = [
            pd.read_csv(
                out_path,
                sep="\t",
                header=None,
                names=columns,
                quoting=csv.QUOTE_NONE,
                dtype=str,
                keep_default_na=False,
                engine="c",
            )
            for _, out_path, _ in processes
            if os.path.getsize(out_path) > 0
        ]
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    if not parts:
        frame = pd.DataFrame(columns=["ngram", "window_count", "documents"])
    else:
        rows: pd.DataFrame = pd.concat(parts, ignore_index=True)
        rows["f"] = rows["f"].astype("int64")
        rows["ngram"] = rows[[f"t{i}" for i in range(case.n)]].agg(" ".join, axis=1)
        frame = (
            rows.groupby("ngram")
            .agg(window_count=("f", "sum"), documents=("speech_id", lambda x: ",".join(sorted(set(x)))))
            .reset_index()
        )

    seconds: float = perf_counter() - started
    return RunResult(seconds=seconds, rows=len(frame), frame=frame)


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def compare(current: pd.DataFrame, other: pd.DataFrame, *, max_examples: int) -> dict[str, Any]:
    """Compare a result with the single-process result by n-gram, count and document set.

    Keys ending in ``_other`` describe the compared implementation (scan or multiprocess).
    """
    merged: pd.DataFrame = current.merge(
        other, on="ngram", how="outer", suffixes=("_current", "_other"), indicator=True
    )

    only_current = merged[merged["_merge"] == "left_only"]
    only_other = merged[merged["_merge"] == "right_only"]
    both = merged[merged["_merge"] == "both"].copy()

    both["count_diff"] = both["window_count_other"].astype("int64") - both["window_count_current"].astype("int64")
    count_mismatch = both[both["count_diff"] != 0]

    def _doc_set(value: Any) -> frozenset[str]:
        return frozenset(str(value).split(",")) if isinstance(value, str) and value else frozenset()

    both["docs_equal"] = [
        _doc_set(a) == _doc_set(b) for a, b in zip(both["documents_current"], both["documents_other"])
    ]
    docs_mismatch = both[~both["docs_equal"]]

    def _total(frame: pd.DataFrame) -> int:
        return int(frame["window_count"].astype("int64").sum()) if len(frame) else 0

    def _examples(frame: pd.DataFrame, columns: list[str]) -> list[dict[str, Any]]:
        return frame[columns].head(max_examples).astype(str).to_dict(orient="records")

    return {
        "identical": bool(only_current.empty and only_other.empty and count_mismatch.empty and docs_mismatch.empty),
        "ngrams_current": len(current),
        "ngrams_other": len(other),
        "ngrams_only_current": len(only_current),
        "ngrams_only_other": len(only_other),
        "count_mismatches": len(count_mismatch),
        "document_mismatches": len(docs_mismatch),
        "total_count_current": _total(current),
        "total_count_other": _total(other),
        "examples_only_current": _examples(only_current, ["ngram", "window_count_current"]),
        "examples_only_other": _examples(only_other, ["ngram", "window_count_other"]),
        "examples_count_mismatch": _examples(count_mismatch, ["ngram", "window_count_current", "window_count_other"]),
        "examples_document_mismatch": _examples(docs_mismatch, ["ngram", "documents_current", "documents_other"]),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config/config.yml", help="Config file (default: config/config.yml)")
    parser.add_argument("--list", action="store_true", help="List the reference cases and exit")
    parser.add_argument("--case", action="append", default=[], help="Run only this reference case (repeatable)")
    parser.add_argument("--word", help="Run a custom query instead of the reference cases")
    parser.add_argument("--n", type=int, default=3, help="N-gram width for --word (default: 3)")
    parser.add_argument("--mode", choices=["sliding", "left-aligned", "right-aligned"], default="sliding")
    parser.add_argument("--target", choices=["word", "lemma"], default="word")
    parser.add_argument("--from-year", type=int)
    parser.add_argument("--to-year", type=int)
    parser.add_argument("--party-id", type=int, action="append")
    parser.add_argument("--gender-id", type=int, action="append")
    parser.add_argument("--within-speech", action="store_true", help="Run the scan with -w speech")
    parser.add_argument("--skip-current", action="store_true", help="Time the scan only; no comparison")
    parser.add_argument("--skip-scan", action="store_true", help="Do not run the cwb-scan-corpus implementation")
    parser.add_argument(
        "--multiprocess", action="store_true", help="Also run the production multiprocess path and time its parts"
    )
    parser.add_argument(
        "--processes", type=int, default=os.cpu_count(), help="Pool size for --multiprocess (default: CPU count)"
    )
    parser.add_argument(
        "--no-write-aggregate",
        action="store_true",
        help="With --multiprocess, do not write the running aggregate after each shard",
    )
    parser.add_argument("--scan-cmd", default="cwb-scan-corpus", help="cwb-scan-corpus binary")
    parser.add_argument("--max-examples", type=int, default=5, help="Examples per mismatch type")
    parser.add_argument("--output", help="Write a JSON report to this file")
    return parser.parse_args(argv)


def select_cases(args: argparse.Namespace) -> list[Case]:
    if args.word:
        return [
            Case(
                name="custom",
                search=args.word,
                n=args.n,
                mode=args.mode,
                target=args.target,
                from_year=args.from_year,
                to_year=args.to_year,
                party_id=args.party_id,
                gender_id=args.gender_id,
            )
        ]
    if not args.case:
        return REFERENCE_CASES
    by_name: dict[str, Case] = {case.name: case for case in REFERENCE_CASES}
    unknown: list[str] = [name for name in args.case if name not in by_name]
    if unknown:
        raise SystemExit(f"Unknown case(s): {', '.join(unknown)}. Use --list.")
    return [by_name[name] for name in args.case]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.list:
        for case in REFERENCE_CASES:
            print(f"{case.name:28} {asdict(case)}")
        return 0

    if not args.skip_scan and shutil.which(args.scan_cmd) is None:
        raise SystemExit(f"{args.scan_cmd} not found on PATH")

    get_config_store().configure_context(source=args.config)
    corpus_opts = CorpusCreateOpts(
        registry_dir=os.path.abspath(ConfigValue("cwb.registry_dir").resolve()),
        corpus_name=ConfigValue("cwb.corpus_name").resolve(),
    )

    report: list[dict[str, Any]] = []
    for case in select_cases(args):
        logger.info("case {}: {}", case.name, asdict(case))
        entry: dict[str, Any] = {"case": asdict(case), "within_speech": args.within_speech}

        try:
            current: RunResult | None = None
            if not args.skip_current:
                current = run_current(case, corpus_opts)
                entry["current_seconds"] = round(current.seconds, 2)
                entry["current_rows"] = current.rows

            if not args.skip_scan:
                scan = run_scan(case, corpus_opts, within_speech=args.within_speech, scan_cmd=args.scan_cmd)
                entry["scan_seconds"] = round(scan.seconds, 2)
                entry["scan_rows"] = scan.rows
                if current is not None:
                    entry["comparison"] = compare(current.frame, scan.frame, max_examples=args.max_examples)

            if args.multiprocess:
                multi, stats = run_multiprocess(
                    case,
                    corpus_opts,
                    num_processes=args.processes,
                    write_aggregate=not args.no_write_aggregate,
                )
                entry["multiprocess_seconds"] = round(multi.seconds, 2)
                entry["multiprocess_rows"] = multi.rows
                entry["multiprocess_stats"] = stats
                if current is not None:
                    entry["multiprocess_comparison"] = compare(
                        current.frame, multi.frame, max_examples=args.max_examples
                    )
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("case {} failed", case.name)
            entry["error"] = str(exc)

        report.append(entry)
        _print_entry(entry)

    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as fp:
            json.dump(report, fp, ensure_ascii=False, indent=2)
        logger.info("wrote {}", args.output)

    return 1 if any("error" in entry for entry in report) else 0


def _print_entry(entry: dict[str, Any]) -> None:
    name: str = entry["case"]["name"]
    if "error" in entry:
        print(f"{name:28} ERROR {entry['error']}")
        return

    def _diff(c: dict[str, Any]) -> str:
        return (
            f"identical={c['identical']} only_current={c['ngrams_only_current']}"
            f" only_other={c['ngrams_only_other']} count_diff={c['count_mismatches']}"
            f" docs_diff={c['document_mismatches']}"
        )

    parts: list[str] = []
    if "current_seconds" in entry:
        parts.append(f"current {entry['current_seconds']:>7}s {entry['current_rows']:>8} rows")
    if "scan_seconds" in entry:
        line = f"scan {entry['scan_seconds']:>7}s {entry['scan_rows']:>8} rows"
        if "comparison" in entry:
            line += f" [{_diff(entry['comparison'])}]"
        parts.append(line)
    if "multiprocess_seconds" in entry:
        stats = entry["multiprocess_stats"]
        line = (
            f"multiprocess {entry['multiprocess_seconds']:>7}s {entry['multiprocess_rows']:>8} rows"
            f" (processes={stats['processes']} merge={stats['merge_seconds']}s write={stats['write_seconds']}s)"
        )
        if "multiprocess_comparison" in entry:
            line += f" [{_diff(entry['multiprocess_comparison'])}]"
        parts.append(line)
    print(f"{name:28} " + " | ".join(parts), flush=True)


if __name__ == "__main__":
    sys.exit(main())
