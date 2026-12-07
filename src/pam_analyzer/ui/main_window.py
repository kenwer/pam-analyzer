import logging
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Slot
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QGuiApplication,
    QKeySequence,
    QPalette,
    QSessionManager,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..domain import AnalysisRunner, logging_setup, paths, shared_locales
from ..infrastructure import models_folder
from ..orchestrators import (
    AnalysisOrchestrator,
    AppUpdateOrchestrator,
    AudioImportOrchestrator,
    ModelInstallOrchestrator,
    SnippetExportOrchestrator,
    UpdateState,
)
from ..runtime import Notifier, TaskRunner, TaskScope
from ..session import Project
from ..widgets import MapPickerWidget
from .dialogs.about_dialog import show_about_dialog
from .dialogs.shortcuts_dialog import ShortcutsDialog
from .dialogs.update_dialog import UpdateDialog
from .panels.birdnet_panel import BirdNetPanel
from .panels.campaigns_panel import CampaignsPanel
from .panels.examine_panel import ExaminePanel
from .panels.project_panel import ProjectPanel
from .panels.welcome_panel import WelcomePanel
from .settings import AppSettings
from .toasts import open_in_file_manager, show_error_toast, show_info_toast, show_warning_toast
from .ui_main_window import Ui_MainWindow

# How long quitting waits for the writing tasks, then main() exits without Qt teardown (invariant 7)
_QUIT_TIMEOUT_S = 5.0

CHECK_FOR_UPDATES_TEXT = "Check for Updates..."
STARTUP_CHECK_TEXT = "Check for Updates at Startup"
LOG_LEVEL_NAMES = ("Debug", "Info", "Warning", "Error", "Critical")


