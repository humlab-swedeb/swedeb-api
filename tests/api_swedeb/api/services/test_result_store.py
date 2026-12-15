import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, patch

import fakeredis
import pandas as pd
import pytest
from redis.exceptions import ResponseError

from api_swedeb.api.services.result_store import (
    TICKET_ROW_ID,
    WORK_FINISH_MARGIN_SECONDS,
    ResultStore,
    ResultStoreCapacityError,
    ResultStoreNotFound,
    ResultStorePendingLimitError,
    TicketStatus,
    record_timings,
)
from api_swedeb.api.services.ticket_state_store import TicketStateStore, serialize_ticket_meta


def test_ticket_state_store_lock_raises_if_redis_lock_fails() -> None:
    client = MagicMock()
    failing_lock = MagicMock()
    failing_lock.__enter__.side_effect = ResponseError("lock failure")
    client.lock.return_value = failing_lock
    ticket_state_store = TicketStateStore(client=client, key_prefix="test:ticket-state")

    with patch("api_swedeb.api.services.ticket_state_store.logger.exception") as log_exception:
        with pytest.raises(ResponseError, match="lock failure"):
            with ticket_state_store.lock():
                pass

    client.lock.assert_called_once_with(
        "test:ticket-state:lock",
        timeout=30,
        blocking_timeout=30,
        thread_local=False,
    )
    log_exception.assert_called_once()


def test_result_store_enforces_pending_job_limit(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=10_000,
        max_pending_jobs=1,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        assert ticket.status == TicketStatus.PENDING

        with pytest.raises(ResultStorePendingLimitError):
            store.create_ticket(query_meta={"search": "skatt"})
    finally:
        asyncio.run(store.shutdown())


def test_result_store_delete_ticket_updates_shared_pending_counter(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=10_000,
        max_pending_jobs=2,
        max_page_size=200,
        ticket_state_store=TicketStateStore(client=fake_redis, key_prefix="test:result-store:delete"),
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})

        assert store.pending_jobs == 1

        store.delete_ticket(ticket.ticket_id)

        assert store.pending_jobs == 0
        assert store.get_ticket(ticket.ticket_id) is None
    finally:
        asyncio.run(store.shutdown())


def test_result_store_persists_and_loads_ready_artifact(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        frame = pd.DataFrame([{"node_word": "demokrati", "speech_id": "s1", "year": 1970}])

        ready = store.store_ready(
            ticket.ticket_id,
            df=frame,
            speech_ids=["s1"],
            manifest_meta={"search": "demokrati"},
        )

        loaded = store.load_artifact(ticket.ticket_id)

        assert ready.status == TicketStatus.READY
        assert ready.total_hits == 1
        assert ready.speech_ids == ["s1"]
        assert ready.manifest_meta == {"search": "demokrati"}
        assert loaded.to_dict(orient="records") == frame.to_dict(orient="records")
    finally:
        asyncio.run(store.shutdown())


def test_result_store_cleans_up_expired_ticket_and_artifact(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))

        expired = replace(
            store.require_ticket(ticket.ticket_id), expires_at=store.require_ticket(ticket.ticket_id).created_at
        )
        store._tickets[ticket.ticket_id] = expired

        store.cleanup_expired()

        assert store.get_ticket(ticket.ticket_id) is None
        with pytest.raises(ResultStoreNotFound):
            store.load_artifact(ticket.ticket_id)
    finally:
        asyncio.run(store.shutdown())


def test_result_store_evicts_oldest_ready_ticket_when_budget_is_exceeded(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=10_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        first = store.create_ticket(query_meta={"search": "first"})
        first_ready = store.store_ready(first.ticket_id, df=pd.DataFrame([{"node_word": "a" * 5000}]))

        store.max_artifact_bytes = (first_ready.artifact_bytes or 0) + 1

        second = store.create_ticket(query_meta={"search": "second"})
        store.store_ready(second.ticket_id, df=pd.DataFrame([{"node_word": "b" * 5000}]))

        assert store.get_ticket(first.ticket_id) is None
        assert store.require_ticket(second.ticket_id).status == TicketStatus.READY
    finally:
        asyncio.run(store.shutdown())


def test_result_store_does_not_evict_retained_ready_ticket(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=10_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        first = store.create_ticket(query_meta={"search": "first"})
        first_ready = store.store_ready(first.ticket_id, df=pd.DataFrame([{"node_word": "a" * 5000}]))
        store.retain_ticket(first.ticket_id, ttl_seconds=24 * 60 * 60)

        store.max_artifact_bytes = (first_ready.artifact_bytes or 0) + 1

        second = store.create_ticket(query_meta={"search": "second"})
        with pytest.raises(ResultStoreCapacityError):
            store.store_ready(second.ticket_id, df=pd.DataFrame([{"node_word": "b" * 5000}]))

        assert store.require_ticket(first.ticket_id).status == TicketStatus.READY
        assert store.require_ticket(second.ticket_id).status == TicketStatus.ERROR
    finally:
        asyncio.run(store.shutdown())


def test_result_store_startup_keeps_artifacts_and_removes_only_stale_partial_files(tmp_path) -> None:
    stale_artifact = Path(tmp_path) / "stale.feather"
    stale_partial = Path(tmp_path) / "stale.feather.partial"
    stale_tmp = Path(tmp_path) / "stale.tmp"
    stale_artifact.write_bytes(b"artifact")
    stale_partial.write_bytes(b"partial")
    stale_tmp.write_bytes(b"tmp")
    stale_timestamp = datetime.now(UTC).timestamp() - ResultStore.STALE_PARTIAL_FILE_SECONDS - 1
    os.utime(stale_partial, (stale_timestamp, stale_timestamp))
    os.utime(stale_tmp, (stale_timestamp, stale_timestamp))

    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )

    asyncio.run(store.startup())
    try:
        assert stale_artifact.exists() is True
        assert stale_partial.exists() is False
        assert stale_tmp.exists() is False
    finally:
        asyncio.run(store.shutdown())


def test_result_store_startup_preserves_recent_partial_files(tmp_path) -> None:
    recent_partial = Path(tmp_path) / "recent.feather.partial"
    recent_tmp = Path(tmp_path) / "recent.tmp"
    recent_partial.write_bytes(b"partial")
    recent_tmp.write_bytes(b"tmp")

    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )

    asyncio.run(store.startup())
    try:
        assert recent_partial.exists() is True
        assert recent_tmp.exists() is True
    finally:
        asyncio.run(store.shutdown())


