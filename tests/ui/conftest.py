"""Shared fixtures for tests/ui."""

import pytest
from PySide6.QtCore import QCoreApplication, QSettings
from PySide6.QtGui import QCloseEvent

from pam_analyzer.app.services import Services
from pam_analyzer.ui import toasts as toasts_module
from pam_analyzer.ui.main_window import MainWindow
from pam_analyzer.ui.panels.campaigns_panel import CampaignsPanel
from pam_analyzer.ui.settings import AppSettings
from tests.conftest import DEFAULT_MODEL_KEY, FakeCatalog, FakeRunner


class RecordingWindow(MainWindow):
    """Records an accepted close. A closing window is already hidden, so visibility cannot tell."""

    closed = False

    def closeEvent(self, event: QCloseEvent) -> None:
        super().closeEvent(event)
        self.closed = event.isAccepted()


def make_main_window(services: Services, runner: FakeRunner | None = None) -> RecordingWindow:
    return RecordingWindow(
        {DEFAULT_MODEL_KEY: runner or FakeRunner()},
        FakeCatalog(),
        services.audio_import,
        AppSettings(),
        services.tasks,
        services.notifier,
        services.project,
        services.model_install,
        services.app_update,
        services.analysis,
        services.snippet_export,
    )


def make_campaigns_panel(services: Services, runner: FakeRunner | None = None) -> CampaignsPanel:
    return CampaignsPanel(
        services.project,
        services.audio_import,
        AppSettings(),
        {DEFAULT_MODEL_KEY: runner or FakeRunner()},
        FakeCatalog(),
    )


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
