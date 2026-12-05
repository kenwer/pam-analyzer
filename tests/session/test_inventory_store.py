"""InventoryStore on a real TaskRunner: audio refreshes, the size pass, superseding and dropping them."""

import threading
from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import AudioInventory, CampaignInventory, ProjectSettings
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
def project_dir(tmp_path: Path) -> Path:
    """One campaign with one card holding two WAVs."""
    folder = tmp_path / "proj"
    card = folder / "alpha" / "MSD-X" / "week_01"
    card.mkdir(parents=True)
    (folder / "alpha" / "campaign.toml").write_text("", encoding="utf-8")
    (card / "20240101_120000.WAV").write_bytes(b"\x00" * 1024)
    (card / "20240102_120000.WAV").write_bytes(b"\x00" * 2048)
    return folder


@pytest.fixture
def stuck_walk(monkeypatch) -> threading.Event:
    """Make every refresh walk block until released, then find a campaign named "stale"."""
    release = threading.Event()

    def walk(_folder: Path) -> AudioInventory:
        release.wait(10)
        return AudioInventory(campaigns=(_campaign("stale"),))

    monkeypatch.setattr(inventory_store, "discover_audio_structure", walk)
    return release


def _campaign(name: str) -> CampaignInventory:
    # No cards, so the size pass fills its total without touching disk
    return CampaignInventory(
        name=name, folder=Path(name), cards=(), file_count=0, total_bytes=None, date_range=None
    )


def _settle(qtbot, services: Services) -> None:
    """Wait for every task function to return, then deliver whatever it queued."""
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)
    qtbot.wait(50)


def test_a_refresh_announces_the_tree_then_its_sizes(
    qtbot, store: InventoryStore, received: list[AudioInventory], project_dir: Path
) -> None:
    store.refresh_audio(project_dir)

    qtbot.waitUntil(lambda: len(received) == 2, timeout=5000)
    tree, sized = received
    assert tree.sizes_pending is True
    assert campaign_of(tree, "alpha").file_count == 2
    assert sized.sizes_pending is False
    assert campaign_of(sized, "alpha").total_bytes == 3072
    assert store.audio is sized


def test_a_reset_with_pending_sizes_runs_only_the_size_pass(
    qtbot, store: InventoryStore, received: list[AudioInventory], stuck_walk: threading.Event
) -> None:
    pending = AudioInventory(campaigns=(_campaign("alpha"),))

    store.reset_audio(pending, Path("/projects/demo"))

    assert store.audio is pending
    qtbot.waitUntil(lambda: len(received) == 1, timeout=5000)
    assert received[0].sizes_pending is False
    assert campaign_of(received[0], "alpha").total_bytes == 0


def test_a_reset_announces_nothing_and_starts_nothing_without_pending_sizes(
    services: Services, store: InventoryStore, received: list[AudioInventory]
) -> None:
    store.reset_audio(AudioInventory(), Path("/projects/demo"))

    assert services.tasks.running_count() == 0
    assert received == []


def test_a_second_refresh_supersedes_the_first(
    qtbot,
    services: Services,
    store: InventoryStore,
    received: list[AudioInventory],
    project_dir: Path,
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
    store.refresh_audio(project_dir)
    qtbot.waitUntil(lambda: len(walks) == 1)
    store.refresh_audio(project_dir)
    release.set()

    _settle(qtbot, services)

    assert [inv.for_campaign("stale") for inv in received] == [None, None]
    assert campaign_of(store.audio, "alpha").total_bytes == 3072


def test_a_reset_drops_the_running_refresh(
    qtbot,
    services: Services,
    store: InventoryStore,
    received: list[AudioInventory],
    project_dir: Path,
    stuck_walk: threading.Event,
) -> None:
    store.refresh_audio(project_dir)
    store.reset_audio(AudioInventory(), None)
    stuck_walk.set()

    _settle(qtbot, services)

    assert received == []
    assert store.audio == AudioInventory()


def _open(qtbot, services: Services, folder: Path) -> None:
    with qtbot.waitSignal(services.project.opened, timeout=5000):
        assert services.project.open(folder)


def test_invariant_5_a_refresh_for_the_old_project_delivers_nothing_after_a_switch(
    qtbot, services: Services, received: list[AudioInventory], tmp_path: Path, stuck_walk: threading.Event
) -> None:
    state = AppState(services.project.inventory, services.project.campaigns)
    services.project.bind(state)
    announced: list[AudioInventory] = []
    state.audioInventoryChanged.connect(announced.append)
    _open(qtbot, services, ProjectSettings.create(tmp_path / "first").folder)
    state.refresh_audio_inventory()

    _open(qtbot, services, ProjectSettings.create(tmp_path / "second").folder)
    stuck_walk.set()
    _settle(qtbot, services)

    assert received == []
    assert all(inv.for_campaign("stale") is None for inv in announced)
    assert state.audio_inventory.campaigns == ()
