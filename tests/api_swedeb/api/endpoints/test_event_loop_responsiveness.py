"""The result-page handlers must not block the event loop.

Loading and sorting a large ticket result can take tens of seconds. While a page request
does that, other requests, such as ticket status polls, must still be answered.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

from api_swedeb.api.dependencies import get_kwic_ticket_service, get_ngrams_ticket_service, get_result_store
from api_swedeb.api.services.result_store import ResultStoreNotFound
from api_swedeb.api.v1.endpoints import tool_router
from api_swedeb.schemas.kwic_schema import KWICTicketStatus

SLOW_PAGE_SECONDS = 2.0
STATUS_DEADLINE_SECONDS = 0.5


def _slow_page(**_kwargs):
    time.sleep(SLOW_PAGE_SECONDS)
    raise ResultStoreNotFound("Ticket not found or expired")


def _make_app() -> FastAPI:
    kwic_ticket_service = MagicMock()
    kwic_ticket_service.get_page_result.side_effect = _slow_page
    kwic_ticket_service.get_status.return_value = KWICTicketStatus(
        ticket_id="t-status", status="ready", expires_at=datetime.now(UTC) + timedelta(minutes=10)
    )
    ngrams_ticket_service = MagicMock()
    ngrams_ticket_service.get_page_result.side_effect = _slow_page

    app = FastAPI()
    app.include_router(tool_router.router)
    app.dependency_overrides[get_kwic_ticket_service] = lambda: kwic_ticket_service
    app.dependency_overrides[get_ngrams_ticket_service] = lambda: ngrams_ticket_service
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
    "slow_path",
    ["/v1/tools/ngrams/page/t-slow", "/v1/tools/kwic/results/t-slow"],
    ids=["ngrams-page", "kwic-results"],
)
def test_status_request_returns_while_result_page_is_loading(slow_path: str):
    elapsed, status_code, slow_status_code = asyncio.run(_status_time_during_slow_request(slow_path))

    assert status_code == 200
    assert slow_status_code == 404
    assert elapsed < STATUS_DEADLINE_SECONDS, f"status request took {elapsed:.2f} s while {slow_path} was loading"
