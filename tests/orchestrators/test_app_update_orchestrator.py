"""AppUpdateOrchestrator against fake feed and install functions on the real task pool."""

import threading
from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.infrastructure.http_download import DownloadCancelled, DownloadError
from pam_analyzer.infrastructure.update import feed
from pam_analyzer.infrastructure.update.feed import Update, UpdateError
from pam_analyzer.infrastructure.update.install import (
    AppInstall,
    LinuxAppInstall,
    MacOSAppInstall,
    UnixAppInstall,
)
from pam_analyzer.orchestrators import NO_INSTALL_REASON, AppUpdateOrchestrator, UpdateSource, UpdateState
from pam_analyzer.runtime import TaskScope
from tests.conftest import UPDATE, linux_install, wait_until_cancelled


def _feed(monkeypatch: pytest.MonkeyPatch, update: Update | None = UPDATE, error: Exception | None = None) -> list[str]:
    """Answer checks with update, or raise error. Returns the URLs asked."""
    asked: list[str] = []

    def fetch(url: str) -> dict:
        asked.append(url)
        if error is not None:
            raise error
        return {}

    monkeypatch.setattr(feed, "fetch_releases", fetch)
    monkeypatch.setattr(feed, "find_update", lambda release, version, asset: update)
    return asked


def _updater(services: Services, install: AppInstall | None) -> AppUpdateOrchestrator:
    source = UpdateSource("0.8.0", install, "https://feed", "a.AppImage")
    updater = AppUpdateOrchestrator(services.tasks, services.notifier, source, services)
    services.tasks.draining.connect(updater.on_draining)
    return updater


def _errors(services: Services) -> list[tuple[str, str]]:
    errors: list[tuple[str, str]] = []
    services.notifier.error.connect(lambda title, text: errors.append((title, text)))
    return errors


def _checked(qtbot, updater: AppUpdateOrchestrator, manual: bool = False) -> list:
    """Run a check and return checkFinished's arguments."""
    with qtbot.waitSignal(updater.checkFinished, timeout=5000) as blocker:
        updater.check(manual)
    return blocker.args


def _wait_settled(qtbot, updater: AppUpdateOrchestrator) -> None:
    qtbot.waitUntil(lambda: updater.state not in (UpdateState.CHECKING, UpdateState.DOWNLOADING), timeout=5000)


def test_a_check_finds_an_update(qtbot, services: Services, monkeypatch) -> None:
    asked = _feed(monkeypatch)
    updater = _updater(services, None)
    states: list[UpdateState] = []
    updater.stateChanged.connect(states.append)

    assert _checked(qtbot, updater) == [True, False]

    assert states == [UpdateState.CHECKING, UpdateState.AVAILABLE]
    assert updater.update == UPDATE
    assert asked == ["https://feed"]


def test_a_manual_check_without_an_update_reports_up_to_date(qtbot, services: Services, monkeypatch) -> None:
    _feed(monkeypatch, update=None)
    updater = _updater(services, None)

    assert _checked(qtbot, updater, manual=True) == [False, True]
    assert updater.state is UpdateState.IDLE


def test_a_staged_payload_goes_straight_to_ready_and_applies_after_exit(
    qtbot, services: Services, monkeypatch, tmp_path: Path
) -> None:
    staged = tmp_path / "stage" / "0.9.0" / "a.AppImage"
    _feed(monkeypatch)
    monkeypatch.setattr(LinuxAppInstall, "staged_payload", lambda target, update: staged)
    applied: list[Path] = []
    monkeypatch.setattr(LinuxAppInstall, "apply", lambda target, payload: applied.append(payload))
    updater = _updater(services, linux_install(tmp_path))
    states: list[UpdateState] = []
    updater.stateChanged.connect(states.append)

    assert _checked(qtbot, updater) == [True, False]
    assert states == [UpdateState.CHECKING, UpdateState.READY]

    updater.apply_pending_update()
    assert applied == []
    updater.apply_on_exit(True)
    updater.apply_on_exit(False)
    updater.apply_pending_update()
    assert applied == []
    updater.apply_on_exit(True)
    updater.apply_pending_update()
    assert applied == [staged]


