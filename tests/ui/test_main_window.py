"""pytest-qt tests for MainWindow behaviour that spans several panels."""

import threading
import time
from pathlib import Path
from typing import cast

import pytest
import shiboken6
from PySide6.QtCore import SIGNAL, QCoreApplication, Qt
from PySide6.QtGui import QGuiApplication, QKeySequence, QSessionManager
from PySide6.QtTest import QSignalSpy

from pam_analyzer.app.services import Services
from pam_analyzer.domain import AnalysisRunResult, Campaign, FilterMode, ProjectSettings, RunStatus, paths
from pam_analyzer.infrastructure.http_download import DownloadCancelled
from pam_analyzer.orchestrators import RunPhase
from pam_analyzer.runtime import TaskContext, TaskScope
from pam_analyzer.session import inventory_store
from pam_analyzer.session import project as project_module
from pam_analyzer.ui import main_window
from pam_analyzer.ui.main_window import MainWindow
from pam_analyzer.widgets.spectrogram import SpectrogramWidget
from tests.conftest import (
    DEFAULT_MODEL_KEY,
    FAKE_MODEL_INFO,
    FakeRunner,
    FlakySave,
    ImporterUntilCancelled,
    folder_card,
    wait_until_cancelled,
)
from tests.ui.conftest import RecordingWindow, make_main_window


@pytest.fixture
def window(qtbot, services) -> RecordingWindow:
    w = make_main_window(services)
    qtbot.addWidget(w)
    return w


def _welcome_paths(window: MainWindow) -> list[str]:
    recent_list = window._welcome_panel.ui.recent_list
    return [recent_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(recent_list.count())]


def test_missing_recent_project_is_kept_until_removed_from_the_toast(
    window: MainWindow, tmp_path: Path, toasts
) -> None:
    missing = str(tmp_path / "unplugged-drive" / "project")
    kept = str(tmp_path / "other-project")
    window._settings.add_recent_project(kept)
    window._settings.add_recent_project(missing)
    window._rebuild_recent_menu()

    window._open_recent(missing)

    # A drive that is merely unplugged must not cost the user the entry.
    assert window._settings.recent_projects == [missing, kept]
    [(kind, title, text, kwargs)] = toasts
    assert (kind, title) == ("warning", "Project not found")
    assert missing in text

    links = dict(kwargs["links"])
    assert list(links) == ["Locate…", "Remove from list"]
    links["Remove from list"]()
    assert window._settings.recent_projects == [kept]
    assert _welcome_paths(window) == [kept]
    menu_texts = [a.text() for a in window.ui.recent_projects_menu.actions()]
    assert paths.contract_user_path(kept) in menu_texts
    assert paths.contract_user_path(missing) not in menu_texts


def test_debug_menu_opens_the_log_models_and_install_folders(
    window: MainWindow, tmp_path: Path, monkeypatch
) -> None:
    folders = {"log": tmp_path / "logs", "models": tmp_path / "models", "install": tmp_path / "install"}
    monkeypatch.setattr(main_window.paths, "log_dir", lambda: folders["log"])
    monkeypatch.setattr(main_window, "models_folder", lambda: folders["models"])
    monkeypatch.setattr(main_window.paths, "install_dir", lambda: folders["install"])
    opened = []
    monkeypatch.setattr(main_window, "open_in_file_manager", opened.append)

    assert window.ui.menu_debug.menuAction() in window.ui.menu_help.actions()
    debug_actions = window.ui.menu_debug.actions()
    assert window.ui.menu_log_level.menuAction() in debug_actions
    for action in (
        window.ui.action_open_log_folder,
        window.ui.action_open_models_folder,
        window.ui.action_open_install_folder,
    ):
        assert action in debug_actions
        action.trigger()

    assert opened == list(folders.values())
    assert all(folder.is_dir() for folder in opened)


def test_install_dir_is_the_package_folder_in_a_source_run() -> None:
    assert (paths.install_dir() / "__main__.py").is_file()
    assert paths.install_dir().name == "pam_analyzer"


