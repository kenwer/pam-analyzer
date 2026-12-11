"""Smoke tests for the Project settings panel, covering the analysis knobs
(min confidence, overlap, output languages) that moved here from the BirdNET
panel to become project-wide settings."""

from pathlib import Path

import pytest

from pam_analyzer.domain import DEFAULT_SPECIES_LANG, MIN_CONF_FLOOR, ProjectSettings
from pam_analyzer.session import Project
from pam_analyzer.ui.panels.project_panel import ProjectPanel

_LOCALES = ("de", "en_uk", "en_us", "fr")


@pytest.fixture
def state(services) -> Project:
    return services.project


@pytest.fixture
def loaded_project(tmp_path: Path) -> ProjectSettings:
    proj = ProjectSettings(folder=tmp_path / "proj")
    proj.save()
    return proj


def _panel(qtbot, state: Project) -> ProjectPanel:
    p = ProjectPanel(state, _LOCALES)
    qtbot.addWidget(p)
    return p


def test_settings_disabled_without_project(qtbot, state: Project):
    p = _panel(qtbot, state)
    assert not p.ui.min_conf_slider.isEnabled()
    assert not p.ui.overlap_slider.isEnabled()
    assert not p.ui.species_lang_combo.isEnabled()


def test_controls_reflect_loaded_project(qtbot, state: Project, tmp_path: Path, load_project):
    proj = ProjectSettings(folder=tmp_path / "p", min_conf=0.6, overlap=1.2)
    proj.save()
    p = _panel(qtbot, state)
    load_project(proj.folder)

    assert p.ui.min_conf_slider.value() == 60
    assert p.ui.overlap_slider.value() == 12
    assert p.ui.min_conf_value.text() == "0.60"


def test_slider_autosave_persists_to_project(
    qtbot, state: Project, loaded_project: ProjectSettings, load_project
):
    p = _panel(qtbot, state)
    load_project(loaded_project.folder)

    p.ui.min_conf_slider.setValue(60)
    assert state.settings is not None
    assert abs(state.settings.min_conf - 0.60) < 1e-9
    # Persisted to disk, not just held in memory.
    state.flush()
    assert abs(ProjectSettings.load(loaded_project.folder).min_conf - 0.60) < 1e-9


def test_main_combo_uses_model_locales(qtbot, state: Project, tmp_path: Path, load_project):
    """The combo offers the model locale list: no bare 'en', and a legacy
    stored 'en' displays as its canonical 'en_us'."""
    proj = ProjectSettings(folder=tmp_path / "p", preferred_species_lang="en")
    proj.save()
    p = _panel(qtbot, state)
    load_project(proj.folder)

    combo = p.ui.species_lang_combo
    items = [combo.itemText(i) for i in range(combo.count())]
    assert "en" not in items
    assert {"en_uk", "en_us"} <= set(items)
    assert combo.currentText() == "en_us"


def test_overlap_slider_capped_at_max(
    qtbot, state: Project, loaded_project: ProjectSettings, load_project
):
    """The conservative cross-model cap (2.9 s) bounds the slider."""
    p = _panel(qtbot, state)
    load_project(loaded_project.folder)

    p.ui.overlap_slider.setValue(999)  # clamps to the slider maximum
    assert state.settings is not None
    assert state.settings.overlap <= 2.9



def test_min_conf_slider_stops_at_the_floor(
    qtbot, state: Project, loaded_project: ProjectSettings, load_project
):
    p = _panel(qtbot, state)
    load_project(loaded_project.folder)

    p.ui.min_conf_slider.setValue(0)  # clamps to the slider minimum
    assert state.settings is not None
    assert abs(state.settings.min_conf - MIN_CONF_FLOOR) < 1e-9

def test_main_combo_is_closed(qtbot, state: Project):
    """Typing is off, so a language outside the offered list cannot come back
    in through the line edit after the panel filtered it out."""
    p = _panel(qtbot, state)
    assert not p.ui.species_lang_combo.isEditable()


def test_unsupported_main_language_is_corrected_on_disk_not_just_on_screen(
    qtbot, state: Project, tmp_path: Path, load_project
):
    """A project naming a language not every model ships falls back to en_us.

    Saved rather than only displayed: leaving the combo saying en_us while
    the next run wrote Italian names would make the panel lie about the CSV.
    """
    proj = ProjectSettings(folder=tmp_path / "p", preferred_species_lang="it")
    proj.save()
    p = _panel(qtbot, state)
    load_project(proj.folder)

    assert p.ui.species_lang_combo.currentText() == DEFAULT_SPECIES_LANG
    state.flush()
    assert ProjectSettings.load(proj.folder).preferred_species_lang == DEFAULT_SPECIES_LANG

