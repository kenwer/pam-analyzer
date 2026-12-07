from functools import partial
from pathlib import Path

import shiboken6
from PySide6.QtCore import Property, QObject, Signal, Slot

from ..domain import SnippetExportResult, SnippetJob
from ..infrastructure import extract_snippets
from ..runtime import Activity, Notifier, Task, TaskContext, TaskRunner, TaskScope

EXPORT_KEY = "snippet-export"
LABEL = "audio snippet export"
REFUSAL_TITLE = "Snippets not exported"


def _export(folder: Path, jobs: tuple[SnippetJob, ...], context: TaskContext) -> SnippetExportResult:
    return extract_snippets(folder, jobs, context.report, context.is_cancelled)


class SnippetExportOrchestrator(QObject):
    """Writes audio snippets on a writing PROJECT task under an exclusive activity.

    Exclusive, so the tab lock keeps an analysis, which holds the libsndfile
    lock for its whole run, from starting meanwhile (invariant 1). A
    cancelled export still reports the snippets it wrote (invariant 8).
    Leaving the project stops it through on_draining.
    """

    busyChanged = Signal(bool)
    progress = Signal(int, int)  # snippets done, total
    exportFinished = Signal(object)  # SnippetExportResult, also after a cancel

    def __init__(self, tasks: TaskRunner, notifier: Notifier, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._notifier = notifier
        self._task: Task | None = None
        self._activity: Activity | None = None
        self._nothing_written = SnippetExportResult(Path(), 0)  # what a failed export reports

    def _get_busy(self) -> bool:
        return self._activity is not None

    busy = Property(bool, _get_busy, notify=busyChanged)

    def start(self, folder: Path, jobs: tuple[SnippetJob, ...]) -> bool:
        """Write the jobs' snippets into folder. False, after posting why, if refused."""
        if self._activity is not None or not jobs:
            return False
        activity = self._tasks.begin_activity(LABEL, scope=TaskScope.PROJECT, exclusive=True)
        if activity is None:
            if running := self._tasks.exclusive_activity:
                self._notifier.post_info(REFUSAL_TITLE, f"Cannot export snippets while the {running} is running.")
            return False
        task = self._tasks.start(partial(_export, folder, jobs), writes=True, scope=TaskScope.PROJECT, key=EXPORT_KEY)
        if task is None:
            activity.end()
            return False
        task.progress.connect(self._on_progress)
        task.succeeded.connect(self._on_succeeded)
        task.failed.connect(self._on_failed)
        task.cancelled.connect(self._on_cancelled)
        self._task = task
        self._activity = activity
        self._nothing_written = SnippetExportResult(folder, len(jobs))
        self.busyChanged.emit(True)
        return True

    def cancel(self) -> None:
        """Ask the export to stop before the next snippet. exportFinished follows once it returns."""
        if self._task is not None:
            self._task.cancel()

    @Slot(object)
    def on_draining(self, scope: TaskScope) -> None:
        """Connected to TaskRunner.draining."""
        if scope is TaskScope.PROJECT:
            self.stop()

    def stop(self) -> None:
        """Cancel the export and forget it at once. No exportFinished follows."""
        task, self._task = self._task, None
        # A drained task is deleted once its function returns, without a finished
        if task is not None and shiboken6.isValid(task):
            task.progress.disconnect(self._on_progress)
            task.succeeded.disconnect(self._on_succeeded)
            task.failed.disconnect(self._on_failed)
            task.cancelled.disconnect(self._on_cancelled)
            task.cancel()
        self._end()

    def _end(self) -> None:
        activity, self._activity = self._activity, None
        if activity is not None:
            activity.end()
            self.busyChanged.emit(False)

    @Slot(object)
    def _on_progress(self, done: int) -> None:
        self.progress.emit(done, self._nothing_written.total)

    @Slot(object)
    def _on_succeeded(self, result: SnippetExportResult) -> None:
        self._task = None
        self._end()
        self.exportFinished.emit(result)

    @Slot(str)
    def _on_failed(self, error: str) -> None:
        # extract_snippets collects every per-snippet error, so only a bug in it lands here
        result = self._nothing_written
        self._on_succeeded(SnippetExportResult(result.folder, result.total, errors=(error,)))

    @Slot()
    def _on_cancelled(self) -> None:
        # Only an export cancelled before it started lands here, extract_snippets returns after that
        result = self._nothing_written
        self._on_succeeded(SnippetExportResult(result.folder, result.total, cancelled=True))