def test_choosing_a_recent_project_from_the_menu_opens_it(window: MainWindow, tmp_path: Path, toasts) -> None:
    missing = str(tmp_path / "unplugged-drive" / "project")
    window._settings.add_recent_project(missing)
    window._rebuild_recent_menu()
    [entry] = [a for a in window.ui.recent_projects_menu.actions() if a.text() == paths.contract_user_path(missing)]

    entry.trigger()

    [(_kind, title, text, _kwargs)] = toasts
    assert title == "Project not found"
    assert missing in text


def test_removing_a_recent_project_on_the_welcome_screen_updates_settings_and_menu(
    window: MainWindow, tmp_path: Path
) -> None:
    first, second = str(tmp_path / "first"), str(tmp_path / "second")
    window._settings.add_recent_project(first)
    window._settings.add_recent_project(second)
    window._rebuild_recent_menu()

    window._welcome_panel.removeRecentRequested.emit(first)

    assert window._settings.recent_projects == [second]
    assert _welcome_paths(window) == [second]
    menu_texts = [a.text() for a in window.ui.recent_projects_menu.actions()]
    assert paths.contract_user_path(first) not in menu_texts


def _locate(window: MainWindow, monkeypatch, old: str, chosen: Path) -> list[Path]:
    """Run the Locate flow for *old* with the folder dialog answering *chosen*. Returns the folders opened."""
    monkeypatch.setattr(
        "pam_analyzer.ui.main_window.QFileDialog.getExistingDirectory", lambda *_a, **_k: str(chosen)
    )
    opened: list[Path] = []
    monkeypatch.setattr(window, "_open_project", opened.append)
    window._welcome_panel.locateRecentRequested.emit(old)
    return opened


def test_locate_replaces_the_entry_in_place_and_opens_the_project(
    window: MainWindow, tmp_path: Path, monkeypatch
) -> None:
    first, moved, last = (str(tmp_path / n) for n in ("first", "old-location", "last"))
    for p in (last, moved, first):
        window._settings.add_recent_project(p)
    new_folder = tmp_path / "new-location"
    new_folder.mkdir()
    paths.project_toml(new_folder).touch()

    opened = _locate(window, monkeypatch, moved, new_folder)

    assert window._settings.recent_projects == [first, str(new_folder), last]
    assert _welcome_paths(window) == [first, str(new_folder), last]
    assert opened == [new_folder]


def test_locate_rejects_a_folder_without_a_project(
    window: MainWindow, tmp_path: Path, monkeypatch, toasts
) -> None:
    moved = str(tmp_path / "old-location")
    window._settings.add_recent_project(moved)

    opened = _locate(window, monkeypatch, moved, tmp_path)

    assert window._settings.recent_projects == [moved]
    assert opened == []
    [(kind, title, _text, _kwargs)] = toasts
    assert (kind, title) == ("information", "Not a project folder")


@pytest.fixture
def confirm_stop(monkeypatch) -> list[list[str]]:
    """Answer the stop-running-tasks prompt with Quit, recording what it lists."""
    asked: list[list[str]] = []

    def _confirm(_self, busy, _action, _doing) -> bool:
        asked.append(busy)
        return True

    monkeypatch.setattr(MainWindow, "_confirm_stop", _confirm)
    return asked


def test_closing_an_idle_window_closes_at_once(window: RecordingWindow, confirm_stop) -> None:
    assert window.close()
    assert window.closed
    assert confirm_stop == []


class _RunnerUntilCancelled(FakeRunner):
    def __init__(self) -> None:
        self.running = threading.Event()
        self.cancelled = threading.Event()

    def run(self, *, progress, **kwargs) -> AnalysisRunResult:
        self.running.set()
        if not wait_until_cancelled(progress.is_cancelled):
            return AnalysisRunResult(status=RunStatus.COMPLETED)
        self.cancelled.set()
        return AnalysisRunResult(status=RunStatus.CANCELLED)


