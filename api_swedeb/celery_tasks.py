"""Celery task definitions for Swedeb background processing.

This module is imported by the Celery worker entry-point.  Importing it in the
FastAPI application process is deliberately avoided to prevent requiring a live
Redis connection at API startup.  The router imports this module lazily (inside
the request handler) only when ``development.celery_enabled`` is ``true``.
"""

from __future__ import annotations

import os

from celery.signals import worker_init

from api_swedeb.api.services.archive_ticket_service import execute_archive_task as _execute_archive_task
from api_swedeb.api.services.kwic_ticket_service import execute_ticket_task as _execute_ticket_task
from api_swedeb.api.services.ngrams_ticket_service import execute_ticket_task as _execute_ngrams_ticket_task
from api_swedeb.api.services.speeches_ticket_service import (
    execute_speeches_ticket_task as _execute_speeches_ticket_task,
)
from api_swedeb.api.services.word_trend_speeches_ticket_service import (
    execute_word_trend_speeches_ticket_task as _execute_wt_speeches_ticket_task,
)
from api_swedeb.celery_app import (
    celery_app,
    configure_celery,
    get_multiprocessing_queue_name,
    get_ngrams_queue_name,
)

# pylint: disable=import-outside-toplevel


def _worker_queues() -> set[str]:
    """Return the queue names given to this worker with ``--queues`` (or ``-Q``) on its command line.

    Parses sys.argv, so no extra environment variable is needed. Accepts ``--queues=a,b``,
    ``--queues a,b``, ``-Q a,b`` and ``-Qa,b``. Returns an empty set when the option is absent.
    """
    import sys  # pylint: disable=import-outside-toplevel

    names: list[str] = []
    args = sys.argv[1:]
    for index, arg in enumerate(args):
        if arg.startswith("--queues="):
            names.append(arg.split("=", 1)[1])
        elif arg in ("--queues", "-Q") and index + 1 < len(args):
            names.append(args[index + 1])
        elif arg.startswith("-Q") and len(arg) > 2:
            names.append(arg[2:])
    return {name.strip() for value in names for name in value.split(",") if name.strip()}


@worker_init.connect
def _on_worker_init(**_kwargs):
    """Initialise config and Celery settings when a worker process starts.

    After config is ready, eagerly preload the shared CorpusLoader so that
    expensive resources are fully initialised before the first task arrives.

    The KWIC-only (multiprocessing queue) worker only needs ``prebuilt_speech_index``, so it
    warms just that.  This saves ~18 s of cold-start time (vectorized_corpus + SpeechStore)
    that would be wasted in a worker that never uses those resources.  The N-gram-only
    worker loads nothing.  Any other worker runs the full ``preload()``.
    """
    from api_swedeb.api.services.corpus_loader import get_worker_corpus_loader  # type: ignore[import]
    from api_swedeb.core.configuration import get_config_store  # type: ignore[import]
    from api_swedeb.mappers.kwic import KWIC_SPEECH_INDEX_COLUMNS  # type: ignore[import]

    config_source = os.environ.get("SWEDEB_CONFIG_PATH", "config/config.yml")
    get_config_store().configure_context(source=config_source)
    configure_celery()
    queues = _worker_queues()
    if queues == {get_ngrams_queue_name()}:
        # The N-gram path reads the CWB corpus and the result store directly and uses no
        # CorpusLoader, so an N-gram-only worker loads nothing up front.
        return
    if queues == {get_multiprocessing_queue_name()}:
        loader = get_worker_corpus_loader(speech_index_columns=tuple(KWIC_SPEECH_INDEX_COLUMNS))
        # Eagerly warm the slim speech index before the first task arrives.
        # Skipping vectorized_corpus and repository saves ~18 s of cold-start time.
        _ = loader.prebuilt_speech_index
    else:
        loader = get_worker_corpus_loader()
        loader.preload()


@celery_app.task(bind=True, name="api_swedeb.execute_kwic_ticket")
def execute_ticket_celery_task(self, ticket_id: str, request_data: dict, cwb_opts: dict) -> dict:
    """Celery-wrapped KWIC ticket execution.

    Delegates to ``execute_ticket_task`` which initialises per-worker singletons
    (CorpusLoader, KWICService, ResultStore) and runs the full ticket pipeline.
    """
    self.update_state(state="PROGRESS", meta={"ticket_id": ticket_id})
    return _execute_ticket_task(ticket_id, request_data, cwb_opts)


@celery_app.task(bind=True, name="api_swedeb.execute_word_trend_speeches_ticket")
def execute_word_trend_speeches_ticket_celery_task(self, ticket_id: str, request_data: dict) -> dict:
    """Celery-wrapped word trend speeches ticket execution.

    Delegates to ``execute_word_trend_speeches_ticket_task`` which initialises per-worker
    singletons (CorpusLoader, WordTrendsService, ResultStore) and runs the full ticket pipeline.
    """
    self.update_state(state="PROGRESS", meta={"ticket_id": ticket_id})
    return _execute_wt_speeches_ticket_task(ticket_id, request_data)


@celery_app.task(bind=True, name="api_swedeb.execute_speeches_ticket")
def execute_speeches_ticket_celery_task(self, ticket_id: str, selections: dict) -> dict:
    """Celery-wrapped speeches ticket execution."""
    self.update_state(state="PROGRESS", meta={"ticket_id": ticket_id})
    return _execute_speeches_ticket_task(ticket_id, selections)


@celery_app.task(bind=True, name="api_swedeb.execute_archive_task")
def execute_archive_task_celery_task(self, archive_ticket_id: str) -> dict:
    """Celery-wrapped bulk archive generation.

    Delegates to ``execute_archive_task`` which initialises per-worker singletons
    (SearchService, ResultStore) and generates the archive file.
    """
    self.update_state(state="PROGRESS", meta={"archive_ticket_id": archive_ticket_id})
    return _execute_archive_task(archive_ticket_id)


@celery_app.task(bind=True, name="api_swedeb.execute_ngrams_ticket")
def execute_ngrams_ticket_celery_task(self, ticket_id: str, request_data: dict, cwb_opts: dict) -> dict:
    """Celery-wrapped n-gram ticket execution.

    Delegates to ``execute_ticket_task`` which initialises per-worker singletons
    (NGramsService, ResultStore) and runs the multiprocess n-gram pipeline.
    """
    self.update_state(state="PROGRESS", meta={"ticket_id": ticket_id})
    return _execute_ngrams_ticket_task(ticket_id, request_data, cwb_opts)
