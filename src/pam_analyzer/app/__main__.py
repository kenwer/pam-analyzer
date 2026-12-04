"""Application entry point. Builds the object graph and launches the UI."""

import logging
import os
import sys
import threading
from pathlib import Path

from .startup_timer import StartupTimer

_STARTUP = StartupTimer()

# Disable onnxruntime telemetry on macOS and Linux
# Windows is covered by infrastructure/onnx_telemetry, which also reaches the workers
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")

# PySide6 before ..domain pulls in polars, or the frozen build recurses in PySide's import hook
import shiboken6  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtGui import QAction, QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

_STARTUP.mark("qt imports")

from ..domain import paths  # noqa: E402


def _configure_frozen_model_dir() -> None:
    """Point the birdnet lib at the app's own model folder.

    The lib's default is a "birdnet" folder shared with any other birdnet
    install, and in the roaming profile on Windows. setdefault() so a user
    can still override it from the shell. Source runs keep the lib default,
    which the dev scripts fill.
    """
    # Nuitka defines __compiled__ in the globals of every compiled module
    if "__compiled__" in globals():
        os.environ.setdefault("BIRDNET_APP_DATA", str(paths.model_dir()))


_configure_frozen_model_dir()

from .. import __version__  # noqa: E402
from ..domain import logging_setup  # noqa: E402

_STARTUP.mark("domain imports")

from ..infrastructure import (  # noqa: E402
    AudioImporter,
    Birdnet24Runner,
    Birdnet30Runner,
    PerchRunner,
    PsutilSdCardScanner,
)
from ..infrastructure.legacy_onefile_cache import legacy_cache_dir, remove_legacy_cache  # noqa: E402
from ..infrastructure.running_mutex import hold_running_mutex  # noqa: E402
from ..infrastructure.update.feed import DEFAULT_FEED_URL, release_asset_name  # noqa: E402
from ..infrastructure.update.install import detect_install  # noqa: E402

_STARTUP.mark("infrastructure imports")

from ..ui import resources_rc  # noqa: F401, E402  registers :/icons/* resources
from ..ui.app_state import AppState  # noqa: E402
from ..ui.main_window import MainWindow  # noqa: E402
from ..ui.settings import AppSettings  # noqa: E402
from ..ui.update_controller import UpdateController  # noqa: E402
from ..workers import ImportOrchestrator  # noqa: E402
from .services import Services  # noqa: E402

_STARTUP.mark("ui imports")


def build_main_window(settings: AppSettings) -> tuple[MainWindow, Services]:
    """Construct the services and the window and wire them together. The caller owns both."""
    analysis_runners = {r.model_key: r for r in (Birdnet24Runner(), Birdnet30Runner(), PerchRunner())} # Insertion order is the combo order
    services = Services(analysis_runners)
    sdcard_scanner = PsutilSdCardScanner()
    audio_importer = AudioImporter()
    import_orchestrator = ImportOrchestrator(audio_importer, sdcard_scanner)

    app_state = AppState()
    window = MainWindow(
        app_state,
        analysis_runners,
        import_orchestrator,
        settings,
        services.tasks,
        services.notifier,
        services.project,
        services.model_install,
    )
    services.project.bind(app_state)
    return window, services


STARTUP_CHECK_TEXT = "Check for Updates at Startup"


def attach_updater(window: MainWindow, settings: AppSettings, compiled: bool) -> UpdateController:
    """Give window the in-app updater and the switch for its startup check.

    A source run gets no install, so it only reports new versions.
    """
    install = detect_install(sys.platform, Path(sys.executable), os.environ) if compiled else None
    feed_url = os.environ.get("PAM_UPDATE_FEED_URL", DEFAULT_FEED_URL)
    updater = UpdateController(window, __version__, install, feed_url, release_asset_name())
    debug = window.ui.menu_debug.menuAction()
    window.ui.menu_help.insertAction(debug, updater.action)

    startup_check = QAction(STARTUP_CHECK_TEXT, window)
    startup_check.setCheckable(True)
    startup_check.setChecked(settings.check_updates_at_startup)

    def store(checked: bool) -> None:
        settings.check_updates_at_startup = checked

    # triggered, not toggled, so the setChecked above writes nothing back
    startup_check.triggered.connect(store)
    window.ui.menu_help.insertAction(debug, startup_check)
    window.ui.menu_help.insertSeparator(debug)
    window.ui.status_bar.addPermanentWidget(updater.status_button)
    return updater


def main() -> int:
    settings = AppSettings()
    levels = logging.getLevelNamesMapping()
    env_level = os.environ.get("PAM_LOG_LEVEL", "").upper()
    # An explicit env var is the developer override. It wins over the persisted choice and locks the menu.
    locked = env_level in levels
    level = levels[env_level] if locked else levels[settings.log_level]
    _STARTUP.mark("settings")
    logging_setup.configure(paths.log_dir() / "pam-analyzer.log", level, locked=locked)
    log = logging.getLogger(__name__)
    log.debug(
        "BIRDNET_APP_DATA=%s", os.environ.get("BIRDNET_APP_DATA", "<unset, per-user cache>")
    )
    _STARTUP.mark("logging")

    # Held until the process exits, so the installer waits for this instance
    hold_running_mutex()
    _STARTUP.mark("mutex")
    app = QApplication(sys.argv)
    app.setApplicationName("PAM Analyzer")
    app.setOrganizationName("PAM Analyzer")
    app.setWindowIcon(QIcon(":/icons/icon.svg"))
    _STARTUP.mark("qt app")
    window, services = build_main_window(settings)
    _STARTUP.mark("main window")

    if "__compiled__" in globals():
        # A daemon thread, so gigabytes of deletion never hold up startup or exit
        threading.Thread(
            target=remove_legacy_cache, args=(legacy_cache_dir(),), name="legacy-cache-cleanup", daemon=True
        ).start()

    updater = attach_updater(window, settings, compiled="__compiled__" in globals())
    _STARTUP.mark("updater")

    window.show()
    _STARTUP.mark("show")

    def log_startup() -> None:
        _STARTUP.mark("first paint")
        log.info(_STARTUP.summary())

    # show() only posts the paint events, so the first event loop pass is the
    # closest a callback gets to the window appearing on screen. Queued before
    # the update check so a slow feed does not land in the measurement.
    QTimer.singleShot(0, log_startup)
    if settings.check_updates_at_startup:
        QTimer.singleShot(0, updater.check)
    exit_code = app.exec()
    # Only reached once the close went through, so a declined quit applies nothing
    updater.apply_pending_update()
    # A counter, not a property updated by signals, as queued signals are no longer delivered here
    if services.tasks.running_count() > 0 or window.running_threads():
        settings.sync()  # os._exit skips the QSettings destructor that would write it
        logging.shutdown()
        os._exit(exit_code)  # Skip all Qt teardown: deleting a running QThread or the task pool blocks or aborts
    # Signal-connected lambdas keep the window referenced from C++, where gc
    # cannot see them. Deleting it fires each widget's destroyed signal, which
    # stops threads like the spectrogram renderer. Views go first, as they
    # hold connections to the services.
    shiboken6.delete(window)
    shiboken6.delete(services)
    # Explicit rather than `del app` as a lingering reference would leave it to PySide6's
    # atexit hook, which destroys it after Qt internals are freed and segfaults.
    shiboken6.delete(app)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
