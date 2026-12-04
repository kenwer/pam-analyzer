from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import QObject, Signal, Slot

from ..domain import AnalysisRunner, CancelledError
from ..runtime import Activity, Task, TaskContext, TaskRunner, TaskScope


@dataclass(eq=False)
class _Install:
    task: Task
    activity: Activity
    done: int = 0
    total: int = 0  # 0 while queued behind another engine's install


def _install(runner: AnalysisRunner, context: TaskContext) -> None:
    def report(done: int, total: int) -> None:
        context.report((done, total))

    try:
        runner.install_model(report, context.is_cancelled)
    except CancelledError:
        pass


class ModelInstallOrchestrator(QObject):
    """Installs models ahead of a run, at most one install per engine.

    Each install is a writing APP-scope task with a non-exclusive APP
    activity. Installs belong to no project, so they outlive a project
    switch, and several engines can install at once. Only quitting drains
    them.
    """

    changed = Signal(str)  # model key, on progress and when its install ends
    failed = Signal(str, str)  # model key, error message

    def __init__(
        self, tasks: TaskRunner, runners: Mapping[str, AnalysisRunner], parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._runners = runners
        self._installs: dict[str, _Install] = {}

    def start(self, model_key: str) -> bool:
        """Install the engine's model. True if an install runs now, False only while the app quits."""
        if model_key in self._installs:
            return True
        runner = self._runners[model_key]
        activity = self._tasks.begin_activity(
            f"{runner.model_info.name} model download", scope=TaskScope.APP, exclusive=False
        )
        if activity is None:
            return False
        task = self._tasks.start(
            partial(_install, runner), writes=True, scope=TaskScope.APP, key=f"model-install:{model_key}"
        )
        if task is None:
            activity.end()
            return False
        install = _Install(task, activity)
        task.progress.connect(partial(self._on_progress, model_key, install))
        task.failed.connect(partial(self._on_failed, model_key, install))
        task.finished.connect(partial(self._on_finished, model_key, install))
        self._installs[model_key] = install
        self.changed.emit(model_key)
        return True

    def cancel(self, model_key: str) -> None:
        """Ask the engine's install to stop. It ends, and changed is emitted, once the task returns."""
        if (install := self._installs.get(model_key)) is not None:
            install.task.cancel()

    def install_progress(self, model_key: str) -> tuple[int, int] | None:
        """Done and total bytes of the engine's install, None when it is not installing."""
        install = self._installs.get(model_key)
        return None if install is None else (install.done, install.total)

    @Slot(object)
    def on_draining(self, scope: TaskScope) -> None:
        """Connected to TaskRunner.draining. Installs are APP scope, so only quitting stops them."""
        if scope is TaskScope.APP:
            self.stop()

    def stop(self) -> None:
        """Cancel every install and forget it at once, ending its activity."""
        installs, self._installs = self._installs, {}
        for key, install in installs.items():
            install.task.cancel()
            install.activity.end()
            self.changed.emit(key)

    def _current(self, model_key: str, install: _Install) -> bool:
        """False once stop() forgot the install, whose task may still report until it returns."""
        return self._installs.get(model_key) is install

    def _on_progress(self, model_key: str, install: _Install, value: object) -> None:
        if self._current(model_key, install):
            match value:
                case (int() as done, int() as total):
                    install.done, install.total = done, total
                    self.changed.emit(model_key)

    def _on_failed(self, model_key: str, install: _Install, error: str) -> None:
        if self._current(model_key, install):
            self.failed.emit(model_key, error)

    def _on_finished(self, model_key: str, install: _Install) -> None:
        if self._current(model_key, install):
            del self._installs[model_key]
            install.activity.end()
            self.changed.emit(model_key)

