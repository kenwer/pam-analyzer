"""Project's settings: edits, when they are written, and what may write them while a project is entered."""

from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import Campaign, FilterMode, LatLon, ProjectSettings
from pam_analyzer.session import Project
from tests.conftest import FlakySave

pytestmark = pytest.mark.usefixtures("short_save_delays")


@pytest.fixture
def first(tmp_path: Path) -> ProjectSettings:
    return ProjectSettings.create(tmp_path / "p")


@pytest.fixture
def project(services: Services, first: ProjectSettings, load_project) -> Project:
    load_project(first.folder)
    return services.project


@pytest.fixture
def errors(services: Services) -> list[str]:
    posted: list[str] = []

    def record(title: str, text: str) -> None:
        posted.append(f"{title}: {text}")

    services.notifier.error.connect(record)
    return posted


def test_closing_the_project_writes_its_pending_changes(project: Project, first: ProjectSettings) -> None:
    project.edit(min_conf=0.42)
    assert ProjectSettings.load(first.folder).min_conf != 0.42
    assert project.close()
    assert ProjectSettings.load(first.folder).min_conf == 0.42
    assert project.settings is None


def test_opening_another_project_writes_the_pending_changes_of_the_first(
    tmp_path: Path, project: Project, first: ProjectSettings, load_project
) -> None:
    project.edit(min_conf=0.42)
    other = ProjectSettings.create(tmp_path / "other")
    other_toml = other.to_toml()
    load_project(other.folder)
    assert ProjectSettings.load(first.folder).min_conf == 0.42
    assert ProjectSettings.load(other.folder).to_toml() == other_toml


def test_an_edit_is_announced_at_once_and_written_once_edits_pause(
    qtbot, project: Project, first: ProjectSettings
) -> None:
    with qtbot.waitSignal(project.settingsChanged, timeout=0) as blocker:
        project.edit(sdcard_name_pattern="^X-")
    assert blocker.args == [project.settings]
    assert project.settings is not None and project.settings.sdcard_name_pattern == "^X-"
    qtbot.waitUntil(lambda: ProjectSettings.load(first.folder).sdcard_name_pattern == "^X-")


def test_an_edit_that_changes_nothing_is_not_announced(project: Project) -> None:
    assert project.settings is not None
    announced: list[object] = []
    project.settingsChanged.connect(announced.append)
    project.edit(min_conf=project.settings.min_conf)
    assert announced == []


def test_an_edit_without_an_open_project_is_ignored(services: Services) -> None:
    services.project.edit(min_conf=0.42)
    assert services.project.settings is None


def test_a_failed_save_is_reported_once(qtbot, project: Project, flaky_save: FlakySave, errors: list[str]) -> None:
    flaky_save.failures = 999
    project.edit(min_conf=0.42)
    qtbot.waitUntil(lambda: errors != [])
    assert errors == ["Could not save project settings: locked by the sync client"]


def test_a_failed_save_before_quitting_is_only_logged(
    project: Project, flaky_save: FlakySave, errors: list[str], caplog
) -> None:
    project.edit(min_conf=0.42)
    flaky_save.failures = 999
    project.flush(quiet=True)
    assert errors == []
    assert "locked by the sync client" in caplog.text


def test_a_change_undone_before_the_write_leaves_the_file_alone(
    project: Project, first: ProjectSettings, flaky_save: FlakySave
) -> None:
    project.edit(min_conf=0.9)
    project.edit(min_conf=first.min_conf)
    project.flush()
    assert flaky_save.attempts == 0


def test_invariant_2_settings_are_in_place_before_the_parts(
    services: Services, project: Project, tmp_path: Path, load_project
) -> None:
    other = ProjectSettings.create(tmp_path / "other")
    Campaign("alpha", other.folder / "alpha", FilterMode.LOCATION, LatLon(48.0, 11.0)).create()
    seen: list[str] = []
    project.settingsChanged.connect(
        lambda settings: seen.append(f"settings {settings.folder.name} campaigns {len(project.campaigns.campaigns)}")
    )
    project.campaigns.modelReset.connect(
        lambda: seen.append(f"reset settings {project.folder.name if project.folder else None}")
    )
    project.opened.connect(lambda: seen.append("opened"))

    load_project(other.folder)

    assert seen == ["settings other campaigns 0", "reset settings other", "opened"]


def test_invariant_2_a_view_reacting_to_the_new_campaigns_cannot_write_the_old_settings(
    project: Project, first: ProjectSettings, tmp_path: Path, load_project
) -> None:
    other = ProjectSettings.create(tmp_path / "other")
    first_toml = ProjectSettings.load(first.folder).to_toml()
    # What a view saving its selection on a model change would do
    project.campaigns.modelReset.connect(lambda: project.edit(min_conf=0.11))

    load_project(other.folder)
    project.flush(quiet=True)

    assert ProjectSettings.load(first.folder).to_toml() == first_toml
    assert project.settings is not None and project.settings.folder == other.folder


def test_invariant_3_edits_are_refused_while_a_project_is_entered(
    project: Project, tmp_path: Path, load_project
) -> None:
    other = ProjectSettings.create(tmp_path / "other")
    other_toml = other.to_toml()
    attempts: list[None] = []

    def edit_while_entering(*_args: object) -> None:
        attempts.append(None)
        project.edit(min_conf=0.11)

    project.settingsChanged.connect(edit_while_entering)
    project.campaigns.modelReset.connect(edit_while_entering)
    load_project(other.folder)
    project.settingsChanged.disconnect(edit_while_entering)
    project.campaigns.modelReset.disconnect(edit_while_entering)
    project.flush(quiet=True)

    assert len(attempts) == 2
    assert project.settings is not None and project.settings.min_conf == other.min_conf
    assert ProjectSettings.load(other.folder).to_toml() == other_toml
    project.edit(min_conf=0.33)  # accepted once the project is open
    assert project.settings.min_conf == 0.33
