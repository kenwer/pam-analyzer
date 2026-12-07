"""AnalysisOrchestrator: one run at a time on a writing PROJECT task, over a FakeRunner at the runner seam."""

import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import (
    AnalysisProgress,
    AnalysisProgressSnapshot,
    AnalysisRunResult,
    Campaign,
    CampaignRunResult,
    CancelledError,
    FilterMode,
    InstallProgress,
    ProjectSettings,
    RunStatus,
)
from pam_analyzer.infrastructure import audio_io
from pam_analyzer.infrastructure.http_download import DownloadCancelled, DownloadError
from pam_analyzer.orchestrators import RunPhase
from pam_analyzer.orchestrators.analysis_orchestrator import (
    CANCELLED_MESSAGE,
    FLUSH_REFUSAL,
    NO_CAMPAIGNS_REFUSAL,
    REFUSAL_TITLE,
)
from pam_analyzer.runtime import TaskScope
from pam_analyzer.session import Project
from tests.conftest import DEFAULT_MODEL_KEY, FakeRunner, wait_until_cancelled

LOOPS = 20
_SNAPSHOT = AnalysisProgressSnapshot("alpha", 1, 1, 1, 2, "analyzing")


class _Runner(FakeRunner):
    """Runs the step a test sets, records each run's arguments and reports install and run progress."""

    def __init__(self) -> None:
        self.result = AnalysisRunResult(status=RunStatus.COMPLETED)
        self.install_raises: type[Exception] | None = None
        # Called with the progress port inside run(). A result it returns replaces self.result.
        self.during_run: Callable[[AnalysisProgress], object] | None = None
        self.calls: list[dict] = []

    def install_model(self, progress, cancelled) -> None:
        progress(1, 2)
        if self.install_raises is not None:
            # A fresh instance per call, a stored one would keep its traceback alive
            raise self.install_raises("example.org answered 503.")

    def run(self, *, campaigns, settings, preferred_lang, progress) -> AnalysisRunResult:
        self.calls.append({"campaigns": campaigns, "preferred_lang": preferred_lang})
        progress.report(_SNAPSHOT)
        if self.during_run is not None:
            outcome = self.during_run(progress)
            if isinstance(outcome, AnalysisRunResult):
                return outcome
        return self.result


@pytest.fixture
def runner() -> _Runner:
    return _Runner()


@pytest.fixture
def analysis_runners(runner: _Runner) -> dict[str, _Runner]:
    return {DEFAULT_MODEL_KEY: runner}


@pytest.fixture
def project(qtbot, services: Services, tmp_path: Path) -> Project:
    """An open project with the campaigns alpha and beta."""
    folder = tmp_path / "proj"
    for name in ("alpha", "beta"):
        Campaign(name=name, folder=folder / name, species_filter_mode=FilterMode.LIST).create()
    ProjectSettings(folder=folder, preferred_species_lang="de").save()
    assert services.project.open(folder)
    qtbot.waitSignal(services.project.stateChanged, timeout=5000).wait()
    assert services.project.is_open
    return services.project


@pytest.fixture
def messages(services: Services) -> list[str]:
    posted: list[str] = []
    services.notifier.message.connect(posted.append)
    return posted


@pytest.fixture
def infos(services: Services) -> list[tuple[str, str]]:
    posted: list[tuple[str, str]] = []
    services.notifier.info.connect(lambda title, text: posted.append((title, text)))
    return posted


@pytest.fixture
def errors(services: Services) -> list[tuple[str, str]]:
    posted: list[tuple[str, str]] = []
    services.notifier.error.connect(lambda title, text: posted.append((title, text)))
    return posted


def _run(qtbot, services: Services, names: tuple[str, ...] = ("alpha",)) -> AnalysisRunResult:
    analysis = services.analysis
    with qtbot.waitSignal(analysis.runFinished, timeout=5000) as blocker:
        assert analysis.start(DEFAULT_MODEL_KEY, names)
        assert analysis.phase is RunPhase.RUNNING
    assert analysis.phase is RunPhase.IDLE
    assert services.tasks.activity_labels() == ()
    return blocker.args[0]


