"""The detections under review and the saving of their edits."""

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, Signal

from ..domain import DetectionStore
from ..domain.detection_store import annotated_row_count
from ..runtime import Notifier
from .auto_saver import AutoSaver


class ReviewSession(QObject):
    """The loaded DetectionStore and the single writer of its edits.

    Owned by Project. The Examine panel chooses what is loaded and shows the
    store, and every annotation edit goes through set_annotations(). Nothing
    else changes the store or writes its CSVs. Every replacement of the store first saves the edits of the
    one it replaces, and edits that still fail are lost, after being reported
    through the Notifier.
    """

    storeChanged = Signal()

    def __init__(self, notifier: Notifier, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._notifier = notifier
        self._store = DetectionStore.empty()
        self._saver = AutoSaver(self._write, self)
        self._saver.saveFailed.connect(self._on_save_failed)

    @property
    def store(self) -> DetectionStore:
        return self._store

    def load_campaign(self, campaign_folder: Path) -> None:
        self._replace(lambda: DetectionStore.load_for_campaign(campaign_folder))

    def load_all_campaigns(self, project_folder: Path) -> None:
        self._replace(lambda: DetectionStore.load_combined(project_folder))

    def clear(self) -> None:
        self._replace(DetectionStore.empty)

    def set_annotations(self, row_ids: Sequence[int], column: str, value: str) -> None:
        """Set an annotation column on the store's rows and save once edits pause.

        Raises ValueError, with nothing changed, for a column or value the store rejects.
        """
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

    def _replace(self, load: Callable[[], DetectionStore]) -> None:
        self._saver.flush(wait=True)
        self._saver.discard()
        try:
            store = load()
        except Exception as exc:
            self._notifier.post_error("Could not load detections", str(exc))
            store = DetectionStore.empty()
        self._store = store
        self.storeChanged.emit()
        if store.unreadable:
            self._notifier.post_error("Could not load detections", "\n".join(store.unreadable))

    def _on_save_failed(self, error: str) -> None:
        self._notifier.post_error("Could not save detection edits", error)

    def _write(self) -> None:
        # Each owning file is rewritten with all of its rows, including the ones
        # the table's filters hide.
        if saved := self._store.save_dirty():
            self._notifier.post_message(f"Saved {saved} edited detection(s).")