class _StuckRunner(FakeRunner):
    """Ignores cancellation, like a write the runner cannot interrupt, until released."""

    def __init__(self) -> None:
        self.running = threading.Event()
        self.release = threading.Event()
        self.returned = threading.Event()

    def run(self, **kwargs) -> AnalysisRunResult:
        self.running.set()
        self.release.wait()
        self.returned.set()
        return AnalysisRunResult(status=RunStatus.CANCELLED)


class _DownloadUntilCancelled(FakeRunner):
    def install_model(self, progress, cancelled) -> None:
        wait_until_cancelled(cancelled)
        raise DownloadCancelled


def _window_downloading(qtbot, services, tmp_path: Path, load_project) -> RecordingWindow:
    w = make_main_window(services)
    qtbot.addWidget(w)
    ProjectSettings(folder=tmp_path).save()
    load_project(tmp_path)
    assert services.model_install.start(DEFAULT_MODEL_KEY)
    w.show()
    return w


_downloading = pytest.mark.parametrize("analysis_runners", [{DEFAULT_MODEL_KEY: _DownloadUntilCancelled()}])


@_downloading
def test_quitting_asks_before_stopping_a_model_download(qtbot, services, tmp_path: Path, load_project, confirm_stop) -> None:
    w = _window_downloading(qtbot, services, tmp_path, load_project)

    w.close()

    qtbot.waitUntil(lambda: w.closed)
    assert confirm_stop == [[f"{FAKE_MODEL_INFO.name} model download"]]
    assert services.tasks.activity_labels() == ()
    assert services.tasks.running_count() == 0  # quitting waited for the writing install


@_downloading
def test_switching_projects_leaves_a_model_download_running(qtbot, services, tmp_path: Path, load_project, confirm_stop) -> None:
    """Models belong to no project, so a switch neither asks nor stops the download."""
    w = _window_downloading(qtbot, services, tmp_path, load_project)

    assert w._confirm_leaving()
    assert services.project.leave()

    assert confirm_stop == []
    assert services.model_install.install_progress(DEFAULT_MODEL_KEY) is not None
    services.model_install.cancel(DEFAULT_MODEL_KEY)
    qtbot.waitUntil(lambda: services.model_install.install_progress(DEFAULT_MODEL_KEY) is None)


def _until_cancelled():
    return pytest.mark.parametrize("analysis_runners", [{DEFAULT_MODEL_KEY: _RunnerUntilCancelled()}])


def _stuck():
    return pytest.mark.parametrize("analysis_runners", [{DEFAULT_MODEL_KEY: _StuckRunner()}])


def _window_running_analysis(qtbot, services, tmp_path: Path, load_project, runner) -> RecordingWindow:
    """A window whose analysis runs on runner, which must be the services' runner."""
    w = make_main_window(services, runner)
    qtbot.addWidget(w)
    Campaign(name="alpha", folder=tmp_path / "alpha", species_filter_mode=FilterMode.LIST).create()
    ProjectSettings(folder=tmp_path).save()
    load_project(tmp_path)
    assert services.analysis.start(DEFAULT_MODEL_KEY, ("alpha",))
    qtbot.waitUntil(runner.running.is_set)
    w.show()
    return w


@_until_cancelled()
def test_the_status_bar_shows_the_running_analysis_until_it_ends(
    qtbot, services, tmp_path: Path, load_project, analysis_runners
) -> None:
    w = _window_running_analysis(qtbot, services, tmp_path, load_project, analysis_runners[DEFAULT_MODEL_KEY])
    assert w._activity_label.text() == f"{DEFAULT_MODEL_KEY} analysis running..."
    tab_bar = w.ui.tab_widget.tabBar()
    assert not all(tab_bar.isTabEnabled(i) for i in range(tab_bar.count()))

    with qtbot.waitSignal(services.analysis.runFinished, timeout=5000):
        services.analysis.cancel()

    assert w.ui.status_bar.currentMessage() == "Analysis cancelled."
    assert w._activity_label.text() == ""
    assert all(tab_bar.isTabEnabled(i) for i in range(tab_bar.count()))


