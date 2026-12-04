"""AnalysisWorker runs a runner on the worker thread and reports one outcome.

The runner takes domain Campaign objects and loads each SpeciesFilter itself,
so the worker's only job is to run it off the UI thread and emit a single
finished(AnalysisRunResult). It handles the runner two ways, both of which
happen in production:
  * The runner returns an AnalysisRunResult (any status), forwarded verbatim.
    This is the normal path, including a per-campaign cancel or failure, where
    the runner's own loop stops and returns a partial outcome.
  * The runner raises, which the worker translates into a matching outcome.
    Setup before the runner's loop (_load_model, file counting) runs outside
    the runner's own try/except, so a model-load failure escapes run() and
    lands here rather than killing the worker thread.
"""

import threading
from pathlib import Path

from pam_analyzer.domain import (
    AnalysisRunResult,
    AnalysisSettings,
    Campaign,
    CampaignRunResult,
    CancelledError,
    FilterMode,
    ProjectSettings,
    RunStatus,
)
from pam_analyzer.infrastructure import audio_io
from pam_analyzer.infrastructure.http_download import DownloadCancelled, DownloadError
from pam_analyzer.workers import AnalysisWorker, ModelDownloadWorker
from tests.conftest import DEFAULT_MODEL_KEY, FAKE_MODEL_INFO


class FakeRunner:
    """Runner stub whose run() enacts `enacts`.

    enacts is either an AnalysisRunResult to return or an Exception to raise.
    Records the kwargs it was called with so a test can check forwarding.
    """

    model_key = DEFAULT_MODEL_KEY
    model_info = FAKE_MODEL_INFO

    def __init__(self, enacts: AnalysisRunResult | Exception, install_raises: type[Exception] | None = None) -> None:
        self.enacts = enacts
        self.install_raises = install_raises
        self.calls: list[dict] = []

    def missing_download_bytes(self) -> int:
        return 0

    def install_model(self, progress, cancelled) -> None:
        progress(1, 2)
        if self.install_raises is not None:
            # A fresh instance per call: a stored one would keep its traceback, and the worker with it, alive
            raise self.install_raises("example.org answered 503.")

    def count_audio_files(self, campaign_dir: Path) -> int:
        return 0

    def available_locales(self) -> list[str]:
        return ["en", "de"]

    def run(self, **kwargs) -> AnalysisRunResult:
        self.calls.append(kwargs)
        if isinstance(self.enacts, Exception):
            raise self.enacts
        return self.enacts


def _worker(runner: FakeRunner, tmp_path: Path, *, preferred_lang: str = "en") -> AnalysisWorker:
    project = ProjectSettings(folder=tmp_path, preferred_species_lang=preferred_lang)
    campaigns = [Campaign(name="X", folder=tmp_path / "X", species_filter_mode=FilterMode.LOCATION)]
    return AnalysisWorker(runner, project, campaigns, AnalysisSettings())


def test_success_emits_finished_and_forwards_preferred_lang(tmp_path: Path, qtbot) -> None:
    outcome = AnalysisRunResult(status=RunStatus.COMPLETED, elapsed=1.5)
    runner = FakeRunner(outcome)
    worker = _worker(runner, tmp_path, preferred_lang="de")

    with qtbot.waitSignal(worker.finished, raising=True) as blocker:
        worker.run()

    assert blocker.args == [outcome]
    # The worker's one piece of real forwarding: the project's preferred language.
    assert runner.calls[0]["preferred_lang"] == "de"


def test_forwards_returned_cancelled_outcome_with_its_campaigns(tmp_path: Path, qtbot) -> None:
    """Normal cancel path: the runner returns a CANCELLED outcome carrying the
    campaigns that finished before the cancel, and the worker forwards it
    unchanged, so the completed work survives the seam.
    """
    done = CampaignRunResult(
        campaign_name="a",
        detections_csv=tmp_path / f"detections-{DEFAULT_MODEL_KEY}.csv",
        detection_count=3,
        wav_count=5,
        aru_count=1,
        elapsed=0.5,
    )
    outcome = AnalysisRunResult(status=RunStatus.CANCELLED, campaigns=(done,))
    worker = _worker(FakeRunner(outcome), tmp_path)

    with qtbot.waitSignal(worker.finished, raising=True) as blocker:
        worker.run()

    assert blocker.args == [outcome]  # forwarded verbatim, campaigns intact


