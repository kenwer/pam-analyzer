"""The species list editor of the campaign form, against FakeCatalog's three species."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QModelIndex, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu

from pam_analyzer.app.services import Services
from pam_analyzer.domain import ProjectSettings
from pam_analyzer.domain.species_catalog import CatalogSpecies, ListReading, Taxon
from pam_analyzer.domain.species_filter import species_list_lines
from pam_analyzer.ui.dialogs.preselect_species_dialog import PreselectSpeciesDialog
from pam_analyzer.ui.models.species_list_model import COMMON_COLUMN, MODELS_COLUMN, SCIENTIFIC_COLUMN, SpeciesListModel
from pam_analyzer.ui.panels.species_list_editor import SpeciesListEditor
from tests.conftest import ALT_MODEL_KEY, DEFAULT_MODEL_KEY, FakeCatalog, FakeRunner


class _NotInstalledRunner(FakeRunner):
    def missing_download_bytes(self) -> int:
        return 1


class _UnnamedCatalog(FakeCatalog):
    """Gives no common names until named is set, as before the label files are downloaded."""

    def __init__(self) -> None:
        self.named = False

    def name_sources(self) -> tuple[str, ...]:
        return super().name_sources() if self.named else ()

    def species(self, lang: str) -> list[CatalogSpecies]:
        catalog = super().species(lang)
        return catalog if self.named else [replace(species, common="") for species in catalog]


class _RecordingCatalog(FakeCatalog):
    def __init__(self) -> None:
        self.langs: list[str] = []

    def species(self, lang: str) -> list[CatalogSpecies]:
        self.langs.append(lang)
        return super().species(lang)


class _FailingCatalog(FakeCatalog):
    failing = True

    def species(self, lang: str) -> list[CatalogSpecies]:
        if self.failing:
            raise OSError("label file unreadable")
        return super().species(lang)


class _ManyFamiliesCatalog(FakeCatalog):
    """200 families of two species each, "Genus0 listed" and "Genus0 other" in the first."""

    def species(self, lang: str) -> list[CatalogSpecies]:
        return [
            CatalogSpecies(f"Genus{i} {epithet}", "", Taxon("Aves", f"Family{i}", f"Genus{i}"))
            for i in range(200)
            for epithet in ("listed", "other")
        ]

    def read_list_lines(self, lines: Iterable[str]) -> ListReading:
        return ListReading(frozenset(lines), ())


@pytest.fixture
def model_calls(monkeypatch) -> Counter[str]:
    """Counts the calls of the model's data() and parent(), for editors made after it.

    Each is Python called from Qt, so their number is what makes a large tree slow.
    """
    calls: Counter[str] = Counter()

    def count(name: str) -> None:
        method = getattr(SpeciesListModel, name)

        def counted(self, *args):
            calls[name] += 1
            return method(self, *args)

        monkeypatch.setattr(SpeciesListModel, name, counted)

    count("data")
    count("parent")
    return calls


@pytest.fixture
def make_editor(qtbot, services: Services, tmp_path: Path, load_project):
    folder = tmp_path / "proj"
    folder.mkdir()
    ProjectSettings(folder=folder).save()
    load_project(folder)

    def make(catalog: FakeCatalog | None = None, runner: FakeRunner | None = None) -> SpeciesListEditor:
        runners = {DEFAULT_MODEL_KEY: runner or FakeRunner(), ALT_MODEL_KEY: FakeRunner()}
        editor = SpeciesListEditor(services.project, runners, catalog or FakeCatalog())
        qtbot.addWidget(editor)
        return editor

    return make


@pytest.fixture
def editor(make_editor) -> SpeciesListEditor:
    return make_editor()


def _open(qtbot, editor: SpeciesListEditor, text: str) -> None:
    editor.set_text(text)
    editor.show()
    assert editor.ui.species_tree.isEnabled()


def _rows(editor: SpeciesListEditor) -> list[tuple[int, QModelIndex]]:
    """Every row the tree holds, expanded or not, depth-first with its depth."""
    model = editor.ui.species_tree.model()
    rows: list[tuple[int, QModelIndex]] = []

    def walk(parent: QModelIndex, depth: int) -> None:
        for row in range(model.rowCount(parent)):
            index = model.index(row, SCIENTIFIC_COLUMN, parent)
            rows.append((depth, index))
            walk(index, depth + 1)

    walk(QModelIndex(), 0)
    return rows


def _shown(editor: SpeciesListEditor) -> list[str]:
    """The common names of the species the filter shows, in tree order."""
    model = editor.ui.species_tree.model()
    return [index.siblingAtColumn(COMMON_COLUMN).data() for _depth, index in _rows(editor) if not model.hasChildren(index)]


def _row(editor: SpeciesListEditor, text: str) -> QModelIndex:
    """The first column of the row showing text in its first column or as its common name."""
    return next(i for _depth, i in _rows(editor) if text in (i.data(), i.siblingAtColumn(COMMON_COLUMN).data()))


def _check(editor: SpeciesListEditor, text: str, checked: bool) -> None:
    state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
    editor.ui.species_tree.model().setData(_row(editor, text), state, Qt.ItemDataRole.CheckStateRole)


def test_an_unchanged_list_saves_as_given(qtbot, editor: SpeciesListEditor):
    """Opening a campaign to rename it must not rewrite its list."""
    text = "# my birds\nParus major  # tit\n"

    _open(qtbot, editor, text)

    assert editor.text() == text


def test_only_listed_species_show_until_unlisted_ones_are_asked_for(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major_Great Tit\n")
    assert editor.ui.checked_only_check.isChecked()
    assert _shown(editor) == ["Great Tit"]

    editor.ui.checked_only_check.setChecked(False)

    assert _shown(editor) == ["Common Toad", "Great Tit", "Eurasian Blackbird"]


def test_an_empty_list_starts_with_every_species_shown(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "")

    assert not editor.ui.checked_only_check.isChecked()
    assert len(_shown(editor)) == 3


def test_species_sit_under_their_group_family_and_genus_with_counts(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\n")
    editor.ui.checked_only_check.setChecked(False)

    assert [(depth, index.data()) for depth, index in _rows(editor)] == [
        (0, "Amphibians (0/1)"),
        (1, "Bufonidae (0/1)"),
        (2, "Bufo (0/1)"),
        (3, "Bufo bufo"),
        (0, "Birds (1/2)"),
        (1, "Paridae (1/1)"),
        (2, "Parus (1/1)"),
        (3, "Parus major"),
        (1, "Turdidae (0/1)"),
        (2, "Turdus (0/1)"),
        (3, "Turdus merula"),
    ]
    assert _row(editor, "Birds (1/2)").data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.PartiallyChecked


def test_a_species_names_the_models_that_emit_it(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Bufo bufo\n")

    assert _row(editor, "Common Toad").siblingAtColumn(MODELS_COLUMN).data() == "BirdNET v3.0, Perch 2.0"


def test_checking_a_group_lists_every_species_below_it(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\n")
    editor.ui.checked_only_check.setChecked(False)

    with qtbot.waitSignal(editor.changed):
        _check(editor, "Birds (1/2)", True)

    assert species_list_lines(editor.text()) == {"Parus major", "Turdus merula"}
    assert _row(editor, "Birds (2/2)").data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked


def test_a_search_matches_a_family(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "")

    editor.ui.search_edit.setText("turdidae")

    assert _shown(editor) == ["Eurasian Blackbird"]
    assert editor.ui.species_tree.isExpanded(_row(editor, "Turdus (0/1)"))


def test_another_campaigns_list_shows_without_the_last_search(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\n")
    editor.ui.search_edit.setText("tit")

    editor.set_text("Bufo bufo\n")

    assert _shown(editor) == ["Common Toad"]
    assert editor.ui.search_edit.text() == ""


def test_show_checked_only_leaves_a_wholly_listed_genus_closed(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\nTurdus merula\n")
    tree = editor.ui.species_tree

    assert tree.isExpanded(_row(editor, "Paridae (1/1)"))
    assert not tree.isExpanded(_row(editor, "Parus (1/1)"))


def test_opening_many_branches_does_not_measure_the_columns_for_each(qtbot, model_calls: Counter[str], make_editor):
    editor = make_editor(_ManyFamiliesCatalog())

    _open(qtbot, editor, "\n".join(f"Genus{i} listed" for i in range(200)))

    assert editor.ui.species_tree.isExpanded(_row(editor, "Genus199 (1/2)"))
    assert model_calls["data"] < 100_000


def test_narrowing_a_broad_search_does_not_track_its_open_branches(qtbot, model_calls: Counter[str], make_editor):
    editor = make_editor(_ManyFamiliesCatalog())
    _open(qtbot, editor, "")
    editor.ui.search_edit.setText("genus")
    model_calls.clear()

    editor.ui.search_edit.setText("genus1")

    assert model_calls["parent"] < 1_000


def test_listing_many_species_at_once_filters_the_tree_once(qtbot, model_calls: Counter[str], make_editor):
    """Qt filters the whole tree again for each dataChanged, which froze the window on a large preselection."""
    editor = make_editor(_ManyFamiliesCatalog())
    _open(qtbot, editor, "")
    model_calls.clear()

    _check(editor, "Birds (0/400)", True)

    assert editor.ui.count_label.text() == "400 of 400 species"
    assert model_calls["data"] < 10_000


def test_unchecking_a_group_keeps_its_rows_until_the_filter_changes(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\nTurdus merula\n")
    editor.ui.species_tree.expandAll()

    _check(editor, "Birds (2/2)", False)

    assert _shown(editor) == ["Great Tit", "Eurasian Blackbird"]
    assert _row(editor, "Great Tit").data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Unchecked


def test_checking_a_species_writes_the_list(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\n")
    editor.ui.checked_only_check.setChecked(False)

    with qtbot.waitSignal(editor.changed):
        _check(editor, "Common Toad", True)

    assert editor.text() == "Bufo bufo  # Common Toad\nParus major  # Great Tit\n"


def test_a_list_in_an_old_spelling_is_saved_in_the_current_names(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major_Kohlmeise\n")

    assert editor.text() == "Parus major  # Great Tit\n"


def test_a_list_in_the_current_names_is_saved_as_written(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major  # my own note\n")

    assert editor.text() == "Parus major  # my own note\n"


def test_an_unknown_line_is_flagged_and_kept(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Turdus merla_Blackbird\nParus major\n")
    assert editor.ui.count_label.text() == "1 of 3 species, 1 not recognised"

    _check(editor, "Great Tit", False)

    assert editor.text() == "Turdus merla_Blackbird\n"


def test_an_unchecked_row_stays_put_until_the_filter_changes(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\nBufo bufo\n")

    _check(editor, "Great Tit", False)
    assert _shown(editor) == ["Common Toad", "Great Tit"]

    editor.ui.search_edit.setText("o")
    assert _shown(editor) == ["Common Toad"]


def test_space_toggles_and_delete_removes_the_selected_rows(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\n")
    editor.ui.checked_only_check.setChecked(False)
    tree = editor.ui.species_tree
    tree.selectAll()

    qtbot.keyClick(tree, Qt.Key.Key_Space)
    assert editor.ui.count_label.text() == "3 of 3 species"

    qtbot.keyClick(tree, Qt.Key.Key_Backspace)
    assert editor.ui.count_label.text() == "0 of 3 species"


def _menu_action(editor: SpeciesListEditor, index: QModelIndex, text: str) -> QAction:
    """The entry of the menu a right click on index opens."""
    return next(action for action in editor.ui.species_tree._build_menu(index).actions() if action.text() == text)


def test_the_buttons_open_and_close_the_whole_tree(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "")
    tree = editor.ui.species_tree
    branches = [index for _depth, index in _rows(editor) if tree.model().hasChildren(index)]

    editor._expand_all_button.click()
    assert all(tree.isExpanded(index) for index in branches)

    editor._collapse_all_button.click()
    assert not any(tree.isExpanded(index) for index in branches)


def test_the_menu_opens_and_closes_one_branch(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "")
    tree = editor.ui.species_tree
    tree.collapseAll()
    birds = _row(editor, "Birds (0/2)")

    _menu_action(editor, birds, "Expand Branch").trigger()
    assert tree.isExpanded(_row(editor, "Turdus (0/1)"))
    assert not tree.isExpanded(_row(editor, "Amphibians (0/1)"))

    _menu_action(editor, birds, "Collapse Branch").trigger()
    assert not tree.isExpanded(birds)


def test_a_right_click_copies_the_species_name_as_a_birdnet_label(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "")
    tree = editor.ui.species_tree
    tree.expandAll()
    tree.setCurrentIndex(_row(editor, "Great Tit"))
    seen: list[str] = []

    def copy_and_close() -> None:
        popup = QApplication.activePopupWidget()
        assert isinstance(popup, QMenu)
        seen.extend(action.text() for action in popup.actions() if not action.isSeparator())
        popup.actions()[0].trigger()
        popup.close()

    QTimer.singleShot(0, copy_and_close)
    tree.customContextMenuRequested.emit(tree.visualRect(_row(editor, "Great Tit")).center())

    assert seen == ["Copy Species Name", "Expand All", "Collapse All"]
    assert QApplication.clipboard().text() == "Parus major_Great Tit"


def test_several_selected_species_are_copied_one_per_line(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Not a bird\n")
    editor.ui.checked_only_check.setChecked(False)
    editor.ui.species_tree.expandAll()
    editor.ui.species_tree.selectAll()

    _menu_action(editor, QModelIndex(), "Copy 4 Species Names").trigger()

    assert QApplication.clipboard().text().splitlines() == [
        "Bufo bufo_Common Toad",
        "Not a bird",
        "Parus major_Great Tit",
        "Turdus merula_Eurasian Blackbird",
    ]


def test_uncheck_all_empties_the_list_including_unrecognised_lines(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Turdus merla_Blackbird\nParus major\n")
    assert editor.ui.uncheck_all_button.isEnabled()

    with qtbot.waitSignal(editor.changed):
        editor.ui.uncheck_all_button.click()

    assert editor.text() == ""
    assert editor.ui.count_label.text() == "0 of 3 species"
    assert not editor.ui.uncheck_all_button.isEnabled()


def test_a_search_matching_only_unlisted_species_offers_them(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Parus major\n")

    editor.ui.search_edit.setText("toad")
    assert _shown(editor) == []
    assert "Search all species" in editor.ui.status_label.text()

    editor.ui.status_label.linkActivated.emit("show")
    assert _shown(editor) == ["Common Toad"]


def test_a_file_adds_to_the_list(qtbot, editor: SpeciesListEditor, tmp_path: Path):
    _open(qtbot, editor, "Parus major\n")
    path = tmp_path / "more.txt"
    path.write_text("Bufo bufo\n", encoding="utf-8")

    with qtbot.waitSignal(editor.changed):
        editor.add_file(path)

    assert editor.text() == "Bufo bufo  # Common Toad\nParus major  # Great Tit\n"


def test_without_the_model_installed_the_list_is_edited_but_not_preselected(qtbot, make_editor):
    editor = make_editor(runner=_NotInstalledRunner())
    _open(qtbot, editor, "Parus major\n")

    editor.ui.checked_only_check.setChecked(False)
    _check(editor, "Common Toad", True)
    assert editor.text() == "Bufo bufo  # Common Toad\nParus major  # Great Tit\n"
    assert not editor.ui.preselect_button.isEnabled()
    assert "Install" in editor.ui.preselect_button.toolTip()


def test_common_names_come_once_their_labels_arrive(qtbot, make_editor):
    catalog = _UnnamedCatalog()
    editor = make_editor(catalog)
    _open(qtbot, editor, "Parus major\nBufo bufo\n")
    assert _shown(editor) == ["", ""]

    editor.hide()
    catalog.named = True
    editor.show()

    assert _shown(editor) == ["Common Toad", "Great Tit"]


def test_a_new_species_language_reloads_the_names_and_keeps_the_edits(qtbot, make_editor, services: Services):
    catalog = _RecordingCatalog()
    editor = make_editor(catalog)
    _open(qtbot, editor, "Parus major\n")
    editor.ui.checked_only_check.setChecked(False)
    _check(editor, "Common Toad", True)

    services.project.edit(preferred_species_lang="de")

    assert catalog.langs[-1] == "de"
    assert species_list_lines(editor.text()) == {"Bufo bufo", "Parus major"}


def test_a_failed_load_keeps_the_list_and_is_tried_again_when_shown_next(make_editor, tmp_path: Path):
    more = tmp_path / "more.txt"
    more.write_text("Bufo bufo\n", encoding="utf-8")
    catalog = _FailingCatalog()
    editor = make_editor(catalog)
    editor.set_text("Parus major\n")
    editor.show()
    editor.add_file(more)
    assert "Could not load the species: label file unreadable." in editor.ui.status_label.text()
    assert species_list_lines(editor.text()) == {"Parus major", "Bufo bufo"}

    editor.hide()
    catalog.failing = False
    editor.show()

    assert _shown(editor) == ["Common Toad", "Great Tit"]


def test_a_hidden_editor_reads_no_species(make_editor):
    """A campaign filtered by location opens the same form, and must not wait for a list it does not show."""
    catalog = _RecordingCatalog()
    editor = make_editor(catalog)

    editor.set_text("Parus major\n")

    assert catalog.langs == []
    assert editor.text() == "Parus major\n"


def test_a_hidden_editor_reads_a_new_language_only_once_shown(qtbot, make_editor, services: Services):
    catalog = _RecordingCatalog()
    editor = make_editor(catalog)
    _open(qtbot, editor, "Parus major\n")
    editor.hide()

    services.project.edit(preferred_species_lang="de")
    assert catalog.langs == ["en_us"]
    editor.show()

    assert catalog.langs == ["en_us", "de"]


def test_another_model_keeps_the_tree_and_its_edits(qtbot, make_editor, services: Services):
    """The catalog names every model's species the same way, so only preselecting depends on the model."""
    catalog = _RecordingCatalog()
    editor = make_editor(catalog)
    _open(qtbot, editor, "Parus major\n")
    editor.ui.checked_only_check.setChecked(False)
    _check(editor, "Common Toad", True)

    services.project.edit(analysis_model=ALT_MODEL_KEY)

    assert catalog.langs == ["en_us"]
    assert species_list_lines(editor.text()) == {"Bufo bufo", "Parus major"}


