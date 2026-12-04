from PySide6.QtCore import QObject

from ..runtime import Notifier, TaskRunner


class Services(QObject):
    """Owns every long-lived service as a Qt child, so deleting it deletes them all.

    main() owns it and deletes it after the window. It lives in app/ because
    it will hold the session and orchestrator services too, which runtime/
    must not import.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.tasks = TaskRunner(self)
        self.notifier = Notifier(self)