@pytest.fixture
def stuck_analysis(qtbot, services, tmp_path: Path, load_project, confirm_stop, analysis_runners):
    """A window whose analysis keeps running after the close cancels it, until released. Needs _stuck()."""
    runner = analysis_runners[DEFAULT_MODEL_KEY]
    w = _window_running_analysis(qtbot, services, tmp_path, load_project, runner)
    yield w, runner
    runner.release.set()


@_stuck()
def test_invariant_6_quitting_waits_for_the_analysis_run(stuck_analysis) -> None:
    w, runner = stuck_analysis
    releaser = threading.Timer(0.05, runner.release.set)
    releaser.start()

    assert w.close()

    assert w.closed
    assert not w.isVisible()
    assert runner.returned.is_set()  # the close blocked until the run returned
    releaser.join()


@_stuck()
def test_invariant_7_quitting_gives_up_on_a_stuck_analysis_after_the_deadline(
    stuck_analysis, services, monkeypatch
) -> None:
    w, runner = stuck_analysis
    monkeypatch.setattr(main_window, "_QUIT_TIMEOUT_S", 0.2)

    assert w.close()

    assert not runner.returned.is_set()
    assert services.tasks.running_count() == 1  # main() exits without Qt teardown


@_until_cancelled()
def test_closing_cancels_a_running_analysis(
    qtbot, services, tmp_path: Path, load_project, confirm_stop, analysis_runners
) -> None:
    runner = analysis_runners[DEFAULT_MODEL_KEY]
    w = _window_running_analysis(qtbot, services, tmp_path, load_project, runner)

    assert w.close()

    assert runner.cancelled.is_set()
    assert confirm_stop == [[f"{DEFAULT_MODEL_KEY} analysis"]]


@_until_cancelled()
def test_declining_the_quit_prompt_keeps_the_analysis_running(
    qtbot, services, tmp_path: Path, load_project, monkeypatch, analysis_runners
) -> None:
    runner = analysis_runners[DEFAULT_MODEL_KEY]
    w = _window_running_analysis(qtbot, services, tmp_path, load_project, runner)
    monkeypatch.setattr(MainWindow, "_confirm_stop", lambda *_a: False)

    assert not w.close()

    assert w.isVisible()
    assert services.analysis.phase is RunPhase.RUNNING
    with qtbot.waitSignal(services.analysis.runFinished, timeout=5000):
        services.analysis.cancel()


@pytest.fixture
def stuck_load(window: MainWindow, services: Services, tmp_path: Path, monkeypatch):
    """Start a project load that blocks, like a scan of a slow drive, until released."""
    release = threading.Event()

    def _stuck_load(_folder: Path) -> None:
        release.wait()
        raise OSError("drive released")

    monkeypatch.setattr(project_module, "load_project", _stuck_load)
    paths.project_toml(tmp_path).touch()
    window._open_project(tmp_path)
    assert services.project.loading
    yield release
    release.set()


def test_closing_does_not_wait_for_a_project_load(
    window: RecordingWindow, services: Services, stuck_load: threading.Event, confirm_stop
) -> None:
    window.show()

    assert window.close()

    assert services.tasks.running_count() == 1  # main() exits past it
    assert confirm_stop == []


def test_the_welcome_page_shows_the_load_until_it_fails(
    window: RecordingWindow, services: Services, stuck_load: threading.Event, qtbot, toasts
) -> None:
    assert window.ui.content_stack.currentWidget() is window.ui.welcome_page
    assert "Opening" in window._welcome_panel.ui.tagline_label.text()

    stuck_load.set()

    qtbot.waitUntil(lambda: not services.project.loading)
    assert "Opening" not in window._welcome_panel.ui.tagline_label.text()
    assert toasts[-1][0] == "error"
    assert "drive released" in toasts[-1][2]


def test_the_project_actions_are_disabled_while_a_project_loads(
    window: RecordingWindow, services: Services, stuck_load: threading.Event, qtbot
) -> None:
    actions = (
        window.ui.action_new,
        window.ui.action_open_project_folder,
        window.ui.recent_projects_menu.menuAction(),
        window.ui.action_close,
    )
    assert not any(action.isEnabled() for action in actions)

    stuck_load.set()

    qtbot.waitUntil(lambda: not services.project.loading)
    assert [action.isEnabled() for action in actions] == [True, True, True, False]  # the load failed, nothing is open


