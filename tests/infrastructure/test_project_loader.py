"""Tests for load_project: the read sequence Project.open runs on a task.
Exercised directly here, without a TaskRunner, since it is plain Qt-free
composition (see project_loader.py)."""

from pathlib import Path

import pytest

from pam_analyzer.domain import DetectionStore, ProjectSettings
from pam_analyzer.infrastructure import load_project


def test_bundles_project_campaigns_and_inventory(tmp_path: Path) -> None:
    ProjectSettings.create(tmp_path)
    campaign_dir = tmp_path / "alpha"
    campaign_dir.mkdir()
    (campaign_dir / "campaign.toml").write_text('species_filter_mode = "location"\n', encoding="utf-8")

    result = load_project(tmp_path)

    assert result.project.folder == tmp_path
    assert [c.name for c in result.campaigns] == ["alpha"]
    (inventory_campaign,) = result.audio_inventory.campaigns
    assert inventory_campaign.name == "alpha"
    assert inventory_campaign.file_count == 0  # no audio imported into 'alpha' yet
    assert result.analysis_inventory is None  # no analysis has been run yet


def test_missing_project_toml_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_project(tmp_path)


def test_an_unreadable_campaign_is_left_out_and_named(tmp_path: Path) -> None:
    ProjectSettings.create(tmp_path)
    # "beta" holds what a write cut off mid-file leaves behind
    for name, text in (("alpha", 'species_filter_mode = "location"\n'), ("beta", "latitude = 48.5\nlongitude = ")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "campaign.toml").write_text(text, encoding="utf-8")

    result = load_project(tmp_path)

    assert [c.name for c in result.campaigns] == ["alpha"]
    (error,) = result.unreadable_campaigns
    assert error.startswith("beta/campaign.toml: ")


def _campaign_with_rows(project: Path, name: str, rows: int) -> Path:
    folder = project / name
    folder.mkdir()
    (folder / "campaign.toml").write_text('species_filter_mode = "location"\n', encoding="utf-8")
    (folder / "detections-test.csv").write_text("Species\n" + "Robin\n" * rows, encoding="utf-8")
    return folder


def test_reads_every_campaign_for_the_detections_panel(tmp_path: Path) -> None:
    ProjectSettings.create(tmp_path)
    _campaign_with_rows(tmp_path, "alpha", 2)
    _campaign_with_rows(tmp_path, "beta", 3)

    result = load_project(tmp_path)

    assert result.store is not None
    assert result.store.row_count == 5
    assert result.store.source == tmp_path
    assert result.analysis_inventory is not None
    assert [e.detection_count for e in result.analysis_inventory.campaigns] == [2, 3]


def test_a_store_that_cannot_be_read_is_left_to_the_detections_panel(tmp_path: Path, monkeypatch) -> None:
    ProjectSettings.create(tmp_path)
    _campaign_with_rows(tmp_path, "alpha", 2)

    def fail(_folder: Path) -> DetectionStore:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(DetectionStore, "load_combined", fail)

    result = load_project(tmp_path)

    assert result.store is None
    assert result.analysis_inventory is not None  # counted the usual way


def test_reads_nothing_for_the_detections_panel_without_campaigns(tmp_path: Path) -> None:
    ProjectSettings.create(tmp_path)

    result = load_project(tmp_path)

    assert result.store is None
