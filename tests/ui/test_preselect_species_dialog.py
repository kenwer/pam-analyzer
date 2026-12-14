"""The dialog that preselects a species list from a location, against FakeRunner's expected species."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QAbstractButton

from pam_analyzer.domain import LatLon
from pam_analyzer.ui.dialogs.preselect_species_dialog import PreselectSpeciesDialog
from tests.conftest import FakeRunner

TUEBINGEN = LatLon(48.52, 9.06)
EXPECTED = frozenset({"Parus major", "Turdus merula"})


class _NothingExpectedRunner(FakeRunner):
    def expected_species(self, location: LatLon) -> frozenset[str]:
        return frozenset()


class _FailingRunner(FakeRunner):
    def expected_species(self, location: LatLon) -> frozenset[str]:
        raise RuntimeError("no geo model")


@pytest.fixture
def make_dialog(qtbot):
    def make(
        *, location: LatLon | None = TUEBINGEN, list_empty: bool = False, runner: FakeRunner | None = None
    ) -> PreselectSpeciesDialog:
        dialog = PreselectSpeciesDialog(runner or FakeRunner(), location=location, list_empty=list_empty)
        qtbot.addWidget(dialog)
        return dialog

    return make


def _button(dialog: PreselectSpeciesDialog, text: str) -> QAbstractButton:
    return next(b for b in dialog.ui.button_box.buttons() if b.text() == text)


def test_the_species_expected_at_the_location_given_are_counted(make_dialog):
    dialog = make_dialog()

    assert _button(dialog, "Add to List").isEnabled()
    assert dialog.species() == EXPECTED
    assert dialog.ui.status_label.text().startswith("2 species expected here")


def test_add_and_replace_say_which_was_chosen(make_dialog):
    adding = make_dialog()
    replacing = make_dialog()

    _button(adding, "Add to List").click()
    _button(replacing, "Replace List").click()

    assert not adding.replaces()
    assert replacing.replaces()


def test_an_empty_list_offers_a_single_button(make_dialog):
    dialog = make_dialog(list_empty=True)

    texts = [b.text() for b in dialog.ui.button_box.buttons()]

    assert "List Species" in texts
    assert "Add to List" not in texts
    assert "Replace List" not in texts


def test_without_a_location_nothing_can_be_listed_until_one_is_entered(make_dialog):
    dialog = make_dialog(location=None, list_empty=True)
    button = _button(dialog, "List Species")
    assert not button.isEnabled()
    assert dialog.ui.status_label.text() == "No location picked yet."

    dialog.ui.location_picker.lat_spin.setValue(48.52)

    assert button.isEnabled()
    assert dialog.location() == LatLon(48.52, 0.0)
    assert dialog.species() == EXPECTED


def test_a_failed_count_says_why_and_lists_nothing(make_dialog):
    dialog = make_dialog()

    dialog._runner = _FailingRunner()
    dialog.ui.location_picker.lat_spin.setValue(10.0)

    assert dialog.ui.status_label.text() == "Could not count the species: no geo model"
    assert dialog.species() == frozenset()
    assert not _button(dialog, "Add to List").isEnabled()


def test_a_place_where_nothing_is_expected_cannot_be_listed(make_dialog):
    dialog = make_dialog(runner=_NothingExpectedRunner())

    assert dialog.ui.status_label.text() == "No species are expected here."
    assert not _button(dialog, "Add to List").isEnabled()
