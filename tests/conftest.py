"""Shared test fixtures.

`qtbot` is auto-provided by pytest-qt. We force the offscreen platform so
headless CI works the same as a developer laptop.
"""

import gc
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import numpy as np
import pytest
import shiboken6
import soundfile as sf
from PySide6.QtCore import QCoreApplication, QThread
from PySide6.QtQuickWidgets import QQuickWidget

from pam_analyzer.app.services import Services
from pam_analyzer.domain import (
    AnalysisProgress,
    AnalysisRunner,
    AnalysisRunResult,
    AnalysisSettings,
    AudioInventory,
    Campaign,
    CampaignInventory,
    LatLon,
    ModelInfo,
    ProjectSettings,
    RunStatus,
)
from pam_analyzer.domain.audio_import import (
    CardImportResult,
    ConflictChoice,
    DetectedCard,
    ImportProgress,
    ImportSource,
)
from pam_analyzer.domain.species_catalog import CatalogSpecies, ListReading, Taxon
from pam_analyzer.infrastructure import AudioImporter
from pam_analyzer.infrastructure.birdnet_2_4_runner import MODEL_KEY as MODEL_KEY_V2_4
from pam_analyzer.infrastructure.birdnet_3_0_runner import MODEL_KEY as MODEL_KEY_V3_0
from pam_analyzer.infrastructure.update.feed import Update
from pam_analyzer.infrastructure.update.install import LinuxAppInstall
from pam_analyzer.orchestrators import UpdateSource
from pam_analyzer.runtime import TaskContext, TaskRunner, TaskScope
from pam_analyzer.session import auto_saver, trash

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Models come from `poe prewarm`, so a lib download during tests means a file it
# missed. This fails that test with the URL instead of fetching it silently.
os.environ.setdefault("BIRDNET_OFFLINE", "1")

# The model key a run writes by default
DEFAULT_MODEL_KEY = MODEL_KEY_V3_0

# The other engine the app ships. Tests whose subject is the model selector
# or cross-engine CSV coexistence should name this one.
ALT_MODEL_KEY = MODEL_KEY_V2_4
FAKE_MODEL_INFO = ModelInfo("Fake 1.0", "https://example.org/fake", "CC0 1.0")

# Keys the app can still read but no longer writes. Only tests whose subject
# is that continuity should name one of these, and they should say so.
RETIRED_MODEL_KEYS = ("BirdNET-3.0-preview3.1",)


def wait_until_cancelled(is_cancelled: Callable[[], bool]) -> bool:
    """Block a fake task function until cancelled. Gives up after 10 s so a regression fails instead of hanging."""
    deadline = time.monotonic() + 10
    while not is_cancelled():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


FAKE_CATALOG = (
    CatalogSpecies("Bufo bufo", "Common Toad", Taxon("Amphibia", "Bufonidae", "Bufo", ("BirdNET v3.0", "Perch 2.0"))),
    CatalogSpecies("Parus major", "Great Tit", Taxon("Aves", "Paridae", "Parus")),
    CatalogSpecies("Turdus merula", "Eurasian Blackbird", Taxon("Aves", "Turdidae", "Turdus")),
)


class FakeRunner:
    model_key = DEFAULT_MODEL_KEY
    model_info = FAKE_MODEL_INFO

    def missing_download_bytes(self) -> int:
        return 0

    def install_model(self, progress, cancelled) -> None:
        pass

    def count_audio_files(self, campaign_dir: Path) -> int:
        return 0

    def available_locales(self) -> list[str]:
        return ["en"]

    def expected_species(self, location: LatLon) -> frozenset[str]:
        return frozenset(species.name for species in FAKE_CATALOG if species.taxon.group == "Aves")

    def run(
        self,
        *,
        campaigns: list[Campaign],
        settings: AnalysisSettings,
        preferred_lang: str,
        progress: AnalysisProgress,
    ) -> AnalysisRunResult:
        return AnalysisRunResult(status=RunStatus.COMPLETED)


class FakeCatalog:
    def species(self, lang: str) -> list[CatalogSpecies]:
        return list(FAKE_CATALOG)

    def name_sources(self) -> tuple[str, ...]:
        return ("Fake labels",)

    def read_list_lines(self, lines: Iterable[str]) -> ListReading:
        """Reads a line the way a run does: 'Scientific_Common' loses its common half."""
        known = {species.name for species in FAKE_CATALOG}
        read = {line: line.split("_", 1)[0].strip() for line in lines}
        names = frozenset(name for name in read.values() if name in known)
        return ListReading(names, tuple(sorted(line for line, name in read.items() if name not in known)))


