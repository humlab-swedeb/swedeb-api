"""Integration tests for api_swedeb.core.n_grams with real CWB corpus."""

from collections import Counter, defaultdict
from typing import Iterable

import pandas as pd
from ccc import Corpus

from api_swedeb.core import n_grams as ng


def test_compute_n_grams2(corpus: Corpus):
    """Test compute_n_grams with real corpus data."""
    n: int = 2
    keyword: str = "'sverige'%c"

    windows: pd.DataFrame = ng.query_keyword_windows(corpus, query_or_opts=keyword, context_size=n, p_show="word")

    ngram_counter: Counter | defaultdict[str, int] = defaultdict(int)
    ngram_documents: Counter | defaultdict[str, set[str]] = defaultdict(set)

    windows_count: dict[int, int] = windows['count'].to_dict()  # type: ignore

    n_grams: Iterable[tuple[int, str, str]] = (
        (int(index), ngram, row['documents'])  # type: ignore
        for index, row in windows.iterrows()
        for ngram in ng.to_n_grams(row['window'], n)
    )

    for index, ngram, documents in n_grams:
        ngram_counter[ngram] += windows_count.get(int(index), 0)
        ngram_documents['documents'] |= set(documents.split(','))

    assert ngram_counter is not None


def test_n_grams(corpus: Corpus):
    """Test n_grams function with real corpus in different modes."""
    query_or_opts = {
        "target": "information",
    }
    n: int = 2

    # Test sliding window mode
    data: pd.DataFrame = ng.n_grams(corpus, query_or_opts, n=n, threshold=2, mode="sliding")
    assert data is not None
    assert len(data) > 0
    assert data.columns.tolist() == ['window_count', 'documents']
    assert data.index.name == 'ngram'
    assert data.index.str.lower().str.contains('information').all()
    assert (data.index.str.split().str.len() == 2).all()

    # Test left-aligned mode
    data_left_aligned: pd.DataFrame = ng.n_grams(corpus, query_or_opts, n=n, threshold=1, mode="left-aligned")
    assert data_left_aligned is not None
    assert len(data_left_aligned) > 0
    assert data_left_aligned.index.str.lower().str.startswith('information').all()
    assert (data_left_aligned.index.str.split().str.len() == 2).all()

    # Test right-aligned mode
    data_right_aligned: pd.DataFrame = ng.n_grams(corpus, query_or_opts, n=n, threshold=1, mode="right-aligned")
    assert data_right_aligned is not None
    assert len(data_right_aligned) > 0
    assert data_right_aligned.index.str.lower().str.endswith('information').all()
    assert (data_right_aligned.index.str.split().str.len() == 2).all()


TALMAN_QUERY = '[word="talman"%c] within speech'


def _windows_without_speech_boundary(corpus: Corpus, left: int) -> dict[str, int]:
    """Window counts as CQP gives them when the context is not stopped at speech boundaries."""
    subcorpus = corpus.query(cqp_query=TALMAN_QUERY, context_left=left, context_right=0, context_break=None)
    lines = subcorpus.concordance(form="simple", p_show=["word"], s_show=["speech_id"], order="first", cut_off=None)
    return lines["word"].value_counts().to_dict()


def test_keyword_windows_stop_at_the_speech_boundary(corpus: Corpus):
    """Speeches open with "Herr talman"; the previous speech's last token must not be prepended."""
    windows = ng.query_keyword_windows(corpus, TALMAN_QUERY, context_size=(2, 0), p_show="word")
    counts = dict(zip(windows["window"], windows["count"]))
    crossing = _windows_without_speech_boundary(corpus, left=2)

    assert sum(counts.values()) == sum(crossing.values())
    assert counts["Herr talman"] > 0
    assert counts[". Herr talman"] < crossing[". Herr talman"]


def test_keyword_windows_full_context_only_drops_windows_cut_at_a_speech_boundary(corpus: Corpus):
    windows = ng.query_keyword_windows(corpus, TALMAN_QUERY, context_size=(2, 0), p_show="word", full_context_only=True)
    all_windows = ng.query_keyword_windows(corpus, TALMAN_QUERY, context_size=(2, 0), p_show="word")

    assert len(windows) > 0
    assert "Herr talman" not in set(windows["window"])
    assert windows["count"].sum() < all_windows["count"].sum()


def test_aligned_n_grams_never_shorter_than_the_width(corpus: Corpus):
    result = ng.n_grams(corpus, TALMAN_QUERY, n=3, mode="right-aligned")

    assert len(result) > 0
    assert all(len(ngram.split()) >= 3 for ngram in result.index)
    assert "Herr talman" not in result.index


def test_sliding_n_grams_do_not_cross_speech_boundaries(corpus: Corpus):
    result = ng.n_grams(corpus, TALMAN_QUERY, n=3, mode="sliding")
    crossing = _windows_without_speech_boundary(corpus, left=2)

    assert result.loc["Herr talman !", "window_count"] > 0
    assert result.loc[". Herr talman", "window_count"] < crossing[". Herr talman"]