def test_without_a_runner_for_the_projects_model_the_list_is_edited_but_not_preselected(
    qtbot, make_editor, services: Services
):
    """A project saved by a newer version may name a model this one does not ship."""
    editor = make_editor()
    services.project.edit(analysis_model="BirdNET-99")

    _open(qtbot, editor, "Parus major\n")

    assert editor.text() == "Parus major\n"
    assert not editor.ui.preselect_button.isEnabled()


def test_a_preselection_adds_to_the_list_and_shows_only_the_listed(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Bufo bufo\n")
    editor.ui.checked_only_check.setChecked(False)
    editor.ui.search_edit.setText("toad")

    editor.preselect(frozenset({"Parus major", "Turdus merula"}), replace=False)

    assert _shown(editor) == ["Common Toad", "Great Tit", "Eurasian Blackbird"]
    assert editor.ui.checked_only_check.isChecked()
    assert editor.ui.search_edit.text() == ""
    assert species_list_lines(editor.text()) == {
        "Bufo bufo",
        "Parus major",
        "Turdus merula",
    }


def test_a_preselection_can_replace_the_list(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "Bufo bufo\nNot a bird\n")

    editor.preselect(frozenset({"Parus major"}), replace=True)

    assert _shown(editor) == ["Great Tit"]
    assert editor.text() == "Parus major  # Great Tit\n"


def test_the_preselect_button_lists_the_species_expected_at_the_picked_location(qtbot, editor: SpeciesListEditor):
    _open(qtbot, editor, "")

    def pick_and_accept() -> None:
        dialog = QApplication.activeModalWidget()
        if not isinstance(dialog, PreselectSpeciesDialog):
            QTimer.singleShot(10, pick_and_accept)
            return
        dialog.ui.location_picker.lat_spin.setValue(48.5)
        next(b for b in dialog.ui.button_box.buttons() if b.text() == "List Species").click()

    QTimer.singleShot(0, pick_and_accept)
    editor.ui.preselect_button.click()

    assert species_list_lines(editor.text()) == {"Parus major", "Turdus merula"}
