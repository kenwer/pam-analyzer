"""ModelInstallOrchestrator: model installs on writing APP-scope tasks, one per engine."""

import dataclasses
import threading

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.infrastructure.http_download import DownloadCancelled, DownloadError
from pam_analyzer.runtime import TaskScope
from tests.conftest import ALT_MODEL_KEY, DEFAULT_MODEL_KEY, FAKE_MODEL_INFO, FakeRunner

LOOPS = 30


class _InstallingRunner(FakeRunner):
    """Reports 3 of 10 bytes, then waits for release or a cancel."""

    def __init__(self, model_key: str = DEFAULT_MODEL_KEY) -> None:
        self.model_key = model_key
        self.model_info = dataclasses.replace(FAKE_MODEL_INFO, name=f"{model_key} model")
        self.release = threading.Event()
        self.error: str | None = None
        self.returned = threading.Event()

    def install_model(self, progress, cancelled) -> None:
        try:
            progress(3, 10)
            while not self.release.wait(0.01):
                if cancelled():
                    raise DownloadCancelled
            if self.error is not None:
                # A fresh instance per call, a stored one would keep its traceback alive
                raise DownloadError(self.error)
        finally:
            self.returned.set()


@pytest.fixture
def analysis_runners() -> dict[str, _InstallingRunner]:
    return {DEFAULT_MODEL_KEY: _InstallingRunner(DEFAULT_MODEL_KEY), ALT_MODEL_KEY: _InstallingRunner(ALT_MODEL_KEY)}


def test_an_install_reports_progress_and_ends(qtbot, services: Services, analysis_runners) -> None:
    installs = services.model_install
    assert installs.install_progress(DEFAULT_MODEL_KEY) is None

    assert installs.start(DEFAULT_MODEL_KEY)

    assert installs.install_progress(DEFAULT_MODEL_KEY) == (0, 0)
    qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) == (3, 10))
    with qtbot.waitSignal(installs.changed) as changed:
        analysis_runners[DEFAULT_MODEL_KEY].release.set()
    assert changed.args == [DEFAULT_MODEL_KEY]
    assert installs.install_progress(DEFAULT_MODEL_KEY) is None
    assert services.tasks.activity_labels() == ()


def test_an_install_is_a_non_exclusive_app_activity(services: Services) -> None:
    """Installs never lock the tabs, and they are not listed when a project is left."""
    assert services.model_install.start(DEFAULT_MODEL_KEY)

    assert services.tasks.activity_labels(TaskScope.APP) == (f"{DEFAULT_MODEL_KEY} model model download",)
    assert services.tasks.activity_labels(TaskScope.PROJECT) == ()
    assert services.tasks.exclusive_activity == ""


def test_starting_a_running_install_again_keeps_the_one_install(services: Services) -> None:
    installs = services.model_install
    assert installs.start(DEFAULT_MODEL_KEY)
    assert installs.start(DEFAULT_MODEL_KEY)

    assert len(services.tasks.activity_labels()) == 1


def test_several_engines_install_at_once(qtbot, services: Services) -> None:
    installs = services.model_install
    assert installs.start(DEFAULT_MODEL_KEY)
    assert installs.start(ALT_MODEL_KEY)

    qtbot.waitUntil(lambda: installs.install_progress(ALT_MODEL_KEY) == (3, 10))
    qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) == (3, 10))
    assert len(services.tasks.activity_labels()) == 2


def test_a_failed_install_reports_its_error(qtbot, services: Services, analysis_runners) -> None:
    installs = services.model_install
    runner = analysis_runners[DEFAULT_MODEL_KEY]
    runner.error = "example.org answered 503."
    assert installs.start(DEFAULT_MODEL_KEY)

    with qtbot.waitSignal(installs.failed) as failed:
        runner.release.set()

    assert failed.args == [DEFAULT_MODEL_KEY, "example.org answered 503."]
    qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) is None)


def test_a_cancelled_install_ends_without_an_error(qtbot, services: Services) -> None:
    installs = services.model_install
    errors: list[str] = []
    installs.failed.connect(lambda _key, error: errors.append(error))
    assert installs.start(DEFAULT_MODEL_KEY)
    qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) == (3, 10))

    installs.cancel(DEFAULT_MODEL_KEY)

    qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) is None)
    assert errors == []
    assert services.tasks.activity_labels() == ()


def test_invariant_5_an_install_outlives_a_project_switch(qtbot, services: Services, analysis_runners) -> None:
    """Installs belong to no project, so draining the project scope leaves them running."""
    installs = services.model_install
    assert installs.start(DEFAULT_MODEL_KEY)

    services.tasks.drain(TaskScope.PROJECT)
    assert services.tasks.wait_for_writers(TaskScope.PROJECT, 1.0)
    services.tasks.resume(TaskScope.PROJECT)

    qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) == (3, 10))
    with qtbot.waitSignal(installs.changed):
        analysis_runners[DEFAULT_MODEL_KEY].release.set()
    assert installs.install_progress(DEFAULT_MODEL_KEY) is None


def test_invariant_6_quitting_stops_installs_and_waits_for_them(services: Services, analysis_runners) -> None:
    """An install writes model files, so quitting waits for it after draining ends its activity at once."""
    installs = services.model_install
    changed: list[str] = []
    installs.changed.connect(changed.append)
    assert installs.start(DEFAULT_MODEL_KEY)
    assert installs.start(ALT_MODEL_KEY)

    services.tasks.drain()

    assert installs.install_progress(DEFAULT_MODEL_KEY) is None
    assert installs.install_progress(ALT_MODEL_KEY) is None
    assert services.tasks.activity_labels() == ()
    assert changed[-2:] == [DEFAULT_MODEL_KEY, ALT_MODEL_KEY]
    assert services.tasks.wait_for_writers(None, 5.0)
    assert all(r.returned.is_set() for r in analysis_runners.values())
    assert not installs.start(DEFAULT_MODEL_KEY)  # refused while the app scope drains


def test_an_install_started_again_after_a_cancel_survives_the_old_tasks_end(qtbot, services: Services) -> None:
    """A late finished of the cancelled install must not end the new one."""
    installs = services.model_install
    for _ in range(LOOPS):
        assert installs.start(DEFAULT_MODEL_KEY)
        installs.cancel(DEFAULT_MODEL_KEY)
        installs.stop()
        assert installs.start(DEFAULT_MODEL_KEY)
        qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) == (3, 10))
        assert len(services.tasks.activity_labels()) == 1
        installs.cancel(DEFAULT_MODEL_KEY)
        qtbot.waitUntil(lambda: installs.install_progress(DEFAULT_MODEL_KEY) is None)
        qtbot.waitUntil(lambda: services.tasks.running_count() == 0)
