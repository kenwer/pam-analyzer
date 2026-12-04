import logging
import threading
import time
import traceback
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto

import shiboken6
from PySide6.QtCore import Property, QObject, QRunnable, Qt, QThreadPool, Signal, Slot

from .activity import Activity
from .task import Task, TaskCancelled, TaskContext
from .task_scope import TaskScope

_log = logging.getLogger(__name__)

# The most tasks that legitimately run at once is about nine: an analysis, an
# install per engine, an update download, an inventory refresh, a project
# load, an SD poll and a card listing or copy. Readers abandoned on a hung
# network mount keep their thread until the mount answers, so the pool leaves
# room for a few of those on top. Idle pool threads expire after 30 s, so the
# headroom costs nothing while unused.
MAX_THREADS = 16


class _Outcome(Enum):
    SUCCEEDED = auto()
    FAILED = auto()
    CANCELLED = auto()


class _Counters:
    """Runnables not yet returned, counted from start() so a queued task counts too. Thread-safe."""

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.total = 0
        self.writers = dict.fromkeys(TaskScope, 0)

    def add(self, scope: TaskScope, writes: bool) -> None:
        with self.changed:
            self.total += 1
            self.writers[scope] += writes

    def remove(self, scope: TaskScope, writes: bool) -> None:
        with self.changed:
            self.total -= 1
            self.writers[scope] -= writes
            self.changed.notify_all()


@dataclass(eq=False)
class _Control:
    """What the UI thread and the runnable share. The lock orders a cancel against the start of run()."""

    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    started: bool = False
    taken: bool = False


class _Relay(QObject):
    """The only QObject a runnable emits to. Lives on the UI thread, tags carry task id and generation."""

    progressed = Signal(int, int, object)
    done = Signal(int, int, object, object)  # id, generation, _Outcome, payload


class _Runnable(QRunnable):
    """Runs one task function. It never touches the Task, so deleting the Task cannot race with it."""

    def __init__(
        self,
        fn: Callable[[TaskContext], object],
        name: str,
        task_id: int,
        generation: int,
        scope: TaskScope,
        writes: bool,
        control: _Control,
        relay: _Relay,
        counters: _Counters,
        queued_at: float | None,
    ) -> None:
        super().__init__()
        self._fn = fn
        self._name = name
        self._id = task_id
        self._generation = generation
        self._scope = scope
        self._writes = writes
        self._control = control
        self._relay = relay
        self._counters = counters
        self._queued_at = queued_at

    def run(self) -> None:
        try:
            with self._control.lock:
                self._control.started = True
            if self._queued_at is not None:
                _log.info("task %s waited %.1f s for a free pool thread", self._name, time.monotonic() - self._queued_at)
            context = TaskContext(self._control.cancel_event, self._report)
            try:
                outcome, payload = _Outcome.SUCCEEDED, self._fn(context)
            except TaskCancelled:
                outcome, payload = _Outcome.CANCELLED, None
            except Exception as exc:
                # A string, never the exception, whose traceback would keep this frame and its QObjects alive
                _log.error("task %s failed\n%s", self._name, traceback.format_exc())
                outcome, payload = _Outcome.FAILED, str(exc) or type(exc).__name__
            self._relay.done.emit(self._id, self._generation, outcome, payload)
        finally:
            self._counters.remove(self._scope, self._writes)

    def _report(self, value: object) -> None:
        self._relay.progressed.emit(self._id, self._generation, value)


@dataclass(eq=False)
class _Record:
    task: Task
    runnable: _Runnable  # only touched while the control lock says it has not started
    control: _Control
    generation: int
    current: bool = True  # False once superseded or drained


