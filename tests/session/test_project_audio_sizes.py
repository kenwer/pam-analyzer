"""Project's audio inventory after a project opens: the tree first, its sizes once the size pass lands."""

from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import AudioInventory, Campaign, FilterMode, ProjectSettings, paths
from pam_analyzer.session import inventory_store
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


def test_an_open_shows_the_tree_while_the_size_pass_runs(
    services: Services, project_folder: Path, load_project, monkeypatch
) -> None:
    def sizes_until_cancelled(inventory: AudioInventory, is_cancelled) -> AudioInventory:
        wait_until_cancelled(is_cancelled)
        return inventory

    monkeypatch.setattr(inventory_store, "resolve_audio_sizes", sizes_until_cancelled)

    load_project(project_folder)

    assert services.project.inventory.audio.sizes_pending is True
    assert campaign_of(services.project.inventory.audio, "alpha").file_count == 1
    assert services.tasks.running_count() == 1


def test_an_open_resolves_the_sizes(qtbot, services: Services, project_folder: Path, load_project) -> None:
    load_project(project_folder)

    qtbot.waitUntil(lambda: not services.project.inventory.audio.sizes_pending, timeout=5000)
    assert campaign_of(services.project.inventory.audio, "alpha").total_bytes == 4096


@pytest.fixture
def broken_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "broken"
    folder.mkdir()
    paths.project_toml(folder).write_text("not = [valid toml")
    return folder


def _fail_to_open(qtbot, services: Services, folder: Path) -> None:
    with qtbot.waitSignal(services.notifier.error, timeout=5000):
        assert services.project.open(folder)


def test_a_failed_open_resumes_the_size_pass_it_dropped(
    qtbot, services: Services, project_folder: Path, broken_folder: Path, load_project, monkeypatch
) -> None:
    real = inventory_store.resolve_audio_sizes
    calls: list[None] = []

    def first_pass_held(inventory: AudioInventory, is_cancelled) -> AudioInventory:
        calls.append(None)
        if len(calls) == 1:
            wait_until_cancelled(is_cancelled)
            return inventory
        return real(inventory, is_cancelled)

    monkeypatch.setattr(inventory_store, "resolve_audio_sizes", first_pass_held)
    load_project(project_folder)
    assert services.project.inventory.audio.sizes_pending is True

    _fail_to_open(qtbot, services, broken_folder)

    assert services.project.folder == project_folder
    qtbot.waitUntil(lambda: not services.project.inventory.audio.sizes_pending, timeout=5000)
    assert campaign_of(services.project.inventory.audio, "alpha").total_bytes == 4096


def test_a_failed_open_restarts_the_analysis_refresh_it_dropped(
    qtbot, services: Services, project_folder: Path, broken_folder: Path, load_project, monkeypatch
) -> None:
    load_project(project_folder)
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)
    real = inventory_store._rebuild_analysis
    calls: list[None] = []

    def first_held(folder: Path, context):
        calls.append(None)
        if len(calls) == 1:
            wait_until_cancelled(context.is_cancelled)
        return real(folder, context)

    monkeypatch.setattr(inventory_store, "_rebuild_analysis", first_held)
    services.project.inventory.refresh_analysis()

    with qtbot.waitSignal(services.project.inventory.analysisChanged, timeout=5000):
        _fail_to_open(qtbot, services, broken_folder)

    assert len(calls) == 2


def test_a_failed_open_starts_no_refresh_when_none_was_dropped(
    qtbot, services: Services, project_folder: Path, broken_folder: Path, load_project
) -> None:
    load_project(project_folder)
    qtbot.waitUntil(lambda: not services.project.inventory.audio.sizes_pending, timeout=5000)
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0, timeout=5000)

    _fail_to_open(qtbot, services, broken_folder)

    assert services.tasks.running_count() == 0
