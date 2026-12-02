import json
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from loguru import logger

from api_swedeb.api.services.kwic_ticket_service import KWICTicketService
from api_swedeb.api.services.ngrams_ticket_service import NGramsTicketService
from api_swedeb.api.services.query_cost import ESTIMATE_KEY, QueryCost
from api_swedeb.api.services.result_store import ResultStore, ResultStorePendingLimitError, TicketMeta, TicketStatus
from api_swedeb.core.configuration.inject import ConfigStore
from api_swedeb.core.process_pool import ShardTimeoutError
from api_swedeb.core.query_work import record_match_count
from api_swedeb.schemas.kwic_schema import KWICQueryRequest
from api_swedeb.schemas.ngrams_schema import NGramResult, NGramResultItem, NGramsQueryRequest


@pytest.fixture(name="cost_records")
def _cost_records():
    records: list[dict] = []

    def collect(message):
        body = message.record["message"]
        if body.startswith('{"event": "query_cost"'):
            records.append(json.loads(body))

    handler = logger.add(collect)
    try:
        yield records
    finally:
        logger.remove(handler)


@pytest.mark.parametrize(
    "service_class,request_class,tool",
    [(KWICTicketService, KWICQueryRequest, "kwic"), (NGramsTicketService, NGramsQueryRequest, "ngrams")],
)
def test_pending_limit_records_rejection_without_creating_a_ticket(cost_records, service_class, request_class, tool):
    estimate = Mock()
    estimate.estimate_hits.return_value = 40
    store = Mock(spec=ResultStore)
    store.create_ticket.side_effect = ResultStorePendingLimitError
    query = request_class(search="riksdagen", filters={"from_year": 1970})

    with pytest.raises(ResultStorePendingLimitError):
        service_class(estimate).submit_query(query, store)

    estimate.estimate_hits.assert_called_once_with("riksdagen", {"year": {"low": 1970, "high": 3000}})
    (record,) = cost_records
    assert (record["tool"], record["outcome"], record["dtm_estimated_hits"]) == (tool, "rejected", 40)
    assert record["ticket_id"] is None
    assert record["actual_hits"] is None
    assert record["execution_seconds"] is None


def test_ready_ngram_cost_distinguishes_matches_from_artifact_rows(cost_records):
    service = NGramsTicketService()
    request = NGramsQueryRequest(search="riksdagen")
    now = datetime.now(UTC)
    queued = TicketMeta("ticket", TicketStatus.PENDING, now - timedelta(seconds=2), now, query_meta={ESTIMATE_KEY: 25})
    store = Mock(spec=ResultStore)
    store.get_ticket.return_value = queued
    store.store_ready.return_value = TicketMeta(
        "ticket", TicketStatus.READY, now, now, total_hits=1, artifact_bytes=512
    )

    def compute(**_kwargs):
        record_match_count(30)
        return NGramResult(ngram_list=[NGramResultItem(ngram="a b", count=30, documents=["doc"])])

    with patch.object(service, "_create_corpus"):
        service.execute_ticket(
            ticket_id="ticket",
            request=request,
            cwb_opts={},
            ngrams_service=Mock(get_ngrams=compute),
            result_store=store,
        )

    (record,) = cost_records
    assert record["outcome"] == "ready"
    assert record["dtm_estimated_hits"] == 25
    assert record["actual_hits"] == 30
    assert record["result_row_count"] == 1
    assert record["artifact_bytes"] == 512
    assert record["queue_wait_seconds"] >= 2
    assert record["execution_seconds"] > 0


@pytest.mark.parametrize(
    "error,outcome",
    [(ShardTimeoutError("timeout"), "time limit"), (BrokenProcessPool("dead child"), "error")],
)
def test_kwic_records_failed_execution(cost_records, error, outcome):
    service = KWICTicketService()
    store = Mock(spec=ResultStore)
    store.work_seconds_left.return_value = 30

    with patch.object(service, "_create_corpus"):
        service.execute_ticket(
            ticket_id="ticket",
            request=KWICQueryRequest(search="riksdagen"),
            cwb_opts={},
            kwic_service=Mock(get_kwic=Mock(side_effect=error)),
            result_store=store,
        )

    (record,) = cost_records
    assert record["outcome"] == outcome
    assert record["execution_seconds"] > 0
    assert record["actual_hits"] is None
    assert record["result_row_count"] is None
    store.store_error.assert_called_once()


def test_fingerprint_groups_equivalent_requests_without_recording_the_terms(cost_records):
    config = ConfigStore()
    config.configure_context(
        source={"observability": {"query_cost_fingerprint_key": "test-key"}, "provenance": {"corpus_version": "v1"}},
        env_prefix=None,
    )
    with patch("api_swedeb.core.configuration.inject.get_config_store", return_value=config):
        for search, people in [
            ("private terms", ["speaker-a", "speaker-b"]),
            (" private  terms ", ["speaker-b", "speaker-a"]),
            ("private terms", ["speaker-a"]),
        ]:
            query = NGramsQueryRequest(search=search, filters={"who": people})
            QueryCost("ngrams", query).emit("rejected")

    first, second, third = cost_records
    assert first["query_fingerprint"] == second["query_fingerprint"] != third["query_fingerprint"]
    assert first["corpus_version"] == "v1"
    assert "private" not in json.dumps(cost_records)
    assert "speaker-a" not in json.dumps(cost_records)
