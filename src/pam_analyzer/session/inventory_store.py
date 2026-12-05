from functools import partial
from pathlib import Path

import shiboken6
from PySide6.QtCore import QObject, Signal, Slot

from ..domain import AnalysisInventory, AudioInventory
from ..infrastructure import discover_analysis_inventory, discover_audio_structure, resolve_audio_sizes
from ..runtime import Task, TaskCancelled, TaskContext, TaskRunner, TaskScope

AUDIO_REFRESH_KEY = "audio-inventory"
ANALYSIS_REFRESH_KEY = "analysis-inventory"
NO_ANALYSIS = AnalysisInventory(campaigns=())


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


def _rebuild_analysis(folder: Path, _context: TaskContext) -> AnalysisInventory:
    return discover_analysis_inventory(folder) or NO_ANALYSIS


class InventoryStore(QObject):
    """The open project's audio and analysis inventories and their rebuild from disk on read-only tasks.

    An audio refresh walks the tree, then stats every file, and announces
    the result after each phase through audioChanged, so the tree shows
    before its sizes. An analysis refresh re-reads the detection CSVs and
    announces the result through analysisChanged. A new refresh supersedes
    the running one of the same inventory. Refreshes are PROJECT scope, so
    leaving the project drops their late results (invariant 5).

    Only refreshes announce. reset() replaces both inventories silently, and
    views render the reset contents when the project is opened or closed.
    """

    audioChanged = Signal(object)  # AudioInventory, only from a refresh
    analysisChanged = Signal(object)  # AnalysisInventory, only from a refresh

    def __init__(self, tasks: TaskRunner, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._folder: Path | None = None
        self._audio = AudioInventory()
        self._analysis = NO_ANALYSIS
        self._audio_task: Task | None = None
        self._analysis_task: Task | None = None

    @property
    def audio(self) -> AudioInventory:
        return self._audio

    @property
    def analysis(self) -> AnalysisInventory:
        """Every detection CSV of the open project, an inventory without campaigns if there is none."""
        return self._analysis

    def refresh_audio(self) -> None:
        """Rebuild the audio inventory from scratch, after the project's file set may have changed."""
        if self._folder is not None:
            self._start_audio(self._folder, None)

    def refresh_analysis(self) -> None:
        """Rebuild the analysis inventory, after a run may have written detection CSVs."""
        if self._folder is None:
            return
        task = self._tasks.start(
            partial(_rebuild_analysis, self._folder), writes=False, scope=TaskScope.PROJECT, key=ANALYSIS_REFRESH_KEY
        )
        self._analysis_task = task
        if task is None:
            return
        task.succeeded.connect(self._on_analysis_rebuilt)
        task.finished.connect(self._on_analysis_finished)

    def reset(self, audio: AudioInventory, analysis: AnalysisInventory | None, folder: Path | None) -> None:
        """Replace both inventories and the folder refreshes read, without announcing either.

        Called as a project opens (folder set) or closes (folder None).
        Drops running refreshes, which were for the previous contents. An
        audio inventory with sizes_pending gets its size pass started here,
        on the already-walked structure, so a load does not walk folder twice.
        """
        self._drop_refreshes()
        self._folder = folder
        self._audio = audio
        self._analysis = analysis or NO_ANALYSIS
        if folder is not None and audio.sizes_pending:
            self._start_audio(folder, audio)

    def restart_dropped(self) -> None:
        """Start again the refreshes leaving the project dropped, as it stays open after a failed switch.

        A drained task emits nothing further, not even finished, so a refresh
        still held here is one the drain dropped.
        """
        audio, analysis = self._audio_task is not None, self._analysis_task is not None
        self._drop_refreshes()
        if self._folder is None:
            return
        if audio:
            # A pass that already announced the tree sizes that tree rather than walking the folder again
            self._start_audio(self._folder, self._audio if self._audio.sizes_pending else None)
        if analysis:
            self.refresh_analysis()

    def _start_audio(self, folder: Path, structure: AudioInventory | None) -> None:
        task = self._tasks.start(
            partial(_rebuild_audio, folder, structure), writes=False, scope=TaskScope.PROJECT, key=AUDIO_REFRESH_KEY
        )
        self._audio_task = task
        if task is None:
            return
        task.progress.connect(self._on_audio_rebuilt)
        task.succeeded.connect(self._on_audio_rebuilt)
        task.finished.connect(self._on_audio_finished)

    def _drop_refreshes(self) -> None:
        audio, analysis = self._audio_task, self._analysis_task
        self._audio_task = self._analysis_task = None
        # A drained task is deleted once its function returns, without a finished.
        # Disconnected, not only cancelled, as a function that already returned still succeeds.
        if audio is not None and shiboken6.isValid(audio):
            audio.progress.disconnect(self._on_audio_rebuilt)
            audio.succeeded.disconnect(self._on_audio_rebuilt)
            audio.finished.disconnect(self._on_audio_finished)
            audio.cancel()
        if analysis is not None and shiboken6.isValid(analysis):
            analysis.succeeded.disconnect(self._on_analysis_rebuilt)
            analysis.finished.disconnect(self._on_analysis_finished)
            analysis.cancel()

    @Slot(object)
    def _on_audio_rebuilt(self, audio: AudioInventory) -> None:
        self._audio = audio
        self.audioChanged.emit(audio)

    @Slot()
    def _on_audio_finished(self) -> None:
        self._audio_task = None

    @Slot(object)
    def _on_analysis_rebuilt(self, analysis: AnalysisInventory) -> None:
        self._analysis = analysis
        self.analysisChanged.emit(analysis)

    @Slot()
    def _on_analysis_finished(self) -> None:
        self._analysis_task = None
