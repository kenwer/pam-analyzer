"""Picks a location and counts the species a geo model expects there, to preselect them in a species list."""

from __future__ import annotations

import logging
import traceback

from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPushButton, QWidget

from ...domain import AnalysisRunner, LatLon
from .ui_preselect_species_dialog import Ui_PreselectSpeciesDialog


class PreselectSpeciesDialog(QDialog):
    """Shows how many species the project's model expects at a location, year-round.

    With an empty list the dialog offers one button that lists them, otherwise
    the user chooses between adding them to the list and replacing it.
    """

    def __init__(
        self,
        runner: AnalysisRunner,
        *,
        location: LatLon | None,
        list_empty: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_PreselectSpeciesDialog()
        self.ui.setupUi(self)
        self._runner = runner
        self._species: frozenset[str] = frozenset()
        self._replace = False

        box = self.ui.button_box
        self._replace_button: QPushButton | None = None
        if list_empty:
            self._add_button = box.addButton("List Species", QDialogButtonBox.ButtonRole.AcceptRole)
        else:
            # Destructive, as it drops the list, so each platform places it apart from Add
            self._replace_button = box.addButton("Replace List", QDialogButtonBox.ButtonRole.DestructiveRole)
            self._replace_button.clicked.connect(lambda: self._finish(replace=True))
            self._add_button = box.addButton("Add to List", QDialogButtonBox.ButtonRole.AcceptRole)
        self._add_button.clicked.connect(lambda: self._finish(replace=False))
        self._add_button.setDefault(True)

        self.ui.location_picker.locationChanged.connect(self._count)
        self.ui.location_picker.set_location(location)
        self._count()

    def location(self) -> LatLon | None:
        return self.ui.location_picker.location()

    def species(self) -> frozenset[str]:
        """The species expected at location(), empty without one or when they could not be read."""
        return self._species

    def replaces(self) -> bool:
        """True when the user chose to replace the list rather than add to it."""
        return self._replace

    def _count(self) -> None:
        """Not a task, as the geo model answers within tens of milliseconds even during an analysis."""
        if (location := self.location()) is None:
            self._set_species(frozenset(), "No location picked yet.")
            return
        try:
            names = self._runner.expected_species(location)
        except Exception as exc:  # birdnet and onnxruntime have their own error types
            logging.error("could not count the expected species\n%s", traceback.format_exc())
            self._set_species(frozenset(), f"Could not count the species: {exc}")
        else:
            status = f"{len(names):,} species expected here over the year." if names else "No species are expected here."
            self._set_species(names, status)

    def _set_species(self, names: frozenset[str], status: str) -> None:
        """Show status, and let the dialog be accepted only with species to list."""
        self._species = names
        self.ui.status_label.setText(status)
        self._add_button.setEnabled(bool(names))
        if self._replace_button is not None:
            self._replace_button.setEnabled(bool(names))

    def _finish(self, *, replace: bool) -> None:
        self._replace = replace
        self.accept()