def test_closing_does_not_wait_for_an_audio_size_pass(
    window: RecordingWindow, services: Services, qtbot, tmp_path: Path, load_project, monkeypatch, confirm_stop
) -> None:
    def _sizes_until_cancelled(inventory, is_cancelled):
        wait_until_cancelled(is_cancelled)
        return inventory

    monkeypatch.setattr(inventory_store, "resolve_audio_sizes", _sizes_until_cancelled)
    Campaign(name="alpha", folder=tmp_path / "alpha", species_filter_mode=FilterMode.LIST).create()
    week = tmp_path / "alpha" / "MSD-X" / "week_01"
    week.mkdir(parents=True)
    (week / "20240101_120000.WAV").write_bytes(b"\x00" * 4096)
    ProjectSettings(folder=tmp_path).save()
    load_project(tmp_path)  # starts the size pass
    window.show()
    assert services.tasks.running_count() == 1

    assert window.close()

    assert confirm_stop == []
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0)  # the close still cancelled it


@pytest.mark.parametrize("audio_importer", [ImporterUntilCancelled], indirect=True)
def test_invariant_6_quitting_waits_for_a_card_copy(
    qtbot, services, audio_importer: ImporterUntilCancelled, tmp_path: Path, confirm_stop
) -> None:
    w = make_main_window(services)
    qtbot.addWidget(w)
    campaign = Campaign(name="alpha", folder=tmp_path / "alpha", species_filter_mode=FilterMode.LIST)
    campaign.create()
    assert services.audio_import.start_folder_import(
        campaign, (folder_card(tmp_path, "CardA"), folder_card(tmp_path, "CardB"))
    )
    qtbot.waitUntil(lambda: audio_importer.imported == ["CardA"])
    w.show()

    w.close()

    assert confirm_stop == [["folder import"]]
    assert audio_importer.returned == ["CardA"]  # the close blocked until the copy returned
    qtbot.waitUntil(lambda: w.closed)
    assert audio_importer.imported == ["CardA"]  # the drained copy's result started no next card


def test_invariant_1_the_tabs_lock_while_watching_for_sd_cards_with_no_task_running(
    window: RecordingWindow, services: Services, tmp_path: Path, load_project
) -> None:
    campaign = Campaign(name="alpha", folder=tmp_path / "alpha", species_filter_mode=FilterMode.LIST)
    campaign.create()
    ProjectSettings(folder=tmp_path).save()
    load_project(tmp_path)
    tab_bar = window.ui.tab_widget.tabBar()

    assert services.audio_import.start_watching(campaign)

    assert services.tasks.running_count() == 0
    current = window.ui.tab_widget.currentIndex()
    assert [tab_bar.isTabEnabled(i) for i in range(tab_bar.count())] == [i == current for i in range(tab_bar.count())]
    assert window._activity_label.text() == "SD-card watcher running..."

    services.audio_import.stop()

    assert all(tab_bar.isTabEnabled(i) for i in range(tab_bar.count()))
    assert window._activity_label.text() == ""


def test_a_timed_out_message_leaves_the_running_activity_in_the_status_bar(
    window: RecordingWindow, services: Services, tmp_path: Path, load_project
) -> None:
    campaign = Campaign(name="alpha", folder=tmp_path / "alpha", species_filter_mode=FilterMode.LIST)
    campaign.create()
    ProjectSettings(folder=tmp_path).save()
    load_project(tmp_path)
    window.show()  # the bar hides its normal widgets under a message only once shown
    assert services.audio_import.start_watching(campaign)
    try:
        services.notifier.post_message("Saved 3 edited detections.")
        assert window._activity_label.isHidden()
        window.ui.status_bar.clearMessage()  # what the message's timeout does
        shown = (window._activity_label.text(), window._activity_label.isHidden())
    finally:
        services.audio_import.stop()
    assert shown == ("SD-card watcher running...", False)


