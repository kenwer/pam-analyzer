"""TaskRunner on its real pool. Loop tests repeat each lifecycle, since thread lifetime bugs show up intermittently."""

import logging
import threading
import time

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent

from pam_analyzer.app.services import Services
from pam_analyzer.infrastructure import AudioImporter
from pam_analyzer.runtime import Task, TaskCancelled, TaskContext, TaskRunner, TaskScope
from tests.conftest import SOURCE_RUN_UPDATES, FakeScanner, wait_until_cancelled

LOOPS = 50


class Recorder:
    """Every public signal a task emits, in order."""

    def __init__(self, task: Task | None) -> None:
        assert task is not None
        self.task = task
        self.events: list[tuple[str, object]] = []
        task.progress.connect(lambda v: self.events.append(("progress", v)))
        task.succeeded.connect(lambda v: self.events.append(("succeeded", v)))
        task.failed.connect(lambda m: self.events.append(("failed", m)))
        task.cancelled.connect(lambda: self.events.append(("cancelled", None)))
        task.finished.connect(lambda: self.events.append(("finished", None)))


def _deliver() -> None:
    """Deliver queued relay signals and run deleteLater, which processEvents alone skips outside an event loop."""
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _wait_idle(runner: TaskRunner) -> None:
    deadline = time.monotonic() + 5
    while runner.running_count():
        assert time.monotonic() < deadline, "a task never returned"
        time.sleep(0.005)
    _deliver()


def _blocker(release: threading.Event, started: threading.Event | None = None):
    def fn(_ctx: TaskContext) -> str:
        if started is not None:
            started.set()
        assert release.wait(10)
        return "released"

    return fn


def _until_cancelled(started: threading.Event):
    def fn(ctx: TaskContext) -> str:
        started.set()
        assert wait_until_cancelled(ctx.is_cancelled)
        return "partial"

    return fn


@pytest.fixture
def tasks(services: Services) -> TaskRunner:
    return services.tasks


@pytest.fixture
def single_thread(services: Services) -> TaskRunner:
    """A runner with one pool thread, so a second task queues. The services fixture checks it at teardown."""
    return TaskRunner(services, max_threads=1)


def test_start_emits_progress_then_succeeded_then_finished(qtbot, tasks: TaskRunner) -> None:
    for i in range(LOOPS):

        def fn(ctx: TaskContext, i: int = i) -> int:
            ctx.report(i)
            ctx.report(i + 1)
            return i * 2

        rec = Recorder(tasks.start(fn, writes=i % 2 == 0))
        with qtbot.waitSignal(rec.task.finished):
            pass
        assert rec.events == [("progress", i), ("progress", i + 1), ("succeeded", i * 2), ("finished", None)]
    _wait_idle(tasks)
    assert tasks.findChildren(Task) == []


def test_a_failing_function_emits_failed_then_finished(qtbot, tasks: TaskRunner) -> None:
    def fn(_ctx: TaskContext) -> None:
        raise ValueError("boom")

    for _ in range(LOOPS):
        rec = Recorder(tasks.start(fn, writes=False))
        with qtbot.waitSignal(rec.task.finished):
            pass
        assert rec.events == [("failed", "boom"), ("finished", None)]


def test_cancel_lets_the_function_return_a_partial_result(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS):
        started = threading.Event()
        rec = Recorder(tasks.start(_until_cancelled(started), writes=True))
        assert started.wait(5)  # else cancel takes it off the queue
        rec.task.cancel()
        with qtbot.waitSignal(rec.task.finished):
            pass
        assert rec.events == [("succeeded", "partial"), ("finished", None)]


def test_a_function_raising_task_cancelled_emits_cancelled(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS):
        started = threading.Event()

        def fn(ctx: TaskContext, started: threading.Event = started) -> None:
            started.set()
            wait_until_cancelled(ctx.is_cancelled)
            raise TaskCancelled

        rec = Recorder(tasks.start(fn, writes=False))
        assert started.wait(5)
        rec.task.cancel()
        with qtbot.waitSignal(rec.task.finished):
            pass
        assert rec.events == [("cancelled", None), ("finished", None)]


def test_cancel_before_start_takes_the_task_off_the_queue(qtbot, single_thread: TaskRunner) -> None:
    for _ in range(LOOPS):
        release = threading.Event()
        blocker = Recorder(single_thread.start(_blocker(release), writes=False))
        ran: list[bool] = []
        victim = Recorder(single_thread.start(lambda _ctx, ran=ran: ran.append(True), writes=True))
        assert single_thread.running_count() == 2

        victim.task.cancel()
        victim.task.cancel()

        assert single_thread.running_count() == 1
        assert victim.events == []  # queued, not emitted into the caller
        with qtbot.waitSignal(victim.task.finished):
            pass
        assert victim.events == [("cancelled", None), ("finished", None)]
        release.set()
        with qtbot.waitSignal(blocker.task.finished):
            pass
        assert ran == []
        # finished arrives before the runnable leaves run(), so the next iteration's running_count() could still include it
        _wait_idle(single_thread)


