"""Tests that slow n-gram status and page requests are logged with a timing breakdown."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import patch

import pandas as pd
import pytest
from loguru import logger

from api_swedeb.api.services import ngrams_ticket_service
from api_swedeb.api.services.ngrams_ticket_service import NGramsTicketService
from api_swedeb.api.services.result_store import TICKET_ROW_ID, ResultStore
from api_swedeb.schemas.sort_order import SortOrder


@pytest.fixture()
def warnings() -> Iterator[list[str]]:
    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING", format="{message}")
    yield messages
    logger.remove(sink_id)


@pytest.fixture()
def store(tmp_path) -> Iterator[ResultStore]:
    result_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
    )
    asyncio.run(result_store.startup())
    yield result_store
    asyncio.run(result_store.shutdown())


def _ready_ticket(store: ResultStore) -> str:
    ticket = store.create_ticket(query_meta={"search": "och"})
    store.store_ready(
        ticket.ticket_id,
        df=pd.DataFrame(
            {"ngram": ["a b", "b c"], "window_count": [1, 2], "documents": ["i-1", "i-2,i-3"], TICKET_ROW_ID: [0, 1]}
        ),
    )
    return ticket.ticket_id


def test_slow_page_request_is_logged_with_breakdown(store: ResultStore, warnings: list[str]) -> None:
    ticket_id = _ready_ticket(store)

    with patch.object(ngrams_ticket_service, "SLOW_REQUEST_SECONDS", 0.0):
        page = NGramsTicketService().get_page_result(
            ticket_id=ticket_id, result_store=store, page=1, page_size=10, sort_by=None, sort_order=SortOrder.desc
        )

    assert [item.documents for item in page.items] == [["i-1"], ["i-2", "i-3"]]
    assert len(warnings) == 1
    assert f"slow n-gram page request for ticket {ticket_id}" in warnings[0]
    for part in ("lock_wait", "read", "sort"):
        assert part in warnings[0]


def test_slow_status_request_is_logged(store: ResultStore, warnings: list[str]) -> None:
    ticket_id = _ready_ticket(store)

    with patch.object(ngrams_ticket_service, "SLOW_REQUEST_SECONDS", 0.0):
        NGramsTicketService().get_status(ticket_id, store)

    assert len(warnings) == 1
    assert f"slow n-gram status request for ticket {ticket_id}" in warnings[0]


def test_fast_requests_are_not_logged(store: ResultStore, warnings: list[str]) -> None:
    ticket_id = _ready_ticket(store)

    NGramsTicketService().get_status(ticket_id, store)
    NGramsTicketService().get_page_result(
        ticket_id=ticket_id, result_store=store, page=1, page_size=10, sort_by=None, sort_order=SortOrder.desc
    )

    assert not warnings