class TaskRunner(QObject):
    """Runs functions off the UI thread and knows what is running.

    Each function runs in a QRunnable on a private QThreadPool and only ever
    emits to one relay QObject, tagged with its task id and its scope's
    generation. The relay re-emits the public Task signals on the UI thread
    only while the task is current, since Qt cannot take back events it has
    already queued. A Task is deleted once its runnable has emitted its last
    signal, and the runnable never references the Task (invariant 11).

    The pool is a child, and deleting it waits for every runnable. main()
    therefore skips Qt teardown while running_count() is not 0.
    """

    tasksChanged = Signal()
    activitiesChanged = Signal()
    draining = Signal(object)  # TaskScope: stop your activities in this scope now

    def __init__(self, parent: QObject | None = None, *, max_threads: int = MAX_THREADS) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max_threads)
        self._relay = _Relay(self)
        # Queued even for emissions on the UI thread, so cancel() never emits into its caller
        self._relay.progressed.connect(self._on_progressed, Qt.ConnectionType.QueuedConnection)
        self._relay.done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        self._counters = _Counters()
        self._records: dict[int, _Record] = {}
        self._next_id = 0
        self._generation = dict.fromkeys(TaskScope, 0)
        self._draining: set[TaskScope] = set()
        self._activities: list[Activity] = []

    def start(
        self,
        fn: Callable[[TaskContext], object],
        *,
        writes: bool,
        scope: TaskScope = TaskScope.PROJECT,
        key: str | None = None,
    ) -> Task | None:
        """Run fn(context) on the pool. None while the scope drains.

        writes False lets a switch or quit abandon the task. A new task with
        the key of a running one supersedes it: the old one is cancelled and
        emits nothing further.
        """
        if scope in self._draining:
            return None
        if key is not None:
            for record in list(self._records.values()):
                if record.current and record.task.key == key:
                    self._retire(record)
        self._next_id += 1
        task_id = self._next_id
        name = key or getattr(fn, "__qualname__", repr(fn))
        task = Task(
            task_id, name, writes=writes, scope=scope, key=key, cancel=weakref.WeakMethod(self._cancel), parent=self
        )
        queued_at = None
        if self._pool.activeThreadCount() >= self._pool.maxThreadCount():
            queued_at = time.monotonic()
            _log.warning("all %d pool threads are busy, task %s waits for one", self._pool.maxThreadCount(), name)
        control = _Control()
        generation = self._generation[scope]
        runnable = _Runnable(
            fn, name, task_id, generation, scope, writes, control, self._relay, self._counters, queued_at
        )
        self._records[task_id] = _Record(task, runnable, control, generation)
        self._counters.add(scope, writes)
        self._pool.start(runnable)
        self.tasksChanged.emit()
        return task

    def begin_activity(self, label: str, *, scope: TaskScope, exclusive: bool) -> Activity | None:
        """Register an activity. None while the scope drains, or if exclusive and another exclusive one exists.

        Exclusivity is app-wide whatever the scope, because the tab lock is.
        """
        if scope in self._draining:
            return None
        if exclusive and self._exclusive() is not None:
            return None
        activity = Activity(label, scope, exclusive, weakref.WeakMethod(self._end_activity))
        self._activities.append(activity)
        self.activitiesChanged.emit()
        return activity

    def _exclusive(self) -> Activity | None:
        return next((a for a in self._activities if a.exclusive), None)

    def _exclusive_label(self) -> str:
        activity = self._exclusive()
        return activity.label if activity is not None else ""

    exclusive_activity = Property(str, _exclusive_label, notify=activitiesChanged)  # its label, "" if none

    def activity_labels(self, scope: TaskScope | None = None) -> tuple[str, ...]:
        """Labels of the running activities in begin order, all scopes for None."""
        return tuple(a.label for a in self._activities if scope is None or a.scope is scope)

    def drain(self, scope: TaskScope | None = None) -> None:
        """Cancel the scope's tasks, refuse new ones, drop their late signals and emit draining.

        start() and begin_activity() return None for the scope until resume().
        """
        scopes = _scopes(scope)
        for s in scopes:
            self._draining.add(s)
            self._generation[s] += 1
        for record in list(self._records.values()):
            if record.current and record.task.scope in scopes:
                self._retire(record)
        for s in scopes:
            self.draining.emit(s)
        self.tasksChanged.emit()

    def resume(self, scope: TaskScope | None = None) -> None:
        self._draining.difference_update(_scopes(scope))

    def wait_for_writers(self, scope: TaskScope | None, timeout_s: float) -> bool:
        """Block until the scope's writing tasks have returned or timeout_s passes. True if they all returned.

        Read-only tasks are not waited for. No events are processed, so no
        slot runs while it waits.
        """
        scopes = _scopes(scope)
        counters = self._counters
        with counters.changed:
            done = counters.changed.wait_for(lambda: not any(counters.writers[s] for s in scopes), timeout_s)
            left = sum(counters.writers[s] for s in scopes)
        if not done:
            _log.warning("gave up waiting after %.1f s with %d writing tasks still running", timeout_s, left)
        return done

    def running_count(self) -> int:
        """Tasks whose function has not returned, queued ones included. Thread-safe."""
        with self._counters.changed:
            return self._counters.total

    def _cancel(self, task: Task) -> None:
        record = self._records.get(task.task_id)
        if record is not None and record.current:
            self._stop(record)

    def _retire(self, record: _Record) -> None:
        """Supersede or drain: the task emits nothing further."""
        record.current = False
        self._stop(record)

    def _stop(self, record: _Record) -> None:
        control = record.control
        control.cancel_event.set()
        with control.lock:
            if control.started or control.taken or not self._pool.tryTake(record.runnable):
                return
            control.taken = True
        task = record.task
        self._counters.remove(task.scope, task.writes)
        # tryTake handed the runnable back to us
        shiboken6.delete(record.runnable)
        if record.current:
            self._relay.done.emit(task.task_id, record.generation, _Outcome.CANCELLED, None)
        else:
            del self._records[task.task_id]
            task.deleteLater()
            self.tasksChanged.emit()

    def _is_current(self, record: _Record, generation: int) -> bool:
        return record.current and generation == self._generation[record.task.scope]

    @Slot(int, int, object)
    def _on_progressed(self, task_id: int, generation: int, value: object) -> None:
        record = self._records.get(task_id)
        if record is not None and self._is_current(record, generation):
            record.task.progress.emit(value)

    @Slot(int, int, object, object)
    def _on_done(self, task_id: int, generation: int, outcome: _Outcome, payload: object) -> None:
        record = self._records.pop(task_id, None)
        if record is None:
            return
        task = record.task
        if self._is_current(record, generation):
            if outcome is _Outcome.SUCCEEDED:
                task.succeeded.emit(payload)
            elif outcome is _Outcome.FAILED:
                task.failed.emit(payload)
            else:
                task.cancelled.emit()
            # A slot above may have drained the scope
            if self._is_current(record, generation):
                task.finished.emit()
        task.deleteLater()
        self.tasksChanged.emit()

    def _end_activity(self, activity: Activity) -> None:
        self._activities.remove(activity)
        self.activitiesChanged.emit()


def _scopes(scope: TaskScope | None) -> tuple[TaskScope, ...]:
    return tuple(TaskScope) if scope is None else (scope,)
