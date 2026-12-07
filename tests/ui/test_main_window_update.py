"""MainWindow's update menu entries, status bar link, prompts and restart, over the real AppUpdateOrchestrator."""

from collections.abc import Callable
from pathlib import Path

import pytest

from pam_analyzer.app.__main__ import update_source as build_update_source
from pam_analyzer.infrastructure.update import feed
from pam_analyzer.infrastructure.update.feed import DEFAULT_FEED_URL, Update, UpdateError
from pam_analyzer.infrastructure.update.install import LinuxAppInstall, UnixAppInstall, WindowsAppInstall
from pam_analyzer.orchestrators import NO_INSTALL_REASON, UpdateSource, UpdateState
from pam_analyzer.runtime import TaskScope
from pam_analyzer.ui import update_controls
from pam_analyzer.ui.settings import AppSettings
from pam_analyzer.ui.update_controls import CHECK_FOR_UPDATES_TEXT, STARTUP_CHECK_TEXT
from tests.conftest import SOURCE_RUN_UPDATES, UPDATE, linux_install
from tests.ui.conftest import RecordingWindow, make_main_window


@pytest.fixture
def update_source(tmp_path: Path) -> UpdateSource:
    """An AppImage install whose folder is writable, so it can update itself."""
    return UpdateSource("0.8.0", linux_install(tmp_path), "https://feed", "a.AppImage")


@pytest.fixture
def window(qtbot, services):
    win = make_main_window(services)
    qtbot.addWidget(win)
    return win


def _feed(monkeypatch: pytest.MonkeyPatch, update: Update | None = UPDATE, error: str | None = None) -> None:
    def fetch(url: str) -> dict:
        if error:
            raise UpdateError(error)
        return {}

    monkeypatch.setattr(feed, "fetch_releases", fetch)
    monkeypatch.setattr(feed, "find_update", lambda release, version, asset: update)
    monkeypatch.setattr(LinuxAppInstall, "staged_payload", lambda target, update: None)


def _titles(toasts) -> list[str]:
    return [title for _kind, title, _text, _kw in toasts]


def _link(toasts, index: int, label: str) -> Callable[[], None]:
    return dict(toasts[index][3].get("links", ()))[label]


def _record_dialogs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []

    class FakeDialog:
        def __init__(self, update, current_version, reason, parent) -> None:
            opened.append(update.version)

        def exec(self) -> bool:
            return False

    monkeypatch.setattr(update_controls, "UpdateDialog", FakeDialog)
    return opened


