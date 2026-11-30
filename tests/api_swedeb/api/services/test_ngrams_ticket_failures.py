"""Tests that a failed shard run puts an N-gram ticket in error status."""

from __future__ import annotations

from concurrent.futures.process import BrokenProcessPool
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from api_swedeb.api.services.ngrams_ticket_service import NGramsTicketService
from api_swedeb.core.configuration import ConfigValue
from api_swedeb.core.process_pool import ShardTimeoutError
from api_swedeb.schemas.ngrams_schema import NGramsQueryRequest


def _config_value(key: str, default: Any = None) -> Any:
    if key == "development.celery_enabled":
        return MagicMock(resolve=MagicMock(return_value=True))
    return ConfigValue(key, default=default)


@pytest.mark.parametrize(
    "error",
    [
        ShardTimeoutError("no shard finished within the 600 s stall timeout"),
        ShardTimeoutError("shards ran past the 7200 s ceiling"),
        BrokenProcessPool("A process in the process pool was terminated abruptly"),
    ],
    ids=["stall", "ceiling", "dead-child"],
)
def test_execute_ticket_stores_error_when_shard_run_fails(error: Exception):
    result_store = MagicMock(ticket_state_store=None)

    with (
        patch("api_swedeb.api.services.ngrams_ticket_service.ConfigValue", side_effect=_config_value),
        patch.object(NGramsTicketService, "_create_corpus", return_value=MagicMock()),
        patch("api_swedeb.core.n_grams.multiprocess.execute_ngrams_multiprocess", side_effect=error),
    ):
        NGramsTicketService().execute_ticket(
            ticket_id="t-1",
            request=NGramsQueryRequest(search="och"),
            cwb_opts={},
            ngrams_service=MagicMock(),
            result_store=result_store,
        )

    result_store.store_error.assert_called_once_with("t-1", message="Failed to generate n-gram results")
    result_store.store_ready.assert_not_called()
