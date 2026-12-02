"""Structured operational records for KWIC and N-gram queries."""

import hmac
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from loguru import logger
from redis.exceptions import RedisError

from api_swedeb.api.params import build_filter_opts
from api_swedeb.api.services.result_store import ResultStore, ResultStoreError, TicketMeta
from api_swedeb.api.services.word_trends_service import WordTrendsService
from api_swedeb.core.configuration import ConfigValue
from api_swedeb.core.query_work import QueryWork
from api_swedeb.schemas.kwic_schema import KWICQueryRequest
from api_swedeb.schemas.ngrams_schema import NGramsQueryRequest

QueryRequest = KWICQueryRequest | NGramsQueryRequest
Outcome = Literal["ready", "error", "time limit", "rejected"]
ESTIMATE_KEY = "_query_cost_dtm_estimate"


def estimate_query_hits(request: QueryRequest, estimator: WordTrendsService | None) -> int | None:
    word = request.search.strip()
    if estimator is None or not word.isalpha():
        return None
    try:
        return estimator.estimate_hits(word, build_filter_opts(**request.filters.model_dump()))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        logger.warning("Query cost DTM estimate unavailable ({})", type(exc).__name__)
        return None


@dataclass
class QueryCost:
    tool: Literal["kwic", "ngrams"]
    request: QueryRequest
    ticket_id: str | None = None
    dtm_estimated_hits: int | None = None
    work: QueryWork = field(default_factory=QueryWork)
    _started: float = field(default_factory=time.monotonic)
    _queue_wait: float | None = None

    def read_submission(self, result_store: ResultStore) -> None:
        started = datetime.now(UTC)
        try:
            ticket = result_store.get_ticket(self.ticket_id) if self.ticket_id is not None else None
        except (ResultStoreError, RedisError) as exc:
            logger.warning("Query cost submission metadata unavailable ({})", type(exc).__name__)
            return
        if isinstance(ticket, TicketMeta) and ticket.query_meta:
            self._queue_wait = max(0.0, (started - ticket.created_at).total_seconds())
            self.dtm_estimated_hits = ticket.query_meta.get(ESTIMATE_KEY)

    def emit(self, outcome: Outcome, *, executed: bool = False, result: TicketMeta | None = None) -> None:
        execution_seconds = time.monotonic() - self._started if executed else None
        corpus_version = ConfigValue("provenance.corpus_version", default=None).resolve()
        metadata_version = ConfigValue("metadata.version", default=None).resolve()
        key = ConfigValue("observability.query_cost_fingerprint_key", default=None).resolve()
        fingerprint = None
        if isinstance(key, str) and key:
            params = self.request.model_dump(mode="json")
            tokens = self.request.search.split()
            if self.tool == "ngrams" or len(tokens) > 1:
                params["search"] = " ".join(tokens)
            for name, value in params["filters"].items():
                if isinstance(value, list):
                    params["filters"][name] = sorted(value)
            identity = json.dumps([self.tool, corpus_version, metadata_version, params], sort_keys=True)
            fingerprint = hmac.new(key.encode(), identity.encode(), "sha256").hexdigest()

        artifact = result if isinstance(result, TicketMeta) else None
        logger.info(
            "{}",
            json.dumps(
                {
                    "event": "query_cost",
                    "tool": self.tool,
                    "ticket_id": self.ticket_id,
                    "query_fingerprint": fingerprint,
                    "corpus_version": corpus_version,
                    "metadata_version": metadata_version,
                    "dtm_estimated_hits": self.dtm_estimated_hits,
                    "actual_hits": self.work.actual_hits,
                    "shard_count": self.work.shard_count,
                    "process_count": self.work.process_count,
                    "queue_wait_seconds": self._queue_wait if executed else None,
                    "execution_seconds": execution_seconds,
                    "slowest_shard_seconds": self.work.slowest_shard_seconds,
                    "result_row_count": artifact.total_hits if artifact is not None else None,
                    "artifact_bytes": artifact.artifact_bytes if artifact is not None else None,
                    "outcome": outcome,
                }
            ),
        )
