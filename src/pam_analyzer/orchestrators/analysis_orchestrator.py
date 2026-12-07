import logging
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial

import shiboken6
from PySide6.QtCore import Property, QObject, Signal, Slot

from ..domain import (
    AnalysisProgressSnapshot,
    AnalysisRunner,
    AnalysisRunResult,
    AnalysisSettings,
    Campaign,
    CancelledError,
    InstallProgress,
    RunStatus,
)
from ..domain import detection_schema as schema
from ..domain.detection_store import annotated_row_count
from ..infrastructure import audio_io
from ..runtime import Activity, Notifier, Task, TaskContext, TaskRunner, TaskScope
from ..session import Project
from .model_install_orchestrator import ModelInstallOrchestrator

_log = logging.getLogger(__name__)

RUN_KEY = "analysis-run"
REFUSAL_TITLE = "Analysis not started"
FLUSH_REFUSAL = "Run again once the detection edits are saved."
NO_CAMPAIGNS_REFUSAL = "No campaigns to run."
CANCELLED_MESSAGE = "Analysis cancelled."


class RunPhase(Enum):
    """IDLE, then RUNNING once a run starts, CANCELLING after cancel(), and IDLE again when it ends."""

    IDLE = auto()
    RUNNING = auto()
    CANCELLING = auto()


@dataclass(frozen=True, slots=True)
class Preparation:
    """What prepare() found. A refusal means the run cannot start, and prepare() posted why."""

    refusal: str = ""
    reviewed: tuple[tuple[str, int], ...] = ()  # (campaign name, reviewed rows) the run would replace


class _ContextProgress:
    """The runner's AnalysisProgress port on the task's context."""

    def __init__(self, context: TaskContext) -> None:
        self._context = context

    def report(self, snapshot: AnalysisProgressSnapshot) -> None:
        self._context.report(snapshot)

    def is_cancelled(self) -> bool:
        return self._context.is_cancelled()


def _run(
    runner: AnalysisRunner,
    campaigns: tuple[Campaign, ...],
    settings: AnalysisSettings,
    preferred_lang: str,
    context: TaskContext,
) -> AnalysisRunResult:
    """Install the runner's missing model files, then run it. Every way it ends is a result."""

    def report_install(done: int, total: int) -> None:
        context.report(InstallProgress(done, total))

    try:
        runner.install_model(report_install, context.is_cancelled)
        # birdnet calls sf.info on its own thread in this process, which audio_io cannot wrap (invariant 1)
        with audio_io.hold_lock("analysis run"):
            return runner.run(
                campaigns=list(campaigns),
                settings=settings,
                preferred_lang=preferred_lang,
                progress=_ContextProgress(context),
            )
    except CancelledError:
        # A cancelled model download. The real runners return a CANCELLED result rather than raising.
        return AnalysisRunResult(status=RunStatus.CANCELLED)
    except Exception as exc:
        # install_model's DownloadError and the runner's setup before its own try/except raise straight out
        _log.error("analysis run failed\n%s", traceback.format_exc())
        return AnalysisRunResult(status=RunStatus.FAILED, error=str(exc) or type(exc).__name__)