def test_result_store_shares_ticket_metadata_across_store_instances(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    ticket_state_store = TicketStateStore(client=fake_redis, key_prefix="test:ticket-state")

    first_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    second_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )

    asyncio.run(first_store.startup())
    asyncio.run(second_store.startup())

    try:
        ticket = first_store.create_ticket(query_meta={"search": "demokrati"})

        shared_ticket = second_store.require_ticket(ticket.ticket_id)
        assert shared_ticket.status == TicketStatus.PENDING

        first_store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))

        updated_ticket = second_store.require_ticket(ticket.ticket_id)
        assert updated_ticket.status == TicketStatus.READY
        assert updated_ticket.total_hits == 1
    finally:
        asyncio.run(first_store.shutdown())
        asyncio.run(second_store.shutdown())


def test_result_store_preserves_ready_ticket_across_store_restart_with_shared_state(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    ticket_state_store = TicketStateStore(client=fake_redis, key_prefix="test:ticket-state")

    first_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    asyncio.run(first_store.startup())

    try:
        ticket = first_store.create_ticket(query_meta={"search": "demokrati"})
        first_store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati", "year": 1970}]))
    finally:
        asyncio.run(first_store.shutdown())

    restarted_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    asyncio.run(restarted_store.startup())

    try:
        ready_ticket = restarted_store.require_ticket(ticket.ticket_id)
        artifact = restarted_store.load_artifact(ticket.ticket_id)

        assert ready_ticket.status == TicketStatus.READY
        assert ready_ticket.total_hits == 1
        assert artifact.to_dict(orient="records") == [{"node_word": "demokrati", "year": 1970}]
    finally:
        asyncio.run(restarted_store.shutdown())


def test_result_store_caches_loaded_artifact_and_sorted_positions(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.store_ready(
            ticket.ticket_id,
            df=pd.DataFrame(
                [
                    {"node_word": "b", "year": 1971, "_ticket_row_id": 1},
                    {"node_word": "a", "year": 1970, "_ticket_row_id": 0},
                ]
            ),
        )

        with patch("pandas.read_feather", wraps=pd.read_feather) as read_feather:
            first = store.load_artifact(ticket.ticket_id)
            second = store.load_artifact(ticket.ticket_id)

        with patch.object(store, "_build_sorted_positions", wraps=store._build_sorted_positions) as build_positions:
            first_positions = store.get_sorted_positions(
                ticket.ticket_id,
                data=first,
                sort_columns=("year", "_ticket_row_id"),
                ascending=(True, True),
            )
            second_positions = store.get_sorted_positions(
                ticket.ticket_id,
                data=first,
                sort_columns=("year", "_ticket_row_id"),
                ascending=(True, True),
            )

        assert read_feather.call_count == 1
        assert first.to_dict(orient="records") == second.to_dict(orient="records")
        assert build_positions.call_count == 1
        assert first_positions.tolist() == second_positions.tolist() == [1, 0]
    finally:
        asyncio.run(store.shutdown())


def test_result_store_evicts_oldest_artifact_cache_entry_when_limit_is_exceeded(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
        artifact_cache_max_entries=2,
    )
    asyncio.run(store.startup())

    try:
        tickets = [store.create_ticket(query_meta={"search": f"term-{index}"}) for index in range(3)]
        for index, ticket in enumerate(tickets):
            store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": f"term-{index}"}]))

        for ticket in tickets:
            store.load_artifact(ticket.ticket_id)

        assert list(store._artifact_cache.keys()) == [
            (tickets[1].ticket_id, "ready"),
            (tickets[2].ticket_id, "ready"),
        ]
    finally:
        asyncio.run(store.shutdown())


def _cache_store(tmp_path, **kwargs) -> ResultStore:
    return ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
        **kwargs,
    )


def _frame(label: str) -> pd.DataFrame:
    return pd.DataFrame({"ngram": [f"{label} {index}" for index in range(100)], "window_count": range(100)})


def _frame_bytes(frame: pd.DataFrame) -> int:
    return int(frame.memory_usage(deep=True).sum())


def test_result_store_artifact_cache_drops_superseded_versions_of_a_ticket(tmp_path) -> None:
    store = _cache_store(tmp_path)

    with store._lock:
        store._cache_artifact_locked("t", "partial-1", _frame("a"))
        store._cache_artifact_locked("other", "partial-1", _frame("b"))
        store._cache_artifact_locked("t", "partial-2", _frame("c"))

    assert list(store._artifact_cache.keys()) == [("other", "partial-1"), ("t", "partial-2")]
    assert set(store._artifact_cache_sizes) == {("other", "partial-1"), ("t", "partial-2")}


def test_result_store_artifact_cache_evicts_oldest_when_byte_limit_is_exceeded(tmp_path) -> None:
    frames = [_frame("a"), _frame("b"), _frame("c")]
    limit = _frame_bytes(frames[0]) + _frame_bytes(frames[1]) + 1
    store = _cache_store(tmp_path, artifact_cache_max_bytes=limit)

    with store._lock:
        for index, frame in enumerate(frames):
            store._cache_artifact_locked(f"t-{index}", "ready", frame)

    assert list(store._artifact_cache.keys()) == [("t-1", "ready"), ("t-2", "ready")]
    assert sum(store._artifact_cache_sizes.values()) <= limit


def test_result_store_artifact_cache_skips_artifact_larger_than_byte_limit(tmp_path) -> None:
    small, large = _frame("a"), pd.concat([_frame("b")] * 10, ignore_index=True)
    store = _cache_store(tmp_path, artifact_cache_max_bytes=_frame_bytes(small) + 1)

    with store._lock:
        store._cache_artifact_locked("small", "ready", small)
        store._cache_artifact_locked("large", "ready", large)

    assert list(store._artifact_cache.keys()) == [("small", "ready")]
    assert list(store._artifact_cache_sizes) == [("small", "ready")]


def test_result_store_reads_artifact_cache_max_bytes_from_config() -> None:
    store = ResultStore.from_config()

    assert store.artifact_cache_max_bytes == 4294967296


def test_result_store_evicts_oldest_sorted_positions_cache_entry_when_limit_is_exceeded(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
        sorted_positions_cache_max_entries=2,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.store_ready(
            ticket.ticket_id,
            df=pd.DataFrame(
                [
                    {"node_word": "b", "year": 1971, "_ticket_row_id": 1},
                    {"node_word": "a", "year": 1970, "_ticket_row_id": 0},
                ]
            ),
        )

        df = store.load_artifact(ticket.ticket_id)

        first_key = ("year", "_ticket_row_id")
        second_key = ("node_word", "_ticket_row_id")
        third_key = ("year", "node_word")

        store.get_sorted_positions(ticket.ticket_id, data=df, sort_columns=first_key, ascending=(True, True))
        store.get_sorted_positions(ticket.ticket_id, data=df, sort_columns=second_key, ascending=(True, True))
        store.get_sorted_positions(ticket.ticket_id, data=df, sort_columns=third_key, ascending=(True, True))

        cached_sort_keys = [cache_key[2] for cache_key in store._sorted_positions_cache.keys()]
        assert cached_sort_keys == [second_key, third_key]
    finally:
        asyncio.run(store.shutdown())


def test_result_store_worker_startup_sync_does_not_delete_ready_artifact_from_another_store(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    api_state_store = TicketStateStore(client=fake_redis, key_prefix="test:worker-churn")
    worker_state_store = TicketStateStore(client=fake_redis, key_prefix="test:worker-churn")

    api_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
        ticket_state_store=api_state_store,
    )
    asyncio.run(api_store.startup())

    try:
        ticket = api_store.create_ticket(query_meta={"search": "demokrati"})
        ready = api_store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))
        assert ready.artifact_path is not None
        assert ready.artifact_path.exists() is True

        worker_store = ResultStore(
            root_dir=tmp_path,
            result_ttl_seconds=600,
            cleanup_interval_seconds=0,
            max_artifact_bytes=1_000_000,
            max_pending_jobs=2,
            max_page_size=200,
            ticket_state_store=worker_state_store,
        )
        try:
            worker_store.startup_sync()

            assert ready.artifact_path.exists() is True
            worker_ticket = worker_store.require_ticket(ticket.ticket_id)
            assert worker_ticket.status == TicketStatus.READY
            assert worker_store.load_artifact(ticket.ticket_id).to_dict(orient="records") == [
                {"node_word": "demokrati"}
            ]
        finally:
            asyncio.run(worker_store.shutdown())
    finally:
        asyncio.run(api_store.shutdown())