def test_apply_on_exit_needs_a_ready_update(services: Services, monkeypatch, tmp_path: Path) -> None:
    applied: list[Path] = []
    monkeypatch.setattr(LinuxAppInstall, "apply", lambda target, payload: applied.append(payload))
    updater = _updater(services, linux_install(tmp_path))
    updater.apply_on_exit(True)
    updater.apply_pending_update()
    assert applied == []


def test_a_blocked_install_skips_the_staged_lookup(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(UnixAppInstall, "unwritable_reason", lambda self: self.move_hint)
    monkeypatch.setattr(LinuxAppInstall, "staged_payload", lambda *_a: pytest.fail("looked for a staged update"))
    _feed(monkeypatch)
    updater = _updater(services, linux_install(tmp_path))
    _checked(qtbot, updater)
    assert updater.state is UpdateState.AVAILABLE


def test_a_broken_staged_payload_still_reports_the_update(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    def broken(target, update):
        raise UpdateError("Could not unpack the downloaded update")

    _feed(monkeypatch)
    monkeypatch.setattr(LinuxAppInstall, "staged_payload", broken)
    updater = _updater(services, linux_install(tmp_path))
    _checked(qtbot, updater)
    assert updater.state is UpdateState.AVAILABLE


def test_a_staged_older_version_is_replaced_by_a_newer_release(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "stage" / "0.8.5").mkdir(parents=True)
    _feed(monkeypatch)
    updater = _updater(services, linux_install(tmp_path))
    _checked(qtbot, updater)
    assert updater.state is UpdateState.AVAILABLE
    assert not (tmp_path / "stage" / "0.8.5").exists()


def test_a_check_cleans_up_even_when_offline(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    """The applied version's staging copy goes, though no feed answers."""
    (tmp_path / "stage" / "0.8.0").mkdir(parents=True)
    _feed(monkeypatch, error=UpdateError("offline"))
    updater = _updater(services, linux_install(tmp_path))
    updater.check()
    _wait_settled(qtbot, updater)
    assert not (tmp_path / "stage" / "0.8.0").exists()


def test_a_failed_startup_check_reports_nothing(qtbot, services: Services, monkeypatch) -> None:
    _feed(monkeypatch, error=UpdateError("offline"))
    errors = _errors(services)
    updater = _updater(services, None)
    found: list = []
    updater.checkFinished.connect(lambda *args: found.append(args))

    updater.check()
    _wait_settled(qtbot, updater)

    assert updater.state is UpdateState.IDLE
    assert errors == []
    assert found == []


@pytest.mark.parametrize("error", [UpdateError("offline"), RuntimeError("bug in the parser")])
def test_a_failed_manual_check_posts_the_error(qtbot, services: Services, monkeypatch, error: Exception) -> None:
    _feed(monkeypatch, error=error)
    errors = _errors(services)
    updater = _updater(services, None)

    updater.check(manual=True)
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)

    assert errors == [("Update check failed", str(error))]
    assert updater.state is UpdateState.IDLE


def test_block_reasons(services: Services, tmp_path: Path, monkeypatch) -> None:
    assert _updater(services, None).block_reason() == NO_INSTALL_REASON
    mac = MacOSAppInstall(tmp_path / "PAM-Analyzer.app", tmp_path / "stage")
    monkeypatch.setattr(UnixAppInstall, "unwritable_reason", lambda self: self.move_hint)
    assert _updater(services, mac).block_reason() == MacOSAppInstall.move_hint
    assert _updater(services, linux_install(tmp_path)).block_reason() == LinuxAppInstall.move_hint
    monkeypatch.setattr(UnixAppInstall, "unwritable_reason", lambda self: None)
    assert _updater(services, linux_install(tmp_path)).block_reason() is None


def test_a_blocked_swap_explains_itself_once(services: Services, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(UnixAppInstall, "unwritable_reason", lambda self: None)
    mac = MacOSAppInstall(tmp_path / "PAM-Analyzer.app", tmp_path / "stage")
    (tmp_path / "stage").mkdir()
    (tmp_path / "stage" / "apply-failed.txt").write_text("Operation not permitted")
    assert _updater(services, mac).block_reason() == MacOSAppInstall.apply_failed_reason
    assert _updater(services, mac).block_reason() is None


def _available(qtbot, services: Services, monkeypatch, tmp_path: Path) -> AppUpdateOrchestrator:
    _feed(monkeypatch)
    monkeypatch.setattr(LinuxAppInstall, "staged_payload", lambda target, update: None)
    monkeypatch.setattr(LinuxAppInstall, "free_space_ok", lambda target, update: True)
    updater = _updater(services, linux_install(tmp_path))
    _checked(qtbot, updater)
    assert updater.state is UpdateState.AVAILABLE
    return updater


def test_a_download_reports_progress_and_reaches_ready(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    payload = tmp_path / "stage" / "0.9.0" / "a.AppImage"

    def fake_fetch(target, update, progress, cancelled):
        progress(5, 10)
        progress(10, 10)
        return payload

    updater = _available(qtbot, services, monkeypatch, tmp_path)
    monkeypatch.setattr(LinuxAppInstall, "fetch_payload", fake_fetch)
    progress: list[tuple[int, int]] = []
    updater.progress.connect(lambda done, total: progress.append((done, total)))

    assert updater.start_download()
    qtbot.waitUntil(lambda: updater.state is UpdateState.READY, timeout=5000)

    assert progress == [(5, 10), (10, 10)]
    applied: list[Path] = []
    monkeypatch.setattr(LinuxAppInstall, "apply", lambda target, p: applied.append(p))
    updater.apply_on_exit(True)
    updater.apply_pending_update()
    assert applied == [payload]


def test_a_download_without_space_posts_an_error(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    updater = _available(qtbot, services, monkeypatch, tmp_path)
    monkeypatch.setattr(LinuxAppInstall, "free_space_ok", lambda target, update: False)
    errors = _errors(services)

    assert not updater.start_download()

    assert updater.state is UpdateState.AVAILABLE
    assert [title for title, _text in errors] == ["Not enough disk space"]


def test_a_cancelled_download_returns_to_available(qtbot, services: Services, monkeypatch, tmp_path: Path) -> None:
    started = threading.Event()

    def until_cancelled(target, update, progress, cancelled):
        started.set()
        wait_until_cancelled(cancelled)
        raise DownloadCancelled

    updater = _available(qtbot, services, monkeypatch, tmp_path)
    monkeypatch.setattr(LinuxAppInstall, "fetch_payload", until_cancelled)
    errors = _errors(services)
    assert updater.start_download()
    assert started.wait(5)

    updater.cancel_download()

    qtbot.waitUntil(lambda: updater.state is UpdateState.AVAILABLE, timeout=5000)
    assert errors == []


@pytest.mark.parametrize(
    "error", [UpdateError("checksum mismatch"), DownloadError("checksum mismatch"), RuntimeError("checksum mismatch")]
)
def test_a_failed_download_posts_the_error(qtbot, services: Services, monkeypatch, tmp_path: Path, error) -> None:
    def failing_fetch(*_args) -> None:
        raise type(error)(str(error))  # a fresh instance, a stored one would keep its traceback alive

    updater = _available(qtbot, services, monkeypatch, tmp_path)
    monkeypatch.setattr(LinuxAppInstall, "fetch_payload", failing_fetch)
    errors = _errors(services)

    assert updater.start_download()
    qtbot.waitUntil(lambda: bool(errors), timeout=5000)

    assert errors == [("Update download failed", "checksum mismatch")]
    assert updater.state is UpdateState.AVAILABLE


def test_invariant_6_quitting_abandons_a_download_and_keeps_a_ready_update(
    qtbot, services: Services, monkeypatch, tmp_path: Path
) -> None:
    """The download is read-only, so draining drops it at once and nothing waits for it."""
    release = threading.Event()

    def until_released(target, update, progress, cancelled):
        release.wait(5)
        raise DownloadCancelled

    updater = _available(qtbot, services, monkeypatch, tmp_path)
    monkeypatch.setattr(LinuxAppInstall, "fetch_payload", until_released)
    assert updater.start_download()

    services.tasks.drain(TaskScope.APP)

    assert updater.state is UpdateState.AVAILABLE
    assert services.tasks.wait_for_writers(None, 0.0)
    release.set()
    services.tasks.resume(TaskScope.APP)

    updater._payload = tmp_path / "payload"
    updater._set_state(UpdateState.READY)
    services.tasks.drain(TaskScope.APP)
    assert updater.state is UpdateState.READY
