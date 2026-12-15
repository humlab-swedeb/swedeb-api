# Reusable Profiling Scripts for Critical Query Paths

## Status

- Proposed feature / change request
- Scope: small, repeatable scripts that measure time and memory for the system's critical paths in isolation, starting with today's known hotspots
- Goal: every performance decision rests on a fresh, comparable measurement instead of a one-off script
- Split out of [Query Execution Architecture](./QUERY_EXECUTION_ARCHITECTURE/QUERY_EXECUTION_ARCHITECTURE.md), whose execution choices (finishing option A, options D and E, the scheduler decision) depend on these measurements.

## Summary

Add one small measurement helper and a few profiling scripts, each exercising one critical path outside the API and Celery. Each script reports, per stage, wall time and memory: not only the peak, but what the stage allocates, the peak during it, and what it leaves behind. Start with the N-gram ticket path and serving large results, where today's measurements already show most of the cost. Do not build a profiling framework.

## Problem

Recent performance work relied on ad-hoc scripts written for one investigation and then left in a scratch directory: replaying saved shard results, timing the parent's merge, sizing the API's page path. Each answered one question and is now gone. The checked-in tools cover only parts of the system:

- `tests/profiling/` has pyinstrument scripts for n-gram compilation, word trends, word trend speeches, archives and zip streaming, and `tests/profile_kwic.py` profiles KWIC. `profile_n_grams.py` records the `tracemalloc` peak, and the word-trends scripts print the size of their result frame. None records memory per stage or over time.
- `scripts/benchmark_kwic.py` times KWIC runs, and `scripts/diagnose_memory.py` reports the memory of a loaded `CorpusLoader`.
- Nothing measures the N-gram ticket path stage by stage, the parent process's merge and writes, or the API's handling of a large result.

Peak memory alone also misleads. A stage that briefly doubles a 2 GB frame and then frees it has the same peak as one that keeps it, but very different effects on a worker with eight children, and on an API that caches results. On 2026-12-01 the API held 8.8 GB, and an earlier N-gram parent peaked at 9.2 GB; neither figure says which stage allocated what.

### Known hotspots

Measured in this repository's recent work, mostly for `och` at width 3 (8,444,696 n-grams):

