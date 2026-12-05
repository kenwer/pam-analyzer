import logging
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Property, QObject, QSignalBlocker, Signal, Slot

from ..domain import AnalysisInventory, AudioInventory, Campaign, ProjectSettings
from ..infrastructure import LegacyProject, MigrationReport, ProjectLoadResult, load_project, migrate
from ..runtime import Notifier, TaskRunner, TaskScope
from .auto_saver import AutoSaver
from .campaign_model import CampaignModel
from .inventory_store import InventoryStore
from .review_session import ReviewSession

_log = logging.getLogger(__name__)

# A hung network mount delays a project switch by at most this (invariant 7)
LEAVE_TIMEOUT_S = 5.0
LOAD_KEY = "project-load"
LOADING_MESSAGE = "Already opening a project, please wait."


class Project(QObject):
    """The open project: its settings and parts, leaving it, and entering the next one.

    Open, create, close and legacy migration all leave the open project
    through leave(), so none of them can skip a step. While a load or a
    migration runs, every one of them is refused with a message
    (invariant 9). Long-lived: switching folders resets it rather than
    replacing it.

    Entering a project installs its settings and announces them before the
    parts are reset (invariant 2), and refuses edit() until the parts are in
    place, so a view reacting to a reset cannot write settings (invariant 3).
    A renamed or deleted campaign updates the settings that name it before
    any view sees the row change (invariant 10), and every row change
    rebuilds the audio inventory, which is keyed by campaign name.

    Settings edits are written once edits pause. Pending settings and
    detection edits are written before a project is left, before campaign
    files move and whenever flush() is called (invariant 4).
    """

    stateChanged = Signal()
    settingsChanged = Signal(object)  # ProjectSettings | None, before the parts on an open
    opened = Signal()  # after stateChanged, once a loaded or created project is the open one
    closed = Signal()  # after stateChanged, once no project is open

    def __init__(self, tasks: TaskRunner, notifier: Notifier, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._notifier = notifier
        self._settings: ProjectSettings | None = None
        self._written_toml: bytes | None = None
        self._saver = AutoSaver(self._write_settings, self)
        self._saver.saveFailed.connect(self._on_save_failed)
        self.review = ReviewSession(notifier, self)
        self.inventory = InventoryStore(tasks, self)
        self.campaigns = CampaignModel(self.moving_files, self)
        # Connected before any view, and the model emits these before its row signals
        self.campaigns.campaignRenamed.connect(self._on_campaign_renamed)
        self.campaigns.campaignRemoved.connect(self._on_campaign_removed)
        self.campaigns.rowsInserted.connect(self._on_campaign_rows_changed)
        self.campaigns.rowsRemoved.connect(self._on_campaign_rows_changed)
        self.campaigns.dataChanged.connect(self._on_campaign_rows_changed)
        self._loading = False
        self._entering = False
        self._loading_folder: Path | None = None

    def _get_loading(self) -> bool:
        return self._loading

    def _get_is_open(self) -> bool:
        return self._settings is not None

    loading = Property(bool, _get_loading, notify=stateChanged)
    is_open = Property(bool, _get_is_open, notify=stateChanged)

    @property
    def settings(self) -> ProjectSettings | None:
        """The open project's settings, None while none is open."""
        return self._settings

    @property
    def folder(self) -> Path | None:
        """The open project's folder, None while none is open."""
        return self._settings.folder if self._settings is not None else None

    def edit(self, **fields: object) -> None:
        """Change fields of the open project's settings, write them once edits pause and emit settingsChanged.

        Ignored while no project is open, and while a project is entered,
        so a view that reacts to the new project cannot write it (invariant 3).
        """
        if self._settings is None or self._entering:
            _log.debug("Settings edit ignored: %s", sorted(fields))
            return
        self._replace_settings(replace(self._settings, **fields))

    def flush(self, *, quiet: bool = False) -> None:
        """Write the pending settings and detection edits now (invariant 4).

        Without quiet, as the app is deactivated, a failed write is retried
        later and reported. With quiet, as the app quits, it is retried for a
        moment and then only logged, since a message shown while the app
        quits could no longer be read.
        """
        if quiet:
            with QSignalBlocker(self._saver):
                self._saver.flush(wait=True)
            self.review.flush(wait=True, quiet=True)
        else:
            self._saver.flush()
            self.review.flush()

    @contextmanager
    def moving_files(self) -> Generator[None]:
        """The hook a campaign folder rename or delete runs in, so pending edits are written first (invariant 4)."""
        self._saver.flush(wait=True)
        with self.review.moving_files():
            yield

    def can_leave(self) -> bool:
        """False, after posting why, while a load runs. A view asks this before it prompts."""
        if self._loading:
            self._notifier.post_message(LOADING_MESSAGE)
            return False
        return True

    def leave(self) -> bool:
        """Stop the open project's work and write its pending edits. False while a load runs.

        Blocks the UI thread until the writing tasks have returned or
        LEAVE_TIMEOUT_S passes, so no edit can slip in after the flush.
        Read-only tasks are abandoned and their late signals dropped.
        """
        if not self.can_leave():
            return False
        self._tasks.drain(TaskScope.PROJECT)
        try:
            self._tasks.wait_for_writers(TaskScope.PROJECT, LEAVE_TIMEOUT_S)
            self._saver.flush(wait=True)
            self._saver.discard()
            self.review.flush_and_discard()
        finally:
            self._tasks.resume(TaskScope.PROJECT)
        return True

    def open(self, folder: Path) -> bool:
        """Leave the open project and load folder on a read-only task. False if refused.

        The open project stays open until the load succeeds, and stays open
        if it fails. Its activities stay stopped then, but its inventory
        refreshes start again.
        """
        return self.leave() and self._start_load(folder)

    def create(self, folder: Path) -> bool:
        """Leave the open project and initialize folder as the new one. False if refused or creation failed."""
        if not self.leave():
            return False
        try:
            settings = ProjectSettings.create(folder)
        except Exception as exc:
            self._notifier.post_error("Error", f"Failed to create {folder.name}: {exc}")
            return False
        self._enter(settings, Campaign.discover(folder), AudioInventory(), None)
        self._notifier.post_message(f"Created {settings.name}")
        return True

    def close(self) -> bool:
        """Leave the open project and open none. False if refused."""
        if not self.leave():
            return False
        self._enter(None, (), AudioInventory(), None)
        return True

    def migrate_legacy(self, legacy: LegacyProject) -> bool:
        """Leave the open project, convert legacy on a writing task, then load the result. False if refused.

        Counts as loading from the start, so nothing else opens meanwhile
        (invariant 9). A failed migration keeps the open project open.
        """
        if not self.leave():
            return False
        task = self._tasks.start(lambda _context: migrate(legacy), writes=True)
        if task is None:
            return False
        task.succeeded.connect(self._on_migrated)
        task.failed.connect(self._on_migration_failed)
        self._set_loading(legacy.audio_root)
        return True

    def _start_load(self, folder: Path) -> bool:
        # Captures only the folder, a value, so the pool thread touches no QObject
        task = self._tasks.start(lambda _context: load_project(folder), writes=False, key=LOAD_KEY)
        if task is None:
            return False
        task.succeeded.connect(self._on_load_succeeded)
        task.failed.connect(self._on_load_failed)
        self._set_loading(folder)
        return True

    def _set_loading(self, folder: Path) -> None:
        self._loading_folder = folder
        if not self._loading:
            self._loading = True
            self.stateChanged.emit()

    def _stop_loading(self) -> None:
        self._loading_folder = None
        self._loading = False

    def _stay_after_failed_load(self) -> None:
        """End a load or migration that failed, keeping the open project open."""
        self._stop_loading()
        self.stateChanged.emit()
        self.inventory.restart_dropped()

    def _enter(
        self,
        settings: ProjectSettings | None,
        campaigns: Sequence[Campaign],
        audio: AudioInventory,
        analysis: AnalysisInventory | None,
    ) -> None:
        """Make settings and the parts read from its folder the open project, None for none (invariant 2)."""
        folder = settings.folder if settings is not None else None
        self._entering = True
        try:
            self._settings = settings
            self._written_toml = settings.to_toml() if settings is not None else None
            self.settingsChanged.emit(settings)
            self.campaigns.reset(campaigns, folder)
            self.inventory.reset(audio, analysis, folder)
            self.review.clear()
        finally:
            self._entering = False
        self._stop_loading()
        self.stateChanged.emit()
        if settings is not None:
            self.opened.emit()
        else:
            self.closed.emit()

    def _replace_settings(self, settings: ProjectSettings) -> None:
        if settings == self._settings:
            return
        self._settings = settings
        self._saver.schedule()
        self.settingsChanged.emit(settings)

    def _write_settings(self) -> None:
        """Save the open project's settings, unless that would leave the file's bytes as they are."""
        if self._settings is None:
            return
        data = self._settings.to_toml()
        if data != self._written_toml:
            self._settings.save()
            self._written_toml = data

    @Slot(str)
    def _on_save_failed(self, error: str) -> None:
        self._notifier.post_error("Error", f"Could not save the project settings: {error}")

    def _follow_campaign(self, old_name: str, new_name: str | None) -> None:
        if self._settings is not None:
            self._replace_settings(self._settings.follow_campaign(old_name, new_name))

    @Slot(str, str)
    def _on_campaign_renamed(self, old_name: str, new_name: str) -> None:
        self._follow_campaign(old_name, new_name)

    @Slot(str)
    def _on_campaign_removed(self, name: str) -> None:
        self._follow_campaign(name, None)

    @Slot()
    def _on_campaign_rows_changed(self) -> None:
        self.inventory.refresh_audio()

    @Slot(object)
    def _on_load_succeeded(self, result: ProjectLoadResult) -> None:
        self._enter(result.project, result.campaigns, result.audio_inventory, result.analysis_inventory)
        self._notifier.post_message(f"Opened {result.project.name}")

    @Slot(str)
    def _on_load_failed(self, message: str) -> None:
        name = self._loading_folder.name if self._loading_folder is not None else ""
        self._stay_after_failed_load()
        self._notifier.post_error("Error", f"Failed to open {name}: {message}")

    @Slot(object)
    def _on_migrated(self, report: MigrationReport) -> None:
        _log.debug(
            "migration finished: project_folder=%s moved_csvs=%d warnings=%d",
            report.project_folder,
            report.moved_csvs,
            len(report.warnings),
        )
        if report.warnings:
            self._notifier.post_error("Migration finished with warnings", "\n".join(report.warnings))
        if not self._start_load(report.project_folder):
            self._stay_after_failed_load()

    @Slot(str)
    def _on_migration_failed(self, message: str) -> None:
        self._stay_after_failed_load()
        self._notifier.post_error("Migration failed", message)