def test_result_store_enforces_pending_limit_globally_under_concurrent_submissions(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    first_state_store = TicketStateStore(client=fake_redis, key_prefix="test:global-pending")
    second_state_store = TicketStateStore(client=fake_redis, key_prefix="test:global-pending")

    first_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=1,
        max_page_size=200,
        ticket_state_store=first_state_store,
    )
    second_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=1,
        max_page_size=200,
        ticket_state_store=second_state_store,
    )

    asyncio.run(first_store.startup())
    asyncio.run(second_store.startup())

    barrier = Barrier(2)

    def attempt_create(store: ResultStore, search: str):
        barrier.wait()
        try:
            ticket = store.create_ticket(query_meta={"search": search})
            return ("created", ticket.ticket_id)
        except ResultStorePendingLimitError:
            return ("rejected", None)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(lambda args: attempt_create(*args), [(first_store, "demokrati"), (second_store, "skatt")])
            )

        assert [result[0] for result in results].count("created") == 1
        assert [result[0] for result in results].count("rejected") == 1
        assert first_store.pending_jobs == 1
        assert second_store.pending_jobs == 1
        assert first_state_store.get_pending_jobs() == 1
    finally:
        asyncio.run(first_store.shutdown())
        asyncio.run(second_store.shutdown())


def test_result_store_enforces_artifact_capacity_globally_across_store_instances(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    first_state_store = TicketStateStore(client=fake_redis, key_prefix="test:global-artifacts")
    second_state_store = TicketStateStore(client=fake_redis, key_prefix="test:global-artifacts")

    first_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=3,
        max_page_size=200,
        ticket_state_store=first_state_store,
    )
    second_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=3,
        max_page_size=200,
        ticket_state_store=second_state_store,
    )

    asyncio.run(first_store.startup())
    asyncio.run(second_store.startup())

    try:
        first_ticket = first_store.create_ticket(query_meta={"search": "demokrati"})
        first_ready = first_store.store_ready(first_ticket.ticket_id, df=pd.DataFrame([{"node_word": "a" * 5000}]))
        assert first_ready.artifact_bytes is not None

        first_store.max_artifact_bytes = (first_ready.artifact_bytes or 0) + 1
        second_store.max_artifact_bytes = (first_ready.artifact_bytes or 0) + 1

        second_ticket = second_store.create_ticket(query_meta={"search": "skatt"})
        second_store.store_ready(second_ticket.ticket_id, df=pd.DataFrame([{"node_word": "b" * 5000}]))

        assert first_store.get_ticket(first_ticket.ticket_id) is None
        assert second_store.require_ticket(second_ticket.ticket_id).status == TicketStatus.READY
        assert first_state_store.get_artifact_bytes() == (
            second_store.require_ticket(second_ticket.ticket_id).artifact_bytes or 0
        )
    finally:
        asyncio.run(first_store.shutdown())
        asyncio.run(second_store.shutdown())


