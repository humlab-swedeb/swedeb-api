"""Regression: a failing shard callback must not hang KWIC or n-gram execution.

Production worker hang, 2026-11-20 to 2026-11-28: the pool children inherited the
Celery worker's SIGTERM handler, which prints "Warm shutdown" and returns instead of
exiting. When an exception left the ``with mp.Pool(...)`` block while children were
still busy, ``Pool.terminate()`` sent SIGTERM, the children ignored it, and the parent
waited for them forever.

Each scenario runs in its own Python process with a timeout, so a regression fails the
test instead of hanging the test session.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap

import pytest

from api_swedeb.core.process_pool import reset_signal_handlers

SCENARIO_TIMEOUT_SECONDS = 60

# Shared set-up for both scenarios: a SIGTERM handler like Celery's, a config store with
# a short year range, and a shard function that keeps most children busy long enough to
# still be running when the first callback raises. Their results are large enough not to
# fit in the pipe buffer, which is what kept the production children blocked.
_PRELUDE = textwrap.dedent("""
    import os, signal, time
    import pandas as pd
    from api_swedeb.core.configuration.inject import get_config_store
    from api_swedeb.core.cwb.utility import CorpusCreateOpts

    get_config_store().configure_context(
        source={"kwic": {"default_min_year": 1900, "default_max_year": 1907}}, env_prefix=None
    )

    def swallow_sigterm(signum, frame):
        print(f"worker: Warm shutdown (MainProcess) pid={os.getpid()}", flush=True)

    signal.signal(signal.SIGTERM, swallow_sigterm)

    def busy_shard(args):
        shard_index = args[0]
        if shard_index > 0:
            time.sleep(2)
        rows = 1 if shard_index == 0 else 200_000
        return shard_index, pd.DataFrame({"ngram": ["x"] * rows, "window_count": [1] * rows, "documents": ["d"] * rows})

    def failing_callback(shard_index, df):
        raise RuntimeError("callback failed")

    corpus = CorpusCreateOpts(registry_dir="/nonexistent", corpus_name="TEST")
    """)

_NGRAMS_SCENARIO = textwrap.dedent("""
    from api_swedeb.core.n_grams import multiprocess as module

    module.ngrams_worker = busy_shard
    try:
        module.execute_ngrams_multiprocess(
            corpus, [{"target": "word", "value": "x"}], n=2, p_show="word", mode="sliding",
            num_processes=4, on_shard_complete=failing_callback,
        )
    except RuntimeError as exc:
        print(f"raised: {exc}", flush=True)
    """)

_KWIC_SCENARIO = textwrap.dedent("""
    from api_swedeb.core.kwic import multiprocess as module

    module.kwic_worker = busy_shard
    try:
        module.execute_kwic_multiprocess(
            corpus, [{"target": "word", "value": "x"}], words_before=2, words_after=2, p_show="word",
            cut_off=None, num_processes=4, on_shard_complete=failing_callback,
        )
    except RuntimeError as exc:
        print(f"raised: {exc}", flush=True)
    """)


def _run_scenario(code: str) -> subprocess.CompletedProcess[str]:
    """Run a scenario in a new process group; kill the whole group if it does not finish."""
    process = subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, "-c", _PRELUDE + code],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, _ = process.communicate(timeout=SCENARIO_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        stdout, _ = process.communicate()
        pytest.fail(
            f"execution did not finish within {SCENARIO_TIMEOUT_SECONDS} s after the callback raised "
            f"(pool.terminate() is waiting for children that ignore SIGTERM).\nOutput:\n{stdout[-2000:]}"
        )
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, None)


@pytest.mark.parametrize("scenario", [_NGRAMS_SCENARIO, _KWIC_SCENARIO], ids=["ngrams", "kwic"])
def test_failing_callback_raises_instead_of_hanging_when_children_inherit_swallowing_sigterm_handler(scenario: str):
    result = _run_scenario(scenario)

    assert result.returncode == 0, result.stdout[-2000:]
    assert "raised: callback failed" in result.stdout


def test_reset_signal_handlers_restores_default_handling():
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)
    original = {sig: signal.getsignal(sig) for sig in signals}
    try:
        for sig in signals:
            signal.signal(sig, lambda *_: None)

        reset_signal_handlers()

        assert all(signal.getsignal(sig) == signal.SIG_DFL for sig in signals)
    finally:
        for sig, handler in original.items():
            signal.signal(sig, handler)
