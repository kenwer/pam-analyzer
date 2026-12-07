import unicodedata
from pathlib import Path

from pam_analyzer.domain import ExamineView, ProjectSettings


def test_renaming_a_campaign_updates_the_settings_that_name_it(tmp_path: Path) -> None:
    project = ProjectSettings(tmp_path, examine_view=ExamineView(campaign="alpha"))
    assert project.follow_campaign("alpha", "gamma").examine_view.campaign == "gamma"
    assert project.follow_campaign("beta", "gamma") is project


def test_deleting_a_campaign_clears_the_settings_that_name_it(tmp_path: Path) -> None:
    project = ProjectSettings(tmp_path, examine_view=ExamineView(campaign="alpha"))
    assert project.follow_campaign("alpha", None).examine_view.campaign is None


def test_a_campaign_saved_in_another_normal_form_follows_its_rename(tmp_path: Path) -> None:
    # Some network mounts hand back names in NFD, while the folder is named in NFC
    project = ProjectSettings(tmp_path, examine_view=ExamineView(campaign=unicodedata.normalize("NFD", "Löffingen")))
    renamed = project.follow_campaign(unicodedata.normalize("NFC", "Löffingen"), "Lenzkirch")
    assert renamed.examine_view.campaign == "Lenzkirch"
