"""The app update's Help menu entries and status bar link."""

from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import QApplication, QMainWindow, QMenu, QMessageBox, QToolButton

from ..orchestrators import AppUpdateOrchestrator, UpdateState
from .dialogs.update_dialog import UpdateDialog
from .settings import AppSettings
from .toasts import show_error_toast, show_info_toast

CHECK_FOR_UPDATES_TEXT = "Check for Updates..."
STARTUP_CHECK_TEXT = "Check for Updates at Startup"


class UpdateControls(QObject):
    """Shows the AppUpdateOrchestrator's state and turns clicks into its next step.

    Installing quits through window.close(), so the window's quit
    confirmation and flush still run first.
    """

    def __init__(
        self,
        window: QMainWindow,
        app_update: AppUpdateOrchestrator,
        settings: AppSettings,
        menu: QMenu,
        before: QAction,
    ) -> None:
        super().__init__(window)
        self._window = window
        self._app_update = app_update
        self._settings = settings

        self.action = QAction(CHECK_FOR_UPDATES_TEXT, self)
        self.action.triggered.connect(self._on_activated)
        menu.insertAction(before, self.action)
        startup_check = QAction(STARTUP_CHECK_TEXT, self)
        startup_check.setCheckable(True)
        startup_check.setChecked(settings.check_updates_at_startup)
        # triggered, not toggled, so the setChecked above writes nothing back
        startup_check.triggered.connect(self._on_startup_check_triggered)
        menu.insertAction(before, startup_check)
        menu.insertSeparator(before)

        # A QPushButton's macOS bezel would nearly double the status bar's height
        self.button = QToolButton(window)
        self.button.setFont(QApplication.font())  # QToolButton defaults to a 10pt font on macOS
        self.button.clicked.connect(self._on_activated)
        self.button.hide()
        window.statusBar().addPermanentWidget(self.button)

        app_update.stateChanged.connect(self._on_state_changed)
        app_update.progress.connect(self._on_progress)
        app_update.checkFinished.connect(self._on_checked)

    def install_and_relaunch(self) -> None:
        """Quit so main() applies the ready update. A declined quit applies nothing."""
        if self._app_update.state is not UpdateState.READY:
            return
        if (blocker := self._app_update.restart_blocker()) is not None:
            show_error_toast(self._window, *blocker)
            return
        self._app_update.apply_on_exit(True)
        if not self._window.close():
            self._app_update.apply_on_exit(False)

    @Slot(bool)
    def _on_startup_check_triggered(self, checked: bool) -> None:
        self._settings.check_updates_at_startup = checked

    def _version(self) -> str:
        update = self._app_update.update
        return update.version if update else ""

    @Slot(object)
    def _on_state_changed(self, state: UpdateState) -> None:
        version = self._version()
        texts = {
            UpdateState.AVAILABLE: (f"Update to {version}", f"Update to {version}..."),
            UpdateState.DOWNLOADING: (f"Downloading {version}...", "Downloading Update..."),
            UpdateState.READY: ("Install and relaunch", "Install and Relaunch"),
        }
        status_text, action_text = texts.get(state, ("", CHECK_FOR_UPDATES_TEXT))
        self._set_status(status_text)
        self.action.setText(action_text)
        self.action.setEnabled(state not in (UpdateState.CHECKING, UpdateState.DOWNLOADING))
        if state is UpdateState.READY:
            show_info_toast(
                self._window,
                "Update ready",
                f"PAM Analyzer {version} is downloaded.",
                links=[("Install and relaunch", self.install_and_relaunch)],
            )

    @Slot(object, object)
    def _on_progress(self, done: int, total: int) -> None:
        if total:
            self._set_status(f"Downloading {self._version()}: {100 * done // total}%")

    @Slot(bool, bool)
    def _on_checked(self, found: bool, manual: bool) -> None:
        if not found:
            if manual:
                version = self._app_update.current_version
                show_info_toast(self._window, "You're up to date", f"PAM Analyzer {version} is the latest version")
        elif self._app_update.state is UpdateState.AVAILABLE:
            if manual:
                self._show_dialog()
            else:
                show_info_toast(
                    self._window,
                    "Update available",
                    f"PAM Analyzer {self._version()} is available.",
                    links=[("What's new", self._show_dialog)],
                )

    def _set_status(self, text: str) -> None:
        self.button.setText(text)
        self.button.setVisible(bool(text))

    def _show_dialog(self) -> None:
        update = self._app_update.update
        if update is None:
            return
        reason = self._app_update.block_reason()
        if not UpdateDialog(update, self._app_update.current_version, reason, self._window).exec():
            return
        if reason:
            QDesktopServices.openUrl(QUrl(update.page_url))
        else:
            self._app_update.start_download()

    def _on_activated(self) -> None:
        """The menu action or the status bar link was clicked."""
        state = self._app_update.state
        if state is UpdateState.AVAILABLE:
            self._show_dialog()
        elif state is UpdateState.READY:
            self.install_and_relaunch()
        elif state is UpdateState.DOWNLOADING:
            answer = QMessageBox.question(self._window, "Cancel update?", "Stop downloading the update?")
            if answer == QMessageBox.StandardButton.Yes:
                self._app_update.cancel_download()
        else:
            self._app_update.check(manual=True)
