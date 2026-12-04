import threading
import weakref
from collections.abc import Callable

from PySide6.QtCore import QObject, Signal, Slot

from .task_scope import TaskScope


class TaskCancelled(Exception):
    """Raised inside a task function to end it without a result."""


class TaskContext:
    """Handed to the task function on its pool thread. Plain Python, no Qt."""

    def __init__(self, cancel_event: threading.Event, report: Callable[[object], None]) -> None:
        self._cancel_event = cancel_event
        self._report = report

    def report(self, value: object) -> None:
        """Emit value as Task.progress on the UI thread."""
        self._report(value)

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()


class Task(QObject):
    """One function call that TaskRunner runs on its pool. Only TaskRunner creates and deletes it.

    Every signal is queued to the UI thread, so a caller that connects right
    after TaskRunner.start() returns misses none. finished comes last and
    exactly once. A superseded or drained task emits nothing further, not
    even finished. Do not keep the task past finished, TaskRunner deletes it.
    """

    progress = Signal(object)  # a value the function passed to TaskContext.report
    succeeded = Signal(object)  # whatever the function returned, also after a cancel
    failed = Signal(str)
    cancelled = Signal()  # only when the function raised TaskCancelled or never started
    finished = Signal()

    def __init__(
        self,
        task_id: int,
        name: str,
        *,
        writes: bool,
        scope: TaskScope,
        key: str | None,
        cancel: weakref.WeakMethod[Callable[[Task], None]],
        parent: QObject,
    ) -> None:
        super().__init__(parent)
        self.task_id = task_id
        self.name = name
        self.writes = writes
        self.scope = scope
        self.key = key
        # Weak, as the runner is the parent and a strong ref back would make a cycle only the GC frees
        self._cancel = cancel

    @Slot()
    def cancel(self) -> None:
        """Ask the function to stop. A task that has not started yet never runs."""
        if (cancel := self._cancel()) is not None:
            cancel(self)
