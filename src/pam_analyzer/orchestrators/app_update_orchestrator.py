import logging
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from pathlib import Path

from PySide6.QtCore import Property, QObject, Signal, Slot

from ..infrastructure.http_download import DownloadCancelled, DownloadError
from ..infrastructure.update import feed
from ..infrastructure.update.feed import Update, UpdateError
from ..infrastructure.update.install import AppInstall, required_space
from ..runtime import Notifier, Task, TaskCancelled, TaskContext, TaskRunner, TaskScope

_log = logging.getLogger(__name__)

NO_INSTALL_REASON = "This copy cannot update itself. Install the new version from the download page."
CHECK_KEY = "app-update-check"
DOWNLOAD_KEY = "app-update-download"


class UpdateState(Enum):
    IDLE = auto()
    CHECKING = auto()
    AVAILABLE = auto()
    DOWNLOADING = auto()
    READY = auto()


@dataclass(frozen=True)
class UpdateSource:
    """Where updates come from and what they replace. install is None when the app cannot install by itself."""

    current_version: str
    install: AppInstall | None
    feed_url: str
    asset_name: str | None


@dataclass(frozen=True)
class _Checked:
    update: Update | None
    staged: Path | None  # a payload an earlier session downloaded for update


@dataclass(frozen=True)
class _Failed:
    message: str


def check_for_update(source: UpdateSource, reuse_staged: bool, _context: TaskContext) -> _Checked | _Failed:
    """Clear applied updates, ask the feed for a newer release and look for one staged earlier.

    reuse_staged is False when the install is blocked, since a staged update
    would then offer an install that cannot work.
    """
    # Here rather than in a task of its own, so it never prunes the staging
    # folder at the same time as the staged lookup below
    if source.install is not None:
        source.install.cleanup(source.current_version)
    try:
        releases = feed.fetch_releases(source.feed_url)
        update = feed.find_update(releases, source.current_version, source.asset_name)
    except UpdateError as exc:
        return _Failed(str(exc))
    if update is None or source.install is None or not reuse_staged:
        return _Checked(update, None)
    try:
        return _Checked(update, source.install.staged_payload(update))
    except Exception as exc:  # a broken staged copy only means downloading again
        _log.info("no reusable staged update: %s", exc)
        return _Checked(update, None)


def download_update(install: AppInstall, update: Update, context: TaskContext) -> Path | _Failed:
    """Download, verify and prepare update, or reuse one staged earlier. Returns the payload."""

    def report(done: int, total: int) -> None:
        context.report((done, total))

    try:
        return install.fetch_payload(update, report, context.is_cancelled)
    except DownloadCancelled:
        raise TaskCancelled from None
    except (UpdateError, DownloadError, OSError) as exc:
        # str(), no traceback: a network or disk failure is not a bug, and TaskRunner logs the others
        _log.warning("update download failed: %s", str(exc))
        return _Failed(str(exc))


