"""SnippetExportOrchestrator: snippet exports on a writing PROJECT task under an exclusive activity."""

import threading
from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import SnippetExportResult, SnippetJob
from pam_analyzer.runtime import TaskScope

_EXTRACT = "pam_analyzer.infrastructure.audio_extractor.extract_snippet"


def _jobs(folder: Path, count: int) -> tuple[SnippetJob, ...]:
    source = folder / "rec.wav"
    source.write_bytes(b"")  # presence check only, the extractor is stubbed
    return tuple(SnippetJob(source, i, i + 1.0, folder / f"{i}.flac", "rec.wav") for i in range(count))


class _Paused:
    """An extractor that pauses on its nth call until released."""

    def __init__(self, nth: int) -> None:
        self.nth = nth
        self.calls = 0
        self.reached = threading.Event()
        self.release = threading.Event()

    def __call__(self, *_args) -> None:
        self.calls += 1
        if self.calls == self.nth:
            self.reached.set()
            assert self.release.wait(5)


def test_an_export_reports_progress_and_its_result(qtbot, services: Services, tmp_path: Path, monkeypatch) -> None:
    written: list[Path] = []
    monkeypatch.setattr(_EXTRACT, lambda _src, _start, _end, dst: written.append(dst))
    progress: list[tuple[int, int]] = []
    services.snippet_export.progress.connect(lambda done, total: progress.append((done, total)))
    jobs = _jobs(tmp_path, 3)

    with qtbot.waitSignal(services.snippet_export.exportFinished) as finished:
        assert services.snippet_export.start(tmp_path, jobs)

    assert finished.args == [SnippetExportResult(tmp_path, 3, exported=3)]
    assert written == [job.target for job in jobs]
    assert progress == [(0, 3), (1, 3), (2, 3)]
    assert not services.snippet_export.busy


def test_an_export_is_an_exclusive_project_activity(services: Services, tmp_path: Path, monkeypatch) -> None:
    paused = _Paused(1)
    monkeypatch.setattr(_EXTRACT, paused)
    assert services.snippet_export.start(tmp_path, _jobs(tmp_path, 2))
    try:
        assert services.snippet_export.busy
        assert services.tasks.activity_labels(TaskScope.PROJECT) == ("audio snippet export",)
        assert services.tasks.exclusive_activity == "audio snippet export"
        assert not services.snippet_export.start(tmp_path, _jobs(tmp_path, 1))
    finally:
        paused.release.set()


def test_an_export_is_refused_while_another_exclusive_activity_runs(
    services: Services, tmp_path: Path
) -> None:
    infos: list[tuple[str, str]] = []
    services.notifier.info.connect(lambda title, text: infos.append((title, text)))
    activity = services.tasks.begin_activity("BirdNET analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert activity is not None

    assert not services.snippet_export.start(tmp_path, _jobs(tmp_path, 1))

    assert infos == [("Snippets not exported", "Cannot export snippets while the BirdNET analysis is running.")]
    activity.end()


def test_invariant_8_a_cancelled_export_reports_the_snippets_it_wrote(
    qtbot, services: Services, tmp_path: Path, monkeypatch
) -> None:
    paused = _Paused(2)
    monkeypatch.setattr(_EXTRACT, paused)
    assert services.snippet_export.start(tmp_path, _jobs(tmp_path, 4))
    qtbot.waitUntil(paused.reached.is_set)

    with qtbot.waitSignal(services.snippet_export.exportFinished) as finished:
        services.snippet_export.cancel()
        paused.release.set()

    [result] = finished.args
    assert (result.exported, result.cancelled, paused.calls) == (2, True, 2)


@pytest.mark.usefixtures("busy_pool")
def test_an_export_cancelled_before_it_starts_finishes_as_cancelled(
    qtbot, services: Services, tmp_path: Path, monkeypatch
) -> None:
    written: list[Path] = []
    monkeypatch.setattr(_EXTRACT, lambda _src, _start, _end, dst: written.append(dst))

    with qtbot.waitSignal(services.snippet_export.exportFinished, timeout=2000) as finished:
        assert services.snippet_export.start(tmp_path, _jobs(tmp_path, 2))
        services.snippet_export.cancel()

    assert finished.args == [SnippetExportResult(tmp_path, 2, cancelled=True)]
    assert not services.snippet_export.busy
    assert written == []


@pytest.mark.parametrize("leave", ["drain", "stop"])
def test_invariant_5_a_stopped_export_reports_nothing(
    qtbot, services: Services, tmp_path: Path, monkeypatch, leave: str
) -> None:
    paused = _Paused(1)
    monkeypatch.setattr(_EXTRACT, paused)
    finished: list[object] = []
    services.snippet_export.exportFinished.connect(finished.append)
    assert services.snippet_export.start(tmp_path, _jobs(tmp_path, 3))
    qtbot.waitUntil(paused.reached.is_set)

    if leave == "drain":
        services.tasks.drain(TaskScope.PROJECT)
    else:
        services.snippet_export.stop()
    paused.release.set()

    assert not services.snippet_export.busy
    assert services.tasks.activity_labels() == ()
    assert services.tasks.wait_for_writers(TaskScope.PROJECT, 5)
    qtbot.wait(50)
    assert finished == []
    services.tasks.resume(TaskScope.PROJECT)


def test_invariant_6_leaving_the_project_waits_for_the_export(services: Services, tmp_path: Path, monkeypatch) -> None:
    paused = _Paused(1)
    monkeypatch.setattr(_EXTRACT, paused)
    assert services.snippet_export.start(tmp_path, _jobs(tmp_path, 2))
    assert paused.reached.wait(5)

    services.tasks.drain(TaskScope.PROJECT)
    assert not services.tasks.wait_for_writers(TaskScope.PROJECT, 0.05)  # a writer, so it is waited for
    paused.release.set()
    assert services.tasks.wait_for_writers(TaskScope.PROJECT, 5)
    services.tasks.resume(TaskScope.PROJECT)
