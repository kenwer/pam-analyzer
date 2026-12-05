from contextlib import AbstractContextManager
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import Property, QObject, Signal, Slot

from ..domain import AudioInventory, Campaign, ProjectSettings
from ..infrastructure import ProjectLoadResult, load_project
from ..runtime import Notifier, TaskRunner, TaskScope
from .campaign_model import CampaignModel
from .inventory_store import InventoryStore

# A hung network mount delays a project switch by at most this (invariant 7)
LEAVE_TIMEOUT_S = 5.0
LOAD_KEY = "project-load"
LOADING_MESSAGE = "Already opening a project, please wait."


class ProjectState(Protocol):
    """The open project's settings and review, which AppState still holds.

    Project acts on them when it leaves or enters a project. Once Project
    holds that state itself, this interface goes away.
    """

    @property
    def project(self) -> ProjectSettings | None:
        """The open project's settings, None while none is open."""
        ...

    def flush_and_discard(self) -> None:
        """Write the pending settings and detection edits, then forget whatever failed to write."""
        ...

    def flush_review(self) -> bool:
        """Write the pending detection edits now. False, after reporting why, if some could not be saved."""
        ...

    def moving_files(self) -> AbstractContextManager[None]:
        """Write the pending edits before the block moves or deletes campaign files."""
        ...

    def follow_campaign(self, old_name: str, new_name: str | None) -> None:
        """Point the settings that name campaign old_name at new_name, or at none if it was deleted."""
        ...

    def apply_loaded_project(self, project: ProjectSettings, campaigns: list[Campaign]) -> None: ...

    def create_project(self, folder: Path) -> bool:
        """Initialize folder as a project and make it the open one. False, after reporting why, if that failed."""
        ...

    def close_project(self) -> None: ...


class Project(QObject):
    """The open project: leaving it, loading the next one and whether one is open or loading.

    Open, create, close and legacy migration all leave the open project
    through leave(), so none of them can skip a step. While a load runs,
    every one of them is refused with a message (invariant 9). Long-lived:
    switching folders resets it rather than replacing it.

    It owns the CampaignModel, which AppState fills until Project takes
    over entering a project, and the InventoryStore, which it resets after
    AppState applied the settings and campaigns (invariant 2). A renamed
    or deleted campaign updates the settings that name it before any view
    sees the row change (invariant 10), and every row change rebuilds the
    audio inventory, which is keyed by campaign name.
    """

    stateChanged = Signal()
    opened = Signal()  # after stateChanged, once a loaded or created project is the open one
    closed = Signal()  # after stateChanged, once no project is open

    def __init__(self, tasks: TaskRunner, notifier: Notifier, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._notifier = notifier
        self.inventory = InventoryStore(tasks, self)
        self.campaigns = CampaignModel(self.moving_files, self)
        # Connected before any view, and the model emits these before its row signals
        self.campaigns.campaignRenamed.connect(self._on_campaign_renamed)
        self.campaigns.campaignRemoved.connect(self._on_campaign_removed)
        self.campaigns.rowsInserted.connect(self._on_campaign_rows_changed)
        self.campaigns.rowsRemoved.connect(self._on_campaign_rows_changed)
        self.campaigns.dataChanged.connect(self._on_campaign_rows_changed)
        self._state: ProjectState | None = None
        self._loading = False
        self._is_open = False
        self._folder: Path | None = None
        self._loading_folder: Path | None = None

    def bind(self, state: ProjectState) -> None:
        """Set the state that leaving flushes and a load fills. The composition root calls this once."""
        self._state = state

    def _get_loading(self) -> bool:
        return self._loading

    def _get_is_open(self) -> bool:
        return self._is_open

    loading = Property(bool, _get_loading, notify=stateChanged)
    is_open = Property(bool, _get_is_open, notify=stateChanged)

    @property
    def folder(self) -> Path | None:
        """The open project's folder, None while none is open."""
        return self._folder

    @property
    def settings(self) -> ProjectSettings | None:
        """The open project's settings, None while none is open."""
        return self._state.project if self._state is not None else None

    def flush_review(self) -> bool:
        """Write the pending detection edits before their CSVs are rewritten (invariant 4). False if some failed."""
        return self._state is None or self._state.flush_review()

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
            if self._state is not None:
                self._state.flush_and_discard()
        finally:
            self._tasks.resume(TaskScope.PROJECT)
        return True

    def open(self, folder: Path) -> bool:
        """Leave the open project and load folder on a read-only task. False if refused.

        The open project stays open until the load succeeds, and stays open
        if it fails.
        """
        if not self.leave():
            return False
        # Captures only the folder, a value, so the pool thread touches no QObject
        task = self._tasks.start(lambda _context: load_project(folder), writes=False, key=LOAD_KEY)
        if task is None:
            return False
        task.succeeded.connect(self._on_load_succeeded)
        task.failed.connect(self._on_load_failed)
        self._loading_folder = folder
        self._loading = True
        self.stateChanged.emit()
        return True

    def create(self, folder: Path) -> bool:
        """Leave the open project and initialize folder as the new one. False if refused or creation failed."""
        if not self.leave():
            return False
        if self._state is None or not self._state.create_project(folder):
            return False
        self.inventory.reset(AudioInventory(), None, folder)
        self._enter(folder)
        return True

    def close(self) -> bool:
        """Leave the open project and open none. False if refused."""
        if not self.leave():
            return False
        if self._state is not None:
            self._state.close_project()
        self.inventory.reset(AudioInventory(), None, None)
        self._folder = None
        self._is_open = False
        self.stateChanged.emit()
        self.closed.emit()
        return True

    def moving_files(self) -> AbstractContextManager[None]:
        """The hook a campaign folder rename or delete runs in, so pending edits are written first (invariant 4)."""
        assert self._state is not None
        return self._state.moving_files()

    @Slot(str, str)
    def _on_campaign_renamed(self, old_name: str, new_name: str) -> None:
        if self._state is not None:
            self._state.follow_campaign(old_name, new_name)

    @Slot(str)
    def _on_campaign_removed(self, name: str) -> None:
        if self._state is not None:
            self._state.follow_campaign(name, None)

    @Slot()
    def _on_campaign_rows_changed(self) -> None:
        self.inventory.refresh_audio()

    @Slot(object)
    def _on_load_succeeded(self, result: ProjectLoadResult) -> None:
        if self._state is not None:
            self._state.apply_loaded_project(result.project, result.campaigns)
        self.inventory.reset(result.audio_inventory, result.analysis_inventory, result.project.folder)
        self._loading_folder = None
        self._loading = False
        self._enter(result.project.folder)

    @Slot(str)
    def _on_load_failed(self, message: str) -> None:
        name = self._loading_folder.name if self._loading_folder is not None else ""
        self._loading_folder = None
        self._loading = False
        self.stateChanged.emit()
        self._notifier.post_error("Error", f"Failed to open {name}: {message}")

    def _enter(self, folder: Path) -> None:
        self._folder = folder
        self._is_open = True
        self.stateChanged.emit()
        self.opened.emit()
