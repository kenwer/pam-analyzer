"""How AudioImportOrchestrator scans, lists and copies cards on TaskRunner and continues or ends a queue after each."""

import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QCoreApplication

from pam_analyzer.app.services import Services
from pam_analyzer.domain import Campaign, FilterMode, ProjectSettings
from pam_analyzer.domain.audio_import import (
    CardImportResult,
    ConflictChoice,
    DetectedCard,
    ImportProgress,
    ImportSource,
    birdnet_week,
)
from pam_analyzer.infrastructure import AudioImporter
from pam_analyzer.orchestrators import AudioImportOrchestrator, ImportState
from pam_analyzer.runtime import TaskScope
from pam_analyzer.ui.app_state import AppState
from tests.conftest import FakeScanner, ImporterUntilCancelled, campaign_of, folder_card


@pytest.fixture
def campaign(qtbot, services: Services, tmp_path: Path) -> Campaign:
    """The campaign alpha of an open project, whose settings start_watching reads the SD name pattern from."""
    folder = tmp_path / "proj"
    campaign = Campaign(name="alpha", folder=folder / "alpha", species_filter_mode=FilterMode.LIST)
    campaign.create()
    ProjectSettings(folder=folder).save()
    services.project.bind(AppState(services.project.campaigns))
    assert services.project.open(folder)
    qtbot.waitSignal(services.project.stateChanged, timeout=5000).wait()
    return campaign


def _becomes_idle(qtbot, orchestrator: AudioImportOrchestrator):
    return qtbot.waitSignal(orchestrator.stateChanged, check_params_cb=lambda state: state is ImportState.IDLE)


def _poll(qtbot, orchestrator: AudioImportOrchestrator) -> None:
    """Run one SD poll, as a timer tick would, and wait for its scan to return."""
    orchestrator._on_poll()
    qtbot.waitUntil(lambda: orchestrator._poll_task is None)


class _ListingFails(AudioImporter):
    def list_card_files(self, card_root: Path) -> list[Path]:
        raise OSError("card unplugged")


class _GatedImporter(AudioImporter):
    """Holds the copy after its first file until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.first_copied = threading.Event()
        self.release = threading.Event()

    def _import_one(self, src: Path, dest_dir: Path) -> list[str]:
        warnings = super()._import_one(src, dest_dir)
        if not self.first_copied.is_set():
            self.first_copied.set()
            self.release.wait(10)
        return warnings


class _FixedResult(AudioImporter):
    """Copies nothing and returns a result with the error a test sets."""

    error = ""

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
        return CardImportResult(
            card=card, files_copied=1, files_skipped=0, bytes_copied=100, elapsed=0.1, error=self.error,
            dest_dir=dest_dir,
        )


@pytest.mark.parametrize("audio_importer", [_ListingFails], indirect=True)
def test_a_folder_batch_ends_when_its_last_card_cannot_be_listed(
    qtbot, services: Services, campaign: Campaign, tmp_path: Path
) -> None:
    orchestrator = services.audio_import
    results: list[CardImportResult] = []
    orchestrator.cardFinished.connect(results.append)

    with _becomes_idle(qtbot, orchestrator):
        assert orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "CardA"),))

    assert orchestrator.state is ImportState.IDLE
    assert services.tasks.activity_labels() == ()
    assert [r.error for r in results] == ["card unplugged"]


@pytest.mark.parametrize("audio_importer", [ImporterUntilCancelled], indirect=True)
def test_a_late_cancelled_card_does_not_stop_the_session_started_after_it(
    qtbot, services: Services, audio_importer: ImporterUntilCancelled, campaign: Campaign, tmp_path: Path
) -> None:
    orchestrator = services.audio_import
    orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "CardA"),))
    qtbot.waitUntil(lambda: audio_importer.imported == ["CardA"])

    orchestrator.stop()
    assert orchestrator.start_watching(campaign)
    with qtbot.waitSignal(orchestrator.cardFinished):
        pass

    assert orchestrator.state is not ImportState.IDLE
    assert services.tasks.exclusive_activity == "SD-card watcher"
    orchestrator.stop()


class _ReturnsWhenReleased(ImporterUntilCancelled):
    """Like ImporterUntilCancelled, but a cancelled copy returns only once the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def import_card(self, *args, **kwargs) -> CardImportResult:
        result = super().import_card(*args, **kwargs)
        self.release.wait(10)
        return result