def test_deleting_a_closed_window_stops_the_spectrogram_render_thread(qtbot, services) -> None:
    # Not qtbot.addWidget: the window's C++ side is deleted here, so qtbot's own
    # close at teardown would hit a deleted object.
    w = make_main_window(services)
    spectrogram = w.findChild(SpectrogramWidget)
    assert spectrogram is not None
    render_thread = spectrogram._source._thread
    finished = QSignalSpy(render_thread.finished)
    assert w.close()

    shiboken6.delete(w)

    assert finished.count() == 1
    assert not shiboken6.isValid(render_thread)


def test_actions_use_the_platform_shortcuts(window: MainWindow) -> None:
    def bindings(key: QKeySequence.StandardKey) -> list[QKeySequence]:
        return QKeySequence.keyBindings(key)

    assert window.ui.action_open_project_folder.shortcuts() == bindings(QKeySequence.StandardKey.Open)
    assert window.ui.action_quit.shortcuts() == bindings(QKeySequence.StandardKey.Quit)
    assert window.ui.action_keyboard_shortcuts.shortcuts() == [
        QKeySequence("Ctrl+/"),
        *bindings(QKeySequence.StandardKey.HelpContents),
    ]


def test_quit_is_the_last_action_of_the_file_menu(window: MainWindow) -> None:
    assert [action for action in window.ui.menu_file.actions() if action.text()][-1] is window.ui.action_quit


@pytest.fixture
def saved_project(tmp_path: Path) -> ProjectSettings:
    return ProjectSettings.create(tmp_path / "saved")


@pytest.fixture
def edited_window(window: RecordingWindow, saved_project: ProjectSettings, load_project) -> RecordingWindow:
    """A window whose open project has a change that is not yet written."""
    load_project(saved_project.folder)
    window._project.edit(min_conf=0.42)
    assert ProjectSettings.load(saved_project.folder).min_conf != 0.42
    return window


def test_reopening_the_open_project_keeps_its_pending_changes(
    qtbot, edited_window: RecordingWindow, saved_project: ProjectSettings
) -> None:
    edited_window._open_folder(saved_project.folder, confirm_create=False)
    qtbot.waitUntil(lambda: not edited_window._project.loading)
    assert edited_window._project.settings is not None
    assert edited_window._project.settings.min_conf == 0.42


def test_invariant_4_quitting_writes_the_pending_project_changes(edited_window: RecordingWindow, saved_project: ProjectSettings) -> None:
    edited_window.close()
    assert ProjectSettings.load(saved_project.folder).min_conf == 0.42


@pytest.mark.usefixtures("short_save_delays")
def test_a_failed_save_when_quitting_shows_no_error(
    window: RecordingWindow, saved_project: ProjectSettings, load_project, flaky_save: FlakySave, toasts, caplog
) -> None:
    load_project(saved_project.folder)
    # Locked before the edit, as the short debounce may write it before close() on a slow runner
    flaky_save.failures = 999
    window._project.edit(min_conf=0.42)
    window.close()
    assert toasts == []
    assert "locked by the sync client" in caplog.text


def test_invariant_4_the_end_of_the_os_session_writes_the_pending_project_changes(
    qtbot, services, saved_project: ProjectSettings, load_project
) -> None:
    app = QCoreApplication.instance()
    assert isinstance(app, QGuiApplication)
    # The signal carries a QSessionManager reference that Python cannot create, so
    # the test counts the connection and calls the handler it leads to.
    commit_data = SIGNAL("commitDataRequest(QSessionManager&)")
    before = app.receivers(commit_data)
    window = make_main_window(services)
    qtbot.addWidget(window)
    assert app.receivers(commit_data) == before + 1
    load_project(saved_project.folder)
    window._project.edit(min_conf=0.42)
    window._on_commit_data_request(cast(QSessionManager, None))
    assert ProjectSettings.load(saved_project.folder).min_conf == 0.42


