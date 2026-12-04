from collections.abc import Mapping

from PySide6.QtCore import QObject

from ..domain import AnalysisRunner
from ..orchestrators import AppUpdateOrchestrator, ModelInstallOrchestrator, UpdateSource
from ..runtime import Notifier, TaskRunner
from ..session import Project


class Services(QObject):
    """Owns every long-lived service as a Qt child, so deleting it deletes them all.

    main() owns it and deletes it after the window. It lives in app/ because
    it holds the orchestrator services too, which runtime/ and session/ must
    not import. As their common owner it also connects them to each other.
    """

    def __init__(
        self,
        analysis_runners: Mapping[str, AnalysisRunner],
        update_source: UpdateSource,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.tasks = TaskRunner(self)
        self.notifier = Notifier(self)
        self.project = Project(self.tasks, self.notifier, self)
        self.model_install = ModelInstallOrchestrator(self.tasks, analysis_runners, self)
        self.app_update = AppUpdateOrchestrator(self.tasks, self.notifier, update_source, self)
        self.tasks.draining.connect(self.model_install.on_draining)
        self.tasks.draining.connect(self.app_update.on_draining)
