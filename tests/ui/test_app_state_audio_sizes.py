"""AppState's audio inventory after a project opens: the tree first, its sizes once the size pass lands."""

from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import AudioInventory, Campaign, FilterMode, ProjectSettings
from pam_analyzer.session import inventory_store
from pam_analyzer.ui.app_state import AppState
from tests.conftest import campaign_of, wait_until_cancelled


@pytest.fixture
def project_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "proj"
    folder.mkdir()
    campaign = Campaign(name="alpha", folder=folder / "alpha", species_filter_mode=FilterMode.LOCATION)
    campaign.create()
    card = folder / "alpha" / "MSD-X" / "week_01"
    card.mkdir(parents=True)
    (card / "20240101_120000.WAV").write_bytes(b"\x00" * 4096)
    ProjectSettings(folder=folder).save()
    return folder


@pytest.fixture
def state(services: Services) -> AppState:
    return AppState(services.project.inventory, services.project.campaigns)


def test_an_open_shows_the_tree_while_the_size_pass_runs(
    services: Services, state: AppState, project_folder: Path, load_project, monkeypatch
) -> None:
    def sizes_until_cancelled(inventory: AudioInventory, is_cancelled) -> AudioInventory:
        wait_until_cancelled(is_cancelled)
        return inventory

    monkeypatch.setattr(inventory_store, "resolve_audio_sizes", sizes_until_cancelled)

    load_project(state, project_folder)

    assert services.project.inventory.audio.sizes_pending is True
    assert campaign_of(services.project.inventory.audio, "alpha").file_count == 1
    assert services.tasks.running_count() == 1


def test_an_open_resolves_the_sizes(qtbot, services: Services, state: AppState, project_folder: Path, load_project) -> None:
    load_project(state, project_folder)

    qtbot.waitUntil(lambda: not services.project.inventory.audio.sizes_pending, timeout=5000)
    assert campaign_of(services.project.inventory.audio, "alpha").total_bytes == 4096
