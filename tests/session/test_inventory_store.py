"""InventoryStore on a real TaskRunner: both refreshes, the size pass, superseding and dropping them, silent resets."""

import threading
from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import (
    AnalysisInventory,
    AnalysisInventoryEntry,
    AudioInventory,
    CampaignInventory,
    ProjectSettings,
)
from pam_analyzer.session import InventoryStore, inventory_store
from pam_analyzer.ui.app_state import AppState
from tests.conftest import campaign_of


@pytest.fixture
def store(services: Services) -> InventoryStore:
    return services.project.inventory


@pytest.fixture
def received(store: InventoryStore) -> list[AudioInventory]:
    announced: list[AudioInventory] = []
    store.audioChanged.connect(announced.append)
    return announced


@pytest.fixture
def analysed(store: InventoryStore) -> list[AnalysisInventory]:
    announced: list[AnalysisInventory] = []
    store.analysisChanged.connect(announced.append)
    return announced


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """One campaign with one card holding two WAVs, and one detections CSV."""
    folder = tmp_path / "proj"
    card = folder / "alpha" / "MSD-X" / "week_01"
    card.mkdir(parents=True)
    (folder / "alpha" / "campaign.toml").write_text("", encoding="utf-8")
    (folder / "alpha" / "detections-BirdNET-3.0.csv").write_text("Species,Confidence\nRobin,0.9\n", encoding="utf-8")
    (card / "20240101_120000.WAV").write_bytes(b"\x00" * 1024)
    (card / "20240102_120000.WAV").write_bytes(b"\x00" * 2048)
    return folder


@pytest.fixture
def opened_store(store: InventoryStore, project_dir: Path) -> InventoryStore:
    """The store reset to project_dir with nothing known yet, so refreshes read it."""
    store.reset(AudioInventory(), None, project_dir)
    return store


@pytest.fixture
def stuck_walk(monkeypatch) -> threading.Event:
    """Make every audio refresh walk block until released, then find a campaign named "stale"."""
    release = threading.Event()

    def walk(_folder: Path) -> AudioInventory:
        release.wait(10)
        return AudioInventory(campaigns=(_campaign("stale"),))

    monkeypatch.setattr(inventory_store, "discover_audio_structure", walk)
    return release


@pytest.fixture
def stuck_discovery(monkeypatch) -> threading.Event:
    """Make every analysis refresh block until released, then find a CSV of a campaign named "stale"."""
    release = threading.Event()

    def discover(_folder: Path) -> AnalysisInventory:
        release.wait(10)
        return AnalysisInventory(campaigns=(_entry("stale"),))

    monkeypatch.setattr(inventory_store, "discover_analysis_inventory", discover)
    return release


def _campaign(name: str) -> CampaignInventory:
    # No cards, so the size pass fills its total without touching disk
    return CampaignInventory(name=name, folder=Path(name), cards=(), file_count=0, total_bytes=None, date_range=None)


def _entry(name: str) -> AnalysisInventoryEntry:
    return AnalysisInventoryEntry(
        campaign_name=name,
        output_dir=Path(name),
        detections_csv=Path(name) / "detections.csv",
        species_list_txt=None,
        detection_count=1,
    )


def _names(inventory: AnalysisInventory) -> list[str]:
    return [entry.campaign_name for entry in inventory.campaigns]


def _settle(qtbot, services: Services) -> None:
    """Wait for every task function to return, then deliver whatever it queued."""
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)
    qtbot.wait(50)


def test_a_refresh_announces_the_tree_then_its_sizes(
    qtbot, opened_store: InventoryStore, received: list[AudioInventory]
) -> None:
    opened_store.refresh_audio()

    qtbot.waitUntil(lambda: len(received) == 2, timeout=5000)
    tree, sized = received
    assert tree.sizes_pending is True
    assert campaign_of(tree, "alpha").file_count == 2
    assert sized.sizes_pending is False
    assert campaign_of(sized, "alpha").total_bytes == 3072
    assert opened_store.audio is sized


def test_an_analysis_refresh_announces_the_csvs_on_disk(
    qtbot, opened_store: InventoryStore, analysed: list[AnalysisInventory]
) -> None:
    with qtbot.waitSignal(opened_store.analysisChanged, timeout=5000):
        opened_store.refresh_analysis()

    [inventory] = analysed
    assert [(e.campaign_name, e.detection_count) for e in inventory.campaigns] == [("alpha", 1)]
    assert opened_store.analysis is inventory


def test_a_reset_with_pending_sizes_runs_only_the_size_pass(
    qtbot, store: InventoryStore, received: list[AudioInventory], stuck_walk: threading.Event
) -> None:
    pending = AudioInventory(campaigns=(_campaign("alpha"),))

    store.reset(pending, None, Path("/projects/demo"))

    assert store.audio is pending
    qtbot.waitUntil(lambda: len(received) == 1, timeout=5000)
    assert received[0].sizes_pending is False
    assert campaign_of(received[0], "alpha").total_bytes == 0


def test_a_reset_announces_nothing_and_starts_nothing_without_pending_sizes(
    qtbot,
    services: Services,
    store: InventoryStore,
    received: list[AudioInventory],
    analysed: list[AnalysisInventory],
) -> None:
    analysis = AnalysisInventory(campaigns=(_entry("alpha"),))

    store.reset(AudioInventory(), analysis, Path("/projects/demo"))

    assert store.analysis is analysis
    assert services.tasks.running_count() == 0
    qtbot.wait(50)
    assert received == []
    assert analysed == []


