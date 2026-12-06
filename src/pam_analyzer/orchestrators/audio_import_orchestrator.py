"""Orchestrates SD card and folder audio import: card detection, the card queue,
conflicts, and the scan, listing and copy tasks.

State machine:
    IDLE -> WATCHING: start_watching() or start_folder_import() called
    WATCHING -> LISTING: next card in the queue, its files listed on a read-only task
    LISTING -> COPYING: no conflicts (or overwrite enabled)
    LISTING -> AWAITING_CONFLICT: conflicts present and overwrite disabled
    AWAITING_CONFLICT -> COPYING: resolve_conflict() called
    AWAITING_CONFLICT -> WATCHING: skip_card() called
    LISTING or COPYING -> WATCHING: the task returned
    WATCHING -> IDLE: queue drains after a start_folder_import() batch
    any busy state -> IDLE: stop(), also when TaskRunner drains the project scope

start_watching() arms the SD poll timer. start_folder_import() shares the same
queue machinery but never starts the timer, so the SD scanner cannot add cards
to a folder batch, and the state returns to IDLE once its queue is done.

Each session holds an exclusive PROJECT activity, so the tabs lock and the
switch and quit prompts list it. A listing or copy task outlives stop() until
it returns, and no other card starts meanwhile.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from pathlib import Path

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from ..domain import Campaign
from ..domain.audio_import import (
    CardImportResult,
    CardQueue,
    ConflictChoice,
    ConflictReport,
    DetectedCard,
    ImportProgress,
    ImportSource,
    SdCardScanner,
    discover_folder_cards,
)
from ..infrastructure import AudioImporter
from ..runtime import Activity, Notifier, Task, TaskContext, TaskRunner, TaskScope
from ..session import Project

_log = logging.getLogger(__name__)

SD_WATCHER_LABEL = "SD-card watcher"
FOLDER_IMPORT_LABEL = "folder import"
POLL_INTERVAL_MS = 2000
SCAN_KEY = "folder-scan"
REFUSAL_TITLE = "Import not started"
NO_PROJECT_REFUSAL = "Open a project before importing audio."


class ImportState(Enum):
    IDLE = auto()
    WATCHING = auto()
    LISTING = auto()
    AWAITING_CONFLICT = auto()
    COPYING = auto()


@dataclass(frozen=True)
class _Listing:
    files: list[Path]
    report: ConflictReport


@dataclass(frozen=True)
class _PendingCopy:
    """A listed card waiting for the user to resolve its conflicts."""

    card: DetectedCard
    files: list[Path]
    dest_dir: Path
    identical: tuple[str, ...]


def find_folder_cards(
    importer: AudioImporter, roots: tuple[Path, ...], _context: TaskContext
) -> tuple[tuple[DetectedCard, ...], tuple[int, ...]]:
    """Find the cards in the dropped folders and count each card's files."""
    cards = tuple(c for root in roots for c in discover_folder_cards(root, importer.has_direct_audio))
    return cards, tuple(len(importer.list_card_files(c.mountpoint)) for c in cards)


def scan_sd_cards(scanner: SdCardScanner, pattern: str, _context: TaskContext) -> list[DetectedCard]:
    return scanner.scan(pattern)


def list_card(importer: AudioImporter, card_root: Path, dest_dir: Path, _context: TaskContext) -> _Listing:
    files = importer.list_card_files(card_root)
    return _Listing(files, importer.detect_conflicts(files, dest_dir))


def copy_card(
    importer: AudioImporter,
    scanner: SdCardScanner,
    card: DetectedCard,
    files: list[Path],
    dest_dir: Path,
    resolutions: dict[str, ConflictChoice],
    identical: tuple[str, ...],
    clear_after: bool,
    context: TaskContext,
) -> CardImportResult:
    """Copy one card and eject it if it is an SD card. A cancelled copy returns what it copied so far."""
    result = importer.import_card(
        card=card,
        files=files,
        dest_dir=dest_dir,
        resolutions=resolutions,
        identical=identical,
        progress=context.report,
        is_cancelled=context.is_cancelled,
        clear_after=clear_after,
    )
    if not result.error and card.source is ImportSource.SD_CARD:
        try:
            scanner.eject(card)
        except Exception as exc:
            # The copy result stands, the user can still eject by hand
            _log.warning("ejecting %s failed: %s", card.name, str(exc))
    return result