def test_draining_a_task_cancelled_before_start_drops_its_cancelled_signal(single_thread: TaskRunner) -> None:
    for _ in range(LOOPS):
        release = threading.Event()
        single_thread.start(_blocker(release), writes=False)
        victim = Recorder(single_thread.start(lambda _ctx: None, writes=True))
        victim.task.cancel()
        single_thread.drain()
        single_thread.resume()
        release.set()
        _wait_idle(single_thread)
        assert victim.events == []


def test_a_task_with_the_same_key_supersedes_the_running_one(qtbot, tasks: TaskRunner) -> None:
    for i in range(LOOPS):
        old = Recorder(tasks.start(_until_cancelled(threading.Event()), writes=False, key="refresh"))
        new = Recorder(tasks.start(lambda _ctx, i=i: i, writes=False, key="refresh"))
        with qtbot.waitSignal(new.task.finished):
            pass
        _wait_idle(tasks)
        assert old.events == []  # not even finished
        assert new.events == [("succeeded", i), ("finished", None)]


def test_a_superseded_task_that_never_started_never_runs(qtbot, single_thread: TaskRunner) -> None:
    for _ in range(LOOPS):
        release = threading.Event()
        blocker = Recorder(single_thread.start(_blocker(release), writes=False))
        ran: list[str] = []
        old = Recorder(single_thread.start(lambda _ctx, ran=ran: ran.append("old"), writes=False, key="k"))
        new = Recorder(single_thread.start(lambda _ctx, ran=ran: ran.append("new"), writes=False, key="k"))
        release.set()
        with qtbot.waitSignal(new.task.finished):
            pass
        _wait_idle(single_thread)
        assert ran == ["new"]
        assert old.events == []
        assert blocker.events[-1] == ("finished", None)


def test_drain_refuses_the_scope_until_resume(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS):
        with qtbot.waitSignal(tasks.draining) as drained:
            tasks.drain(TaskScope.PROJECT)
        assert drained.args == [TaskScope.PROJECT]
        assert tasks.start(lambda _ctx: None, writes=False) is None
        assert tasks.begin_activity("run", scope=TaskScope.PROJECT, exclusive=True) is None
        app_task = Recorder(tasks.start(lambda _ctx: "app", writes=False, scope=TaskScope.APP))

        tasks.resume(TaskScope.PROJECT)

        rec = Recorder(tasks.start(lambda _ctx: "project", writes=False))
        with qtbot.waitSignals([rec.task.finished, app_task.task.finished]):
            pass
        assert rec.events[0] == ("succeeded", "project")
        assert app_task.events[0] == ("succeeded", "app")


def test_drain_with_no_scope_drains_every_scope(qtbot, tasks: TaskRunner) -> None:
    drained: list[TaskScope] = []
    tasks.draining.connect(drained.append)
    tasks.drain()
    assert drained == [TaskScope.PROJECT, TaskScope.APP]
    assert tasks.start(lambda _ctx: None, writes=False, scope=TaskScope.APP) is None
    tasks.resume()
    rec = Recorder(tasks.start(lambda _ctx: None, writes=False, scope=TaskScope.APP))
    with qtbot.waitSignal(rec.task.finished):
        pass


def test_invariant_5_no_work_leaks_into_next_project(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS):
        release = threading.Event()
        reported = threading.Event()

        def fn(ctx: TaskContext, release: threading.Event = release, reported: threading.Event = reported) -> str:
            ctx.report("early")
            reported.set()
            assert release.wait(10)
            ctx.report("late")
            return "old project's result"

        old = Recorder(tasks.start(fn, writes=True))
        assert reported.wait(5)
        follow_ups: list[Task | None] = []

        def follow_up(_scope: TaskScope, follow_ups: list[Task | None] = follow_ups) -> None:
            follow_ups.append(tasks.start(lambda _ctx: None, writes=False))

        tasks.draining.connect(follow_up)
        tasks.drain(TaskScope.PROJECT)
        tasks.draining.disconnect(follow_up)
        release.set()
        assert tasks.wait_for_writers(TaskScope.PROJECT, 5.0)
        tasks.resume(TaskScope.PROJECT)
        _wait_idle(tasks)

        assert follow_ups == [None]
        # "early" was queued before the drain and is dropped too
        assert old.events == []