def _write_reviewed_csv(campaign_folder: Path, verified: list[str]) -> Path:
    path = campaign_folder / f"detections-{DEFAULT_MODEL_KEY}.csv"
    rows = "".join(f"{campaign_folder.name},Robin,{v}\r\n" for v in verified)
    path.write_text("Campaign,Species,Verified\r\n" + rows, encoding="utf-8", newline="")
    return path


@pytest.mark.usefixtures("project")
def test_a_run_gets_the_named_campaigns_and_the_project_language(qtbot, services: Services, runner: _Runner) -> None:
    result = _run(qtbot, services, ("beta",))

    assert result == runner.result
    [call] = runner.calls
    assert [c.name for c in call["campaigns"]] == ["beta"]
    assert call["preferred_lang"] == "de"


@pytest.mark.usefixtures("project")
def test_progress_and_install_progress_are_reemitted(qtbot, services: Services) -> None:
    installs: list[InstallProgress] = []
    snapshots: list[AnalysisProgressSnapshot] = []
    services.analysis.installProgress.connect(installs.append)
    services.analysis.progress.connect(snapshots.append)

    _run(qtbot, services)

    assert installs == [InstallProgress(1, 2)]
    assert snapshots == [_SNAPSHOT]


@pytest.mark.usefixtures("project")
def test_a_finished_run_refreshes_the_analysis_inventory(qtbot, services: Services, runner: _Runner) -> None:
    def write_csv(_progress) -> None:
        (services.project.campaigns.campaigns[0].folder / f"detections-{DEFAULT_MODEL_KEY}.csv").write_text(
            "Species,Confidence\nRobin,0.9\n", encoding="utf-8"
        )

    runner.during_run = write_csv
    with qtbot.waitSignal(services.project.inventory.analysisChanged, timeout=5000) as blocker:
        _run(qtbot, services)

    assert len(blocker.args[0].campaigns) == 1


@pytest.mark.usefixtures("project")
def test_the_phase_follows_the_run(qtbot, services: Services, runner: _Runner) -> None:
    phases: list[RunPhase] = []
    services.analysis.phaseChanged.connect(phases.append)
    runner.during_run = lambda progress: (
        AnalysisRunResult(status=RunStatus.CANCELLED) if wait_until_cancelled(progress.is_cancelled) else None
    )
    analysis = services.analysis
    with qtbot.waitSignal(analysis.runFinished, timeout=5000):
        assert analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
        analysis.cancel()
        assert analysis.phase is RunPhase.CANCELLING

    assert phases == [RunPhase.RUNNING, RunPhase.CANCELLING, RunPhase.IDLE]


@pytest.mark.usefixtures("project")
def test_invariant_8_a_cancelled_run_reports_the_campaigns_it_finished(
    qtbot, services: Services, runner: _Runner, tmp_path: Path, messages: list[str]
) -> None:
    done = CampaignRunResult("alpha", tmp_path / "detections.csv", 3, 5, 1, 0.5)

    def until_cancelled(progress) -> AnalysisRunResult:
        assert wait_until_cancelled(progress.is_cancelled)
        return AnalysisRunResult(status=RunStatus.CANCELLED, campaigns=(done,))

    runner.during_run = until_cancelled
    analysis = services.analysis
    with qtbot.waitSignal(analysis.runFinished, timeout=5000) as blocker:
        assert analysis.start(DEFAULT_MODEL_KEY, ("alpha", "beta"))
        analysis.cancel()

    result = blocker.args[0]
    assert result.status is RunStatus.CANCELLED
    assert result.campaigns == (done,)
    assert messages == [CANCELLED_MESSAGE]


@pytest.mark.usefixtures("project")
def test_invariant_1_the_run_holds_the_libsndfile_lock(qtbot, services: Services, runner: _Runner) -> None:
    """birdnet's own sf.info calls cannot be wrapped, so no audio_io call may run beside the runner."""
    blocked_during_run: list[bool] = []
    other = threading.Thread(target=audio_io.check_format, args=("FLAC", "PCM_16"))

    def probe(_progress) -> None:
        other.start()
        other.join(timeout=0.2)
        blocked_during_run.append(other.is_alive())

    runner.during_run = probe
    _run(qtbot, services)

    other.join(timeout=5)
    assert blocked_during_run == [True]
    assert not other.is_alive()