@pytest.mark.parametrize("audio_importer", [_ReturnsWhenReleased], indirect=True)
def test_a_new_session_starts_its_card_once_the_cancelled_one_finishes(
    qtbot,
    services: Services,
    audio_importer: _ReturnsWhenReleased,
    sd_scanner: FakeScanner,
    campaign: Campaign,
    tmp_path: Path,
) -> None:
    orchestrator = services.audio_import
    orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "CardA"),))
    qtbot.waitUntil(lambda: audio_importer.imported == ["CardA"])

    orchestrator.stop()
    sd_scanner.cards = [folder_card(tmp_path, "CardB")]
    orchestrator.start_watching(campaign)
    _poll(qtbot, orchestrator)
    assert [c.name for c in orchestrator.queue] == ["CardB"]  # waits for the cancelled copy to return
    assert audio_importer.imported == ["CardA"]

    audio_importer.release.set()
    qtbot.waitUntil(lambda: audio_importer.imported == ["CardA", "CardB"])
    orchestrator.stop()
    qtbot.waitUntil(lambda: audio_importer.returned == ["CardA", "CardB"])


@pytest.mark.parametrize("audio_importer", [_GatedImporter], indirect=True)
def test_invariant_8_a_cancelled_copy_reports_the_files_it_copied(
    qtbot, services: Services, audio_importer: _GatedImporter, campaign: Campaign, tmp_path: Path
) -> None:
    card = folder_card(tmp_path, "CardA")
    sf.write(card.mountpoint / "20260619_080000.WAV", np.zeros(4800, dtype=np.int16), 48_000, subtype="PCM_16")
    orchestrator = services.audio_import
    assert orchestrator.start_folder_import(campaign, (card,))
    qtbot.waitUntil(audio_importer.first_copied.is_set)

    orchestrator.stop()
    assert services.tasks.activity_labels() == ()
    with qtbot.waitSignal(orchestrator.cardFinished) as finished:
        audio_importer.release.set()

    result = finished.args[0]
    assert result.cancelled
    assert result.files_copied == 1


@pytest.mark.parametrize("audio_importer", [ImporterUntilCancelled], indirect=True)
def test_invariant_5_a_card_finishing_after_a_switch_starts_nothing(
    qtbot, services: Services, audio_importer: ImporterUntilCancelled, campaign: Campaign, tmp_path: Path
) -> None:
    orchestrator = services.audio_import
    results: list[CardImportResult] = []
    orchestrator.cardFinished.connect(results.append)
    assert orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "CardA"), folder_card(tmp_path, "CardB")))
    qtbot.waitUntil(lambda: audio_importer.imported == ["CardA"])

    assert services.project.leave()

    assert audio_importer.returned == ["CardA"]  # leaving waited for the copy, a writer
    assert orchestrator.state is ImportState.IDLE
    assert services.tasks.activity_labels() == ()
    QCoreApplication.processEvents()  # the copy posted its result before leave() returned
    assert results == []
    assert audio_importer.imported == ["CardA"]
    assert services.tasks.running_count() == 0


_STAMP = "20260619_073000"


def _flac_card(root: Path, name: str, seed: int) -> DetectedCard:
    folder = root / name
    folder.mkdir()
    audio = np.random.default_rng(seed).integers(-2000, 2000, 4800, dtype=np.int16)
    sf.write(folder / f"{_STAMP}.flac", audio, 48_000, subtype="PCM_16", format="FLAC")
    return DetectedCard(name=name, mountpoint=folder, device="", source=ImportSource.FOLDER)


def _already_imported(campaign: Campaign, card: str, seed: int) -> Path:
    """A different recording under the same name, where the import would write it."""
    week = campaign.folder / card / f"week_{birdnet_week(datetime(2026, 6, 19)):02d}"
    week.mkdir(parents=True)
    path = week / f"{_STAMP}.flac"
    audio = np.random.default_rng(seed).integers(-2000, 2000, 9600, dtype=np.int16)
    sf.write(path, audio, 48_000, subtype="PCM_16", format="FLAC")
    return path