def test_result_store_startup_repairs_shared_counters_from_existing_tickets(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    ticket_state_store = TicketStateStore(client=fake_redis, key_prefix="test:repair-existing-stats")

    first_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=3,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    asyncio.run(first_store.startup())

    try:
        pending_ticket = first_store.create_ticket(query_meta={"search": "demokrati"})
        ready_ticket = first_store.create_ticket(query_meta={"search": "skatt"})
        ready_ticket = first_store.store_ready(ready_ticket.ticket_id, df=pd.DataFrame([{"node_word": "redo"}]))
        assert ready_ticket.artifact_bytes is not None
    finally:
        asyncio.run(first_store.shutdown())

    fake_redis.delete(ticket_state_store._pending_jobs_key())
    fake_redis.delete(ticket_state_store._artifact_bytes_key())
    fake_redis.set(ticket_state_store._stats_initialized_key(), "1")

    restarted_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=3,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    asyncio.run(restarted_store.startup())

    try:
        assert restarted_store.require_ticket(pending_ticket.ticket_id).status == TicketStatus.PENDING
        assert restarted_store.require_ticket(ready_ticket.ticket_id).status == TicketStatus.READY
        assert ticket_state_store.get_pending_jobs() == 1
        assert ticket_state_store.get_artifact_bytes() == (ready_ticket.artifact_bytes or 0)
    finally:
        asyncio.run(restarted_store.shutdown())


def test_result_store_startup_repairs_missing_counters_before_expired_ticket_cleanup(tmp_path) -> None:
    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    ticket_state_store = TicketStateStore(client=fake_redis, key_prefix="test:repair-expired-stats")

    first_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=3,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    asyncio.run(first_store.startup())

    try:
        pending_ticket = first_store.create_ticket(query_meta={"search": "demokrati"})
        ready_ticket = first_store.create_ticket(query_meta={"search": "skatt"})
        ready_ticket = first_store.store_ready(ready_ticket.ticket_id, df=pd.DataFrame([{"node_word": "redo"}]))
        assert ready_ticket.artifact_path is not None

        expired_pending = replace(
            first_store.require_ticket(pending_ticket.ticket_id), expires_at=pending_ticket.created_at
        )
        expired_ready = replace(first_store.require_ticket(ready_ticket.ticket_id), expires_at=ready_ticket.created_at)
        ticket_state_store.set_ticket(expired_pending.ticket_id, serialize_ticket_meta(expired_pending))
        ticket_state_store.set_ticket(expired_ready.ticket_id, serialize_ticket_meta(expired_ready))
    finally:
        asyncio.run(first_store.shutdown())

    fake_redis.delete(ticket_state_store._pending_jobs_key())
    fake_redis.delete(ticket_state_store._artifact_bytes_key())
    fake_redis.set(ticket_state_store._stats_initialized_key(), "1")

    restarted_store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=3,
        max_page_size=200,
        ticket_state_store=ticket_state_store,
    )
    asyncio.run(restarted_store.startup())

    try:
        assert restarted_store.get_ticket(pending_ticket.ticket_id) is None
        assert restarted_store.get_ticket(ready_ticket.ticket_id) is None
        assert ready_ticket.artifact_path.exists() is False
        assert ticket_state_store.get_pending_jobs() == 0
        assert ticket_state_store.get_artifact_bytes() == 0
    finally:
        asyncio.run(restarted_store.shutdown())


def test_result_store_deletes_corrupt_artifact_on_load(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))

        corrupt_path = store.require_ticket(ticket.ticket_id).artifact_path
        assert corrupt_path is not None
        corrupt_path.write_bytes(b"not-a-feather-file")

        with pytest.raises(ResultStoreNotFound):
            store.load_artifact(ticket.ticket_id)

        assert store.get_ticket(ticket.ticket_id) is None
        assert corrupt_path.exists() is False
    finally:
        asyncio.run(store.shutdown())


def test_result_store_marks_ticket_error_when_artifact_exceeds_capacity(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})

        with pytest.raises(ResultStoreCapacityError, match="Insufficient result-store capacity"):
            store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati" * 100}]))

        failed = store.require_ticket(ticket.ticket_id)
        assert failed.status == TicketStatus.ERROR
        assert failed.error == "Insufficient result-store capacity for ticket artifact"
        assert failed.artifact_path is None
    finally:
        asyncio.run(store.shutdown())


def test_result_store_startup_sync_and_adopt_ticket_support_worker_flow(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )

    try:
        store.startup_sync()
        store.adopt_ticket("external-ticket")

        ticket = store.require_ticket("external-ticket")

        assert store.started is True
        assert ticket.status == TicketStatus.PENDING
        assert store.artifact_path("external-ticket") == Path(tmp_path) / "external-ticket.feather"
    finally:
        asyncio.run(store.shutdown())