| Path | Stage | Measured cost | Source |
|---|---|---|---|
| N-gram ticket, parent process | Merging shard results | ~47 s locally | [#463](https://github.com/humlab-swedeb/swedeb-api/issues/463), after #464 |
| | Building the aggregate for partial writes | ~21 s | #463 |
| | Writing partial aggregates | ~13 s | #463 |
| | Final merge | ~9 s | #463 |
| N-gram ticket, children | Shard loop (CQP, concordance, counting) | ~85 s on production; split between CQP and counting unknown | production log |
| API, large result | Reading the artifact, sizing it for the cache, sorting | ~11 s per cache miss before #467, 2.7 s after | #467 |
| API, large result | One status request | ~3½ min once, unexplained | [#466](https://github.com/humlab-swedeb/swedeb-api/issues/466) |

The parent-side costs and the split inside the children's shard loop are where most of the remaining time is.

## Scope

- One measurement helper for stage timing and memory.
- Profiling scripts for the critical paths, in this order:
  1. N-gram ticket path: children's stages, the parent's merge and writes, and the final result.
  2. API handling of a large result: loading, sizing, sorting and serializing a page.
  3. KWIC ticket path, by adapting `tests/profile_kwic.py` to the helper.
- A fixed set of reference queries and a short record of each run's results.

## Non-Goals

- A profiling framework, a results database, dashboards or continuous benchmarking.
- Running profiles in CI or failing builds on performance thresholds.
- Production instrumentation or query cost records ([Query Execution Architecture](./QUERY_EXECUTION_ARCHITECTURE/QUERY_EXECUTION_ARCHITECTURE.md), section 1).
- Profiling every path. Word trends, archives and speech downloads keep their existing scripts until they become a hotspot.
- Fixing the hotspots. Fixes are separate changes, each measured with these scripts.

## Proposed Design

### Measurement helper

A single module in `tests/profiling/`, used as a context manager around each stage:

```python
with stage("parent.merge"):
    ...
```

For each stage it records:

- **Time:** wall time and CPU time.
- **Python allocations:** `tracemalloc` memory allocated during the stage, the peak during it, and the amount still held at its end, so a stage that allocates and frees a large intermediate frame is visible. NumPy reports its buffers to `tracemalloc`; Arrow and CQP allocations do not.
- **Process memory:** resident memory at the start and end, and its peak during the stage, sampled from `/proc/self/status` by a background thread, so native allocations by Arrow and CQP are included.
- **Children:** for stages that start processes, the summed resident memory of the children, sampled the same way.

Each run prints a table and writes one JSON line per stage to `tests/output/`. The module uses only the standard library and `pyinstrument`, which is already a dependency. Turn `tracemalloc` off with a flag when its overhead distorts the timings. For a full allocation flame graph of one stage, run the script under `memray`, documented as an optional tool rather than a dependency.

### Scripts

Each script runs one path outside the API and Celery, calls the same service and core code as production, and takes the query, corpus config and repeat count as arguments:

- **N-gram ticket path.** Times each shard in its child (CQP query, concordance, window grouping, counting), so waiting for the parent is not counted as work, and the parent's merges, partial writes, final merge and `store_ready`. It can save the shard results and replay the parent's work from them, so parent-side changes can be measured without rerunning CQP.
- **Large-result serving.** Loads a saved artifact through `ResultStore`, then times and sizes the cache entry, the sort for each sort order and the serialization of one page.
- **KWIC ticket path.** `tests/profile_kwic.py`, moved to the helper, with per-shard timings.

Each script gets a Make target next to the existing `profile-*` targets.

### Reference queries and records

Fix a small reference set: a frequent word (`och`, width 3, all years), a mid-frequency word, a rare word, a filtered query and a phrase, for N-gram and KWIC. Each run records the corpus and metadata versions, the commit, the machine and the process settings. Summarize the results that support a decision in the issue or pull request that makes the change, not in a separate store.

### Order of work

Follow the hotspots. Build the helper with the N-gram ticket script first, because it covers about 90 s of parent work and the unexplained split in the children. Add the large-result script next. Adapt the KWIC script only when a KWIC question needs it.

## Alternatives Considered

### Keep writing one-off scripts

Each investigation starts from nothing, and results from different scripts cannot be compared. The helper is small enough that reusing it is cheaper.

### A profiling framework or continuous benchmarks

Stored histories, CI runs and regression thresholds need stable hardware and upkeep that this project does not have. Manual runs on a fixed reference set are enough to choose between changes.

### Production metrics instead of scripts

Production measurements show what users experience, but not which stage inside a path is responsible. The service already logs ticket durations and slow status and page requests; scripts complement them.

### Use `memray` or `scalene` throughout

Both give richer memory data, but add a dependency and overhead to every run. Standard-library sampling covers stage-level questions; `memray` stays available for deep dives.

## Risks And Tradeoffs

- **Overhead:** `tracemalloc` slows Python-heavy stages. Report timings from runs with it off, or compare like with like.
- **Machine differences:** local results differ from production, as the 110 s production and 95 s local `och` runs show. Compare runs on one machine, and confirm important results on the production host.
- **Process memory is approximate:** sampling every few tens of milliseconds can miss short spikes. Stage-level peaks are good enough to compare changes.
- **Drift:** scripts that call internal functions break when those functions change. Keep the scripts few, and run each one in the change that touches its path.

## Testing And Validation

- Each script runs against the test corpus in `tests/` without errors, so a broken script is noticed. Whether to add these runs to the test suite, marked like the existing benchmarks, is decided in planning.
- On the full local corpus, the N-gram ticket script reproduces the known `och` costs within the expected variation and adds the split inside the children's shard loop.
- The large-result script reproduces the 2.7 s cold page request measured for #467.

## Acceptance Criteria

- `P-AC-1`: A measurement helper in `tests/profiling/` records, per stage, wall time, CPU time, Python allocations (allocated, peak, retained) and process resident memory (start, end, peak), including the summed memory of child processes, and writes the results as JSON lines under `tests/output/`.
- `P-AC-2`: An N-gram ticket script reports these measurements for each child stage and each parent stage for the reference queries, and can replay the parent's stages from saved shard results.
- `P-AC-3`: A large-result script reports load, sizing, sort and page serialization for a saved artifact.
- `P-AC-4`: Each script has a Make target and runs against the test corpus.
- `P-AC-5`: A first record for `och` at width 3 states the time and memory of each N-gram stage and names the stage to change next.

## Open Questions

1. Should the scripts' test-corpus runs be part of the test suite, marked so they are skipped by default like the existing benchmarks? Resolve before `P-AC-4`.
2. Which mid-frequency, rare, filtered and phrase queries make up the reference set? Resolve before the first record.

## Final Recommendation

Build a small measurement helper and an N-gram ticket profiling script first, and use it to measure where `och` spends its time and memory, stage by stage. Add the large-result script next, and further scripts only when a question needs them.
