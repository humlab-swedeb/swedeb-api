import os
from unittest.mock import MagicMock, patch

from api_swedeb import celery_tasks


def test_worker_init_configures_context_and_celery():
    config_store = MagicMock()

    with (
        patch.dict(os.environ, {"SWEDEB_CONFIG_PATH": "/tmp/swedeb-test-config.yml"}, clear=False),
        patch("api_swedeb.core.configuration.get_config_store", return_value=config_store),
        patch("api_swedeb.celery_tasks.configure_celery") as configure_celery,
    ):
        celery_tasks._on_worker_init()

    config_store.configure_context.assert_called_once_with(source="/tmp/swedeb-test-config.yml")
    configure_celery.assert_called_once_with()


def _run_worker_init(argv: list[str]) -> MagicMock:
    """Run ``_on_worker_init`` with the given argv and return the patched corpus loader factory."""
    with (
        patch("sys.argv", argv),
        patch("api_swedeb.core.configuration.get_config_store", return_value=MagicMock()),
        patch("api_swedeb.celery_tasks.configure_celery"),
        patch("api_swedeb.celery_tasks.get_multiprocessing_queue_name", return_value="multiprocessing"),
        patch("api_swedeb.celery_tasks.get_ngrams_queue_name", return_value="ngrams"),
        patch("api_swedeb.api.services.corpus_loader.get_worker_corpus_loader") as get_loader,
    ):
        celery_tasks._on_worker_init()
    return get_loader


def test_worker_init_loads_nothing_on_ngrams_only_worker():
    get_loader = _run_worker_init(["celery", "worker", "--pool=solo", "--queues=ngrams"])

    get_loader.assert_not_called()


def test_worker_init_warms_only_speech_index_on_kwic_only_worker():
    get_loader = _run_worker_init(["celery", "worker", "--pool=solo", "--queues", "multiprocessing"])

    get_loader.assert_called_once()
    assert "speech_index_columns" in get_loader.call_args.kwargs
    get_loader.return_value.preload.assert_not_called()


def test_worker_init_preloads_everything_on_default_worker():
    get_loader = _run_worker_init(["celery", "worker", "--concurrency=4", "--queues=celery"])

    get_loader.assert_called_once_with()
    get_loader.return_value.preload.assert_called_once_with()


def test_worker_queues_parses_long_and_short_options():
    for argv, expected in [
        (["celery", "worker", "--queues=ngrams"], {"ngrams"}),
        (["celery", "worker", "--queues", "celery,multiprocessing"], {"celery", "multiprocessing"}),
        (["celery", "worker", "-Q", "ngrams"], {"ngrams"}),
        (["celery", "worker", "-Qngrams,celery"], {"ngrams", "celery"}),
        (["celery", "worker"], set()),
    ]:
        with patch("sys.argv", argv):
            assert celery_tasks._worker_queues() == expected, argv


def test_execute_ticket_celery_task_updates_state_and_delegates():
    expected = {"ticket_id": "ticket-1", "row_count": 42}

    with (
        patch.object(celery_tasks.execute_ticket_celery_task, "update_state") as update_state,
        patch("api_swedeb.celery_tasks._execute_ticket_task", return_value=expected) as execute_ticket_task,
    ):
        result = celery_tasks.execute_ticket_celery_task.run(  # type: ignore[attr-defined]
            "ticket-1",
            {"search": "demokrati"},
            {"registry_dir": "/tmp/registry", "corpus_name": "CORPUS"},
        )

    update_state.assert_called_once_with(state="PROGRESS", meta={"ticket_id": "ticket-1"})
    execute_ticket_task.assert_called_once_with(
        "ticket-1",
        {"search": "demokrati"},
        {"registry_dir": "/tmp/registry", "corpus_name": "CORPUS"},
    )
    assert result == expected
