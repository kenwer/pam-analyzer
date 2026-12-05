from functools import partial
from pathlib import Path

import shiboken6
from PySide6.QtCore import QObject, Signal, Slot

from ..domain import AudioInventory
from ..infrastructure import discover_audio_structure, resolve_audio_sizes
from ..runtime import Task, TaskCancelled, TaskContext, TaskRunner, TaskScope

AUDIO_REFRESH_KEY = "audio-inventory"


def _rebuild_audio(folder: Path, structure: AudioInventory | None, context: TaskContext) -> AudioInventory:
    """Walk folder unless its structure is given, report the size-less tree, then return it sized."""
    if structure is None:
        structure = discover_audio_structure(folder)
        if context.is_cancelled():
            raise TaskCancelled
        context.report(structure)
    sized = resolve_audio_sizes(structure, context.is_cancelled)
    if context.is_cancelled():
        raise TaskCancelled
    return sized


class InventoryStore(QObject):
    """The open project's audio inventory and its rebuild from disk on a read-only task.

    A refresh walks the tree, then stats every file, and announces the
    result after each phase through audioChanged, so the tree shows before
    its sizes. A new refresh supersedes the running one. Refreshes are
    PROJECT scope, so leaving the project drops their late results
    (invariant 5). AppState still holds the analysis inventory and calls
    this with the open project's folder until the store takes both.
    """

    audioChanged = Signal(object)  # AudioInventory, only from a refresh

    def __init__(self, tasks: TaskRunner, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._audio = AudioInventory()
        self._task: Task | None = None

    @property
    def audio(self) -> AudioInventory:
        return self._audio

    def refresh_audio(self, folder: Path) -> None:
        """Rebuild the audio inventory of folder from scratch, after its file set may have changed."""
        self._start(folder, None)

    def reset_audio(self, audio: AudioInventory, folder: Path | None) -> None:
        """Replace the audio inventory without announcing it, as a project opens or closes.

        Drops a running refresh, which was for the previous contents. An
        inventory with sizes_pending gets its size pass started here, on the
        already-walked structure, so a load does not walk folder twice.
        """
        self._drop_refresh()
        self._audio = audio
        if folder is not None and audio.sizes_pending:
            self._start(folder, audio)

    def _start(self, folder: Path, structure: AudioInventory | None) -> None:
        task = self._tasks.start(
            partial(_rebuild_audio, folder, structure), writes=False, scope=TaskScope.PROJECT, key=AUDIO_REFRESH_KEY
        )
        self._task = task
        if task is None:
            return
        task.progress.connect(self._on_rebuilt)
        task.succeeded.connect(self._on_rebuilt)
        task.finished.connect(self._on_finished)

    def _drop_refresh(self) -> None:
        task, self._task = self._task, None
        # A drained task is deleted once its function returns, without a finished
        if task is None or not shiboken6.isValid(task):
            return
        # Disconnected, not only cancelled, as a function that already returned still succeeds
        task.progress.disconnect(self._on_rebuilt)
        task.succeeded.disconnect(self._on_rebuilt)
        task.finished.disconnect(self._on_finished)
        task.cancel()

    @Slot(object)
    def _on_rebuilt(self, audio: AudioInventory) -> None:
        self._audio = audio
        self.audioChanged.emit(audio)

    @Slot()
    def _on_finished(self) -> None:
        self._task = None
