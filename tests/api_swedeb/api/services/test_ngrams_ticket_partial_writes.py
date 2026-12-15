"""Tests for throttled partial-aggregate writes in NGramsTicketService (issue #416)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from api_swedeb.api.services.ngrams_ticket_service import NGramsTicketService
from api_swedeb.core.configuration import ConfigValue
from api_swedeb.schemas.ngrams_schema import NGramsQueryRequest

_SHARD_FRAME = pd.DataFrame({"ngram": ["a b"], "window_count": [1], "documents": ["i-1"]})
_FINAL_FRAME = pd.DataFrame({"ngram": ["a b"], "window_count": [4], "documents": ["i-1"]})


def _run_ticket(
    *,
    interval: float,
    shard_times: list[float],
    execute_kwargs: dict[str, Any] | None = None,
    get_aggregate: MagicMock | None = None,
) -> MagicMock:
    """Run execute_ticket with one fake shard callback per entry in *shard_times*.

    Each entry is the clock value when that shard completes. Returns the mocked result store.
    When *execute_kwargs* is given, it receives the keyword arguments passed to
    ``execute_ngrams_multiprocess``. *get_aggregate* is the function passed to the callback;
    by default it returns ``_SHARD_FRAME``.
    """
    read_aggregate = get_aggregate if get_aggregate is not None else MagicMock(return_value=_SHARD_FRAME)
    clock: list[float] = [0.0]

    def fake_execute(*_args: Any, on_shards_total, on_shard_complete, **kwargs: Any) -> pd.DataFrame:
        if execute_kwargs is not None:
            execute_kwargs.update(kwargs)
        on_shards_total(len(shard_times))
        for shard_index, now in enumerate(shard_times):
            clock[0] = now
            on_shard_complete(shard_index, read_aggregate)
        return _FINAL_FRAME.copy()

    overrides = {"development.celery_enabled": True, "ngrams.partial_write_interval_seconds": interval}

    def config_value(key: str, default: Any = None) -> MagicMock:
        if key in overrides:
            return MagicMock(resolve=MagicMock(return_value=overrides[key]))
        return ConfigValue(key, default=default)

    result_store = MagicMock(ticket_state_store=None)
    fake_time = MagicMock(monotonic=MagicMock(side_effect=lambda: clock[0]))

    with (
        patch("api_swedeb.api.services.ngrams_ticket_service.ConfigValue", side_effect=config_value),
        patch("api_swedeb.api.services.ngrams_ticket_service.time", fake_time),
        patch.object(NGramsTicketService, "_create_corpus", return_value=MagicMock()),
        patch("api_swedeb.core.n_grams.multiprocess.execute_ngrams_multiprocess", side_effect=fake_execute),
    ):
        NGramsTicketService().execute_ticket(
            ticket_id="t-1",
            request=NGramsQueryRequest(search="och"),
            cwb_opts={},
            ngrams_service=MagicMock(),
            result_store=result_store,
        )

    result_store.store_error.assert_not_called()
    return result_store


def _written_shard_counts(result_store: MagicMock) -> list[int]:
    return [c.kwargs["shards_complete"] for c in result_store.store_ngrams_aggregate.call_args_list]


def test_partial_aggregate_is_written_for_every_shard_when_interval_is_zero():
    result_store = _run_ticket(interval=0, shard_times=[0.0, 0.0, 0.0, 0.0])

    assert _written_shard_counts(result_store) == [1, 2, 3, 4]


def test_partial_writes_within_the_interval_are_skipped():
    result_store = _run_ticket(interval=5, shard_times=[0.0, 1.0, 2.0, 6.0, 7.0, 12.0])

    assert _written_shard_counts(result_store) == [1, 4, 6]


def test_aggregate_is_read_only_for_partial_writes():
    get_aggregate = MagicMock(return_value=_SHARD_FRAME)

    result_store = _run_ticket(interval=5, shard_times=[0.0, 1.0, 2.0, 6.0, 7.0, 12.0], get_aggregate=get_aggregate)

    assert _written_shard_counts(result_store) == [1, 4, 6]
    assert get_aggregate.call_count == 3
    assert all(c.kwargs["df"] is _SHARD_FRAME for c in result_store.store_ngrams_aggregate.call_args_list)


@pytest.mark.parametrize("interval", [0, 5, 3600])
def test_final_result_is_always_stored(interval: float):
    result_store = _run_ticket(interval=interval, shard_times=[0.0, 1.0, 2.0])

    result_store.store_ready.assert_called_once()
    stored = result_store.store_ready.call_args.kwargs["df"]
    assert stored["window_count"].tolist() == [4]
    assert _written_shard_counts(result_store)[0] == 1


def test_execute_ticket_passes_configured_process_and_shard_counts():
    execute_kwargs: dict[str, Any] = {}

    _run_ticket(interval=0, shard_times=[0.0], execute_kwargs=execute_kwargs)

    assert execute_kwargs["num_processes"] == 8
    assert execute_kwargs["num_shards"] == 32