def test_result_store_sync_external_ready_releases_pending_capacity(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        first = store.create_ticket(query_meta={"search": "demokrati"})
        store.create_ticket(query_meta={"search": "frihet"})
        pd.DataFrame([{"node_word": "demokrati"}]).to_feather(store.artifact_path(first.ticket_id))

        synced = store.sync_external_ready(first.ticket_id, total_hits=1)

        assert synced.status == TicketStatus.READY
        assert store.pending_jobs == 1

        replacement = store.create_ticket(query_meta={"search": "skatt"})
        assert replacement.status == TicketStatus.PENDING
    finally:
        asyncio.run(store.shutdown())


def test_result_store_serves_final_artifact_after_partial_ngram_aggregate_was_cached(tmp_path) -> None:
    """A READY ticket keeps the shards_complete of its last partial write; the cached partial must not be served."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "roger"})
        partial = pd.DataFrame({"ngram": ["a b"], "window_count": [1], "documents": ["i-1"]})
        store.store_ngrams_aggregate(ticket.ticket_id, df=partial, shards_complete=1, shards_total=32)
        assert len(store.load_artifact(ticket.ticket_id)) == 1

        final = pd.DataFrame({"ngram": ["a b", "c d", "e f"], "window_count": [4, 2, 1], "documents": ["i-1"] * 3})
        final.to_feather(store.artifact_path(ticket.ticket_id))
        store.sync_external_ready(ticket.ticket_id, total_hits=3)

        loaded = store.load_artifact(ticket.ticket_id)
        assert loaded["ngram"].tolist() == ["a b", "c d", "e f"]
        positions = store.get_sorted_positions(
            ticket.ticket_id, data=loaded, sort_columns=["window_count"], ascending=[True]
        )
        assert sorted(positions) == [0, 1, 2]
    finally:
        asyncio.run(store.shutdown())


def test_result_store_does_not_reuse_sorted_positions_across_artifact_versions(tmp_path) -> None:
    """Partial and final artifacts with the same row count but different order get their own positions."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "roger"})
        partial = pd.DataFrame({"ngram": ["b", "a"], "window_count": [2, 1], "documents": ["i-1", "i-2"]})
        store.store_ngrams_aggregate(ticket.ticket_id, df=partial, shards_complete=1, shards_total=32)
        partial_loaded = store.load_artifact(ticket.ticket_id)
        assert store.get_sorted_positions(
            ticket.ticket_id, data=partial_loaded, sort_columns=["ngram"], ascending=[True]
        ).tolist() == [1, 0]

        final = pd.DataFrame({"ngram": ["a", "b"], "window_count": [1, 2], "documents": ["i-2", "i-1"]})
        final.to_feather(store.artifact_path(ticket.ticket_id))
        store.sync_external_ready(ticket.ticket_id, total_hits=2)

        final_loaded = store.load_artifact(ticket.ticket_id)
        assert store.get_sorted_positions(
            ticket.ticket_id, data=final_loaded, sort_columns=["ngram"], ascending=[True]
        ).tolist() == [0, 1]
    finally:
        asyncio.run(store.shutdown())


def _sorted_ngrams(store: ResultStore, ticket_id: str, frame: pd.DataFrame) -> list[str]:
    positions = store.get_sorted_positions(ticket_id, data=frame, sort_columns=["ngram"], ascending=[True])
    return frame["ngram"].take(list(positions)).tolist()


def test_result_store_concurrent_partial_loads_of_one_version_share_a_frame(tmp_path) -> None:
    """Two page requests see the same partial version but read the aggregate before and after
    the worker replaces it. Both must get one frame, so cached sorted positions fit it."""
    store = _cache_store(tmp_path)
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "roger"})
        older = pd.DataFrame({"ngram": ["b", "a"], "window_count": [2, 1], "documents": ["i-1", "i-2"]})
        newer = pd.DataFrame({"ngram": ["c", "b", "a"], "window_count": [3, 2, 1], "documents": ["i-3", "i-1", "i-2"]})
        store.store_ngrams_aggregate(ticket.ticket_id, df=older, shards_complete=1, shards_total=32)
        agg_path = store.ngrams_aggregate_path(ticket.ticket_id)
        real_read_feather = pd.read_feather
        concurrent: dict[str, pd.DataFrame] = {}
        reads: list[object] = []

        def read_then_let_second_request_run(path, *args, **kwargs):
            frame = real_read_feather(path, *args, **kwargs)
            reads.append(path)
            if len(reads) == 1:
                # The worker replaces the aggregate before it advances shards_complete, and a
                # second request loads and sorts it while the first is still reading.
                newer.to_feather(agg_path)
                concurrent["frame"] = store.load_artifact(ticket.ticket_id)
                _sorted_ngrams(store, ticket.ticket_id, concurrent["frame"])
            return frame

        with patch("pandas.read_feather", side_effect=read_then_let_second_request_run):
            first = store.load_artifact(ticket.ticket_id)

        assert first is concurrent["frame"]
        later = store.load_artifact(ticket.ticket_id)
        assert _sorted_ngrams(store, ticket.ticket_id, later) == sorted(later["ngram"].tolist())
    finally:
        asyncio.run(store.shutdown())


def test_result_store_drops_sorted_positions_with_an_evicted_artifact(tmp_path) -> None:
    """A frame reloaded under the same version after eviction must not reuse the old frame's positions."""
    store = _cache_store(tmp_path, artifact_cache_max_entries=1)
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "roger"})
        other = store.create_ticket(query_meta={"search": "mahler"})
        older = pd.DataFrame({"ngram": ["b", "a"], "window_count": [2, 1], "documents": ["i-1", "i-2"]})
        newer = pd.DataFrame({"ngram": ["c", "a", "b"], "window_count": [3, 1, 2], "documents": ["i-3", "i-2", "i-1"]})
        store.store_ngrams_aggregate(ticket.ticket_id, df=older, shards_complete=1, shards_total=32)
        store.store_ngrams_aggregate(other.ticket_id, df=older, shards_complete=1, shards_total=32)

        assert _sorted_ngrams(store, ticket.ticket_id, store.load_artifact(ticket.ticket_id)) == ["a", "b"]
        store.load_artifact(other.ticket_id)  # evicts the ticket's frame
        newer.to_feather(store.ngrams_aggregate_path(ticket.ticket_id))

        reloaded = store.load_artifact(ticket.ticket_id)
        assert _sorted_ngrams(store, ticket.ticket_id, reloaded) == ["a", "b", "c"]
    finally:
        asyncio.run(store.shutdown())


