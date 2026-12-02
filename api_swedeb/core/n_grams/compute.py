from collections import defaultdict
from typing import Any, Iterable, Literal

import pandas as pd
from ccc import Corpus, SubCorpus

from api_swedeb.core.cwb import to_cqp_exprs
from api_swedeb.core.query_work import record_match_count

# Structural attribute that bounds the context of n-gram windows.
SPEECH_S_ATTRIBUTE = "speech"

# pylint: disable=redefined-outer-name


def to_n_grams(phrase: str, n: int) -> Iterable[str]:
    """Generate n-grams from a given phrase."""
    words: list[str] = phrase.split()
    return (' '.join(words[i : i + n]) for i in range(len(words) - n + 1))


def _aggregate_sliding_n_grams(windows: pd.DataFrame, n: int) -> pd.DataFrame:
    """Sum window counts and merge document IDs for every n-gram in the sliding windows.

    Each n-gram keeps references to the document strings of its windows; they are split,
    deduplicated and sorted once at the end. This uses less memory than one set per n-gram.
    """
    counts: defaultdict[str, int] = defaultdict(int)
    documents: defaultdict[str, list[str]] = defaultdict(list)

    for text, count, document_text in windows[['window', 'count', 'documents']].itertuples(index=False, name=None):
        for ngram in to_n_grams(text, n):
            counts[ngram] += count
            documents[ngram].append(document_text)

    # Release the aggregation dictionaries while building the columns to keep peak memory down.
    ngrams: list[str] = sorted(counts)
    window_counts: list[int] = [counts[ngram] for ngram in ngrams]
    del counts
    merged_documents: list[str] = [','.join(sorted(set(','.join(documents.pop(ngram)).split(',')))) for ngram in ngrams]
    del documents

    return pd.DataFrame(
        {'window_count': window_counts, 'documents': merged_documents}, index=pd.Index(ngrams, name='ngram')
    )


def compile_n_grams(
    windows: pd.DataFrame, *, n: int = 2, threshold: int | None = None, mode: Literal['sliding', 'locked'] = 'sliding'
) -> pd.DataFrame:
    """Compile n-grams with their summed window counts and source documents.

    Args:
        windows (pd.DataFrame): Grouped windows with `window`, `count` and comma-separated `documents` columns.
        n (int, optional): Size of n-grams. Defaults to 2. Ignored if mode is 'locked'.
        threshold (int, optional): Minimum window count to keep an n-gram. Defaults to None.
        mode (str, optional): 'sliding' splits each window into n-grams; 'locked' uses each window as one n-gram.

    Returns:
        pd.DataFrame: n-grams (index) with `window_count` and sorted, unique `documents`.
    """

    if len(windows) == 0:
        return pd.DataFrame(columns=['ngram', 'window_count', 'documents']).set_index('ngram')

    if mode == 'sliding':
        if n < 1:
            raise ValueError("n must be at least 1")
        n_grams: pd.DataFrame = _aggregate_sliding_n_grams(windows, n)
    else:
        n_grams = windows.rename(columns={'window': 'ngram', 'count': 'window_count'}).set_index('ngram', drop=True)

    if threshold:
        n_grams = n_grams[n_grams.window_count >= threshold]

    return n_grams