class AppUpdateOrchestrator(QObject):
    """Checks for, downloads and stages an app update, and applies it after quit when asked to.

    Both steps are read-only APP-scope tasks with no activity, so the quit
    prompt does not list them and quitting abandons them. A partial download
    resumes next time. main() calls apply_pending_update() after the event
    loop ends, so a declined quit applies nothing.
    """

    stateChanged = Signal(object)  # UpdateState
    progress = Signal(object, object)  # done and total bytes, object as installers approach Qt's 32-bit int
    checkFinished = Signal(bool, bool)  # found an update, the check was manual. Not emitted for a failed check

    def __init__(self, tasks: TaskRunner, notifier: Notifier, source: UpdateSource, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._notifier = notifier
        self._source = source
        self._state = UpdateState.IDLE
        self._update: Update | None = None
        self._payload: Path | None = None
        self._manual = False
        self._apply_on_exit = False
        self._download: Task | None = None  # only while DOWNLOADING, TaskRunner deletes it after finished
        self._apply_failed = source.install is not None and source.install.take_apply_failure()

    def _get_state(self) -> UpdateState:
        return self._state

    state = Property(object, _get_state, notify=stateChanged)

    @property
    def update(self) -> Update | None:
        return self._update

    @property
    def current_version(self) -> str:
        return self._source.current_version

    def block_reason(self) -> str | None:
        """Why the app cannot install an update by itself, or None when it can."""
        install = self._source.install
        if install is None:
            return NO_INSTALL_REASON
        if self._apply_failed:
            return install.apply_failed_reason
        return install.unwritable_reason()

    def restart_blocker(self) -> tuple[str, str] | None:
        """A title and text for why the ready update cannot be applied right now, or None."""
        install = self._source.install
        return None if install is None else install.restart_blocker()

    def check(self, manual: bool = False) -> None:
        if self._state in (UpdateState.CHECKING, UpdateState.DOWNLOADING):
            return
        task = self._tasks.start(
            partial(check_for_update, self._source, self.block_reason() is None),
            writes=False,
            scope=TaskScope.APP,
            key=CHECK_KEY,
        )
        if task is None:
            return
        self._manual = manual
        self._set_state(UpdateState.CHECKING)
        task.succeeded.connect(self._on_checked)
        task.failed.connect(self._on_check_failed)

    def start_download(self) -> bool:
        """Download the available update. False, after posting why, if it cannot start."""
        install, update = self._source.install, self._update
        if update is None or install is None or self._state is not UpdateState.AVAILABLE:
            return False
        if not install.free_space_ok(update):
            size_gb = required_space(update) / 1e9
            self._notifier.post_error(
                "Not enough disk space", f"The update needs about {size_gb:.1f} GB of free space."
            )
            return False
        task = self._tasks.start(
            partial(download_update, install, update), writes=False, scope=TaskScope.APP, key=DOWNLOAD_KEY
        )
        if task is None:
            return False
        self._set_state(UpdateState.DOWNLOADING)
        task.progress.connect(self._on_progress)
        task.succeeded.connect(self._on_downloaded)
        task.failed.connect(self._on_download_failed)
        task.cancelled.connect(self._on_download_cancelled)
        self._download = task
        return True

    def cancel_download(self) -> None:
        if self._download is not None:
            self._download.cancel()

    def apply_on_exit(self, enabled: bool) -> None:
        """Whether apply_pending_update installs the ready update. MainWindow sets it around its close."""
        self._apply_on_exit = enabled and self._state is UpdateState.READY

    def apply_pending_update(self) -> None:
        """Install the ready update if apply_on_exit asked for it. main() calls this after the event loop."""
        if self._apply_on_exit and self._source.install is not None and self._payload is not None:
            self._source.install.apply(self._payload)

    @Slot(object)
    def on_draining(self, scope: TaskScope) -> None:
        """Connected to TaskRunner.draining. The update belongs to no project, so only quitting stops it."""
        if scope is TaskScope.APP:
            self.stop()

    def stop(self) -> None:
        """Drop a running check or download. A ready update stays ready, so it can still be applied."""
        if self._state is UpdateState.CHECKING:
            self._set_state(UpdateState.IDLE)
        elif self._state is UpdateState.DOWNLOADING:
            self.cancel_download()
            self._set_state(UpdateState.AVAILABLE)

    @Slot(object)
    def _on_checked(self, result: object) -> None:
        if self._state is not UpdateState.CHECKING:
            return
        if isinstance(result, _Failed):
            self._on_check_failed(result.message)
            return
        assert isinstance(result, _Checked)
        if result.update is None:
            self._set_state(UpdateState.IDLE)
            self.checkFinished.emit(False, self._manual)
            return
        self._update = result.update
        if result.staged is not None:
            self._payload = result.staged
            self._set_state(UpdateState.READY)
        else:
            self._set_state(UpdateState.AVAILABLE)
        self.checkFinished.emit(True, self._manual)

    @Slot(str)
    def _on_check_failed(self, message: str) -> None:
        if self._state is not UpdateState.CHECKING:
            return
        _log.info("update check failed: %s", message)
        self._set_state(UpdateState.IDLE)
        if self._manual:
            self._notifier.post_error("Update check failed", message)

    @Slot(object)
    def _on_progress(self, value: object) -> None:
        match value:
            case (int() as done, int() as total) if self._state is UpdateState.DOWNLOADING:
                self.progress.emit(done, total)

    @Slot(object)
    def _on_downloaded(self, result: object) -> None:
        if self._state is not UpdateState.DOWNLOADING:
            return
        if isinstance(result, _Failed):
            self._on_download_failed(result.message)
            return
        assert isinstance(result, Path)
        self._payload = result
        self._set_state(UpdateState.READY)

    @Slot(str)
    def _on_download_failed(self, message: str) -> None:
        if self._state is UpdateState.DOWNLOADING:
            self._set_state(UpdateState.AVAILABLE)
            self._notifier.post_error("Update download failed", message)

    @Slot()
    def _on_download_cancelled(self) -> None:
        if self._state is UpdateState.DOWNLOADING:
            self._set_state(UpdateState.AVAILABLE)

    def _set_state(self, state: UpdateState) -> None:
        if state is not UpdateState.DOWNLOADING:
            self._download = None
        self._state = state
        self.stateChanged.emit(state)