def test_a_conflicting_card_waits_and_skipping_it_moves_on_to_the_next(
    qtbot, services: Services, campaign: Campaign, tmp_path: Path
) -> None:
    existing = _already_imported(campaign, "CardA", seed=9)
    kept = existing.read_bytes()
    orchestrator = services.audio_import
    results: list[str] = []
    orchestrator.cardFinished.connect(lambda r: results.append(r.card.name))

    with qtbot.waitSignal(orchestrator.conflictDetected) as conflict:
        orchestrator.start_folder_import(
            campaign, (_flac_card(tmp_path, "CardA", seed=1), _flac_card(tmp_path, "CardB", seed=2))
        )
    assert conflict.args[0].name == "CardA"
    assert orchestrator.state is not ImportState.IDLE

    with _becomes_idle(qtbot, orchestrator):
        orchestrator.skip_card()

    assert results == ["CardB"]
    assert existing.read_bytes() == kept
    assert (campaign.folder / "CardB").is_dir()


def test_replace_overwrites_the_conflicting_file(qtbot, services: Services, campaign: Campaign, tmp_path: Path) -> None:
    existing = _already_imported(campaign, "CardA", seed=9)
    card = _flac_card(tmp_path, "CardA", seed=1)
    orchestrator = services.audio_import

    with qtbot.waitSignal(orchestrator.conflictDetected):
        orchestrator.start_folder_import(campaign, (card,))
    with _becomes_idle(qtbot, orchestrator):
        orchestrator.resolve_conflict({f"{_STAMP}.flac": ConflictChoice.REPLACE})

    assert existing.read_bytes() == (card.mountpoint / f"{_STAMP}.flac").read_bytes()


def test_the_overwrite_option_replaces_without_asking(
    qtbot, services: Services, campaign: Campaign, tmp_path: Path
) -> None:
    existing = _already_imported(campaign, "CardA", seed=9)
    card = _flac_card(tmp_path, "CardA", seed=1)
    orchestrator = services.audio_import
    orchestrator.set_options(overwrite=True, clear_after=False)
    asked: list[object] = []
    orchestrator.conflictDetected.connect(lambda *a: asked.append(a))

    with _becomes_idle(qtbot, orchestrator):
        orchestrator.start_folder_import(campaign, (card,))

    assert asked == []
    assert existing.read_bytes() == (card.mountpoint / f"{_STAMP}.flac").read_bytes()


def _sd_card(tmp_path: Path) -> DetectedCard:
    folder = folder_card(tmp_path, "MSD-1").mountpoint
    return DetectedCard(name="MSD-1", mountpoint=folder, device="/dev/disk4")


@pytest.mark.parametrize(("error", "ejected"), [("", True), ("disk full", False)])
@pytest.mark.parametrize("audio_importer", [_FixedResult], indirect=True)
def test_an_sd_card_is_ejected_only_after_a_clean_copy(
    qtbot,
    services: Services,
    audio_importer: _FixedResult,
    sd_scanner: FakeScanner,
    campaign: Campaign,
    tmp_path: Path,
    error: str,
    ejected: bool,
) -> None:
    audio_importer.error = error
    card = _sd_card(tmp_path)
    sd_scanner.cards = [card]
    orchestrator = services.audio_import
    assert orchestrator.start_watching(campaign)

    with qtbot.waitSignal(orchestrator.cardFinished):
        orchestrator._on_poll()

    assert sd_scanner.ejected == ([card] if ejected else [])
    orchestrator.stop()


@pytest.mark.parametrize("audio_importer", [_FixedResult], indirect=True)
def test_a_folder_card_is_never_ejected(
    qtbot, services: Services, sd_scanner: FakeScanner, campaign: Campaign, tmp_path: Path
) -> None:
    orchestrator = services.audio_import

    with _becomes_idle(qtbot, orchestrator):
        orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "OldRecordings"),))

    assert sd_scanner.ejected == []


