"""Project on a real TaskRunner: leaving the open project, loading the next one, and the invariants they keep."""

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from pam_analyzer.app.services import Services
from pam_analyzer.domain import ProjectSettings
from pam_analyzer.infrastructure import LegacyProject, ProjectLoadResult, load_legacy
from pam_analyzer.runtime import TaskContext, TaskScope
from pam_analyzer.session import Project
from pam_analyzer.session import project as project_module
from tests.conftest import wait_until_cancelled


@pytest.fixture
def first(tmp_path: Path) -> ProjectSettings:
    return ProjectSettings.create(tmp_path / "first")


@pytest.fixture
def second(tmp_path: Path) -> ProjectSettings:
    return ProjectSettings.create(tmp_path / "second")


@pytest.fixture
def messages(services: Services) -> list[str]:
    posted: list[str] = []
    services.notifier.message.connect(posted.append)
    return posted


@pytest.fixture
def errors(services: Services) -> list[str]:
    posted: list[str] = []

    def record(_title: str, text: str) -> None:
        posted.append(text)

    services.notifier.error.connect(record)
    return posted


@pytest.fixture
def stuck_load(monkeypatch) -> Iterator[threading.Event]:
    """Make every load block, like a scan of a hung drive, until released, then fail."""
    release = threading.Event()

    def load(_folder: Path) -> ProjectLoadResult:
        assert release.wait(10)
        raise OSError("drive released")

    monkeypatch.setattr(project_module, "load_project", load)
    yield release
    release.set()


def _open(qtbot, project: Project, folder: Path) -> None:
    assert project.open(folder)
    assert project.loading
    qtbot.waitSignal(project.stateChanged, timeout=5000).wait()
    assert not project.loading


def _wait_idle(qtbot, services: Services) -> None:
    """Wait for every task to return and deliver what it queued, so a dropped signal had its chance."""
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)
    QCoreApplication.processEvents()


def test_opening_loads_the_folder_and_announces_it(qtbot, services: Services, first: ProjectSettings) -> None:
    project = services.project
    events: list[str] = []
    project.stateChanged.connect(lambda: events.append(f"stateChanged loading={project.loading}"))
    project.opened.connect(lambda: events.append("opened"))
    assert not project.is_open

    _open(qtbot, project, first.folder)

    assert events == ["stateChanged loading=True", "stateChanged loading=False", "opened"]
    assert project.is_open
    assert project.folder == first.folder


def test_a_failed_load_reports_the_folder_and_keeps_the_open_project(
    qtbot, services: Services, first: ProjectSettings, tmp_path: Path, errors: list[str], monkeypatch
) -> None:
    _open(qtbot, services.project, first.folder)

    def load(_folder: Path) -> ProjectLoadResult:
        raise OSError("share unavailable")

    monkeypatch.setattr(project_module, "load_project", load)
    _open(qtbot, services.project, tmp_path / "unplugged")

    assert errors == ["Failed to open unplugged: share unavailable"]
    assert services.project.is_open
    assert services.project.folder == first.folder
    assert services.project.settings is not None and services.project.settings.folder == first.folder


def test_creating_and_closing_leave_the_open_project_first(
    qtbot, services: Services, first: ProjectSettings, tmp_path: Path
) -> None:
    _open(qtbot, services.project, first.folder)
    drained: list[TaskScope] = []
    services.tasks.draining.connect(drained.append)
    created = tmp_path / "created"
    created.mkdir()

    with qtbot.waitSignal(services.project.opened, timeout=0):
        assert services.project.create(created)
    assert services.project.folder == created
    assert services.project.settings is not None and services.project.settings.folder == created

    assert services.project.close()
    assert not services.project.is_open
    assert services.project.folder is None
    assert services.project.settings is None
    assert drained == [TaskScope.PROJECT, TaskScope.PROJECT]


def test_invariant_4_pending_settings_are_written_before_a_load_reads_the_folder(
    qtbot, services: Services, first: ProjectSettings, monkeypatch
) -> None:
    _open(qtbot, services.project, first.folder)
    services.project.edit(min_conf=0.42)
    read: list[float] = []
    load = project_module.load_project

    def recording_load(folder: Path) -> ProjectLoadResult:
        read.append(ProjectSettings.load(folder).min_conf)
        return load(folder)

    monkeypatch.setattr(project_module, "load_project", recording_load)

    _open(qtbot, services.project, first.folder)

    assert read == [0.42]
    assert services.project.settings is not None and services.project.settings.min_conf == 0.42


def test_invariant_4_pending_settings_are_written_before_campaign_files_move(
    qtbot, services: Services, first: ProjectSettings
) -> None:
    _open(qtbot, services.project, first.folder)
    services.project.edit(min_conf=0.42)

    with services.project.moving_files():
        assert ProjectSettings.load(first.folder).min_conf == 0.42


def test_invariant_5_no_work_leaks_into_next_project(
    qtbot, services: Services, first: ProjectSettings, second: ProjectSettings
) -> None:
    tasks = services.tasks
    _open(qtbot, services.project, first.folder)
    started = threading.Event()

    def old_work(context: TaskContext) -> str:
        started.set()
        assert wait_until_cancelled(context.is_cancelled)
        return "old project's result"

    task = tasks.start(old_work, writes=False)
    assert task is not None
    late: list[object] = []
    task.succeeded.connect(late.append)
    task.finished.connect(lambda: late.append("finished"))
    follow_ups: list[object] = []
    tasks.draining.connect(lambda _scope: follow_ups.append(tasks.start(lambda _context: None, writes=False)))
    assert started.wait(5)

    _open(qtbot, services.project, second.folder)
    _wait_idle(qtbot, services)

    assert services.project.folder == second.folder
    assert follow_ups == [None]
    assert late == []


