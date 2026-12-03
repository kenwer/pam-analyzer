from dataclasses import replace
from pathlib import Path

import pytest

from pam_analyzer.domain import Project
from pam_analyzer.ui.project_saver import ProjectSaver
from tests.ui.conftest import FlakySave

pytestmark = pytest.mark.usefixtures("short_save_delays")


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project.create(tmp_path / "p")


@pytest.fixture
def saver(project: Project) -> ProjectSaver:
    saver = ProjectSaver()
    saver.reset(project)
    return saver


@pytest.fixture
def failures(saver: ProjectSaver) -> list[str]:
    reported: list[str] = []
    saver.saveFailed.connect(reported.append)
    return reported


def test_a_burst_of_changes_is_written_once(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave
) -> None:
    for conf in (0.3, 0.4, 0.5):
        saver.schedule(replace(project, min_conf=conf))
    assert flaky_save.written == []
    qtbot.waitUntil(lambda: flaky_save.written != [])
    qtbot.wait(50)
    assert flaky_save.written == [0.5]
    assert Project.load(project.folder).min_conf == 0.5


def test_continuous_changes_are_written_by_the_maximum_wait(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave
) -> None:
    # Each change comes before the 20 ms debounce runs out, so only the 200 ms maximum wait writes.
    changes = 0
    while not flaky_save.written:
        changes += 1
        assert changes < 100, "never written"
        saver.schedule(replace(project, min_conf=changes / 100))
        qtbot.wait(5)
    assert changes > 1


def test_a_change_undone_before_the_write_leaves_the_file_alone(
    saver: ProjectSaver, project: Project, flaky_save: FlakySave
) -> None:
    saver.schedule(replace(project, min_conf=0.9))
    saver.schedule(project)
    saver.flush()
    assert flaky_save.attempts == 0


def test_a_locked_file_is_retried_without_an_error(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave, failures: list[str]
) -> None:
    flaky_save.failures = 2
    saver.schedule(replace(project, min_conf=0.4))
    qtbot.waitUntil(lambda: flaky_save.written == [0.4])
    assert failures == []


def test_a_change_during_the_retries_is_written_by_the_next_retry(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave
) -> None:
    flaky_save.failures = 1
    saver.schedule(replace(project, min_conf=0.4))
    qtbot.waitUntil(lambda: flaky_save.failures == 0)
    saver.schedule(replace(project, min_conf=0.5))
    qtbot.waitUntil(lambda: flaky_save.written != [])
    assert flaky_save.written == [0.5]


def test_failing_retries_are_reported_once_until_a_write_succeeds(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave, failures: list[str]
) -> None:
    flaky_save.failures = 99
    saver.schedule(replace(project, min_conf=0.4))
    qtbot.waitUntil(lambda: len(failures) == 1)

    saver.schedule(replace(project, min_conf=0.5))
    qtbot.wait(150)
    assert len(failures) == 1

    flaky_save.failures = 0
    saver.flush()
    assert flaky_save.written == [0.5]
    flaky_save.failures = 99
    saver.schedule(replace(project, min_conf=0.6))
    qtbot.waitUntil(lambda: len(failures) == 2)
    assert failures[0] == "locked by the sync client"


def test_the_first_change_after_a_reported_failure_is_debounced_again(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave, failures: list[str]
) -> None:
    flaky_save.failures = 99
    saver.schedule(replace(project, min_conf=0.4))
    qtbot.waitUntil(lambda: failures != [])
    attempts = flaky_save.attempts
    saver.schedule(replace(project, min_conf=0.5))
    assert flaky_save.attempts == attempts
    qtbot.waitUntil(lambda: flaky_save.attempts > attempts)


def test_a_waiting_flush_retries_a_locked_file(saver: ProjectSaver, project: Project, flaky_save: FlakySave) -> None:
    flaky_save.failures = 3
    saver.schedule(replace(project, min_conf=0.4))
    saver.flush(wait=True)
    assert flaky_save.written == [0.4]


def test_a_waiting_flush_that_keeps_failing_reports_at_once(
    saver: ProjectSaver, project: Project, flaky_save: FlakySave, failures: list[str], caplog
) -> None:
    flaky_save.failures = 999
    saver.schedule(replace(project, min_conf=0.4))
    saver.flush(wait=True)
    assert failures == ["locked by the sync client"]
    assert "locked by the sync client" in caplog.text


def test_a_waiting_flush_gives_up_at_once_on_a_reported_failure(
    qtbot, saver: ProjectSaver, project: Project, flaky_save: FlakySave, failures: list[str]
) -> None:
    """A read-only project must not freeze each project switch for FLUSH_RETRY_S."""
    flaky_save.failures = 999
    saver.schedule(replace(project, min_conf=0.4))
    qtbot.waitUntil(lambda: failures != [])
    attempts = flaky_save.attempts
    saver.flush(wait=True)
    assert flaky_save.attempts == attempts + 1
    assert len(failures) == 1