def _ready(services, payload: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Put the updater in READY with payload and return the payloads it applies."""
    updater = services.app_update
    applied: list[Path] = []
    monkeypatch.setattr(type(updater._source.install), "apply", lambda target, p: applied.append(p))
    updater._update = UPDATE
    updater._payload = payload
    updater._set_state(UpdateState.READY)
    return applied


def _settled(services) -> bool:
    return services.app_update.state not in (UpdateState.CHECKING, UpdateState.DOWNLOADING)


def _update_button(window: RecordingWindow):
    return window._update_controls.button


def test_a_failed_startup_check_shows_nothing(qtbot, window, services, monkeypatch, toasts) -> None:
    _feed(monkeypatch, error="offline")
    services.app_update.check()
    qtbot.waitUntil(lambda: _settled(services))
    assert toasts == []
    assert _update_button(window).isHidden()


def test_a_startup_check_with_an_update_shows_the_link_menu_text_and_toast(qtbot, window, services, monkeypatch, toasts) -> None:
    _feed(monkeypatch)
    services.app_update.check()
    qtbot.waitUntil(lambda: services.app_update.state is UpdateState.AVAILABLE and bool(toasts))
    assert not _update_button(window).isHidden()
    assert _update_button(window).text() == "Update to 0.9.0"
    assert window._update_controls.action.text() == "Update to 0.9.0..."
    assert [(kind, title, text) for kind, title, text, _kw in toasts] == [
        ("information", "Update available", "PAM Analyzer 0.9.0 is available.")
    ]


def test_whats_new_link_opens_the_update_dialog(qtbot, window, services, monkeypatch, toasts) -> None:
    opened = _record_dialogs(monkeypatch)
    _feed(monkeypatch)
    services.app_update.check()
    qtbot.waitUntil(lambda: bool(toasts))
    _link(toasts, 0, "What's new")()
    assert opened == ["0.9.0"]


def test_clicking_the_status_button_opens_the_update_dialog(window, services, monkeypatch) -> None:
    opened = _record_dialogs(monkeypatch)
    services.app_update._update = UPDATE
    services.app_update._set_state(UpdateState.AVAILABLE)
    _update_button(window).click()
    assert opened == ["0.9.0"]


def test_a_manual_check_with_an_update_opens_the_dialog(qtbot, window, services, monkeypatch, toasts) -> None:
    opened = _record_dialogs(monkeypatch)
    _feed(monkeypatch)
    window._update_controls.action.trigger()
    qtbot.waitUntil(lambda: bool(opened))
    assert toasts == []


def test_a_manual_check_up_to_date_shows_a_toast(qtbot, window, services, monkeypatch, toasts) -> None:
    _feed(monkeypatch, update=None)
    window._update_controls.action.trigger()
    qtbot.waitUntil(lambda: bool(toasts))
    assert _titles(toasts) == ["You're up to date"]


def test_a_failed_manual_check_shows_an_error(qtbot, window, services, monkeypatch, toasts) -> None:
    _feed(monkeypatch, error="offline")
    window._update_controls.action.trigger()
    qtbot.waitUntil(lambda: bool(toasts))
    assert [(kind, title) for kind, title, *_ in toasts] == [("error", "Update check failed")]


def test_a_staged_payload_offers_the_restart_and_applies_after_exit(
    qtbot, window, services, monkeypatch, toasts, tmp_path
) -> None:
    staged = tmp_path / "stage" / "0.9.0" / "a.AppImage"
    _feed(monkeypatch)
    monkeypatch.setattr(LinuxAppInstall, "staged_payload", lambda target, update: staged)
    monkeypatch.setattr(update_controls, "UpdateDialog", lambda *_a: pytest.fail("offered a staged download"))
    window.show()
    window._update_controls.action.trigger()
    qtbot.waitUntil(lambda: services.app_update.state is UpdateState.READY and bool(toasts))
    assert _update_button(window).text() == "Install and relaunch"
    # Announced as ready only, never first as merely available
    assert _titles(toasts) == ["Update ready"]
    applied: list = []
    monkeypatch.setattr(LinuxAppInstall, "apply", lambda target, payload: applied.append(payload))
    _link(toasts, 0, "Install and relaunch")()
    qtbot.waitUntil(lambda: window.closed)
    services.app_update.apply_pending_update()
    assert applied == [staged]


def test_a_download_shows_its_progress_then_offers_the_restart(qtbot, window, services, monkeypatch, toasts, tmp_path) -> None:
    def fake_fetch(target, update, progress, cancelled):
        progress(5, 10)
        return tmp_path / "payload"

    _feed(monkeypatch)
    monkeypatch.setattr(UnixAppInstall, "unwritable_reason", lambda self: None)
    monkeypatch.setattr(LinuxAppInstall, "free_space_ok", lambda target, update: True)
    monkeypatch.setattr(LinuxAppInstall, "fetch_payload", fake_fetch)
    texts: list[str] = []
    services.app_update.progress.connect(lambda *_a: texts.append(_update_button(window).text()))

    class AcceptingDialog:
        def __init__(self, *_args) -> None:
            pass

        def exec(self) -> bool:
            return True

    monkeypatch.setattr(update_controls, "UpdateDialog", AcceptingDialog)
    window._update_controls.action.trigger()
    qtbot.waitUntil(lambda: services.app_update.state is UpdateState.READY, timeout=5000)
    assert texts == ["Downloading 0.9.0: 50%"]
    assert _titles(toasts) == ["Update ready"]
    assert callable(_link(toasts, 0, "Install and relaunch"))


def test_restart_declined_keeps_the_app_open_and_applies_nothing(window, services, monkeypatch, tmp_path) -> None:
    applied = _ready(services, tmp_path / "payload", monkeypatch)
    window.show()
    services.tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    monkeypatch.setattr(window, "_confirm_stop", lambda busy, action, doing: False)
    window._update_controls.install_and_relaunch()
    assert window.isVisible()
    services.app_update.apply_pending_update()
    assert applied == []


def test_restart_accepted_applies_after_exit(qtbot, window, services, monkeypatch, tmp_path) -> None:
    applied = _ready(services, tmp_path / "payload", monkeypatch)
    window.show()
    _update_button(window).click()
    qtbot.waitUntil(lambda: window.closed)
    services.app_update.apply_pending_update()
    assert applied == [tmp_path / "payload"]


# Never created on disk: the restart blocker and the patched apply are all the test reaches
_WINDOWS = UpdateSource("0.8.0", WindowsAppInstall(Path("/nonexistent/PAM-Analyzer"), Path("/nonexistent/t")), "", None)


@pytest.mark.parametrize("update_source", [_WINDOWS])
def test_restart_waits_for_other_instances_on_windows(window, services, monkeypatch, toasts, tmp_path) -> None:
    """With a second instance running, Setup would wait 60 s and quit silently."""
    from pam_analyzer.infrastructure import running_mutex

    monkeypatch.setattr(running_mutex, "other_instance_running", lambda: True)
    applied = _ready(services, tmp_path / "setup.exe", monkeypatch)
    window.show()
    window._update_controls.install_and_relaunch()
    assert window.isVisible()
    services.app_update.apply_pending_update()
    assert applied == []
    assert [(kind, title) for kind, title, _text, _kw in toasts[1:]] == [("error", "PAM Analyzer is open twice")]


def test_the_update_entries_sit_between_keyboard_shortcuts_and_debug(window) -> None:
    texts = [a.text() for a in window.ui.menu_help.actions()]
    assert texts.index(CHECK_FOR_UPDATES_TEXT) < texts.index(STARTUP_CHECK_TEXT)
    debug = window.ui.menu_debug.menuAction()
    actions = window.ui.menu_help.actions()
    assert actions[actions.index(debug) - 1].isSeparator()
    assert texts.index(STARTUP_CHECK_TEXT) < actions.index(debug)
    assert texts.index(CHECK_FOR_UPDATES_TEXT) > texts.index(window.ui.action_keyboard_shortcuts.text())
    assert _update_button(window).parent() is window.ui.status_bar


@pytest.mark.parametrize("update_source", [SOURCE_RUN_UPDATES])
def test_a_source_run_cannot_install_updates(services) -> None:
    assert build_update_source(compiled=False).install is None
    assert services.app_update.block_reason() == NO_INSTALL_REASON


@pytest.mark.parametrize("override", [None, "http://localhost:8000/release.json"])
def test_the_feed_url_can_be_overridden(monkeypatch, override: str | None) -> None:
    if override is None:
        monkeypatch.delenv("PAM_UPDATE_FEED_URL", raising=False)
    else:
        monkeypatch.setenv("PAM_UPDATE_FEED_URL", override)
    assert build_update_source(compiled=False).feed_url == (override or DEFAULT_FEED_URL)


def _startup_check_action(window):
    return next(a for a in window.ui.menu_help.actions() if a.text() == STARTUP_CHECK_TEXT)


@pytest.mark.parametrize("stored", [True, False])
def test_the_startup_check_action_shows_the_setting(qtbot, services, stored: bool) -> None:
    AppSettings().check_updates_at_startup = stored
    window = make_main_window(services)
    qtbot.addWidget(window)
    action = _startup_check_action(window)
    assert action.isCheckable()
    assert action.isChecked() is stored


def test_the_startup_check_action_writes_the_setting(window) -> None:
    AppSettings().check_updates_at_startup = True
    _startup_check_action(window).trigger()
    assert AppSettings().check_updates_at_startup is False
    _startup_check_action(window).trigger()
    assert AppSettings().check_updates_at_startup is True