def test_runner_that_raises_cancelled_is_translated(tmp_path: Path, qtbot) -> None:
    """Defensive path: the bundled runner returns a CANCELLED outcome rather
    than raising, so this guards the seam against a different runner (or the
    test fake) that signals cancellation by raising CancelledError.
    """
    worker = _worker(FakeRunner(CancelledError()), tmp_path)

    with qtbot.waitSignal(worker.finished, raising=True) as blocker:
        worker.run()

    assert blocker.args[0].status is RunStatus.CANCELLED


def test_exception_escaping_run_becomes_failed_outcome(tmp_path: Path, qtbot) -> None:
    """A failure that escapes run() uncaught (e.g. _load_model raising, which
    happens before the runner's own try/except) becomes a FAILED outcome with
    the message, instead of a dead worker thread and a stuck UI.
    """
    worker = _worker(FakeRunner(RuntimeError("model failed to load")), tmp_path)

    with qtbot.waitSignal(worker.finished, raising=True) as blocker:
        worker.run()

    outcome = blocker.args[0]
    assert outcome.status is RunStatus.FAILED
    assert "model failed to load" in (outcome.error or "")


def test_download_progress_is_forwarded_before_the_run(tmp_path: Path, qtbot) -> None:
    worker = _worker(FakeRunner(AnalysisRunResult(status=RunStatus.COMPLETED)), tmp_path)

    with qtbot.waitSignal(worker.downloadProgress, raising=True) as blocker:
        worker.run()

    assert blocker.args == [1, 2]


def test_failed_download_fails_the_run_without_running(tmp_path: Path, qtbot) -> None:
    runner = FakeRunner(AnalysisRunResult(status=RunStatus.COMPLETED), DownloadError)
    worker = _worker(runner, tmp_path)

    with qtbot.waitSignal(worker.finished, raising=True) as blocker:
        worker.run()

    outcome = blocker.args[0]
    assert outcome.status is RunStatus.FAILED
    assert outcome.error == "example.org answered 503."
    assert runner.calls == []


def test_cancelled_download_skips_the_run(tmp_path: Path, qtbot) -> None:
    runner = FakeRunner(AnalysisRunResult(status=RunStatus.COMPLETED), DownloadCancelled)
    worker = _worker(runner, tmp_path)

    with qtbot.waitSignal(worker.finished, raising=True) as blocker:
        worker.run()

    assert blocker.args[0].status is RunStatus.CANCELLED
    assert runner.calls == []


def test_model_download_worker_reports_only_a_failure(qtbot) -> None:
    ok = ModelDownloadWorker(FakeRunner(AnalysisRunResult(status=RunStatus.COMPLETED)))
    with qtbot.waitSignal(ok.finished, raising=True) as blocker:
        ok.run()
    assert blocker.args == [DEFAULT_MODEL_KEY, ""]

    cancelled = ModelDownloadWorker(FakeRunner(AnalysisRunResult(status=RunStatus.COMPLETED), DownloadCancelled))
    with qtbot.waitSignal(cancelled.finished, raising=True) as blocker:
        cancelled.run()
    assert blocker.args == [DEFAULT_MODEL_KEY, ""]

    failed = ModelDownloadWorker(FakeRunner(AnalysisRunResult(status=RunStatus.COMPLETED), DownloadError))
    with qtbot.waitSignal(failed.finished, raising=True) as blocker:
        failed.run()
    assert blocker.args[0] == DEFAULT_MODEL_KEY
    assert "503" in blocker.args[1]


def test_invariant_1_the_analysis_run_holds_the_libsndfile_lock(tmp_path: Path, qtbot) -> None:
    """birdnet's own sf.info calls cannot be wrapped, so no audio_io call may run beside the runner."""
    other = threading.Thread(target=audio_io.check_format, args=("FLAC", "PCM_16"))
    blocked_during_run: list[bool] = []

    class LockProbingRunner(FakeRunner):
        def run(self, **kwargs) -> AnalysisRunResult:
            other.start()
            other.join(timeout=0.2)
            blocked_during_run.append(other.is_alive())
            return super().run(**kwargs)

    worker = _worker(LockProbingRunner(AnalysisRunResult(status=RunStatus.COMPLETED)), tmp_path)
    with qtbot.waitSignal(worker.finished, raising=True):
        worker.run()

    other.join(timeout=5)
    assert blocked_during_run == [True]
    assert not other.is_alive()
