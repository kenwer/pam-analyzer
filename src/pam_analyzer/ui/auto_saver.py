"""Debounced, retried writes of a file the user edits."""

import logging
import time
import weakref
from collections.abc import Callable

from PySide6.QtCore import QElapsedTimer, QObject, QTimer, Signal

_log = logging.getLogger(__name__)

DEBOUNCE_MS = 1000
MAX_WAIT_MS = 10_000
# Sync clients such as OneDrive or Dropbox lock a file for a moment while they upload it.
RETRY_DELAYS_MS = (500, 1000, 2000, 4000, 8000)
FLUSH_RETRY_S = 2.0
FLUSH_RETRY_STEP_S = 0.25


class AutoSaver(QObject):
    """Decides when to call write, the function that saves the pending changes.

    schedule() marks changes as pending. write runs once changes have paused
    for DEBOUNCE_MS, and at the latest MAX_WAIT_MS after the first pending
    change. A failed write is retried after each of RETRY_DELAYS_MS, then
    waits for the next change or flush. Every failed write is logged.

    write, a method of the owner, must save everything pending, or raise and
    leave it pending.

    Signals
    -------
    saveFailed(str)
        Emitted once per run of failed writes, with the last error. A successful
        write starts a new run.
    """

    saveFailed = Signal(str)

    def __init__(self, write: Callable[[], None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        # Weak, else owner and saver form a cycle that only the garbage collector
        # frees, possibly on a worker thread, which corrupts Qt's timer list.
        self._write = weakref.WeakMethod(write)
        self._pending = False
        self._retries = 0
        self._reported = False
        self._since_first_change = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.flush)

    def schedule(self) -> None:
        """Mark changes as pending and write them once changes pause."""
        if not self._pending:
            self._pending = True
            self._since_first_change.start()
        if self._retries and self._timer.isActive():
            return  # the retry writes the latest changes
        remaining = MAX_WAIT_MS - self._since_first_change.elapsed()
        self._timer.start(max(0, min(DEBOUNCE_MS, remaining)))

    def discard(self) -> None:
        """Forget the pending changes, for when what they belong to was replaced."""
        self._timer.stop()
        self._pending = False
        self._retries = 0
        self._reported = False

    def flush(self, *, wait: bool = False) -> bool:
        """Write the pending changes now, and tell whether nothing is left pending.

        Without wait, a failure falls back to the timed retries.

        With wait, a failed write is retried for up to FLUSH_RETRY_S, blocking
        the caller, and a final failure is reported at once. That is for the
        last chance to save, before what was edited is replaced or the app
        quits. A failure already reported is tried only once, as it outlasted
        the timed retries.
        """
        self._timer.stop()
        if not self._pending:
            return True
        deadline = time.monotonic() + (FLUSH_RETRY_S if wait and not self._reported else 0.0)
        while True:
            if (write := self._write()) is None:
                return False  # the owner is being deleted
            try:
                write()
            except Exception as exc:
                # Only the text: the exception's traceback would keep the caller's frames alive.
                error = str(exc)
            else:
                self._pending = False
                self._retries = 0
                self._reported = False
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(FLUSH_RETRY_STEP_S)
        _log.warning("Failed to save: %s", error)
        if wait:
            self._report(error)
        else:
            self._retry_later(error)
        return False

    def _retry_later(self, error: str) -> None:
        if self._retries < len(RETRY_DELAYS_MS):
            self._timer.start(RETRY_DELAYS_MS[self._retries])
            self._retries += 1
            return
        # Out of retries: the next change, debounced again, or a flush starts a new round.
        self._retries = 0
        self._since_first_change.start()
        self._report(error)

    def _report(self, error: str) -> None:
        if not self._reported:
            self._reported = True
            self.saveFailed.emit(error)