def test_invariant_4_deactivating_the_app_writes_the_pending_project_changes(
    edited_window: RecordingWindow, saved_project: ProjectSettings
) -> None:
    app = QCoreApplication.instance()
    assert isinstance(app, QGuiApplication)
    app.applicationStateChanged.emit(Qt.ApplicationState.ApplicationInactive)
    assert ProjectSettings.load(saved_project.folder).min_conf == 0.42


def test_the_quit_prompt_lists_the_task_runner_activities(
    window: RecordingWindow, services: Services, qtbot, confirm_stop
) -> None:
    services.tasks.begin_activity("model install", scope=TaskScope.APP, exclusive=False)
    window.show()

    window.close()

    qtbot.waitUntil(lambda: window.closed)
    assert confirm_stop == [["model install"]]


def test_declining_the_quit_prompt_keeps_the_tasks_running(
    window: RecordingWindow, services: Services, monkeypatch
) -> None:
    services.tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    monkeypatch.setattr(MainWindow, "_confirm_stop", lambda *_a: False)
    window.show()

    assert not window.close()

    assert window.isVisible()
    assert services.tasks.start(lambda _ctx: None, writes=False) is not None


def test_invariant_6_quitting_waits_for_a_writing_task(
    window: RecordingWindow, services: Services, qtbot, confirm_stop
) -> None:
    started = threading.Event()
    written = threading.Event()

    def write(_ctx: TaskContext) -> None:
        started.set()
        time.sleep(0.05)  # cancelled, but a writer finishes its write
        written.set()

    services.tasks.start(write, writes=True)
    assert started.wait(5)
    window.show()

    window.close()

    assert written.is_set()  # the close blocked until the writer returned
    qtbot.waitUntil(lambda: window.closed)
    assert services.tasks.running_count() == 0


def test_switching_projects_drains_the_project_tasks_and_asks_only_about_project_activities(
    window: RecordingWindow, services: Services, qtbot, confirm_stop
) -> None:
    tasks = services.tasks
    tasks.begin_activity("model install", scope=TaskScope.APP, exclusive=False)
    tasks.begin_activity("SD-card watcher", scope=TaskScope.PROJECT, exclusive=True)
    drained: list[TaskScope] = []
    tasks.draining.connect(drained.append)

    assert window._confirm_leaving()
    assert services.project.leave()

    assert confirm_stop == [["SD-card watcher"]]
    assert drained == [TaskScope.PROJECT]
    assert tasks.start(lambda _ctx: None, writes=False) is not None  # resumed


def test_the_tabs_lock_while_an_exclusive_activity_runs(window: RecordingWindow, services: Services) -> None:
    tab_bar = window.ui.tab_widget.tabBar()
    activity = services.tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert activity is not None
    current = window.ui.tab_widget.currentIndex()
    assert [tab_bar.isTabEnabled(i) for i in range(tab_bar.count())] == [i == current for i in range(tab_bar.count())]

    activity.end()

    assert all(tab_bar.isTabEnabled(i) for i in range(tab_bar.count()))


def test_an_activated_results_campaign_opens_detections_unless_the_tabs_are_locked(
    window: RecordingWindow, services: Services
) -> None:
    tabs = window.ui.tab_widget
    activity = services.tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert activity is not None
    current = tabs.currentWidget()
    window._models_panel.campaignActivated.emit("alpha")
    assert tabs.currentWidget() is current

    activity.end()
    window._models_panel.campaignActivated.emit("alpha")
    assert tabs.currentWidget() is window._detections_panel


def test_notifier_messages_reach_the_status_bar_infos_and_errors_a_toast(
    window: RecordingWindow, services: Services, toasts
) -> None:
    services.notifier.post_message("Saved 3 edited detections.")
    assert window.ui.status_bar.currentMessage() == "Saved 3 edited detections."

    services.notifier.post_info("Analysis not started", "No campaigns to run.")
    assert toasts[-1][:3] == ("information", "Analysis not started", "No campaigns to run.")

    services.notifier.post_error("Could not save", "disk full")
    assert toasts[-1][:3] == ("error", "Could not save", "disk full")