def test_a_reset_without_detections_holds_an_inventory_without_campaigns(store: InventoryStore) -> None:
    store.reset(AudioInventory(), AnalysisInventory(campaigns=(_entry("alpha"),)), Path("/projects/demo"))

    store.reset(AudioInventory(), None, None)

    assert store.analysis.campaigns == ()


def test_refreshes_without_an_open_project_start_nothing(services: Services, store: InventoryStore) -> None:
    store.refresh_audio()
    store.refresh_analysis()

    assert services.tasks.running_count() == 0


def test_a_second_refresh_supersedes_the_first(
    qtbot,
    services: Services,
    opened_store: InventoryStore,
    received: list[AudioInventory],
    monkeypatch,
) -> None:
    release = threading.Event()
    real_walk = inventory_store.discover_audio_structure
    walks: list[Path] = []

    def first_walk_stuck(folder: Path) -> AudioInventory:
        walks.append(folder)
        if len(walks) == 1:
            release.wait(10)
            return AudioInventory(campaigns=(_campaign("stale"),))
        return real_walk(folder)

    monkeypatch.setattr(inventory_store, "discover_audio_structure", first_walk_stuck)
    opened_store.refresh_audio()
    qtbot.waitUntil(lambda: len(walks) == 1)
    opened_store.refresh_audio()
    release.set()

    _settle(qtbot, services)

    assert [inv.for_campaign("stale") for inv in received] == [None, None]
    assert campaign_of(opened_store.audio, "alpha").total_bytes == 3072


def test_a_second_analysis_refresh_supersedes_the_first(
    qtbot,
    services: Services,
    opened_store: InventoryStore,
    analysed: list[AnalysisInventory],
    monkeypatch,
) -> None:
    release = threading.Event()
    real_discover = inventory_store.discover_analysis_inventory
    calls: list[Path] = []

    def first_discovery_stuck(folder: Path) -> AnalysisInventory | None:
        calls.append(folder)
        if len(calls) == 1:
            release.wait(10)
            return AnalysisInventory(campaigns=(_entry("stale"),))
        return real_discover(folder)

    monkeypatch.setattr(inventory_store, "discover_analysis_inventory", first_discovery_stuck)
    opened_store.refresh_analysis()
    qtbot.waitUntil(lambda: len(calls) == 1)
    opened_store.refresh_analysis()
    release.set()

    _settle(qtbot, services)

    assert [_names(inv) for inv in analysed] == [["alpha"]]
    assert _names(opened_store.analysis) == ["alpha"]


def test_a_reset_drops_the_running_refreshes(
    qtbot,
    services: Services,
    opened_store: InventoryStore,
    received: list[AudioInventory],
    analysed: list[AnalysisInventory],
    stuck_walk: threading.Event,
    stuck_discovery: threading.Event,
) -> None:
    opened_store.refresh_audio()
    opened_store.refresh_analysis()
    opened_store.reset(AudioInventory(), None, None)
    stuck_walk.set()
    stuck_discovery.set()

    _settle(qtbot, services)

    assert received == []
    assert analysed == []
    assert opened_store.audio == AudioInventory()
    assert opened_store.analysis.campaigns == ()


def _bind(services: Services) -> None:
    services.project.bind(AppState(services.project.inventory, services.project.campaigns))


def _open(qtbot, services: Services, folder: Path) -> None:
    with qtbot.waitSignal(services.project.opened, timeout=5000):
        assert services.project.open(folder)


def test_invariant_5_a_refresh_for_the_old_project_delivers_nothing_after_a_switch(
    qtbot, services: Services, received: list[AudioInventory], tmp_path: Path, stuck_walk: threading.Event
) -> None:
    _bind(services)
    _open(qtbot, services, ProjectSettings.create(tmp_path / "first").folder)
    services.project.inventory.refresh_audio()

    _open(qtbot, services, ProjectSettings.create(tmp_path / "second").folder)
    stuck_walk.set()
    _settle(qtbot, services)

    assert received == []
    assert services.project.inventory.audio.campaigns == ()


def test_invariant_5_an_analysis_refresh_for_the_old_project_delivers_nothing_after_a_switch(
    qtbot, services: Services, analysed: list[AnalysisInventory], tmp_path: Path, stuck_discovery: threading.Event
) -> None:
    _bind(services)
    _open(qtbot, services, ProjectSettings.create(tmp_path / "first").folder)
    services.project.inventory.refresh_analysis()

    _open(qtbot, services, ProjectSettings.create(tmp_path / "second").folder)
    stuck_discovery.set()
    _settle(qtbot, services)

    assert analysed == []
    assert services.project.inventory.analysis.campaigns == ()


def test_invariant_5_an_analysis_refresh_delivers_nothing_after_a_close(
    qtbot, services: Services, analysed: list[AnalysisInventory], tmp_path: Path, stuck_discovery: threading.Event
) -> None:
    _bind(services)
    _open(qtbot, services, ProjectSettings.create(tmp_path / "first").folder)
    services.project.inventory.refresh_analysis()

    with qtbot.waitSignal(services.project.closed, timeout=5000):
        assert services.project.close()
    stuck_discovery.set()
    _settle(qtbot, services)

    assert analysed == []
    assert services.project.inventory.analysis.campaigns == ()


def test_an_open_resets_the_inventories_silently_before_opened(
    qtbot, services: Services, analysed: list[AnalysisInventory], project_dir: Path
) -> None:
    ProjectSettings.create(project_dir)
    _bind(services)
    at_opened: list[list[str]] = []
    services.project.opened.connect(lambda: at_opened.append(_names(services.project.inventory.analysis)))

    _open(qtbot, services, project_dir)
    _settle(qtbot, services)

    assert at_opened == [["alpha"]]
    assert analysed == []