class AnalysisOrchestrator(QObject):
    """Runs one analysis at a time on a writing PROJECT task under an exclusive activity.

    The run rewrites detection CSVs, so pending detection edits are written
    before it starts (invariant 4). It holds the libsndfile lock for its whole
    run (invariant 1). A cancelled run still reports the campaigns it finished
    (invariant 8), and every finished run is followed by an analysis
    inventory refresh. Leaving the project stops it through on_draining,
    and the leave waits for its task, which writes.
    """

    phaseChanged = Signal(object)  # RunPhase
    progress = Signal(object)  # AnalysisProgressSnapshot
    installProgress = Signal(object)  # InstallProgress, while the run installs its model
    runFinished = Signal(object)  # AnalysisRunResult, also after a cancel

    def __init__(
        self,
        project: Project,
        tasks: TaskRunner,
        notifier: Notifier,
        model_install: ModelInstallOrchestrator,
        runners: Mapping[str, AnalysisRunner],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._project = project
        self._tasks = tasks
        self._notifier = notifier
        self._model_install = model_install
        self._runners = runners
        self._phase = RunPhase.IDLE
        self._task: Task | None = None
        self._activity: Activity | None = None

    def _get_phase(self) -> RunPhase:
        return self._phase

    phase = Property(object, _get_phase, notify=phaseChanged)

    def prepare(self, model_key: str, campaign_names: tuple[str, ...]) -> Preparation:
        """Write the pending detection edits, then count the reviews a run of model_key would replace.

        Counted after the write, so unsaved edits count too. Only the model's
        own CSV is rewritten, so other models' reviews do not count.
        """
        campaigns = self._campaigns(campaign_names)
        if self._project.settings is None or not campaigns:
            self._notifier.post_info(REFUSAL_TITLE, NO_CAMPAIGNS_REFUSAL)
            return Preparation(refusal=NO_CAMPAIGNS_REFUSAL)
        if not self._project.review.flush(wait=True):
            self._notifier.post_error(REFUSAL_TITLE, FLUSH_REFUSAL)
            return Preparation(refusal=FLUSH_REFUSAL)
        reviewed = tuple(
            (c.name, n)
            for c in campaigns
            if (n := annotated_row_count(schema.campaign_csv_for_model(c.folder, model_key)))
        )
        return Preparation(reviewed=reviewed)

    def start(self, model_key: str, campaign_names: tuple[str, ...]) -> bool:
        """Start a run of model_key over the named campaigns. False, after posting why, if refused."""
        if self._phase is not RunPhase.IDLE:
            return False
        settings = self._project.settings
        campaigns = self._campaigns(campaign_names)
        if settings is None or not campaigns:
            self._notifier.post_info(REFUSAL_TITLE, NO_CAMPAIGNS_REFUSAL)
            return False
        # Again, in case an edit slipped in since prepare()
        if not self._project.review.flush(wait=True):
            self._notifier.post_error(REFUSAL_TITLE, FLUSH_REFUSAL)
            return False
        label = f"{model_key} analysis"
        activity = self._tasks.begin_activity(label, scope=TaskScope.PROJECT, exclusive=True)
        if activity is None:
            if running := self._tasks.exclusive_activity:
                self._notifier.post_info(REFUSAL_TITLE, f"Cannot start the {label} while the {running} is running.")
            return False
        # The run installs the model itself and resumes the partial file, so its Stop cancels the download too
        self._model_install.cancel(model_key)
        fn = partial(
            _run, self._runners[model_key], campaigns, settings.analysis_settings, settings.preferred_species_lang
        )
        task = self._tasks.start(fn, writes=True, scope=TaskScope.PROJECT, key=RUN_KEY)
        if task is None:
            activity.end()
            return False
        task.progress.connect(self._on_progress)
        task.succeeded.connect(self._on_succeeded)
        task.failed.connect(self._on_failed)
        task.cancelled.connect(self._on_cancelled)
        self._task = task
        self._activity = activity
        self._set_phase(RunPhase.RUNNING)
        return True

    def cancel(self) -> None:
        """Ask the run to stop after the current file. runFinished follows once it returns."""
        if self._phase is RunPhase.RUNNING and self._task is not None:
            self._task.cancel()
            self._set_phase(RunPhase.CANCELLING)

    @Slot(object)
    def on_draining(self, scope: TaskScope) -> None:
        """Connected to TaskRunner.draining."""
        if scope is TaskScope.PROJECT:
            self.stop()

    def stop(self) -> None:
        """Cancel the run and forget it at once. No runFinished follows.

        Leaving the project waits for the cancelled task, as it writes.
        """
        task, self._task = self._task, None
        # A drained task is deleted once its function returns, without a finished
        if task is not None and shiboken6.isValid(task):
            task.progress.disconnect(self._on_progress)
            task.succeeded.disconnect(self._on_succeeded)
            task.failed.disconnect(self._on_failed)
            task.cancelled.disconnect(self._on_cancelled)
            task.cancel()
        self._end()

    def _campaigns(self, names: tuple[str, ...]) -> tuple[Campaign, ...]:
        wanted = set(names)
        return tuple(c for c in self._project.campaigns.campaigns if c.name in wanted)

    def _set_phase(self, phase: RunPhase) -> None:
        if phase is not self._phase:
            self._phase = phase
            self.phaseChanged.emit(phase)

    def _end(self) -> None:
        activity, self._activity = self._activity, None
        if activity is not None:
            activity.end()
        self._set_phase(RunPhase.IDLE)

    @Slot(object)
    def _on_progress(self, value: object) -> None:
        if isinstance(value, InstallProgress):
            self.installProgress.emit(value)
        elif isinstance(value, AnalysisProgressSnapshot):
            self.progress.emit(value)

    @Slot(object)
    def _on_succeeded(self, result: AnalysisRunResult) -> None:
        self._task = None
        # Before the tabs unlock, so the rows read before the run can no longer be edited and saved over its CSVs
        if (folder := self._project.folder) is not None:
            self._project.review.read(folder)
        self._end()
        if result.status is RunStatus.CANCELLED:
            self._notifier.post_message(CANCELLED_MESSAGE)
        # Before runFinished, whose receivers may show a modal message that stays up for hours
        self._project.inventory.refresh_analysis()
        self.runFinished.emit(result)

    @Slot(str)
    def _on_failed(self, error: str) -> None:
        # _run turns every exception into a result, so only a bug in it lands here
        self._on_succeeded(AnalysisRunResult(status=RunStatus.FAILED, error=error))

    @Slot()
    def _on_cancelled(self) -> None:
        # Only a run cancelled before it started lands here, _run turns a cancel after that into a result
        self._on_succeeded(AnalysisRunResult(status=RunStatus.CANCELLED))