def test_result_store_does_not_cache_positions_for_a_frame_replaced_while_sorting(tmp_path) -> None:
    """Positions computed for a frame that left the cache during the sort must not be cached for its successor."""
    store = _cache_store(tmp_path)
    older = pd.DataFrame({"ngram": ["b", "a"], "window_count": [2, 1]})
    newer = pd.DataFrame({"ngram": ["c", "a", "b"], "window_count": [3, 1, 2]})
    with store._lock:
        store._cache_artifact_locked("t", "partial-1", older)
    real_build = store._build_sorted_positions

    def build_while_frame_is_replaced(data, **kwargs):
        positions = real_build(data, **kwargs)
        with store._lock:
            store._drop_cached_artifact_locked(("t", "partial-1"))
            store._cache_artifact_locked("t", "partial-1", newer)
        return positions

    with patch.object(store, "_build_sorted_positions", side_effect=build_while_frame_is_replaced):
        assert _sorted_ngrams(store, "t", older) == ["a", "b"]

    assert _sorted_ngrams(store, "t", newer) == ["a", "b", "c"]


def test_result_store_store_error_removes_artifact_and_marks_ticket_failed(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())

    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        ready = store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))
        assert ready.artifact_path is not None
        assert ready.artifact_path.exists() is True

        failed = store.store_error(ticket.ticket_id, message="Task failed")

        assert failed.status == TicketStatus.ERROR
        assert failed.error == "Task failed"
        assert failed.artifact_path is None
        assert ready.artifact_path.exists() is False
    finally:
        asyncio.run(store.shutdown())


# ---------------------------------------------------------------------------
# touch_ticket tests
# ---------------------------------------------------------------------------


def test_touch_ticket_advances_expiry_on_ready_ticket(tmp_path) -> None:
    ttl = 300
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=ttl,
        max_absolute_lifetime_seconds=3600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))

        before = store.require_ticket(ticket.ticket_id).expires_at

        store.touch_ticket(ticket.ticket_id)

        after = store.require_ticket(ticket.ticket_id).expires_at

        assert after >= before
    finally:
        asyncio.run(store.shutdown())


def test_touch_ticket_clamps_to_absolute_lifetime(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=7200,
        max_absolute_lifetime_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "skatt"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "skatt"}]))

        store.touch_ticket(ticket.ticket_id)

        updated = store.require_ticket(ticket.ticket_id)
        cap = updated.created_at + timedelta(seconds=600)
        assert updated.expires_at <= cap + timedelta(seconds=1)
    finally:
        asyncio.run(store.shutdown())


def test_touch_ticket_raises_for_missing_ticket(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=300,
        max_absolute_lifetime_seconds=3600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        with pytest.raises(ResultStoreNotFound):
            store.touch_ticket("nonexistent-ticket-id")
    finally:
        asyncio.run(store.shutdown())


def test_touch_ticket_raises_for_expired_ticket_without_resurrect(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=300,
        max_absolute_lifetime_seconds=3600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "demokrati"}]))

        # Simulate the gap between expiry and the next cleanup pass by
        # back-dating expires_at directly in the in-memory store, without
        # running cleanup_expired().
        live = store.require_ticket(ticket.ticket_id)
        expired = replace(live, expires_at=datetime.now(UTC) - timedelta(seconds=1))
        store._tickets[ticket.ticket_id] = expired

        with pytest.raises(ResultStoreNotFound):
            store.touch_ticket(ticket.ticket_id)

        # The expired ticket must have been deleted, not resurrected.
        assert store.get_ticket(ticket.ticket_id) is None
    finally:
        asyncio.run(store.shutdown())


def test_touch_ticket_does_not_change_status_or_artifact(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=300,
        max_absolute_lifetime_seconds=3600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "riksdag"})
        ready = store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "riksdag"}]))

        store.touch_ticket(ticket.ticket_id)

        after = store.require_ticket(ticket.ticket_id)
        assert after.status == TicketStatus.READY
        assert after.ready_at == ready.ready_at
        assert after.artifact_path == ready.artifact_path
    finally:
        asyncio.run(store.shutdown())


def test_cleanup_removes_ticket_at_absolute_cap(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=7200,
        max_absolute_lifetime_seconds=1,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "parti"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame([{"node_word": "parti"}]))

        store.touch_ticket(ticket.ticket_id)

        updated = store.require_ticket(ticket.ticket_id)
        # Manually expire by clamping expires_at to the past.
        expired = replace(updated, expires_at=datetime.now(UTC) - timedelta(seconds=1))
        with store._lock, store._state_lock():
            store._set_ticket_locked(expired)

        store.cleanup_expired()
        assert store.get_ticket(ticket.ticket_id) is None
    finally:
        asyncio.run(store.shutdown())


def test_work_seconds_left_counts_down_to_the_absolute_lifetime_minus_a_margin(tmp_path) -> None:
    store = _cache_store(tmp_path, max_absolute_lifetime_seconds=3600)
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        queued = replace(ticket, created_at=ticket.created_at - timedelta(seconds=1000))
        with store._lock, store._state_lock():
            store._set_ticket_locked(queued)

        left = store.work_seconds_left(ticket.ticket_id)

        assert 2600 - WORK_FINISH_MARGIN_SECONDS - 5 < left <= 2600 - WORK_FINISH_MARGIN_SECONDS
    finally:
        asyncio.run(store.shutdown())


def test_work_seconds_left_uses_retention_beyond_the_absolute_lifetime(tmp_path) -> None:
    store = _cache_store(tmp_path, max_absolute_lifetime_seconds=60)
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})
        store.retain_ticket(ticket.ticket_id, ttl_seconds=3600)

        left = store.work_seconds_left(ticket.ticket_id)

        assert 3600 - WORK_FINISH_MARGIN_SECONDS - 5 < left <= 3600 - WORK_FINISH_MARGIN_SECONDS
    finally:
        asyncio.run(store.shutdown())