class MainWindow(QMainWindow):
    def __init__(
        self,
        analysis_runners: Mapping[str, AnalysisRunner],
        audio_import: AudioImportOrchestrator,
        settings: AppSettings,
        tasks: TaskRunner,
        notifier: Notifier,
        project: Project,
        model_install: ModelInstallOrchestrator,
        app_update: AppUpdateOrchestrator,
        analysis: AnalysisOrchestrator,
        snippet_export: SnippetExportOrchestrator,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self)
        self._widen_tab_selection_contrast()  # TODO: Recheck on the next Qt upgrade, this may be fixed upstream

        self._settings = settings
        self._tasks = tasks
        self._notifier = notifier
        self._project = project
        self._app_update = app_update

        self._shortcuts_dialog: ShortcutsDialog | None = None

        # Welcome page: mount WelcomePanel into the stacked widget's first page
        self._welcome_panel = WelcomePanel(self.ui.welcome_page)
        welcome_layout = QVBoxLayout(self.ui.welcome_page)
        welcome_layout.setContentsMargins(0, 0, 0, 0)
        welcome_layout.addWidget(self._welcome_panel)

        self._campaigns_panel = CampaignsPanel(
            project,
            audio_import,
            settings,
            self.ui.campaigns_tab,
        )
        self._mount_tab(self.ui.campaigns_tab, self._campaigns_panel, "Campaigns")

        available_locales = shared_locales(analysis_runners.values())
        self._project_panel = ProjectPanel(project, available_locales, self.ui.project_tab)
        self._mount_tab(self.ui.project_tab, self._project_panel, "Project")

        # The Import Audio tab is gone in step 3: imports now live inside the
        # campaign view. Remove the placeholder so users don't see an empty tab.
        import_idx = self.ui.tab_widget.indexOf(self.ui.import_tab)
        if import_idx != -1:
            self.ui.tab_widget.removeTab(import_idx)

        self._birdnet_panel = BirdNetPanel(
            project, analysis_runners, model_install, analysis, self.ui.birdnet_tab
        )
        self._mount_tab(self.ui.birdnet_tab, self._birdnet_panel, "BirdNET")

        self._examine_panel = ExaminePanel(
            project,
            snippet_export,
            settings,
            self.ui.examine_tab,
        )
        self._mount_tab(self.ui.examine_tab, self._examine_panel, "Examine")
        self.ui.tab_widget.setCurrentWidget(self._project_panel)

        self._birdnet_panel.showResultsRequested.connect(
            lambda: self.ui.tab_widget.setCurrentWidget(self._examine_panel)
        )
        self._birdnet_panel.campaignActivated.connect(self._examine_campaign)

        self._wire_actions()
        self._wire_state()
        self._wire_welcome()
        self._restore_geometry()
        self._on_project_state_changed()
        self._rebuild_recent_menu()
        self._show_welcome()

    def prewarm_map(self) -> None:
        """Build the campaign map's Qt Quick view ahead of its first show."""
        for picker in self.findChildren(MapPickerWidget):
            picker.prewarm()

    def _widen_tab_selection_contrast(self) -> None:
        """Make the current tab visible under the Windows 11 style.

        That style fills the selected tab with 70% white over palette.base(),
        which is white as well, so the tabs come out pixel-identical. Giving the
        tab bar the window color as its base restores the intended contrast.
        Recheck on the next Qt upgrade, this may be fixed upstream by then.
        """
        if sys.platform != "win32":
            return
        tab_bar = self.ui.tab_widget.tabBar()
        palette = tab_bar.palette()
        palette.setColor(QPalette.ColorRole.Base, palette.color(QPalette.ColorRole.Window))
        tab_bar.setPalette(palette)

    def _mount_tab(self, placeholder: QWidget, panel: QWidget, label: str) -> None:
        idx = self.ui.tab_widget.indexOf(placeholder)
        self.ui.tab_widget.removeTab(idx)
        self.ui.tab_widget.insertTab(idx, panel, label)

    # wiring

    def _wire_actions(self) -> None:
        self.ui.action_new.triggered.connect(self._on_new)
        self.ui.action_open_project_folder.triggered.connect(self._on_open_project_folder)
        self.ui.action_close.triggered.connect(self._on_close_project)
        self.ui.action_clear_recent.triggered.connect(self._on_clear_recent)
        self.ui.recent_projects_menu.triggered.connect(self._on_recent_chosen)
        self.ui.action_quit.triggered.connect(self.close)
        self.ui.action_open_log_folder.triggered.connect(lambda: self._reveal_folder(paths.log_dir()))
        self.ui.action_open_models_folder.triggered.connect(lambda: self._reveal_folder(models_folder()))
        self.ui.action_open_install_folder.triggered.connect(lambda: self._reveal_folder(paths.install_dir()))
        # Platform shortcuts can't be expressed in the .ui file, which only stores fixed key strings
        self.ui.action_open_project_folder.setShortcuts(QKeySequence.StandardKey.Open)
        self.ui.action_quit.setShortcuts(QKeySequence.StandardKey.Quit)
        self.ui.action_keyboard_shortcuts.setShortcuts(
            [QKeySequence("Ctrl+/"), *QKeySequence.keyBindings(QKeySequence.StandardKey.HelpContents)]
        )
        # Windows has no Quit shortcut, Alt+F4 closes the window instead, and names the action Exit
        if sys.platform == "win32":
            self.ui.action_quit.setText("E&xit")
        self.ui.action_keyboard_shortcuts.triggered.connect(self._on_keyboard_shortcuts)
        self.ui.action_about.triggered.connect(self._on_about)
        self._wire_log_level_menu()
        self._wire_update_ui()

    def _wire_update_ui(self) -> None:
        """The update entries in the Help menu, between Keyboard Shortcuts and Debug, and the status bar link."""
        debug = self.ui.menu_debug.menuAction()
        self._update_action = QAction(CHECK_FOR_UPDATES_TEXT, self)
        self._update_action.triggered.connect(self._on_update_activated)
        self.ui.menu_help.insertAction(debug, self._update_action)
        startup_check = QAction(STARTUP_CHECK_TEXT, self)
        startup_check.setCheckable(True)
        startup_check.setChecked(self._settings.check_updates_at_startup)
        # triggered, not toggled, so the setChecked above writes nothing back
        startup_check.triggered.connect(self._on_startup_check_triggered)
        self.ui.menu_help.insertAction(debug, startup_check)
        self.ui.menu_help.insertSeparator(debug)
        # Its own widget, as a temporary message clears the bar's message slot and with it anything shown there
        self._activity_label = QLabel(self)
        self.ui.status_bar.addWidget(self._activity_label)
        # A QPushButton's macOS bezel would nearly double the status bar's height
        self._update_button = QToolButton(self)
        self._update_button.setFont(QApplication.font())  # QToolButton defaults to a 10pt font on macOS
        self._update_button.clicked.connect(self._on_update_activated)
        self._update_button.hide()
        self.ui.status_bar.addPermanentWidget(self._update_button)
        self._app_update.stateChanged.connect(self._on_update_state_changed)
        self._app_update.progress.connect(self._on_update_progress)
        self._app_update.checkFinished.connect(self._on_update_checked)

    @Slot(bool)
    def _on_startup_check_triggered(self, checked: bool) -> None:
        self._settings.check_updates_at_startup = checked

    def _update_version(self) -> str:
        update = self._app_update.update
        return update.version if update else ""

    @Slot(object)
    def _on_update_state_changed(self, state: UpdateState) -> None:
        version = self._update_version()
        texts = {
            UpdateState.AVAILABLE: (f"Update to {version}", f"Update to {version}..."),
            UpdateState.DOWNLOADING: (f"Downloading {version}...", "Downloading Update..."),
            UpdateState.READY: ("Install and relaunch", "Install and Relaunch"),
        }
        status_text, action_text = texts.get(state, ("", CHECK_FOR_UPDATES_TEXT))
        self._set_update_status(status_text)
        self._update_action.setText(action_text)
        self._update_action.setEnabled(state not in (UpdateState.CHECKING, UpdateState.DOWNLOADING))
        if state is UpdateState.READY:
            show_info_toast(
                self,
                "Update ready",
                f"PAM Analyzer {version} is downloaded.",
                links=[("Install and relaunch", self._install_update_and_relaunch)],
            )

    @Slot(object, object)
    def _on_update_progress(self, done: int, total: int) -> None:
        if total:
            self._set_update_status(f"Downloading {self._update_version()}: {100 * done // total}%")

    @Slot(bool, bool)
    def _on_update_checked(self, found: bool, manual: bool) -> None:
        if not found:
            if manual:
                version = self._app_update.current_version
                show_info_toast(self, "You're up to date", f"PAM Analyzer {version} is the latest version")
        elif self._app_update.state is UpdateState.AVAILABLE:
            if manual:
                self._show_update_dialog()
            else:
                show_info_toast(
                    self,
                    "Update available",
                    f"PAM Analyzer {self._update_version()} is available.",
                    links=[("What's new", self._show_update_dialog)],
                )

    def _set_update_status(self, text: str) -> None:
        self._update_button.setText(text)
        self._update_button.setVisible(bool(text))

    def _show_update_dialog(self) -> None:
        update = self._app_update.update
        if update is None:
            return
        reason = self._app_update.block_reason()
        if not UpdateDialog(update, self._app_update.current_version, reason, self).exec():
            return
        if reason:
            QDesktopServices.openUrl(QUrl(update.page_url))
        else:
            self._app_update.start_download()

    def _on_update_activated(self) -> None:
        """The update menu action or the status bar link was clicked."""
        state = self._app_update.state
        if state is UpdateState.AVAILABLE:
            self._show_update_dialog()
        elif state is UpdateState.READY:
            self._install_update_and_relaunch()
        elif state is UpdateState.DOWNLOADING:
            answer = QMessageBox.question(self, "Cancel update?", "Stop downloading the update?")
            if answer == QMessageBox.StandardButton.Yes:
                self._app_update.cancel_download()
        else:
            self._app_update.check(manual=True)

    def _install_update_and_relaunch(self) -> None:
        """Quit so main() applies the ready update. A declined quit applies nothing."""
        if self._app_update.state is not UpdateState.READY:
            return
        if (blocker := self._app_update.restart_blocker()) is not None:
            show_error_toast(self, *blocker)
            return
        self._app_update.apply_on_exit(True)
        if not self.close():
            self._app_update.apply_on_exit(False)

    def _wire_log_level_menu(self) -> None:
        levels = logging.getLevelNamesMapping()
        current = logging_setup.current_level()
        group = QActionGroup(self)
        for name in LOG_LEVEL_NAMES:
            action = self.ui.menu_log_level.addAction(name)
            action.setCheckable(True)
            action.setData(levels[name.upper()])
            action.setChecked(action.data() == current)
            group.addAction(action)
        group.setEnabled(not logging_setup.is_locked())
        # triggered, not toggled: it fires only on user activation, so the
        # setChecked above cannot write the setting straight back.
        group.triggered.connect(self._on_log_level_chosen)

    def _wire_state(self) -> None:
        self._notifier.message.connect(self._show_message)
        self._notifier.info.connect(self._show_info)
        self._notifier.error.connect(self._show_error)
        self._tasks.activitiesChanged.connect(self._on_activities_changed)
        self._project.stateChanged.connect(self._on_project_state_changed)
        self._project.opened.connect(self._on_project_opened)
        self._project.closed.connect(self._show_welcome)
        if isinstance(app := QApplication.instance(), QGuiApplication):
            # Qt 6 sends no closeEvent when the OS session ends, only commitDataRequest.
            app.commitDataRequest.connect(self._on_commit_data_request)
            app.applicationStateChanged.connect(self._on_application_state_changed)

    @Slot(str)
    def _show_message(self, text: str) -> None:
        self.ui.status_bar.showMessage(text, 5000)

    @Slot(str, str)
    def _show_info(self, title: str, text: str) -> None:
        show_info_toast(self, title, text)

    @Slot(str, str)
    def _show_error(self, title: str, text: str) -> None:
        show_error_toast(self, title, text)

    @Slot()
    def _on_activities_changed(self) -> None:
        self._update_tab_lock()
        label = str(self._tasks.exclusive_activity)
        self._activity_label.setText(f"{label[:1].upper()}{label[1:]} running..." if label else "")

    def _examine_campaign(self, name: str) -> None:
        # An exclusive activity locks the other tabs, and switching would bypass that lock
        if self._tasks.exclusive_activity:
            return
        self._examine_panel.show_campaign(name)
        self.ui.tab_widget.setCurrentWidget(self._examine_panel)

    def _update_tab_lock(self) -> None:
        locked = bool(self._tasks.exclusive_activity)
        tab_bar = self.ui.tab_widget.tabBar()
        current = self.ui.tab_widget.currentIndex()
        for i in range(self.ui.tab_widget.count()):
            enabled = not locked or i == current
            tab_bar.setTabEnabled(i, enabled)
            # macOS Aqua style ignores the disabled state visually; override the text
            # color at the Qt level so the lock is perceptible. Other platforms render
            # disabled tabs correctly on their own. QColor() resets to palette default.
            if sys.platform == "darwin":
                tab_bar.setTabTextColor(i, QColor() if enabled else QColor(128, 128, 128, 160))

    def _wire_welcome(self) -> None:
        self._welcome_panel.newRequested.connect(self._on_new)
        self._welcome_panel.openProjectFolderRequested.connect(self._on_open_project_folder)
        self._welcome_panel.recentRequested.connect(self._open_recent)
        self._welcome_panel.removeRecentRequested.connect(self._forget_recent)
        self._welcome_panel.locateRecentRequested.connect(self._locate_recent)
        self._welcome_panel.folderDropped.connect(self._on_folder_dropped)

    # File menu handlers

    def _on_new(self) -> None:
        if not self._project.can_leave():
            return
        dialog = QFileDialog(self, "Choose or create the project folder", self._settings.last_directory)
        dialog.setFileMode(QFileDialog.FileMode.Directory)
        dialog.setOption(QFileDialog.Option.ShowDirsOnly)
        dialog.setLabelText(QFileDialog.DialogLabel.Accept, "Initialize Project")
        if dialog.exec() == QFileDialog.DialogCode.Accepted and dialog.selectedFiles():
            self._open_folder(Path(dialog.selectedFiles()[0]), confirm_create=False)

    def _on_open_project_folder(self) -> None:
        if not self._project.can_leave():
            return
        folder_str = QFileDialog.getExistingDirectory(
            self,
            "Open project folder",
            self._settings.last_directory,
        )
        if folder_str:
            self._open_folder(Path(folder_str), confirm_create=True)

    def _on_folder_dropped(self, folder_str: str) -> None:
        if not self._project.can_leave():
            return
        self._open_folder(Path(folder_str), confirm_create=True)

    def _open_folder(self, folder: Path, *, confirm_create: bool) -> None:
        """Open folder as a project, offering to initialize it if it is not one yet.

        New and Open differ only in whether initializing a fresh folder needs
        confirmation.
        """
        if paths.project_toml(folder).exists():
            self._open_project(folder)
            return
        if confirm_create:
            choice = QMessageBox.question(
                self,
                "Not a project",
                f"'{folder.name}' is not a PAM Analyzer project.\n"
                "Initialize it as a new project?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if choice != QMessageBox.StandardButton.Yes:
                return
        if not self._confirm_leaving():
            return
        with self._wait_cursor():
            self._project.create(folder)

    def _open_project(self, folder: Path) -> None:
        if not self._confirm_leaving():
            return
        with self._wait_cursor():
            started = self._project.open(folder)
        if started:
            # The welcome tagline stands in as the loading indicator, even over an open project
            self.ui.content_stack.setCurrentWidget(self.ui.welcome_page)
            self._welcome_panel.set_loading(folder.name)

    def _confirm_leaving(self) -> bool:
        """Ask before the open project's activities stop. False while a load runs or if the user keeps them."""
        if not self._project.can_leave():
            return False
        busy = list(self._tasks.activity_labels(TaskScope.PROJECT))
        return not busy or self._confirm_stop(busy, "Switch projects", "Switching projects")

    @contextmanager
    def _wait_cursor(self) -> Generator[None]:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            yield
        finally:
            QApplication.restoreOverrideCursor()

    @Slot()
    def _on_project_state_changed(self) -> None:
        settings = self._project.settings
        loading = self._project.loading
        # The welcome panel disables its own buttons while a load runs
        for action in (self.ui.action_new, self.ui.action_open_project_folder, self.ui.recent_projects_menu.menuAction()):
            action.setEnabled(not loading)
        self.ui.action_close.setEnabled(settings is not None and not loading)
        title = f"PAM Analyzer {__version__}"
        self.setWindowTitle(f"{title} - {settings.name}" if settings is not None else title)
        if loading:
            return
        self._welcome_panel.clear_loading()
        # A failed load leaves the open project open
        if self._project.is_open and self.ui.content_stack.currentWidget() is self.ui.welcome_page:
            self._show_tabs()

    @Slot()
    def _on_project_opened(self) -> None:
        self._show_tabs()
        folder = self._project.folder
        if folder is None:
            return
        self._remember(folder)

    def _on_close_project(self) -> None:
        if not self._confirm_leaving():
            return
        with self._wait_cursor():
            self._project.close()

    def _on_clear_recent(self) -> None:
        self._settings.clear_recent_projects()
        self._rebuild_recent_menu()

    def _on_log_level_chosen(self, action: QAction) -> None:
        level = int(action.data())
        self._settings.log_level = logging.getLevelName(level)
        logging_setup.set_level(level)

    def _reveal_folder(self, folder: Path) -> None:
        # Nothing is logged or downloaded until first needed, so the folder may not exist yet
        folder.mkdir(parents=True, exist_ok=True)
        open_in_file_manager(folder)

    def _on_keyboard_shortcuts(self) -> None:
        if self._shortcuts_dialog is None:
            self._shortcuts_dialog = ShortcutsDialog(self)
        self._shortcuts_dialog.show()
        self._shortcuts_dialog.raise_()
        self._shortcuts_dialog.activateWindow()

    def _on_about(self) -> None:
        show_about_dialog(self)

    # recent projects submenu

    def _remember(self, path: Path) -> None:
        self._settings.add_recent_project(str(path))
        self._rebuild_recent_menu()

    def _rebuild_recent_menu(self) -> None:
        menu = self.ui.recent_projects_menu
        menu.clear()
        recent = self._settings.recent_projects
        if not recent:
            empty = menu.addAction("No recent projects")
            empty.setEnabled(False)
        else:
            for path_str in recent:
                menu.addAction(paths.contract_user_path(path_str)).setData(path_str)
        menu.addSeparator()
        self.ui.action_clear_recent.setEnabled(bool(recent))
        menu.addAction(self.ui.action_clear_recent)
        self._welcome_panel.set_recent_projects(recent)

    def _on_recent_chosen(self, action: QAction) -> None:
        if path_str := action.data():  # Clear Recent shares the menu but carries no data
            self._open_recent(path_str)

    def _open_recent(self, path_str: str) -> None:
        if not self._project.can_leave():
            return
        path = Path(path_str)
        if path.is_dir() and paths.project_toml(path).exists():
            self._open_project(path)
            return

        show_warning_toast(
            self,
            "Project not found",
            f"The project is no longer accessible:\n{path}\n",
            links=[
                ("Locate…", lambda: self._locate_recent(path_str)),
                ("Remove from list", lambda: self._forget_recent(path_str)),
            ],
        )

    def _forget_recent(self, path_str: str) -> None:
        self._settings.remove_recent_project(path_str)
        self._rebuild_recent_menu()

    def _locate_recent(self, path_str: str) -> None:
        """Point a recent entry at the folder its project moved to, then open it."""
        if not self._project.can_leave():
            return
        start = next((p for p in Path(path_str).parents if p.is_dir()), Path(self._settings.last_directory))
        folder_str = QFileDialog.getExistingDirectory(self, "Locate project folder", str(start))
        if not folder_str:
            return
        folder = Path(folder_str)
        if not paths.project_toml(folder).exists():
            show_info_toast(self, "Not a project folder", f"{folder} does not contain a PAM Analyzer project.")
            return
        self._settings.replace_recent_project(path_str, str(folder))
        self._rebuild_recent_menu()
        self._open_project(folder)

    # state reactions

    @Slot()
    def _show_welcome(self) -> None:
        self._welcome_panel.set_recent_projects(self._settings.recent_projects)
        self.ui.content_stack.setCurrentWidget(self.ui.welcome_page)

    def _show_tabs(self) -> None:
        self.ui.content_stack.setCurrentWidget(self.ui.tabs_page)
        # Always land on the Project tab when a new project loads.
        self.ui.tab_widget.setCurrentIndex(self.ui.tab_widget.indexOf(self._project_panel))

    # geometry / close

    def _restore_geometry(self) -> None:
        geom = self._settings.window_geometry
        if geom is not None:
            self.restoreGeometry(geom)

    def _on_commit_data_request(self, _manager: QSessionManager) -> None:
        # The session ends with the app, so an error shown now could no longer be read
        self._project.flush(quiet=True)

    def _on_application_state_changed(self, state: Qt.ApplicationState) -> None:
        # The user may be about to copy or share the project folder.
        if state != Qt.ApplicationState.ApplicationActive:
            self._project.flush()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Ask, hide, write the pending edits, then stop every task and wait for the writing ones.

        The same drain and wait as leaving a project. A pool task needs no
        event loop to return, so the wait blocks and no slot runs meanwhile.
        Read-only tasks are not waited for, main() exits past them. The
        spectrogram's unparented render thread stops later, when main()
        deletes the window.
        """
        busy = list(self._tasks.activity_labels())
        if busy and not self._confirm_stop(busy, "Quit", "Quitting"):
            event.ignore()
            return
        self._settings.window_geometry = self.saveGeometry()
        self.hide()
        self._project.flush(quiet=True)
        self._tasks.drain()
        self._tasks.wait_for_writers(None, _QUIT_TIMEOUT_S)
        super().closeEvent(event)
        QApplication.quit()  # closing a hidden window does not emit lastWindowClosed

    def _confirm_stop(self, busy: list[str], action: str, doing: str) -> bool:
        """Ask whether to stop the busy tasks, e.g. action "Quit" with doing "Quitting"."""
        if len(busy) == 1:
            msg = f"A {busy[0]} is running. {doing} will stop it."
        else:
            joined = ", ".join(busy)
            msg = f"Background tasks are running ({joined}). {doing} will stop them."
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(f"{action}?")
        box.setText(msg)
        action_btn = box.addButton(action, QMessageBox.ButtonRole.DestructiveRole)
        keep_btn = box.addButton("Keep running", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep_btn)
        box.exec()
        return box.clickedButton() is action_btn