class FakeScanner:
    """Stand-in for PsutilSdCardScanner. Offers whatever cards a test sets and records ejects."""

    def __init__(self, cards: list[DetectedCard] | None = None) -> None:
        self.cards: list[DetectedCard] = list(cards or [])
        self.ejected: list[DetectedCard] = []

    def scan(self, name_pattern: str) -> list[DetectedCard]:
        return list(self.cards)

    def eject(self, card: DetectedCard) -> None:
        self.ejected.append(card)


class ImporterUntilCancelled(AudioImporter):
    """Blocks each card's copy until cancelled and records which cards it started."""

    def __init__(self) -> None:
        super().__init__()
        self.imported: list[str] = []
        self.returned: list[str] = []

    def import_card(
        self,
        card: DetectedCard,
        files: list[Path],
        dest_dir: Path,
        resolutions: dict[str, ConflictChoice],
        identical: tuple[str, ...],
        *,
        progress: Callable[[ImportProgress], None],
        is_cancelled: Callable[[], bool],
        clear_after: bool,
    ) -> CardImportResult:
        self.imported.append(card.name)
        wait_until_cancelled(is_cancelled)
        self.returned.append(card.name)
        return CardImportResult(
            card=card, files_copied=0, files_skipped=0, bytes_copied=0, elapsed=0.0,
            error=CardImportResult.CANCELLED, dest_dir=None,
        )


def campaign_of(inventory: AudioInventory, name: str) -> CampaignInventory:
    campaign = inventory.for_campaign(name)
    assert campaign is not None
    return campaign


def folder_card(root: Path, name: str) -> DetectedCard:
    """A folder-import card holding one short recording."""
    folder = root / name
    folder.mkdir()
    sf.write(folder / "20260619_073000.WAV", np.zeros(4800, dtype=np.int16), 48_000, subtype="PCM_16")
    return DetectedCard(name=name, mountpoint=folder, device="", source=ImportSource.FOLDER)


# A release the update tests offer over version 0.8.0
UPDATE = Update("0.9.0", "notes", "https://example.org/r", "a.AppImage", "https://example.org/a", 10, "0" * 64)


def linux_install(tmp_path: Path) -> LinuxAppInstall:
    return LinuxAppInstall(tmp_path / "PAM-Analyzer.AppImage", tmp_path / "stage")


# How long the services fixture gives cancelled read-only tasks to return
TASK_TEARDOWN_TIMEOUT_S = 5.0


@pytest.fixture
def analysis_runners() -> Mapping[str, AnalysisRunner]:
    """The runners the services fixture installs models with. Override or parametrize it for others."""
    return {DEFAULT_MODEL_KEY: FakeRunner()}


# An updater with no install, so it can only report new versions
SOURCE_RUN_UPDATES = UpdateSource("0.8.0", None, "https://feed", "a.AppImage")


@pytest.fixture
def update_source() -> UpdateSource:
    """Where the services fixture's updater looks. Override it for an install."""
    return SOURCE_RUN_UPDATES


@pytest.fixture
def audio_importer(request: pytest.FixtureRequest) -> AudioImporter:
    """What the services fixture's audio import copies cards with.

    Parametrize it indirectly with an AudioImporter subclass to use a fake.
    """
    return getattr(request, "param", AudioImporter)()


@pytest.fixture
def sd_scanner() -> FakeScanner:
    """The SD card scanner of the services fixture's audio import. Set its cards to offer some."""
    return FakeScanner()


@pytest.fixture
def services(
    qapp,
    analysis_runners: Mapping[str, AnalysisRunner],
    update_source: UpdateSource,
    audio_importer: AudioImporter,
    sd_scanner: FakeScanner,
) -> Iterator[Services]:
    """A Services of the test's own, so its TaskRunner and private pool.

    Teardown drains every scope and waits for the tasks. A test that leaves
    one running fails here rather than as a flake in a later test.
    """
    owned = Services(analysis_runners, update_source, audio_importer, sd_scanner)
    yield owned
    runners = owned.findChildren(TaskRunner)
    for runner in runners:
        runner.drain()
    deadline = time.monotonic() + TASK_TEARDOWN_TIMEOUT_S
    for runner in runners:
        assert runner.wait_for_writers(None, max(0.0, deadline - time.monotonic())), "a writing task never returned"
    while any(runner.running_count() for runner in runners) and time.monotonic() < deadline:
        time.sleep(0.01)
    left = sum(runner.running_count() for runner in runners)
    if left:
        # Not deleted: deleting the pool would block until the task returns
        pytest.fail(f"{left} tasks still running at teardown")
    shiboken6.delete(owned)