def test_invariant_4_pending_detection_edits_are_written_before_the_run_rewrites_the_csv(
    qtbot, services: Services, project: Project, runner: _Runner
) -> None:
    alpha = services.project.campaigns.campaigns[services.project.campaigns.row_of("alpha")]
    csv = _write_reviewed_csv(alpha.folder, ["", ""])
    with qtbot.waitSignal(project.review.storeChanged):
        project.review.read(alpha.folder.parent)
    project.review.set_annotations([0], "Verified", "true")
    seen: list[str] = []
    runner.during_run = lambda _progress: seen.append(csv.read_text(encoding="utf-8"))

    _run(qtbot, services)

    [text] = seen
    assert ",true" in text


def test_an_annotation_right_after_a_run_is_refused_and_keeps_the_run_rows(
    qtbot, services: Services, project: Project, runner: _Runner
) -> None:
    alpha = services.project.campaigns.campaigns[services.project.campaigns.row_of("alpha")]
    csv = _write_reviewed_csv(alpha.folder, ["", ""])
    with qtbot.waitSignal(project.review.storeChanged):
        project.review.read(alpha.folder.parent)
    runner.during_run = lambda _progress: _write_reviewed_csv(alpha.folder, ["", "", ""])
    refused: list[bool] = []

    def annotate(_result: AnalysisRunResult) -> None:
        try:
            project.review.set_annotations([0], "Verified", "true")
        except ValueError:
            refused.append(True)

    services.analysis.runFinished.connect(annotate)
    with qtbot.waitSignal(project.review.storeChanged, timeout=5000):
        _run(qtbot, services)

    assert refused == [True]
    assert project.review.store.row_count == 3
    assert csv.read_text(encoding="utf-8").count("Robin") == 3


def test_invariant_4_prepare_counts_the_reviews_after_writing_the_pending_edits(
    qtbot, services: Services, project: Project
) -> None:
    alpha = services.project.campaigns.campaigns[services.project.campaigns.row_of("alpha")]
    _write_reviewed_csv(alpha.folder, ["", "false", ""])
    with qtbot.waitSignal(project.review.storeChanged):
        project.review.read(alpha.folder.parent)
    project.review.set_annotations([0], "Verified", "true")

    preparation = services.analysis.prepare(DEFAULT_MODEL_KEY, ("alpha", "beta"))

    assert preparation.refusal == ""
    assert preparation.reviewed == (("alpha", 2),)


@pytest.mark.usefixtures("project")
def test_prepare_and_start_refuse_without_campaigns(services: Services, infos: list[tuple[str, str]]) -> None:
    assert services.analysis.prepare(DEFAULT_MODEL_KEY, ()).refusal == NO_CAMPAIGNS_REFUSAL
    assert not services.analysis.start(DEFAULT_MODEL_KEY, ("gone",))
    assert infos == [(REFUSAL_TITLE, NO_CAMPAIGNS_REFUSAL)] * 2
    assert services.tasks.activity_labels() == ()


def test_prepare_and_start_refuse_while_the_edits_cannot_be_saved(
    services: Services, project: Project, errors: list[tuple[str, str]], monkeypatch
) -> None:
    monkeypatch.setattr(project.review, "flush", lambda **_kwargs: False)

    assert services.analysis.prepare(DEFAULT_MODEL_KEY, ("alpha",)).refusal == FLUSH_REFUSAL
    assert not services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
    assert errors == [(REFUSAL_TITLE, FLUSH_REFUSAL)] * 2
    assert services.analysis.phase is RunPhase.IDLE