def test_poll_ticks_are_skipped_while_a_scan_still_runs(
    qtbot, services: Services, sd_scanner: FakeScanner, campaign: Campaign, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans: list[str] = []
    release = threading.Event()

    def hung_volume_lookup(pattern: str) -> list[DetectedCard]:
        scans.append(pattern)
        release.wait(10)
        return []

    monkeypatch.setattr(sd_scanner, "scan", hung_volume_lookup)
    orchestrator = services.audio_import
    assert orchestrator.start_watching(campaign)
    orchestrator._on_poll()
    qtbot.waitUntil(lambda: len(scans) == 1)

    orchestrator._on_poll()
    orchestrator._on_poll()

    assert services.tasks.running_count() == 1
    release.set()
    qtbot.waitUntil(lambda: orchestrator._poll_task is None)
    _poll(qtbot, orchestrator)
    assert len(scans) == 2
    orchestrator.stop()


def test_a_poll_scans_off_the_ui_thread_and_imports_the_cards_it_finds(
    qtbot,
    services: Services,
    sd_scanner: FakeScanner,
    campaign: Campaign,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: list[threading.Thread] = []
    scan = sd_scanner.scan

    def record_thread(pattern: str) -> list[DetectedCard]:
        threads.append(threading.current_thread())
        return scan(pattern)

    monkeypatch.setattr(sd_scanner, "scan", record_thread)
    sd_scanner.cards = [_sd_card(tmp_path)]
    orchestrator = services.audio_import
    assert orchestrator.start_watching(campaign)

    with qtbot.waitSignal(orchestrator.cardFinished):
        orchestrator._on_poll()

    assert threads and threads[0] is not threading.main_thread()
    orchestrator.stop()


class _ThreadRecordingImporter(AudioImporter):
    def __init__(self) -> None:
        super().__init__()
        self.threads: set[threading.Thread] = set()

    def has_direct_audio(self, card_root: Path) -> bool:
        self.threads.add(threading.current_thread())
        return super().has_direct_audio(card_root)


@pytest.mark.parametrize("audio_importer", [_ThreadRecordingImporter], indirect=True)
def test_scan_folders_finds_the_cards_and_counts_their_files_off_the_ui_thread(
    qtbot, services: Services, audio_importer: _ThreadRecordingImporter, tmp_path: Path
) -> None:
    root = tmp_path / "Offloaded"
    root.mkdir()
    folder_card(root, "CardA")
    folder_card(root, "CardB")

    with qtbot.waitSignal(services.audio_import.foldersScanned) as scanned:
        services.audio_import.scan_folders((root,))

    cards, file_counts = scanned.args
    assert [c.name for c in cards] == ["CardA", "CardB"]
    assert file_counts == (1, 1)
    assert audio_importer.threads and threading.main_thread() not in audio_importer.threads


class _BlockingListing(AudioImporter):
    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def list_card_files(self, card_root: Path) -> list[Path]:
        self.release.wait(10)
        return super().list_card_files(card_root)


@pytest.mark.parametrize("audio_importer", [_BlockingListing], indirect=True)
def test_invariant_5_a_folder_scan_finishing_after_a_switch_reports_nothing(
    qtbot, services: Services, audio_importer: _BlockingListing, campaign: Campaign, tmp_path: Path
) -> None:
    scans: list[object] = []
    services.audio_import.foldersScanned.connect(lambda *args: scans.append(args))
    services.audio_import.scan_folders((folder_card(tmp_path, "CardA").mountpoint,))

    assert services.project.leave()  # a read-only scan is abandoned, not waited for
    audio_importer.release.set()
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0)

    QCoreApplication.processEvents()
    assert scans == []


@pytest.mark.parametrize("audio_importer", [_FixedResult], indirect=True)
def test_each_finished_card_refreshes_the_audio_inventory(
    qtbot, services: Services, campaign: Campaign, tmp_path: Path
) -> None:
    folder_card(campaign.folder, "CardA")  # where the copy would have written it
    orchestrator = services.audio_import

    with qtbot.waitSignal(services.project.inventory.audioChanged, timeout=5000):
        assert orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "CardA"),))

    assert campaign_of(services.project.inventory.audio, "alpha").file_count == 1


def test_the_state_follows_a_card_from_listing_to_copying_and_back(
    qtbot, services: Services, campaign: Campaign, tmp_path: Path
) -> None:
    orchestrator = services.audio_import
    states: list[ImportState] = []
    orchestrator.stateChanged.connect(states.append)

    with _becomes_idle(qtbot, orchestrator):
        assert orchestrator.start_folder_import(campaign, (folder_card(tmp_path, "CardA"),))
        assert orchestrator.campaign_name == "alpha"

    assert states == [
        ImportState.WATCHING, ImportState.LISTING, ImportState.COPYING, ImportState.WATCHING, ImportState.IDLE
    ]
    assert orchestrator.campaign_name == ""


def test_start_watching_is_refused_while_another_exclusive_activity_runs(
    services: Services, campaign: Campaign
) -> None:
    messages: list[str] = []
    services.notifier.message.connect(messages.append)
    activity = services.tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert activity is not None

    assert not services.audio_import.start_watching(campaign)

    assert messages == ["Cannot start the SD-card watcher while the analysis is running."]
    assert services.audio_import.state is ImportState.IDLE
    activity.end()
