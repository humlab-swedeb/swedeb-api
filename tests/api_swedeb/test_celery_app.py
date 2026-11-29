from unittest.mock import MagicMock, patch

from api_swedeb.celery_app import celery_app, configure_celery, get_ngrams_queue_name


def test_configure_celery_applies_config_values():
    original = {
        "broker_url": celery_app.conf.broker_url,
        "result_backend": celery_app.conf.result_backend,
        "result_expires": getattr(celery_app.conf, "result_expires", None),
        "worker_concurrency": getattr(celery_app.conf, "worker_concurrency", None),
        "task_default_queue": getattr(celery_app.conf, "task_default_queue", None),
        "multiprocessing_queue": getattr(celery_app.conf, "multiprocessing_queue", None),
        "ngrams_queue": getattr(celery_app.conf, "ngrams_queue", None),
        "task_routes": getattr(celery_app.conf, "task_routes", None),
        "task_queues": getattr(celery_app.conf, "task_queues", None),
    }

    try:
        with patch(
            "api_swedeb.core.configuration.ConfigValue.resolve",
            side_effect=[
                "background",
                "multiprocessing-heavy",
                "ngrams-heavy",
                "redis://broker.example:6379/1",
                "redis://backend.example:6379/2",
                7200,
                6,
            ],
        ):
            configure_celery()

        assert celery_app.conf.broker_url == "redis://broker.example:6379/1"
        assert celery_app.conf.result_backend == "redis://backend.example:6379/2"
        assert celery_app.conf.result_expires == 7200
        assert celery_app.conf.worker_concurrency == 6
        assert celery_app.conf.task_default_queue == "background"
        assert celery_app.conf.multiprocessing_queue == "multiprocessing-heavy"
        assert celery_app.conf.task_routes["api_swedeb.execute_kwic_ticket"]["queue"] == "multiprocessing-heavy"
        assert celery_app.conf.ngrams_queue == "ngrams-heavy"
        assert get_ngrams_queue_name() == "ngrams-heavy"
        assert celery_app.conf.task_routes["api_swedeb.execute_ngrams_ticket"]["queue"] == "ngrams-heavy"
        assert celery_app.conf.task_routes["api_swedeb.execute_word_trend_speeches_ticket"]["queue"] == "background"
        assert [queue.name for queue in celery_app.conf.task_queues] == [
            "background",
            "multiprocessing-heavy",
            "ngrams-heavy",
        ]
    finally:
        celery_app.conf.update(**original)


def test_configure_celery_routes_ngrams_to_ngrams_queue_and_kwic_to_multiprocessing():
    original = {
        key: getattr(celery_app.conf, key, None)
        for key in ("task_default_queue", "multiprocessing_queue", "ngrams_queue", "task_routes", "task_queues")
    }
    config = {
        "celery.default_queue": "celery",
        "celery.multiprocessing_queue": "multiprocessing",
        "celery.ngrams_queue": "ngrams",
    }

    try:
        with patch("api_swedeb.core.configuration.ConfigValue") as config_value:
            config_value.side_effect = lambda key, default=None: MagicMock(
                resolve=MagicMock(return_value=config.get(key, default))
            )
            configure_celery()

        assert celery_app.conf.task_routes["api_swedeb.execute_ngrams_ticket"]["queue"] == "ngrams"
        assert celery_app.conf.task_routes["api_swedeb.execute_kwic_ticket"]["queue"] == "multiprocessing"
        assert [queue.name for queue in celery_app.conf.task_queues] == ["celery", "multiprocessing", "ngrams"]
        assert get_ngrams_queue_name() == "ngrams"
    finally:
        celery_app.conf.update(**original)


def test_celery_app_disables_prefetch_for_busy_workers():
    original = {
        key: getattr(celery_app.conf, key, None)
        for key in ("worker_prefetch_multiplier", "worker_disable_prefetch", "task_routes", "task_queues")
    }

    try:
        assert celery_app.conf.worker_prefetch_multiplier == 1
        assert celery_app.conf.worker_disable_prefetch is True
        assert not celery_app.conf.task_acks_late

        with patch("api_swedeb.core.configuration.ConfigValue") as config_value:
            config_value.side_effect = lambda key, default=None: MagicMock(resolve=MagicMock(return_value=default))
            configure_celery()

        assert celery_app.conf.worker_prefetch_multiplier == 1
        assert celery_app.conf.worker_disable_prefetch is True
    finally:
        celery_app.conf.update(**original)