@pytest.mark.usefixtures("project")
def test_start_is_refused_while_another_exclusive_activity_runs(services: Services, infos: list[tuple[str, str]]) -> None:
    watcher = services.tasks.begin_activity("SD-card watcher", scope=TaskScope.PROJECT, exclusive=True)
    assert watcher is not None

    assert not services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))

    assert infos == [(REFUSAL_TITLE, f"Cannot start the {DEFAULT_MODEL_KEY} analysis while the SD-card watcher is running.")]
    assert services.analysis.phase is RunPhase.IDLE
    watcher.end()


@pytest.mark.usefixtures("project")
def test_the_run_is_the_exclusive_activity(qtbot, services: Services, runner: _Runner) -> None:
    release = threading.Event()
    runner.during_run = lambda _progress: release.wait(5) and None
    with qtbot.waitSignal(services.analysis.runFinished, timeout=5000):
        assert services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
        assert services.tasks.exclusive_activity == f"{DEFAULT_MODEL_KEY} analysis"
        release.set()


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    ("raised", "status"),
    [(RuntimeError("model failed to load"), RunStatus.FAILED), (CancelledError(), RunStatus.CANCELLED)],
)
def test_a_runner_that_raises_ends_with_a_result(qtbot, services: Services, runner: _Runner, raised, status) -> None:
    def fail(_progress) -> None:
        raise raised

    runner.during_run = fail
    result = _run(qtbot, services)

    assert result.status is status
    if status is RunStatus.FAILED:
        assert result.error == "model failed to load"


@pytest.mark.usefixtures("project")
def test_a_failed_download_fails_the_run_without_running(qtbot, services: Services, runner: _Runner) -> None:
    runner.install_raises = DownloadError

    result = _run(qtbot, services)

    assert result.status is RunStatus.FAILED
    assert result.error == "example.org answered 503."
    assert runner.calls == []


@pytest.mark.usefixtures("project")
def test_a_cancelled_download_skips_the_run(qtbot, services: Services, runner: _Runner) -> None:
    runner.install_raises = DownloadCancelled

    assert _run(qtbot, services).status is RunStatus.CANCELLED
    assert runner.calls == []


@pytest.mark.usefixtures("project")
def test_leaving_the_project_stops_the_run_and_waits_for_it(qtbot, services: Services, runner: _Runner) -> None:
    started, returned = threading.Event(), threading.Event()

    def until_cancelled(progress) -> AnalysisRunResult:
        started.set()
        wait_until_cancelled(progress.is_cancelled)
        returned.set()
        return AnalysisRunResult(status=RunStatus.CANCELLED)

    runner.during_run = until_cancelled
    finished: list[AnalysisRunResult] = []
    services.analysis.runFinished.connect(finished.append)
    assert services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
    # A run still queued when the leave drains is taken off the queue and never writes
    assert started.wait(5)

    assert services.project.leave()

    assert returned.is_set()  # the leave waited for the writing run
    assert services.analysis.phase is RunPhase.IDLE
    assert services.tasks.activity_labels() == ()
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)
    qtbot.wait(20)
    assert finished == []  # the drained run's late result is dropped


@pytest.mark.usefixtures("project", "busy_pool")
def test_a_run_cancelled_before_it_starts_finishes_as_cancelled(
    qtbot, services: Services, runner: _Runner, messages: list[str]
) -> None:
    with qtbot.waitSignal(services.analysis.runFinished, timeout=2000) as blocker:
        assert services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
        services.analysis.cancel()
    assert blocker.args[0] == AnalysisRunResult(status=RunStatus.CANCELLED)
    assert services.analysis.phase is RunPhase.IDLE
    assert services.tasks.activity_labels() == ()
    assert messages == [CANCELLED_MESSAGE]
    assert runner.calls == []


@pytest.mark.usefixtures("project")
def test_start_cancel_and_leave_loop(qtbot, services: Services, runner: _Runner) -> None:
    runner.during_run = lambda progress: (
        AnalysisRunResult(status=RunStatus.CANCELLED) if wait_until_cancelled(progress.is_cancelled) else None
    )
    for i in range(LOOPS):
        assert services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
        if i % 2:
            with qtbot.waitSignal(services.analysis.runFinished, timeout=5000):
                services.analysis.cancel()
        else:
            assert services.project.leave()
        assert services.analysis.phase is RunPhase.IDLE
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)
