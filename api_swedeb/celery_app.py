from __future__ import annotations

from typing import Any

from celery import Celery
from kombu import Queue

# pylint: disable=import-outside-toplevel

DEFAULT_CELERY_QUEUE = "celery"
DEFAULT_MULTIPROCESSING_QUEUE = "multiprocessing"
DEFAULT_NGRAMS_QUEUE = "ngrams"

# A busy solo worker must not reserve the next ticket: with early acknowledgement, a prefetch
# multiplier of 1 alone still lets it take one queued message while a ticket runs. Do not add
# task_acks_late: a ticket can run longer than Redis's 1-hour visibility timeout and would be
# delivered again.
PREFETCH_SETTINGS: dict[str, Any] = {"worker_prefetch_multiplier": 1, "worker_disable_prefetch": True}


def _build_queue_config(default_queue: str, multiprocessing_queue: str, ngrams_queue: str) -> dict[str, Any]:
    queue_names: list[str] = []
    for name in (default_queue, multiprocessing_queue, ngrams_queue):
        if name not in queue_names:
            queue_names.append(name)

    return {
        "task_default_queue": default_queue,
        "multiprocessing_queue": multiprocessing_queue,
        "ngrams_queue": ngrams_queue,
        "task_queues": tuple(Queue(name) for name in queue_names),
        "task_routes": {
            "api_swedeb.execute_kwic_ticket": {"queue": multiprocessing_queue},
            "api_swedeb.execute_ngrams_ticket": {"queue": ngrams_queue},
            "api_swedeb.execute_word_trend_speeches_ticket": {"queue": default_queue},
            "api_swedeb.execute_speeches_ticket": {"queue": default_queue},
        },
    }


# Create the Celery app with default broker/backend URLs.
# The actual URLs are applied at startup via ``configure_celery()``; these
# defaults allow the module to be imported before the config store has been
# initialised (e.g. during test collection or early FastAPI startup).
celery_app = Celery("swedeb")

celery_app.conf.update(
    broker_url="redis://redis:6379/0",
    result_backend="redis://redis:6379/0",
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    **PREFETCH_SETTINGS,
    **_build_queue_config(DEFAULT_CELERY_QUEUE, DEFAULT_MULTIPROCESSING_QUEUE, DEFAULT_NGRAMS_QUEUE),
)


def get_default_queue_name() -> str:
    return getattr(celery_app.conf, "task_default_queue", DEFAULT_CELERY_QUEUE)


def get_multiprocessing_queue_name() -> str:
    return getattr(celery_app.conf, "multiprocessing_queue", DEFAULT_MULTIPROCESSING_QUEUE)


def get_ngrams_queue_name() -> str:
    return getattr(celery_app.conf, "ngrams_queue", DEFAULT_NGRAMS_QUEUE)


def configure_celery() -> None:
    """Apply project configuration to the Celery app.

    Must be called after the config store has been initialised
    (i.e. inside the FastAPI lifespan or the Celery worker init signal).
    """
    from api_swedeb.core.configuration import ConfigValue

    default_queue = ConfigValue("celery.default_queue", default=DEFAULT_CELERY_QUEUE).resolve()
    multiprocessing_queue = ConfigValue(
        "celery.multiprocessing_queue",
        default=DEFAULT_MULTIPROCESSING_QUEUE,
    ).resolve()
    ngrams_queue = ConfigValue("celery.ngrams_queue", default=DEFAULT_NGRAMS_QUEUE).resolve()

    celery_app.conf.update(
        broker_url=ConfigValue("celery.broker_url", default="redis://redis:6379/0").resolve(),
        result_backend=ConfigValue("celery.result_backend", default="redis://redis:6379/0").resolve(),
        result_expires=ConfigValue("celery.result_expires", default=3600).resolve(),
        worker_concurrency=ConfigValue("celery.worker_concurrency", default=4).resolve(),
        **PREFETCH_SETTINGS,
        **_build_queue_config(default_queue, multiprocessing_queue, ngrams_queue),
    )