def test_invariant_6_leaving_waits_for_writers_and_abandons_readers(qtbot, services: Services) -> None:
    tasks = services.tasks
    written = threading.Event()
    release = threading.Event()
    writer_started = threading.Event()
    reader_started = threading.Event()

    def write(_context: TaskContext) -> None:
        writer_started.set()
        time.sleep(0.05)  # cancelled, but a writer finishes its write
        written.set()

    def read(_context: TaskContext) -> str:
        reader_started.set()
        assert release.wait(10)
        return "stale"

    tasks.start(write, writes=True)
    reader = tasks.start(read, writes=False)
    assert reader is not None
    results: list[object] = []
    reader.succeeded.connect(results.append)
    assert writer_started.wait(5)
    assert reader_started.wait(5)

    try:
        assert services.project.leave()
        assert written.is_set()
        assert tasks.running_count() == 1  # the reader, abandoned
    finally:
        release.set()
    _wait_idle(qtbot, services)
    assert results == []


def test_invariant_7_leaving_gives_up_on_a_stuck_writer_after_the_deadline(services: Services, monkeypatch) -> None:
    monkeypatch.setattr(project_module, "LEAVE_TIMEOUT_S", 0.2)
    release = threading.Event()
    started = threading.Event()

    def stuck_write(_context: TaskContext) -> None:
        started.set()
        assert release.wait(10)  # ignores the cancel, like a write to a hung mount

    services.tasks.start(stuck_write, writes=True)
    assert started.wait(5)
    try:
        begin = time.monotonic()
        assert services.project.leave()
        assert time.monotonic() - begin < 2
    finally:
        release.set()


def test_invariant_9_one_project_load_at_a_time(
    qtbot,
    services: Services,
    first: ProjectSettings,
    second: ProjectSettings,
    tmp_path: Path,
    stuck_load: threading.Event,
    messages: list[str],
    errors: list[str],
) -> None:
    project = services.project
    assert project.open(first.folder)
    drained: list[TaskScope] = []
    services.tasks.draining.connect(drained.append)

    assert not project.open(second.folder)
    assert not project.create(tmp_path / "third")
    assert not project.close()
    assert not project.leave()

    assert messages == [project_module.LOADING_MESSAGE] * 4
    assert drained == []  # the running load was not touched
    assert not (tmp_path / "third").exists()

    stuck_load.set()
    qtbot.waitUntil(lambda: not project.loading, timeout=5000)
    assert errors == ["Failed to open first: drive released"]
    assert project.open(second.folder)  # the next load is accepted
    qtbot.waitUntil(lambda: not project.loading, timeout=5000)


def _legacy(tmp_path: Path) -> LegacyProject:
    audio_root = tmp_path / "audio"
    (audio_root / "alpha").mkdir(parents=True)
    pamproj = tmp_path / "demo.pamproj"
    root = str(audio_root).replace("\\", "\\\\")
    pamproj.write_text(f'[project]\naudio_recordings_path = "{root}"\n', encoding="utf-8")
    return load_legacy(pamproj)


def test_migrating_a_legacy_project_leaves_the_open_one_then_opens_the_result(
    qtbot, services: Services, first: ProjectSettings, tmp_path: Path
) -> None:
    project = services.project
    _open(qtbot, project, first.folder)
    legacy = _legacy(tmp_path)
    drained: list[TaskScope] = []
    services.tasks.draining.connect(drained.append)

    with qtbot.waitSignal(project.opened, timeout=5000):
        assert project.migrate_legacy(legacy)
        assert project.loading
        assert not project.open(first.folder)  # invariant 9

    assert drained == [TaskScope.PROJECT]
    assert project.folder == legacy.audio_root
    assert (legacy.audio_root / "pam-analyzer.toml").exists()
    assert not project.loading


def test_a_failed_migration_reports_it_and_keeps_the_open_project(
    qtbot, services: Services, first: ProjectSettings, tmp_path: Path, errors: list[str], monkeypatch
) -> None:
    project = services.project
    _open(qtbot, project, first.folder)

    def fail(_legacy: LegacyProject) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(project_module, "migrate", fail)
    assert project.migrate_legacy(_legacy(tmp_path))
    qtbot.waitUntil(lambda: not project.loading, timeout=5000)

    assert errors == ["disk full"]
    assert project.folder == first.folder


def test_invariant_4_pending_detection_edits_are_written_before_a_load_reads_the_folder(
    qtbot, services: Services, first: ProjectSettings
) -> None:
    alpha = first.folder / "alpha"
    alpha.mkdir()
    csv = alpha / "detections-test.csv"
    csv.write_text("Species\r\nRobin\r\n", encoding="utf-8")
    _open(qtbot, services.project, first.folder)
    review = services.project.review
    review.load_campaign(alpha)
    review.store.set_annotation(0, "Verified", "true")
    review.mark_edited()

    _open(qtbot, services.project, first.folder)

    assert "true" in csv.read_text(encoding="utf-8")