def test_retain_ticket_extends_expiry_beyond_absolute_lifetime(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=1,
        max_absolute_lifetime_seconds=1,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "demokrati"})

        retained = store.retain_ticket(ticket.ticket_id, ttl_seconds=24 * 60 * 60)

        assert retained.retention_until is not None
        assert retained.expires_at == retained.retention_until
        assert retained.expires_at >= datetime.now(UTC) + timedelta(hours=23, minutes=59)
    finally:
        asyncio.run(store.shutdown())


def test_store_archive_ready_preserves_retained_expiry(tmp_path) -> None:
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=1,
        max_absolute_lifetime_seconds=1,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=2,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(
            source_ticket_id="source-ticket",
            archive_format="jsonl_gz",
        )
        retained = store.retain_ticket(ticket.ticket_id, ttl_seconds=24 * 60 * 60)
        artifact_path = store.archive_artifact_path(ticket.ticket_id, "jsonl_gz")
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_bytes(b"{}\n")

        ready = store.store_archive_ready(ticket.ticket_id, artifact_path=artifact_path)

        assert ready.status == TicketStatus.READY
        assert ready.retention_until == retained.retention_until
        assert ready.expires_at >= retained.expires_at
    finally:
        asyncio.run(store.shutdown())


# ---------------------------------------------------------------------------
# Phase 3 – shard delivery tests
# ---------------------------------------------------------------------------


def test_store_shard_writes_file_and_advances_shards_complete(tmp_path) -> None:
    """store_shard writes a feather file per shard and increments shards_complete in ticket state."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "test"})
        store.set_shards_total(ticket.ticket_id, n=3)

        df0 = pd.DataFrame([{"node_word": "a", "year": 1970}])
        df1 = pd.DataFrame([{"node_word": "b", "year": 1971}])

        meta_after_0 = store.store_shard(ticket.ticket_id, shard_index=0, df=df0)
        assert meta_after_0.status == TicketStatus.PARTIAL
        assert meta_after_0.shards_complete == 1
        assert meta_after_0.shards_total == 3
        assert meta_after_0.total_hits == 1
        assert store._shard_path(ticket.ticket_id, 0).exists()

        meta_after_1 = store.store_shard(ticket.ticket_id, shard_index=1, df=df1)
        assert meta_after_1.shards_complete == 2
        assert meta_after_1.total_hits == 2
        assert store._shard_path(ticket.ticket_id, 1).exists()

        # require_ticket must reflect the latest shard count
        live = store.require_ticket(ticket.ticket_id)
        assert live.shards_complete == 2
        assert live.shards_total == 3
    finally:
        asyncio.run(store.shutdown())


def test_load_artifact_concatenates_shards_in_index_order_during_partial(tmp_path) -> None:
    """load_artifact during PARTIAL returns shards concatenated in shard-index order."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "test"})
        store.set_shards_total(ticket.ticket_id, n=3)

        # Write shards out of arrival order; load_artifact must sort by filename (index order).
        store.store_shard(ticket.ticket_id, shard_index=2, df=pd.DataFrame([{"node_word": "c", "year": 1972}]))
        store.store_shard(ticket.ticket_id, shard_index=0, df=pd.DataFrame([{"node_word": "a", "year": 1970}]))
        store.store_shard(ticket.ticket_id, shard_index=1, df=pd.DataFrame([{"node_word": "b", "year": 1971}]))

        loaded = store.load_artifact(ticket.ticket_id)

        assert list(loaded["node_word"]) == ["a", "b", "c"]
        assert list(loaded["year"]) == [1970, 1971, 1972]
    finally:
        asyncio.run(store.shutdown())


def test_store_shard_invalidates_artifact_cache(tmp_path) -> None:
    """Each store_shard call must evict any cached PARTIAL artifact for the ticket."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "test"})
        store.set_shards_total(ticket.ticket_id, n=2)
        store.store_shard(ticket.ticket_id, shard_index=0, df=pd.DataFrame([{"node_word": "a"}]))

        # Populate cache: key is (ticket_id, shards_complete==1)
        store.load_artifact(ticket.ticket_id)
        ticket_cache_keys_before = [k for k in store._artifact_cache if k[0] == ticket.ticket_id]
        assert len(ticket_cache_keys_before) == 1

        # Second shard must evict the previous cache entry
        store.store_shard(ticket.ticket_id, shard_index=1, df=pd.DataFrame([{"node_word": "b"}]))

        ticket_cache_keys_after = [k for k in store._artifact_cache if k[0] == ticket.ticket_id]
        assert ticket_cache_keys_after == [], "store_shard must invalidate the cached partial artifact"
    finally:
        asyncio.run(store.shutdown())


def test_store_shards_ready_merges_shards_transitions_to_ready_and_deletes_shard_dir(tmp_path) -> None:
    """store_shards_ready produces a merged artifact consistent with all shards and removes the shard directory."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "test"})
        store.set_shards_total(ticket.ticket_id, n=2)
        store.store_shard(ticket.ticket_id, shard_index=0, df=pd.DataFrame([{"node_word": "a", "year": 1970}]))
        store.store_shard(ticket.ticket_id, shard_index=1, df=pd.DataFrame([{"node_word": "b", "year": 1971}]))

        shard_dir = store._shard_dir(ticket.ticket_id)
        assert shard_dir.exists()

        ready = store.store_shards_ready(
            ticket.ticket_id,
            query_meta={"search": "test"},
            speech_ids=None,
            manifest_meta=None,
        )

        assert ready.status == TicketStatus.READY
        assert ready.shards_complete == 2
        assert ready.shards_total == 2
        assert ready.total_hits == 2
        assert not shard_dir.exists(), "Shard directory must be deleted after merge"
        assert ready.artifact_path is not None
        assert ready.artifact_path.exists()

        merged = store.load_artifact(ticket.ticket_id)
        assert list(merged["node_word"]) == ["a", "b"]
    finally:
        asyncio.run(store.shutdown())


