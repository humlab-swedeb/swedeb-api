"""The KWIC, N-gram and word-trends handlers must not block the event loop.

Loading and sorting a large ticket result can take tens of seconds, and estimates and word
trends query the corpus. While such a request runs, other requests, such as ticket status
polls, must still be answered.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest
from fastapi import FastAPI

from api_swedeb.api.dependencies import (
    get_kwic_ticket_service,
    get_ngrams_ticket_service,
    get_result_store,
    get_word_trends_service,
)
from api_swedeb.api.services.result_store import ResultStoreNotFound
from api_swedeb.api.v1.endpoints import tool_router
from api_swedeb.schemas.kwic_schema import KWICTicketStatus

SLOW_PAGE_SECONDS = 2.0
STATUS_DEADLINE_SECONDS = 0.5


def _slow_page(**_kwargs):
    time.sleep(SLOW_PAGE_SECONDS)
    raise ResultStoreNotFound("Ticket not found or expired")


def _slow_estimate(*_args, **_kwargs):
    time.sleep(SLOW_PAGE_SECONDS)
    return 42


def _slow_word_trends(**_kwargs):
    time.sleep(SLOW_PAGE_SECONDS)
    return pd.DataFrame({"jobb": [5]}, index=pd.Index([1970], name="year"))


def _make_app() -> FastAPI:
    kwic_ticket_service = MagicMock()
    kwic_ticket_service.get_page_result.side_effect = _slow_page
    kwic_ticket_service.get_status.return_value = KWICTicketStatus(
        ticket_id="t-status", status="ready", expires_at=datetime.now(UTC) + timedelta(minutes=10)
    )
    ngrams_ticket_service = MagicMock()
    ngrams_ticket_service.get_page_result.side_effect = _slow_page
    word_trends_service = MagicMock()
    word_trends_service.estimate_hits.side_effect = _slow_estimate
    word_trends_service.get_word_trend_results.side_effect = _slow_word_trends

    app = FastAPI()
    app.include_router(tool_router.router)
    app.dependency_overrides[get_kwic_ticket_service] = lambda: kwic_ticket_service
    app.dependency_overrides[get_ngrams_ticket_service] = lambda: ngrams_ticket_service
    app.dependency_overrides[get_word_trends_service] = lambda: word_trends_service
    app.dependency_overrides[get_result_store] = lambda: MagicMock()  # pylint: disable=unnecessary-lambda
    return app


async def _status_time_during_slow_request(slow_path: str) -> tuple[float, int, int]:
    transport = httpx.ASGITransport(app=_make_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        slow = asyncio.create_task(client.get(slow_path))
        await asyncio.sleep(0.2)  # let the slow request reach its handler

        start = time.perf_counter()
        status = await client.get("/v1/tools/kwic/status/t-status")
        elapsed = time.perf_counter() - start

        assert not slow.done(), "the status request was only answered after the slow page request finished"
        slow_response = await slow
    return elapsed, status.status_code, slow_response.status_code


@pytest.mark.parametrize(
    "slow_path, slow_expected_status",
    [
        ("/v1/tools/ngrams/page/t-slow", 404),
        ("/v1/tools/kwic/results/t-slow", 404),
        ("/v1/tools/ngrams/estimate?word=klimat", 200),
        ("/v1/tools/kwic/estimate?word=klimat", 200),
        ("/v1/tools/word_trends/jobb", 200),
    ],
    ids=["ngrams-page", "kwic-results", "ngrams-estimate", "kwic-estimate", "word-trends"],
)
def test_status_request_returns_while_slow_request_runs(slow_path: str, slow_expected_status: int):
    elapsed, status_code, slow_status_code = asyncio.run(_status_time_during_slow_request(slow_path))

    assert status_code == 200
    assert slow_status_code == slow_expected_status
    assert elapsed < STATUS_DEADLINE_SECONDS, f"status request took {elapsed:.2f} s while {slow_path} was loading"
