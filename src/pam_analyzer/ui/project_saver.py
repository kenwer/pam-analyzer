"""Debounced, retried writes of the open project's pam-analyzer.toml."""

import logging
import time

from PySide6.QtCore import QElapsedTimer, QObject, QTimer, Signal

from ..domain import Project

_log = logging.getLogger(__name__)

DEBOUNCE_MS = 1000
MAX_WAIT_MS = 10_000
# Sync clients such as OneDrive or Dropbox lock the file for a moment while they upload it.
RETRY_DELAYS_MS = (500, 1000, 2000, 4000, 8000)
FLUSH_RETRY_S = 2.0
FLUSH_RETRY_STEP_S = 0.25


class ProjectSaver(QObject):
    """The single writer of the open project's pam-analyzer.toml.

    A private helper of AppState, which decides what is written and when it
    must be flushed.

    schedule() writes the project once changes have paused for DEBOUNCE_MS, and
    at the latest MAX_WAIT_MS after the first unsaved change. A write that would
    leave the file's bytes as they are is skipped. A failed write is retried
    after each of RETRY_DELAYS_MS, then waits for the next change or flush.
    Every failed write is logged.

    Signals
    -------
    saveFailed(str)
        Emitted once per run of failed writes, with the last error. A successful
        write starts a new run.
    """

    saveFailed = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pending: Project | None = None
        self._written: bytes | None = None
        self._retries = 0
        self._reported = False
        self._since_first_change = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.flush)

    def reset(self, project: Project | None) -> None:
        """Drop any pending write and take project as the file's current contents."""
        self._timer.stop()
        self._pending = None
        self._written = project.to_toml() if project is not None else None
        self._retries = 0
        self._reported = False

    def schedule(self, project: Project) -> None:
        """Write project once changes pause. Only the latest scheduled project is written."""
        if self._pending is None:
            self._since_first_change.start()
        self._pending = project
        if self._retries and self._timer.isActive():
            return  # the retry writes the latest project
        remaining = MAX_WAIT_MS - self._since_first_change.elapsed()
        self._timer.start(max(0, min(DEBOUNCE_MS, remaining)))

    def flush(self, *, wait: bool = False) -> None:
        """Write the pending project now.

        Without wait, a failure falls back to the timed retries.

        With wait, a failed write is retried for up to FLUSH_RETRY_S, blocking
        the caller, and a final failure is reported at once. That is for the
        last chance to save, before the project is replaced or the app quits.
        A failure already reported is tried only once, as it outlasted the
        timed retries.
        """
        self._timer.stop()
        if self._pending is None:
            return
        deadline = time.monotonic() + (FLUSH_RETRY_S if wait and not self._reported else 0.0)
        while True:
            try:
                self._write()
                return
            except Exception as exc:
                error = exc
            if time.monotonic() >= deadline:
                break
            time.sleep(FLUSH_RETRY_STEP_S)
        _log.warning("Failed to save the project: %s", error)
        if wait:
            self._report(error)
        else:
            self._retry_later(error)

    def _write(self) -> None:
        assert self._pending is not None
        data = self._pending.to_toml()
        if data != self._written:
            self._pending.save()
            self._written = data
        self._pending = None
        self._retries = 0
        self._reported = False

    def _retry_later(self, error: Exception) -> None:
        if self._retries < len(RETRY_DELAYS_MS):
            self._timer.start(RETRY_DELAYS_MS[self._retries])
            self._retries += 1
            return
        # Out of retries: the next change, debounced again, or a flush starts a new round.
        self._retries = 0
        self._since_first_change.start()
        self._report(error)

    def _report(self, error: Exception) -> None:
        if not self._reported:
            self._reported = True
            self.saveFailed.emit(str(error))