@pytest.fixture
def busy_pool(services: Services) -> Iterator[None]:
    """Leave the services fixture's TaskRunner one pool thread and keep it busy, so a started task waits queued."""
    services.tasks._pool.setMaxThreadCount(1)
    started, release = threading.Event(), threading.Event()

    def block(_context: TaskContext) -> None:
        started.set()
        release.wait(10)

    assert services.tasks.start(block, writes=False, scope=TaskScope.APP) is not None
    assert started.wait(5)
    yield
    release.set()


def _drain_qt_events() -> None:
    app = QCoreApplication.instance()
    if app is not None:
        app.processEvents()


# pytest-qt processes pending events after setup and call, but outside
# pytest's capture, so Qt warnings from deferred events reach the terminal.
# trylast puts these wrappers inside the capture, where they drain first.
@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_setup(item):
    result = yield
    _drain_qt_events()
    return result


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_call(item):
    result = yield
    _drain_qt_events()
    return result


@pytest.fixture(autouse=True)
def _no_live_map(monkeypatch) -> None:
    """Keep MapPickerWidget from loading its QML.

    The real map fetches tiles from OpenStreetMap as soon as it exists, so
    every test that builds a campaign panel would hit their server. Without
    the QML the widget has no root object and its methods do nothing.
    """
    monkeypatch.setattr(QQuickWidget, "setSource", lambda self, url: None)


@pytest.fixture(autouse=True)
def trashed(monkeypatch) -> list[Path]:
    """Each path moved to the trash, deleted instead, so no test fills the real trash."""
    seen: list[Path] = []

    def move_to_trash(path: Path) -> None:
        seen.append(path)
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    monkeypatch.setattr(trash, "move_to_trash", move_to_trash)
    return seen


@pytest.fixture
def no_trash(monkeypatch) -> None:
    """A trash that refuses every path, as on a drive without one."""

    def move_to_trash(path: Path) -> None:
        raise trash.TrashUnavailable(path)

    monkeypatch.setattr(trash, "move_to_trash", move_to_trash)


@pytest.fixture(autouse=True)
def _stop_qt_threads():
    """Stop every QThread a test left running before the next test runs.

    Widgets such as SpectrogramWidget start a worker QThread that the running
    app stops via QApplication.aboutToQuit. Under pytest there is no event loop
    and that signal never fires, so each test's widgets keep their threads
    running. When such a widget is later garbage-collected (mid-run, or by
    PySide6's atexit handler at shutdown) its QThread C++ object is destroyed,
    and ~QThread on a still-running thread calls abort(). Quitting the threads
    after each test, while the interpreter is healthy, avoids that crash.
    """
    yield
    for obj in gc.get_objects():
        if not isinstance(obj, QThread):
            continue
        try:
            running = obj.isRunning()
        except RuntimeError:
            continue  # underlying C++ object already gone
        if running:
            # A test that failed mid-run leaves its worker busy in run(), which
            # only an interruption request stops. quit() alone deadlocks wait().
            obj.requestInterruption()
            obj.quit()
            obj.wait()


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


@pytest.fixture
def load_project(qtbot, services: Services):
    """Open a project folder through services.project and its load task, as MainWindow does.

    Returns a callable, load_project(folder), that returns once the load landed
    and raises the error a failed load posted.
    """

    def _load(folder: Path) -> None:
        errors: list[str] = []

        def record(_title: str, text: str) -> None:
            errors.append(text)

        services.notifier.error.connect(record)
        try:
            assert services.project.open(folder)
            # Returns as the load lands, unlike waitUntil, which keeps pumping events, such as the size pass's
            qtbot.waitSignal(services.project.stateChanged, timeout=5000).wait()
        finally:
            services.notifier.error.disconnect(record)
        if errors:
            raise RuntimeError(errors[0])

    return _load