def test_set_shards_total_reserved_bytes_blocks_second_ticket_when_capacity_exhausted(tmp_path) -> None:
    """Reserved bytes from a PARTIAL ticket count toward capacity; a second large reservation must fail."""
    store = ResultStore(
        root_dir=tmp_path,
        result_ttl_seconds=600,
        cleanup_interval_seconds=0,
        max_artifact_bytes=1_000_000,
        max_pending_jobs=4,
        max_page_size=200,
    )
    asyncio.run(store.startup())
    try:
        first = store.create_ticket(query_meta={"search": "a"})
        store.set_shards_total(first.ticket_id, n=3, reserved_bytes=900_000)

        # After reservation, the first ticket holds most of the available capacity.
        first_meta = store.require_ticket(first.ticket_id)
        assert first_meta.status == TicketStatus.PARTIAL
        assert first_meta.artifact_bytes == 900_000

        second = store.create_ticket(query_meta={"search": "b"})
        with pytest.raises(ResultStoreCapacityError):
            store.set_shards_total(second.ticket_id, n=1, reserved_bytes=200_000)
    finally:
        asyncio.run(store.shutdown())


def test_get_ticket_hides_expired_ticket_without_running_cleanup(tmp_path) -> None:
    """get_ticket must not run the store-wide cleanup; an expired ticket reads as missing until cleanup deletes it."""
    store = _cache_store(tmp_path)
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "och"})
        store._tickets[ticket.ticket_id] = replace(ticket, expires_at=datetime.now(UTC) - timedelta(seconds=1))

        with patch.object(store, "cleanup_expired", wraps=store.cleanup_expired) as cleanup:
            assert store.get_ticket(ticket.ticket_id) is None
            with pytest.raises(ResultStoreNotFound):
                store.require_ticket(ticket.ticket_id)
        cleanup.assert_not_called()
        assert ticket.ticket_id in store._tickets

        store.cleanup_expired()
        assert ticket.ticket_id not in store._tickets
    finally:
        asyncio.run(store.shutdown())


def test_cleanup_loop_runs_cleanup_off_the_event_loop(tmp_path) -> None:
    """The periodic cleanup waits for the store locks, so it must not run on the event loop thread."""
    store = _cache_store(tmp_path)
    cleanup_threads: list[int] = []
    sleeps: list[float] = []

    async def stop_after_first_cleanup(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise asyncio.CancelledError

    async def run_loop() -> int:
        with patch("api_swedeb.api.services.result_store.asyncio.sleep", side_effect=stop_after_first_cleanup):
            await store._cleanup_loop()
        return threading.get_ident()

    with patch.object(store, "cleanup_expired", side_effect=lambda: cleanup_threads.append(threading.get_ident())):
        event_loop_thread = asyncio.run(run_loop())

    assert len(cleanup_threads) == 1
    assert cleanup_threads[0] != event_loop_thread


def test_load_artifact_with_arrow_strings_returns_arrow_backed_string_columns(tmp_path) -> None:
    store = _cache_store(tmp_path)
    asyncio.run(store.startup())
    try:
        frame = pd.DataFrame({"ngram": ["a b", "b c"], "window_count": [2, 1], "documents": ["i-1,i-2", None]})

        partial_ticket = store.create_ticket(query_meta={"search": "och"})
        store.store_ngrams_aggregate(partial_ticket.ticket_id, df=frame, shards_complete=1, shards_total=2)
        partial = store.load_artifact(partial_ticket.ticket_id, arrow_strings=True)

        ready_ticket = store.create_ticket(query_meta={"search": "och"})
        store.store_ready(ready_ticket.ticket_id, df=frame)
        ready = store.load_artifact(ready_ticket.ticket_id, arrow_strings=True)

        for loaded in (partial, ready):
            assert isinstance(loaded["ngram"].dtype, pd.ArrowDtype)
            assert isinstance(loaded["documents"].dtype, pd.ArrowDtype)
            assert loaded["window_count"].dtype == "int64"
            assert loaded["ngram"].tolist() == ["a b", "b c"]
            assert loaded["documents"].iloc[1] is pd.NA
    finally:
        asyncio.run(store.shutdown())


def test_sorted_positions_are_a_read_only_array_in_sort_order(tmp_path) -> None:
    store = _cache_store(tmp_path)
    frame = pd.DataFrame(
        {
            "ngram": pd.array(["b", "a", "c"], dtype="string[pyarrow]"),
            "window_count": [2, 2, 3],
            TICKET_ROW_ID: range(3),
        }
    )

    positions = store.get_sorted_positions(
        "t", data=frame, sort_columns=["window_count", TICKET_ROW_ID], ascending=[False, True]
    )

    assert positions.tolist() == [2, 0, 1]
    assert not positions.flags.writeable
    assert store.get_sorted_positions("t", data=frame, sort_columns=["ngram"], ascending=[True]).tolist() == [1, 0, 2]


def test_record_timings_collects_lock_read_and_sort_time(tmp_path) -> None:
    store = _cache_store(tmp_path)
    asyncio.run(store.startup())
    try:
        ticket = store.create_ticket(query_meta={"search": "och"})
        store.store_ready(ticket.ticket_id, df=pd.DataFrame({"ngram": ["a", "b"], "window_count": [1, 2]}))

        with record_timings() as timings:
            data = store.load_artifact(ticket.ticket_id, arrow_strings=True)
            store.get_sorted_positions(ticket.ticket_id, data=data, sort_columns=["window_count"], ascending=[False])

        assert {"lock_wait", "read", "sort"} <= set(timings)
        assert all(seconds >= 0 for seconds in timings.values())

        with record_timings() as outside:
            pass
        store.require_ticket(ticket.ticket_id)
        assert not outside
    finally:
        asyncio.run(store.shutdown())