def _error_result(card: DetectedCard, error: str) -> CardImportResult:
    return CardImportResult(
        card=card, files_copied=0, files_skipped=0, bytes_copied=0, elapsed=0.0, error=error, dest_dir=None
    )


class AudioImportOrchestrator(QObject):
    """Imports audio from SD cards or dropped folders into a campaign, one card at a time.

    It never calls into a view. A conflict is announced with conflictDetected,
    and the view answers with resolve_conflict() or skip_card(). A cancelled
    copy still reports the files it copied (invariant 8), and every finished
    card is followed by an audio inventory refresh. Leaving the project stops
    it through on_draining, and the leave waits for a copy, which writes.
    """

    stateChanged = Signal(object)  # ImportState
    queueChanged = Signal(object)  # tuple[DetectedCard, ...], the cards waiting
    conflictDetected = Signal(object, object)  # DetectedCard, ConflictReport
    foldersScanned = Signal(object, object)  # tuple[DetectedCard, ...], tuple[int, ...] of file counts
    progress = Signal(object)  # ImportProgress, a first one with no file done when a copy starts
    cardFinished = Signal(object)  # CardImportResult, also after a cancel

    def __init__(
        self,
        project: Project,
        tasks: TaskRunner,
        notifier: Notifier,
        importer: AudioImporter,
        scanner: SdCardScanner,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._project = project
        self._tasks = tasks
        self._notifier = notifier
        self._importer = importer
        self._scanner = scanner
        self._campaign: Campaign | None = None
        self._pattern: str = ""
        self._overwrite: bool = False
        self._clear_after: bool = False
        self._state = ImportState.IDLE
        self._activity: Activity | None = None
        self._source = ImportSource.SD_CARD
        # Tells a poll result which session it belongs to
        self._session = 0
        self._queue = CardQueue()
        self._queue_shown: tuple[DetectedCard, ...] = ()
        self._pending: _PendingCopy | None = None
        # The listing or copy in flight, kept after stop() until it returns
        self._task: Task | None = None
        self._task_stopped = False
        # Kept until it returns, even past stop(), so a scan stuck on a hung drive never runs twice
        self._poll_task: Task | None = None
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._on_poll)

    def _get_state(self) -> ImportState:
        return self._state

    state = Property(object, _get_state, notify=stateChanged)

    @property
    def campaign_name(self) -> str:
        """The campaign being imported into, "" while idle."""
        return self._campaign.name if self._campaign is not None and self._activity is not None else ""

    @property
    def source(self) -> ImportSource:
        """Whether the current or last session watches for SD cards or imports folders."""
        return self._source

    @property
    def queue(self) -> tuple[DetectedCard, ...]:
        """The cards waiting to be imported, in order."""
        return tuple(self._queue.pending)

    def start_watching(self, campaign: Campaign) -> bool:
        """Watch for SD cards and import each into campaign. False, after posting why, if refused."""
        settings = self._project.settings
        if settings is None:
            self._notifier.post_info(REFUSAL_TITLE, NO_PROJECT_REFUSAL)
            return False
        if not self._begin(SD_WATCHER_LABEL, campaign, ImportSource.SD_CARD):
            return False
        _log.debug("start_watching: campaign=%r pattern=%r", campaign.name, settings.sdcard_name_pattern)
        self._pattern = settings.sdcard_name_pattern
        self._set_state(ImportState.WATCHING)
        self._emit_queue()
        self._poll_timer.start()
        return True

    def scan_folders(self, roots: tuple[Path, ...]) -> None:
        """Find the cards in roots and count their files on a task. foldersScanned follows."""
        task = self._tasks.start(partial(find_folder_cards, self._importer, tuple(roots)), writes=False, key=SCAN_KEY)
        if task is None:
            return
        task.succeeded.connect(self._on_folders_scanned)
        task.failed.connect(self._on_folder_scan_failed)

    def start_folder_import(self, campaign: Campaign, cards: tuple[DetectedCard, ...]) -> bool:
        """Import a batch of folder cards the user confirmed. False, after posting why, if refused."""
        if not self._begin(FOLDER_IMPORT_LABEL, campaign, ImportSource.FOLDER):
            return False
        self._queue.offer(list(cards))
        self._set_state(ImportState.WATCHING)
        self._emit_queue()
        self._continue_queue()
        return True

    def _begin(self, label: str, campaign: Campaign, source: ImportSource) -> bool:
        activity = self._tasks.begin_activity(label, scope=TaskScope.PROJECT, exclusive=True)
        if activity is None:
            # Empty only while the project scope drains, when nobody is there to read a message
            if running := self._tasks.exclusive_activity:
                self._notifier.post_info(REFUSAL_TITLE, f"Cannot start the {label} while the {running} is running.")
            return False
        self._activity = activity
        self._campaign = campaign
        self._source = source
        self._session += 1
        self._queue.reset()
        return True

    def stop(self) -> None:
        """End the import session at once, SD watching or folder batch alike.

        A running copy is cancelled and still reports what it copied once it
        returns (invariant 8). No other card starts before that.
        """
        if self._activity is None:
            return
        self._poll_timer.stop()
        if self._poll_task is not None:
            self._poll_task.cancel()
        if self._task is not None:
            self._task.cancel()
            self._task_stopped = True
        self._pending = None
        activity, self._activity = self._activity, None
        activity.end()
        self._set_state(ImportState.IDLE)

    @Slot(object)
    def on_draining(self, scope: TaskScope) -> None:
        """Connected to TaskRunner.draining. Stops the session and forgets its tasks, whose signals are dropped."""
        if scope is TaskScope.PROJECT:
            self.stop()
            self._task = None
            self._task_stopped = False
            self._poll_task = None

    def set_options(self, overwrite: bool, clear_after: bool) -> None:
        """Apply from the next card on."""
        self._overwrite = overwrite
        self._clear_after = clear_after

    def resolve_conflict(self, resolutions: dict[str, ConflictChoice]) -> None:
        pending = self._pending
        if self._state is not ImportState.AWAITING_CONFLICT or pending is None:
            return
        self._pending = None
        self._start_copy(pending, resolutions)

    def skip_card(self) -> None:
        if self._state is not ImportState.AWAITING_CONFLICT:
            return
        self._pending = None
        self._set_state(ImportState.WATCHING)
        self._continue_queue()

    def _set_state(self, state: ImportState) -> None:
        if state is not self._state:
            self._state = state
            self.stateChanged.emit(state)

    def _emit_queue(self) -> None:
        queue = self.queue
        if queue != self._queue_shown:
            self._queue_shown = queue
            self.queueChanged.emit(queue)

    @Slot()
    def _on_poll(self) -> None:
        if self._state is not ImportState.WATCHING or self._poll_task is not None:
            return  # a slow volume lookup still runs, superseding it would strand one pool thread per tick
        task = self._tasks.start(partial(scan_sd_cards, self._scanner, self._pattern), writes=False)
        if task is None:
            return
        self._poll_task = task
        task.succeeded.connect(partial(self._on_polled, self._session))
        task.failed.connect(self._on_poll_failed)
        task.finished.connect(partial(self._on_poll_finished, task))

    def _on_polled(self, session: int, cards: list[DetectedCard]) -> None:
        if session != self._session or self._activity is None:
            return
        before = len(self._queue.pending)
        self._queue.offer(cards)
        # scan() logs a summary per poll, so log only when the queue grew
        if len(self._queue.pending) > before:
            _log.debug("_on_polled: queue now %s", [c.name for c in self._queue.pending])
        self._emit_queue()
        if self._state is ImportState.WATCHING:
            self._start_next()

    @Slot(str)
    def _on_poll_failed(self, message: str) -> None:
        _log.warning("scanning for SD cards failed: %s", message)

    def _on_poll_finished(self, task: Task) -> None:
        if self._poll_task is task:
            self._poll_task = None

    @Slot(object)
    def _on_folders_scanned(self, scan: tuple[tuple[DetectedCard, ...], tuple[int, ...]]) -> None:
        cards, file_counts = scan
        self.foldersScanned.emit(cards, file_counts)

    @Slot(str)
    def _on_folder_scan_failed(self, message: str) -> None:
        self._notifier.post_error("Import from folder", f"Could not read the dropped folder: {message}")

    def _start_next(self) -> None:
        if self._task is not None:
            return  # a card stop() cancelled is still finishing. Its return continues the queue.
        campaign = self._campaign
        if campaign is None or not self._queue.pending:
            return
        card = self._queue.pending[0]
        dest_dir = campaign.folder / card.name
        task = self._tasks.start(partial(list_card, self._importer, card.mountpoint, dest_dir), writes=False)
        if task is None:
            return  # the project scope drains, which stops this session
        self._queue.pop()
        _log.debug("_start_next: card=%r mountpoint=%s", card.name, card.mountpoint)
        self._task = task
        self._emit_queue()
        self._set_state(ImportState.LISTING)
        task.succeeded.connect(partial(self._on_listed, task, card, dest_dir))
        task.failed.connect(partial(self._on_card_failed, task, card))
        task.cancelled.connect(partial(self._on_listing_cancelled, task))

    def _start_copy(self, pending: _PendingCopy, resolutions: dict[str, ConflictChoice]) -> None:
        card = pending.card
        task = self._tasks.start(
            partial(
                copy_card,
                self._importer,
                self._scanner,
                card,
                pending.files,
                pending.dest_dir,
                resolutions,
                pending.identical,
                self._clear_after,
            ),
            writes=True,
        )
        if task is None:
            return  # the project scope drains, which stops this session
        self._task = task
        self._set_state(ImportState.COPYING)
        self.progress.emit(ImportProgress(card, 0, len(pending.files), 0.0))
        task.progress.connect(partial(self._on_progress, task))
        task.succeeded.connect(partial(self._on_copied, task))
        task.failed.connect(partial(self._on_card_failed, task, card))
        task.cancelled.connect(partial(self._on_copy_cancelled, task, card))

    def _take_task(self, task: Task) -> bool:
        """Clear the task in flight if it is task. False for a task on_draining already forgot."""
        if self._task is not task:
            return False
        self._task = None
        return True

    def _on_listed(self, task: Task, card: DetectedCard, dest_dir: Path, listing: _Listing) -> None:
        if not self._take_task(task):
            return
        if self._task_stopped:
            # The card belonged to the stopped session. A session started since continues.
            self._task_stopped = False
            self._continue_queue()
            return
        report = listing.report
        _log.debug(
            "_on_listed: %d file(s) found, %d conflict(s), overwrite=%s",
            len(listing.files), len(report.conflicts), self._overwrite,
        )
        pending = _PendingCopy(card, listing.files, dest_dir, report.identical)
        if report.conflicts and not self._overwrite:
            self._pending = pending
            self._set_state(ImportState.AWAITING_CONFLICT)
            self.conflictDetected.emit(card, report)
            return
        self._start_copy(pending, {c.filename: ConflictChoice.REPLACE for c in report.conflicts})

    def _on_listing_cancelled(self, task: Task) -> None:
        if self._take_task(task):
            self._task_stopped = False
            self._continue_queue()

    def _on_progress(self, task: Task, value: ImportProgress) -> None:
        if self._task is task:
            self.progress.emit(value)

    def _on_copied(self, task: Task, result: CardImportResult) -> None:
        if self._take_task(task):
            self._finish_card(result)

    def _on_copy_cancelled(self, task: Task, card: DetectedCard) -> None:
        """The copy was cancelled before it started, so it copied nothing."""
        if self._take_task(task):
            self._finish_card(_error_result(card, CardImportResult.CANCELLED))

    def _on_card_failed(self, task: Task, card: DetectedCard, message: str) -> None:
        if self._take_task(task):
            _log.debug("listing or copying %r failed: %s", card.name, message)
            self._finish_card(_error_result(card, message))

    def _finish_card(self, result: CardImportResult) -> None:
        self._task_stopped = False
        # Files may have landed even when the copy failed or was cancelled
        self._project.inventory.refresh_audio()
        self.cardFinished.emit(result)
        self._continue_queue()

    def _continue_queue(self) -> None:
        """Start the next card, or end a folder batch whose queue is done."""
        if self._state in (ImportState.LISTING, ImportState.COPYING):
            self._set_state(ImportState.WATCHING)
        if self._state is not ImportState.WATCHING:
            return
        if self._queue.pending:
            self._start_next()
        elif self._source is ImportSource.FOLDER:
            self.stop()
