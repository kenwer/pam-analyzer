"""Orchestrates SD card and manual-folder audio import: card detection, queue
processing, conflict negotiation, and the listing and copy tasks.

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
queue-draining machinery but never starts the timer, so a folder batch cannot
be re-offered cards by the SD scanner. self._batch_source tracks which entry
point started the current run so the queue-drained tail (_continue_queue) knows
whether to keep watching for a card (SD) or drop back to IDLE (folder, a
one-shot batch).

Each session holds an exclusive PROJECT activity, so the tabs lock and the
switch and quit prompts list it. A listing or copy task outlives stop() until
it returns, and no other card starts meanwhile.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal, Slot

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
)
from ..infrastructure import AudioImporter
from ..runtime import Activity, Notifier, Task, TaskContext, TaskRunner, TaskScope

_log = logging.getLogger(__name__)

SD_WATCHER_LABEL = "SD-card watcher"
FOLDER_IMPORT_LABEL = "folder import"


class _State(Enum):
    IDLE = "idle"
    WATCHING = "watching"
    LISTING = "listing"
    AWAITING_CONFLICT = "awaiting_conflict"
    COPYING = "copying"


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


class ImportOrchestrator(QObject):
    watching_started = Signal(str)          # campaign name
    watching_stopped = Signal()
    folder_import_started = Signal(str)     # campaign name
    folder_import_stopped = Signal()
    card_started = Signal(object, int)      # DetectedCard, file_count
    progress = Signal(object)               # ImportProgress
    result_ready = Signal(object)           # CardImportResult
    conflict_detected = Signal(object, object)  # DetectedCard, ConflictReport
    queue_changed = Signal(list)            # list[DetectedCard]

    def __init__(
        self,
        tasks: TaskRunner,
        notifier: Notifier,
        importer: AudioImporter,
        scanner: SdCardScanner,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._notifier = notifier
        self._importer = importer
        self._scanner = scanner
        self._campaign: Campaign | None = None
        self._pattern: str = ""
        self._overwrite: bool = False
        self._clear_after: bool = False
        self._state = _State.IDLE
        self._activity: Activity | None = None
        self._batch_source = ImportSource.SD_CARD
        self._queue = CardQueue()
        self._pending: _PendingCopy | None = None
        # The listing or copy in flight, kept after stop() until it returns
        self._task: Task | None = None
        self._task_stopped = False
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._on_poll)

    def start_watching(self, campaign: Campaign, pattern: str) -> bool:
        """Watch for SD cards and import each into campaign. False, after posting why, if refused."""
        _log.debug("start_watching: campaign=%r pattern=%r", campaign.name, pattern)
        if not self._begin(SD_WATCHER_LABEL):
            return False
        self._campaign = campaign
        self._pattern = pattern
        self._batch_source = ImportSource.SD_CARD
        self._queue.reset()
        self._state = _State.WATCHING
        self._poll_timer.start()
        self.watching_started.emit(campaign.name)
        return True

    def start_folder_import(self, campaign: Campaign, cards: list[DetectedCard]) -> bool:
        """Import a pre-confirmed batch of folder-sourced cards. False, after posting why, if refused.

        Reuses the same queue, conflict and copy pipeline as SD watching, but
        never starts the poll timer, so the SD scanner cannot add cards to
        this batch. The queue drains once and the state returns to IDLE
        (see _continue_queue), unlike SD watching, which stays armed for the
        next card until stopped.
        """
        if not self._begin(FOLDER_IMPORT_LABEL):
            return False
        self._campaign = campaign
        self._batch_source = ImportSource.FOLDER
        self._queue.reset()
        self._queue.offer(cards)
        self._state = _State.WATCHING
        self.folder_import_started.emit(campaign.name)
        self.queue_changed.emit(list(self._queue.pending))
        self._continue_queue()
        return True

    def _begin(self, label: str) -> bool:
        activity = self._tasks.begin_activity(label, scope=TaskScope.PROJECT, exclusive=True)
        if activity is None:
            # Empty only while the project scope drains, when nobody is there to read a message
            if running := self._tasks.exclusive_activity:
                self._notifier.post_message(f"Cannot start the {label} while the {running} is running.")
            return False
        self._activity = activity
        return True

    def list_card_files(self, folder: Path) -> list[Path]:
        return self._importer.list_card_files(folder)

    def has_direct_audio(self, folder: Path) -> bool:
        return self._importer.has_direct_audio(folder)

    def stop(self) -> None:
        """End the import session at once, SD-watching or folder batch alike.

        A running copy is cancelled and still reports what it copied once it
        returns (invariant 8). No other card starts before that.
        """
        if self._activity is None:
            return
        self._poll_timer.stop()
        if self._task is not None:
            self._task.cancel()
            self._task_stopped = True
        self._pending = None
        activity, self._activity = self._activity, None
        activity.end()
        self._state = _State.IDLE
        if self._batch_source is ImportSource.FOLDER:
            self.folder_import_stopped.emit()
        else:
            self.watching_stopped.emit()

    @Slot(object)
    def on_draining(self, scope: TaskScope) -> None:
        """Connected to TaskRunner.draining. Stops the session, and forgets its task, whose signals are dropped."""
        if scope is TaskScope.PROJECT:
            self.stop()
            self._task = None
            self._task_stopped = False

    def set_options(self, overwrite: bool, clear_after: bool) -> None:
        self._overwrite = overwrite
        self._clear_after = clear_after

    def resolve_conflict(self, resolutions: dict[str, ConflictChoice]) -> None:
        pending = self._pending
        if self._state != _State.AWAITING_CONFLICT or pending is None:
            return
        self._pending = None
        self._start_copy(pending, resolutions)

    def skip_card(self) -> None:
        if self._state != _State.AWAITING_CONFLICT:
            return
        self._pending = None
        self._state = _State.WATCHING
        self._continue_queue()

    def is_busy(self) -> bool:
        return self._activity is not None

    def busy_label(self) -> str | None:
        return self._activity.label if self._activity is not None else None

    def _on_poll(self) -> None:
        if self._campaign is None or self._state != _State.WATCHING:
            return
        cards = self._scanner.scan(self._pattern)
        before = len(self._queue.pending)
        self._queue.offer(cards)
        # scan() already logs a per-poll summary; only log here when offer()
        # actually grew the queue, since that (not "poll happened") is the
        # event worth seeing without wading through one line every 2s.
        if len(self._queue.pending) > before:
            _log.debug("_on_poll: queue now %s", [c.name for c in self._queue.pending])
        self.queue_changed.emit(list(self._queue.pending))
        if self._queue.pending:
            self._start_next()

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
        self.queue_changed.emit(list(self._queue.pending))
        self._state = _State.LISTING
        self._task = task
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
        self._state = _State.COPYING
        self._task = task
        self.card_started.emit(card, len(pending.files))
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
            self._state = _State.AWAITING_CONFLICT
            self.conflict_detected.emit(card, report)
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
        self.result_ready.emit(result)
        self._continue_queue()

    def _continue_queue(self) -> None:
        """Start the next card, or end a folder batch whose queue is done."""
        if self._state in (_State.LISTING, _State.COPYING):
            self._state = _State.WATCHING
        if self._state != _State.WATCHING:
            return
        if self._queue.pending:
            self._start_next()
        elif self._batch_source is ImportSource.FOLDER:
            self.stop()
