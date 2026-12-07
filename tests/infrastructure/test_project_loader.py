"""Tests for load_project: the read sequence Project.open runs on a task.
Exercised directly here, without a TaskRunner, since it is plain Qt-free
composition (see project_loader.py)."""

from pathlib import Path

import pytest

from pam_analyzer.domain import ProjectSettings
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
