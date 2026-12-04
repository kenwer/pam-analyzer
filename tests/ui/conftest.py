"""Shared fixtures for tests/ui.

AppState has one entry point for a loaded project: apply_loaded_project().
There is no synchronous load_project() shortcut, so opening a project in a
test drives the same ProjectLoadWorker/QThread pair MainWindow does, rather
than a second, harness-only path.
"""

from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QSettings, Qt, QThread
from PySide6.QtGui import QCloseEvent

from pam_analyzer.app.services import Services
from pam_analyzer.domain import ProjectSettings
from pam_analyzer.infrastructure import AudioImporter, ProjectLoadResult
from pam_analyzer.ui import auto_saver
from pam_analyzer.ui import toasts as toasts_module
from pam_analyzer.ui.app_state import AppState
from pam_analyzer.ui.main_window import MainWindow
from pam_analyzer.ui.settings import AppSettings
from pam_analyzer.workers import ImportOrchestrator, ProjectLoadWorker
from tests.conftest import DEFAULT_MODEL_KEY, FakeRunner, FakeScanner


class RecordingWindow(MainWindow):
    """Records an accepted close. A closing window is already hidden, so visibility cannot tell."""

    closed = False

    def closeEvent(self, event: QCloseEvent) -> None:
        super().closeEvent(event)
        self.closed = event.isAccepted()


def make_main_window(
    services: Services, runner: FakeRunner | None = None, importer: AudioImporter | None = None
) -> RecordingWindow:
    return RecordingWindow(
        AppState(),
        {DEFAULT_MODEL_KEY: runner or FakeRunner()},
        ImportOrchestrator(importer or AudioImporter(), FakeScanner()),
        AppSettings(),
        services.tasks,
        services.notifier,
    )


class FlakySave:
    """Wraps ProjectSettings.save, failing the next `failures` calls like a file a sync client has locked."""

    def __init__(self) -> None:
        self.written: list[float] = []  # min_conf of each project written
        self.failures = 0
        self.attempts = 0
        self._save = ProjectSettings.save

    def __call__(self, project: ProjectSettings) -> None:
        self.attempts += 1
        if self.failures:
            self.failures -= 1
            raise PermissionError("locked by the sync client")
        self._save(project)
        self.written.append(project.min_conf)


@pytest.fixture
def flaky_save(monkeypatch) -> FlakySave:
    flaky = FlakySave()
    monkeypatch.setattr(ProjectSettings, "save", lambda project: flaky(project))
    return flaky


@pytest.fixture
def short_save_delays(monkeypatch) -> None:
    """Shrink AutoSaver's debounce and retry delays so tests can wait them out."""
    monkeypatch.setattr(auto_saver, "DEBOUNCE_MS", 20)
    monkeypatch.setattr(auto_saver, "MAX_WAIT_MS", 200)
    monkeypatch.setattr(auto_saver, "RETRY_DELAYS_MS", (10, 10))
    monkeypatch.setattr(auto_saver, "FLUSH_RETRY_S", 0.2)
    monkeypatch.setattr(auto_saver, "FLUSH_RETRY_STEP_S", 0.01)


@pytest.fixture(autouse=True)
def _isolated_qsettings(tmp_path, monkeypatch) -> None:
    """Route QSettings to a per-test scratch directory so AppSettings reads
    don't leak between tests or pollute the developer's real config."""
    QCoreApplication.setOrganizationName("PAMAnalyzerTest")
    QCoreApplication.setApplicationName(f"PAMAnalyzerTest-{tmp_path.name}")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "qsettings"))
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        str(tmp_path / "qsettings"),
    )
    # AppSettings uses the QSettings(organization, application) constructor,
    # which Qt hardcodes to NativeFormat (the real CFPreferences store on
    # macOS) regardless of setDefaultFormat()/setPath() above. Redirect it
    # separately via an explicit file-backed QSettings so tests can never
    # write to the developer's actual application preferences.
    ini_path = tmp_path / "qsettings" / "app_settings.ini"
    monkeypatch.setattr(
        AppSettings,
        "__init__",
        lambda self: setattr(self, "_settings", QSettings(str(ini_path), QSettings.Format.IniFormat)),
    )


@pytest.fixture(autouse=True)
def toasts(monkeypatch) -> list[tuple[str, str, str, dict]]:
    """Record (kind, title, text, kwargs) per toast instead of showing one.

    kind is the preset name in lower case ("success", "warning", ...). A real
    pyqttoast keeps class-level queues and timers alive past the test.
    """
    shown: list[tuple[str, str, str, dict]] = []

    def record(_parent, title, text, preset, **kwargs):
        shown.append((preset.name.lower(), title, text, kwargs))

    monkeypatch.setattr(toasts_module, "_show_toast", record)
    return shown


@pytest.fixture
def load_project(qtbot):
    """Load a project folder through a real ProjectLoadWorker and apply the
    result to state, the same as MainWindow's succeeded handler.

    Returns a callable, load_project(state, folder), so a test body reads
    like the old state.load_project(folder) it replaces.
    """

    def _load(state: AppState, folder: Path) -> None:
        thread = QThread()
        worker = ProjectLoadWorker(folder)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)

        loaded: list[ProjectLoadResult] = []
        errors: list[str] = []
        worker.succeeded.connect(lambda result: loaded.append(result))
        worker.failed.connect(lambda message: errors.append(message))
        # DirectConnection: quit() runs inline on the worker thread as run()
        # returns, so exec() (entered right after) sees the quit request
        # immediately instead of blocking on the test's event loop.
        worker.succeeded.connect(thread.quit, Qt.ConnectionType.DirectConnection)
        worker.failed.connect(thread.quit, Qt.ConnectionType.DirectConnection)

        thread.start()
        qtbot.waitUntil(lambda: not thread.isRunning(), timeout=5000)
        thread.wait()
        worker.deleteLater()
        thread.deleteLater()

        if errors:
            raise RuntimeError(errors[0])
        (result,) = loaded
        state.apply_loaded_project(
            result.project, result.campaigns, result.audio_inventory, result.analysis_inventory
        )

    return _load
