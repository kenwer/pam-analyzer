"""The detections under review and the saving of their edits."""

from collections.abc import Generator, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, Signal, Slot

from ..domain import DetectionStore
from ..domain.detection_store import annotated_row_count
from ..runtime import Notifier, TaskRunner
from .auto_saver import AutoSaver

READ_KEY = "detections"


class ReviewSession(QObject):
    """The loaded DetectionStore and the single writer of its edits.

    Owned by Project. The store holds every campaign of the project, read
    off the UI thread, and the Detections panel shows it. Every annotation edit
    goes through set_annotations(). Nothing else changes the store or writes
    its CSVs. Every replacement of the store first saves the edits of the
    one it replaces, and edits that still fail are lost, after being reported
    through the Notifier.

    Edits are refused while a read is pending, so a store that is read never
    misses an edit and is always adopted.
    """

    storeChanged = Signal()
    readingChanged = Signal(bool)

    def __init__(self, notifier: Notifier, tasks: TaskRunner, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._notifier = notifier
        self._tasks = tasks
        self._store = DetectionStore.empty()
        # The folder of the running read(), None while no read is wanted
        self._reading: Path | None = None
        self._awaiting_load = False
        self._saver = AutoSaver(self._write, self)
        self._saver.saveFailed.connect(self._on_save_failed)

    @property
    def store(self) -> DetectionStore:
        return self._store

    @property
    def reading(self) -> bool:
        """Whether a read is pending, during which edits are refused."""
        return self._reading is not None or self._awaiting_load

    def holds(self, folder: Path) -> bool:
        """Whether the store holds the detections of every campaign in the project folder."""
        return self._store.source == folder

    def read(self, project_folder: Path) -> None:
        """Save the pending edits, then read every campaign on a read-only task into the store.

        Edits are refused until the read lands or fails. A replacement of the
        store drops the read.
        """
        self._saver.flush(wait=True)
        task = self._tasks.start(lambda _context: DetectionStore.load_combined(project_folder), writes=False, key=READ_KEY)
        if task is None:
            return  # the project is being left
        task.succeeded.connect(self._on_read)
        task.failed.connect(self._on_read_failed)
        self._set_reading(project_folder, self._awaiting_load)

    def await_load(self) -> None:
        """Save the pending edits and refuse new ones until adopt(), as a project load reads the store.

        Only adopt() or restart_dropped() ends this. A read or clear() meanwhile
        keeps edits refused, as the store the load read replaces theirs.
        """
        self._saver.flush(wait=True)
        self._set_reading(self._reading, awaiting_load=True)

    def restart_dropped(self) -> None:
        """Accept edits again and restart a read that leaving the project dropped, after a failed switch."""
        folder = self._reading
        self._set_reading(None, awaiting_load=False)
        if folder is not None:
            self.read(folder)

    def adopt(self, store: DetectionStore) -> None:
        """Make store, read by a project load while edits were refused, the loaded one, and accept edits again."""
        self._replace(store, ends_load=True)

    def clear(self) -> None:
        self._replace(DetectionStore.empty())

    def set_annotations(self, row_ids: Sequence[int], column: str, value: str) -> None:
        """Set an annotation column on the store's rows and save once edits pause.

        Raises ValueError, with nothing changed, for a column or value the
        store rejects, and while a read is pending.
        """
        if self.reading:
            raise ValueError("Detections are being read")
        self._store.set_annotations(row_ids, column, value)
        self._saver.schedule()

    def flush(self, *, wait: bool = False, quiet: bool = False) -> bool:
        """Write the pending edits now, and tell whether all are saved. See AutoSaver.flush.

        quiet only logs a failure, for when a reported error could no longer be read.
        """
        with QSignalBlocker(self._saver) if quiet else nullcontext():
            return self._saver.flush(wait=wait)

    def flush_and_discard(self) -> None:
        """Write the pending edits now and forget any that still fail, as the project is left."""
        self._saver.flush(wait=True)
        self._saver.discard()

    def reviewed_rows(self, csv: Path) -> int:
        """Rows of the detection CSV with a review, unsaved edits included, as they are written first.

        A failed write is reported, and its edits are missing from the count.
        """
        self.flush(wait=True)
        return annotated_row_count(csv)

    @contextmanager
    def moving_files(self) -> Generator[None]:
        """Save the edits before the block moves or deletes the store's files, then drop the store.

        A block that raises moved nothing, so the store stays as it is.
        """
        self._saver.flush(wait=True)
        yield
        # Saving to the old paths would recreate the moved folders.
        self._saver.discard()
        self.clear()

    def _replace(self, store: DetectionStore, *, ends_load: bool = False) -> None:
        self._saver.flush(wait=True)
        self._saver.discard()
        self._store = store
        self._set_reading(None, awaiting_load=self._awaiting_load and not ends_load)
        self.storeChanged.emit()
        if store.unreadable:
            self._notifier.post_error("Could not load detections", "\n".join(store.unreadable))

    def _set_reading(self, folder: Path | None, awaiting_load: bool) -> None:
        was = self.reading
        self._reading, self._awaiting_load = folder, awaiting_load
        if self.reading != was:
            self.readingChanged.emit(self.reading)

    @Slot(object)
    def _on_read(self, store: DetectionStore) -> None:
        if self._reading is not None:
            self._replace(store)

    @Slot(str)
    def _on_read_failed(self, error: str) -> None:
        if self._reading is not None:
            self._notifier.post_error("Could not load detections", error)
            self.clear()

    def _on_save_failed(self, error: str) -> None:
        self._notifier.post_error("Could not save detection edits", error)

    def _write(self) -> None:
        # Each owning file is rewritten with all of its rows, including the ones
        # the table's filters hide.
        if saved := self._store.save_dirty():
            self._notifier.post_message(f"Saved {saved} edited detection(s).")
