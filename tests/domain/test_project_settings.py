import unicodedata
from pathlib import Path

from pam_analyzer.domain import MIN_CONF_FLOOR, DetectionsView, ProjectSettings


def test_renaming_a_campaign_updates_the_settings_that_name_it(tmp_path: Path) -> None:
    project = ProjectSettings(tmp_path, detections_view=DetectionsView(campaign="alpha"))
    assert project.follow_campaign("alpha", "gamma").detections_view.campaign == "gamma"
    assert project.follow_campaign("beta", "gamma") is project


def test_deleting_a_campaign_clears_the_settings_that_name_it(tmp_path: Path) -> None:
    project = ProjectSettings(tmp_path, detections_view=DetectionsView(campaign="alpha"))
    assert project.follow_campaign("alpha", None).detections_view.campaign is None


def test_a_campaign_saved_in_another_normal_form_follows_its_rename(tmp_path: Path) -> None:
    # Some network mounts hand back names in NFD, while the folder is named in NFC
    project = ProjectSettings(tmp_path, detections_view=DetectionsView(campaign=unicodedata.normalize("NFD", "Löffingen")))
    renamed = project.follow_campaign(unicodedata.normalize("NFC", "Löffingen"), "Lenzkirch")
    assert renamed.detections_view.campaign == "Lenzkirch"


def test_a_min_conf_below_the_floor_runs_at_the_floor(tmp_path: Path) -> None:
    # Only a hand-edited pam-analyzer.toml goes below the slider, and at 0 a run keeps every class
    assert ProjectSettings(tmp_path, min_conf=0.0).analysis_settings.min_conf == MIN_CONF_FLOOR
    assert ProjectSettings(tmp_path, min_conf=0.4).analysis_settings.min_conf == 0.4