def test_invariant_6_writers_are_waited_for_readers_may_be_abandoned(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS):
        release_reader = threading.Event()
        written = threading.Event()

        started = threading.Semaphore(0)

        def writer(ctx: TaskContext, written: threading.Event = written, started: threading.Semaphore = started) -> None:
            started.release()
            time.sleep(0.01)  # cancelled, but a writer finishes what it writes
            written.set()

        reader_started = threading.Event()
        reader = Recorder(tasks.start(_blocker(release_reader, reader_started), writes=False))
        write = Recorder(tasks.start(writer, writes=True))
        assert reader_started.wait(5)
        assert started.acquire(timeout=5)  # both run, so the drain cannot take either off the queue

        tasks.drain()
        assert tasks.wait_for_writers(None, 5.0)

        assert written.is_set()
        assert tasks.running_count() == 1  # the reader keeps its thread
        release_reader.set()
        tasks.resume()
        _wait_idle(tasks)
        assert reader.events == []
        assert write.events == []


def test_invariant_7_wait_for_writers_gives_up_at_the_deadline(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS // 5):  # each iteration waits out the deadline
        release = threading.Event()
        started = threading.Event()
        tasks.start(_blocker(release, started), writes=True)
        assert started.wait(5)
        tasks.drain(TaskScope.PROJECT)

        started = time.monotonic()
        assert not tasks.wait_for_writers(TaskScope.PROJECT, 0.05)
        assert time.monotonic() - started < 2

        release.set()
        assert tasks.wait_for_writers(TaskScope.PROJECT, 5.0)
        tasks.resume(TaskScope.PROJECT)
        _wait_idle(tasks)


def test_wait_for_writers_ignores_other_scopes(tasks: TaskRunner) -> None:
    release = threading.Event()
    tasks.start(_blocker(release), writes=True, scope=TaskScope.APP)
    assert tasks.wait_for_writers(TaskScope.PROJECT, 0.0)
    assert not tasks.wait_for_writers(None, 0.0)
    release.set()
    assert tasks.wait_for_writers(None, 5.0)
    _wait_idle(tasks)


def test_invariant_11_no_task_is_deleted_while_its_runnable_runs(qtbot, tasks: TaskRunner) -> None:
    for _ in range(LOOPS):
        release = threading.Event()
        started = threading.Event()
        task = tasks.start(_blocker(release, started), writes=False)
        assert task is not None
        assert started.wait(5)  # a task drained before it starts is taken off the queue and deleted at once
        tasks.drain(TaskScope.PROJECT)
        tasks.resume(TaskScope.PROJECT)
        _deliver()
        assert shiboken6.isValid(task)

        release.set()
        _wait_idle(tasks)
        assert not shiboken6.isValid(task)


def test_quitting_deletes_services_once_every_task_returned(qtbot) -> None:
    """main()'s tail: drain, wait for writers, then delete while relay signals may still be queued."""
    for _ in range(LOOPS):
        services = Services({}, SOURCE_RUN_UPDATES, AudioImporter(), FakeScanner())
        tasks = services.tasks

        def chatty(ctx: TaskContext) -> int:
            for i in range(20):
                ctx.report(i)
            return 1

        tasks.start(chatty, writes=True)
        tasks.start(chatty, writes=False, scope=TaskScope.APP)
        tasks.drain()
        assert tasks.wait_for_writers(None, 5.0)
        deadline = time.monotonic() + 5
        while tasks.running_count():
            assert time.monotonic() < deadline
            time.sleep(0.001)
        shiboken6.delete(services)
        _deliver()


def test_running_count_counts_queued_tasks(single_thread: TaskRunner) -> None:
    release = threading.Event()
    single_thread.start(_blocker(release), writes=False)
    single_thread.start(lambda _ctx: None, writes=False)
    assert single_thread.running_count() == 2
    release.set()
    _wait_idle(single_thread)
    assert single_thread.running_count() == 0


def test_a_task_waiting_for_a_pool_thread_is_logged(single_thread: TaskRunner, caplog) -> None:
    caplog.set_level(logging.INFO, logger="pam_analyzer.runtime.task_runner")
    release = threading.Event()
    single_thread.start(_blocker(release), writes=False)
    single_thread.start(lambda _ctx: None, writes=False, key="queued")
    assert "all 1 pool threads are busy, task queued waits for one" in caplog.text
    release.set()
    _wait_idle(single_thread)
    assert "task queued waited" in caplog.text