def query_keyword_windows(
    corpus: Corpus,
    query_or_opts: str | dict[str, Any] | list[dict[str, Any]],
    context_size: int | tuple[int, int],
    p_show: Literal['word', 'lemma'],
    full_context_only: bool = False,
) -> pd.DataFrame:
    """Get KWIC windows from a corpus with window counts and source document ids.

    The context stops at the boundary of the keyword's speech, so a window never contains words
    from another speech. Near a boundary the window is shorter than requested.

    Args:
        corpus (Corpus): a `cwb-ccc` corpus object
        query_or_opts (str|dict[str, Any]): CQO query or CQP query options (see utils/cwp.py to_cqp_exprs() for details
        n (int, optional): Size of n-grams.
        p_show (Literal['word', 'lemma'], optional): Target type to display. Defaults to "word".
        full_context_only (bool, optional): Drop windows that a speech boundary cut short. Defaults to False.

    Returns:
        pd.DataFrame: windows matching the query with number of window and document ids

    Examples:
        >>> corpus = Corpora(registry_dir=CWB_TEST_REGISTRY).corpus(corpus_name=CWB_TEST_CORPUS_NAME)
        >>> query_or_opts = {
        ...     "prefix": "a",
        ...     "target": "lemma",
        ...     "value": "information",
        ...     "criterias": [
        ...         {"key": "a.speech_party_id", "values": "7"},
        ...     ],
        ... }
        >>> data = query_keyword_windows(corpus, opts, context_size=2, p_show="word")
            window                                count document
            alltför högljudda propagandan mot England 1 ['i-19bbfe5b4652a214-2']
            att denna propaganda skulle få            2 ['i-d9090ad17b861735-10']
            för en propaganda och som                 3 ['i-8f7d43d10fec79c5-5', 'i-20935836147b9bcb-0', 'i-93cd7ea6d9946b3f-64']
            gjorde god propaganda samt hade           1 ['i-41e168abca4a1b3e-0']
    """
    query: str

    if query_or_opts is None:
        raise ValueError("query_or_opts cannot be None")

    if not isinstance(query_or_opts, (str, dict, list)):
        raise TypeError("query_or_opts must be a string, a dictionary or a list of dictionaries")

    if not isinstance(context_size, (int, tuple)):
        raise TypeError("context_size must be an integer or a tuple of two integers")

    if isinstance(context_size, tuple):
        if len(context_size) != 2 or not all(isinstance(x, int) for x in context_size):
            raise ValueError("context_size tuple must have exactly two integer elements")

    n_words_in_query: int = 1 if not isinstance(query_or_opts, list) else len(query_or_opts)

    if isinstance(query_or_opts, str):
        query = query_or_opts
    else:
        query = to_cqp_exprs(query_or_opts, within="speech")

    # Example where w_k is the keyword
    # context_size = 2
    #   w_1 w_k w_2 => n-grams [(w_1, w_k), (w_k, w_2)]
    # context_size = 3
    # w_1 w_2 w_k w_3 w_4 => n-grams [(w_1, w_2, w_k), (w_2, w_k, w_3), (w_k, w_3, w_4)]

    context_left, context_right = (
        (context_size - n_words_in_query, context_size - n_words_in_query)
        if isinstance(context_size, int)
        else context_size
    )
    subcorpus: SubCorpus | str = (
        corpus.query(cqp_query=query, context=context_left, context_break=SPEECH_S_ATTRIBUTE)
        if isinstance(context_size, int)
        else corpus.query(
            cqp_query=query, context_left=context_left, context_right=context_right, context_break=SPEECH_S_ATTRIBUTE
        )
    )

    assert isinstance(subcorpus, SubCorpus)
    record_match_count(len(subcorpus.df))

    windows: pd.DataFrame = subcorpus.concordance(
        form="simple",
        p_show=[p_show],
        s_show=['speech_id'],
        order="first",
        cut_off=None,  # type: ignore
    )

    if full_context_only and len(windows) > 0:
        # The dump holds each match's token range (match, matchend) and its context range
        # (context, contextend); a window is complete when the context reaches the requested width.
        bounds: pd.DataFrame = subcorpus.df[['context', 'contextend']].reindex(windows.index)
        match: pd.Index = windows.index.get_level_values('match')
        matchend: pd.Index = windows.index.get_level_values('matchend')
        complete = (match - bounds['context'] == context_left) & (bounds['contextend'] - matchend == context_right)
        windows = windows[complete.to_numpy()]

    windows = windows.reset_index(drop=True)

    if len(windows) == 0:
        return pd.DataFrame(columns=['window', 'count', 'documents'])

    grouped_windows: pd.DataFrame = (
        windows.groupby(p_show)
        .agg(count=('speech_id', 'size'), speech_ids=('speech_id', lambda x: ','.join(sorted(set(x)))))
        .reset_index()
    )
    grouped_windows.columns = ['window', 'count', 'documents']
    return grouped_windows


def n_grams(
    corpus: Corpus,
    query_or_opts: str | dict[str, Any] | list[dict[str, Any]],
    *,
    n: int = 2,
    p_show: Literal["word", "lemma"] = "word",
    threshold: int | None = None,
    mode: Literal['sliding', 'left-aligned', 'right-aligned'] = 'sliding',
) -> pd.DataFrame:
    """Computes n-grams from a corpus segments that contains a keyword specified in opts.

    Args:
        corpus (Corpus): a `cwb-ccc` corpus object
        opts (dict[str, Any]): CQO query or query options (see utils/cwp.py to_cqp_exprs() for details
        n (int, optional): Size of n-grams. Defaults to 2.
        p_show (Literal['word', 'lemma'], optional): Target type to display. Defaults to "word".
        threshold (int, optional): Threshold of number of occurences. Defaults to None.

    Returns:
        pd.DataFrame: n-grams with number of occurences and speech_ids
    """

    if not isinstance(query_or_opts, (str, dict, list)):
        raise TypeError("query_or_opts must be a string, a dictionary or a list of dictionaries")

    n_words_in_query: int = 1 if not isinstance(query_or_opts, list) else len(query_or_opts)
    n_gram_mode: str = 'locked' if mode.endswith('aligned') else 'sliding'

    n_left_right: tuple[int, int] | int = (
        (0, n - n_words_in_query)
        if mode.startswith('left')
        else (n - n_words_in_query, 0) if mode.startswith('right') else n
    )

    # Aligned modes use the whole window as one n-gram, so a window cut short at a speech boundary
    # would give a shorter n-gram; sliding mode takes the n-grams that fit.
    windows: pd.DataFrame = query_keyword_windows(
        corpus,
        query_or_opts,
        context_size=n_left_right,
        p_show=p_show,
        full_context_only=n_gram_mode == 'locked',
    )
    n_grams: pd.DataFrame = compile_n_grams(windows, n=n, threshold=threshold, mode=n_gram_mode)

    return n_grams
