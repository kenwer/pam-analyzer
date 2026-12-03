"""When AppState writes the open project's pending changes."""

from dataclasses import replace
from pathlib import Path

import pytest

from pam_analyzer.domain import Project
from pam_analyzer.ui.app_state import AppState
from tests.ui.conftest import FlakySave

pytestmark = pytest.mark.usefixtures("short_save_delays")


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project.create(tmp_path / "p")


@pytest.fixture
def state(project: Project, load_project) -> AppState:
    state = AppState()
    load_project(state, project.folder)
    return state


def test_closing_the_project_writes_its_pending_changes(state: AppState, project: Project) -> None:
    state.save_project_fields(min_conf=0.42)
    assert Project.load(project.folder).min_conf != 0.42
    state.close_project()
    assert Project.load(project.folder).min_conf == 0.42


def test_opening_another_project_writes_the_pending_changes_of_the_first(
    tmp_path: Path, state: AppState, project: Project, load_project
) -> None:
    state.save_project_fields(min_conf=0.42)
    other = Project.create(tmp_path / "other")
    other_toml = other.to_toml()
    load_project(state, other.folder)
    assert Project.load(project.folder).min_conf == 0.42
    assert Project.load(other.folder).to_toml() == other_toml


def test_a_project_setting_edit_is_broadcast_at_once_and_written_once_edits_pause(
    qtbot, state: AppState, project: Project
) -> None:
    assert state.project is not None
    with qtbot.waitSignal(state.projectChanged, timeout=0):
        state.update_project(replace(state.project, sdcard_name_pattern="^X-"))
    qtbot.waitUntil(lambda: Project.load(project.folder).sdcard_name_pattern == "^X-")


def test_a_failed_save_before_quitting_is_only_logged(
    state: AppState, flaky_save: FlakySave, caplog
) -> None:
    errors: list[str] = []
    state.errorOccurred.connect(errors.append)
    state.save_project_fields(min_conf=0.42)
    flaky_save.failures = 999
    state.flush_before_quitting()
    assert errors == []
    assert "locked by the sync client" in caplog.text


def test_a_change_undone_before_the_write_leaves_the_file_alone(
    state: AppState, project: Project, flaky_save: FlakySave
) -> None:
    state.save_project_fields(min_conf=0.9)
    state.save_project_fields(min_conf=project.min_conf)
    state.flush()
    assert flaky_save.attempts == 0
