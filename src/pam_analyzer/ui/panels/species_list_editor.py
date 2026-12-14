"""The species list of the campaign form: every model's species, checked when listed."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QShowEvent
from PySide6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QWidget

from ...domain import AnalysisRunner, LatLon
from ...domain.species_catalog import ListReading, SpeciesCatalog
from ...domain.species_filter import species_list_lines
from ...session import Project
from ...widgets.glyphs import COLLAPSE_ALL, EXPAND_ALL, GlyphButton
from ..dialogs.preselect_species_dialog import PreselectSpeciesDialog
from ..list_files import accept_list_file, read_list_file
from ..toasts import show_error_toast
from .ui_species_list_editor import Ui_SpeciesListEditor

FILE_FILTER = "Text files (*.txt);;All files (*)"
PRESELECT_TOOLTIP = "List the species expected at a location over the year, as a start to edit"
_TREE_BUTTON_SIZE = 24
# A style sheet, as macOS frames a tool button outside a toolbar even with autoRaise.
# Translucent gray, as palette(midlight) hides the glyph in macOS dark mode.
_TREE_BUTTON_STYLE = """
QToolButton { border: none; border-radius: 4px; background: transparent; }
QToolButton:hover, QToolButton:focus { background: rgba(128, 128, 128, 25%); }
QToolButton:pressed { background: rgba(128, 128, 128, 45%); }
"""


class SpeciesListEditor(QWidget):
    """Edits the text of a campaign's species list as a checkable tree of every model's species.

    text() is the text given until the tree writes the list, which it does
    when the user changes it or when the list names a species in an old
    spelling. The species load when the editor is shown. Until then, and when
    they cannot load, the text stays as given, so saving never loses a list.
    Common names come once their label files are on disk.
    """

    changed = Signal()

    def __init__(
        self,
        project: Project,
        analysis_runners: Mapping[str, AnalysisRunner],
        catalog: SpeciesCatalog,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_SpeciesListEditor()
        self.ui.setupUi(self)
        self._project = project
        self._runners = analysis_runners
        self._catalog = catalog
        self._text = ""
        # The tree wrote _text, so a reload for another language writes its comments again
        self._tree_written = False
        # The _source() the tree was filled for. None while it is empty.
        self._loaded_for: tuple[str, tuple[str, ...]] | None = None
        self._preselect_location: LatLon | None = None

        tree = self.ui.species_tree
        self._model = tree.species_model
        self._expand_all_button = GlyphButton(EXPAND_ALL, "Expand All")
        self._collapse_all_button = GlyphButton(COLLAPSE_ALL, "Collapse All")
        buttons = QHBoxLayout()
        buttons.setSpacing(0)
        for button in (self._expand_all_button, self._collapse_all_button):
            button.setFixedSize(_TREE_BUTTON_SIZE, _TREE_BUTTON_SIZE)
            button.setStyleSheet(_TREE_BUTTON_STYLE)
            buttons.addWidget(button)
        self.ui.filter_row.addLayout(buttons)
        self._expand_all_button.clicked.connect(tree.expandAll)
        self._collapse_all_button.clicked.connect(tree.collapseAll)

        self._model.listedChanged.connect(self._on_edited)
        self.ui.search_edit.textChanged.connect(self._apply_filter)
        self.ui.checked_only_check.toggled.connect(self._apply_filter)
        self.ui.status_label.linkActivated.connect(lambda _link: self.ui.checked_only_check.setChecked(False))
        self.ui.uncheck_all_button.clicked.connect(lambda: self._model.set_listed_names(frozenset()))
        self.ui.preselect_button.clicked.connect(self._on_preselect)
        self.ui.import_button.clicked.connect(self._on_import)
        self.ui.export_button.clicked.connect(self._on_export)
        project.settingsChanged.connect(self._on_settings_changed)
        self.setAcceptDrops(True)
        self._set_browsable(False)
        self._update_counts()

    def set_text(self, text: str) -> None:
        """Show the list text names, replacing the one shown, unchanged until the user edits it."""
        # A search left over from the last campaign could hide this one's whole list
        with QSignalBlocker(self.ui.search_edit):
            self.ui.search_edit.clear()
        self._show(text, tree_written=False)

    def text(self) -> str:
        return self._text

    def _show(self, text: str, *, tree_written: bool) -> None:
        self._text = text
        self._tree_written = tree_written
        self._loaded_for = None
        self._model.set_catalog([], ListReading(frozenset(), ()))
        self._set_status("")
        try:
            # Left to showEvent while hidden, so a campaign filtered by location never waits for the species
            if self.isVisible():
                self._load()
        except Exception as exc:  # birdnet reads the label files and has its own error types
            logging.error("could not load the species list editor\n%s", traceback.format_exc())
            self._set_status(f"Could not load the species: {str(exc).rstrip('.')}.")
        self._set_browsable(self._loaded_for is not None)
        self._update_counts()

    def _load(self) -> None:
        """Fill the tree. Not a task, as reading the species takes far less time than showing them."""
        if (source := self._source()) is None:
            return
        catalog = self._catalog.species(source[0])
        self._model.set_catalog(catalog, self._catalog.read_list_lines(species_list_lines(self._text)))
        self._loaded_for = source
        # Old spellings are written as BirdNET+ Taxonomy v0.6 names on the next save
        if self._tree_written or species_list_lines(self._model.text()) != species_list_lines(self._text):
            self._write_text()
        with QSignalBlocker(self.ui.checked_only_check):
            self.ui.checked_only_check.setChecked(self._model.listed_count() > 0)
        self._apply_filter()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._reload_if_stale()

    def _on_settings_changed(self, _settings: object) -> None:
        self._reload_if_stale()

    def _reload_if_stale(self) -> None:
        """Fill the tree the first time, after a failure, or for another language or newly installed names."""
        if self.isVisible() and self._loaded_for != self._source():
            self._show(self._text, tree_written=self._tree_written)
        self._update_preselect()

    def _source(self) -> tuple[str, tuple[str, ...]] | None:
        """The language and label sets the common names depend on."""
        settings = self._project.settings
        return (settings.preferred_species_lang, self._catalog.name_sources()) if settings else None

    def _runner(self) -> AnalysisRunner | None:
        settings = self._project.settings
        return self._runners.get(settings.analysis_model) if settings else None

    def _set_status(self, text: str) -> None:
        self.ui.status_label.setText(text)
        self.ui.status_label.setVisible(bool(text))

    def _set_browsable(self, browsable: bool) -> None:
        ui = self.ui
        for widget in (
            ui.species_tree,
            ui.search_edit,
            ui.checked_only_check,
            self._expand_all_button,
            self._collapse_all_button,
        ):
            widget.setEnabled(browsable)
        self._update_preselect()

    def _update_preselect(self) -> None:
        """Preselecting runs the project's model's location model, so it waits for the install."""
        runner = self._runner()
        installed = runner is not None and not runner.missing_download_bytes()
        button = self.ui.preselect_button
        button.setEnabled(self._loaded_for is not None and installed)
        if runner is not None and not installed:
            button.setToolTip(f"Install {runner.model_info.name} in the Models tab to preselect from a location")
        else:
            button.setToolTip(PRESELECT_TOOLTIP)

    def _apply_filter(self) -> None:
        """Show the rows the search field and Show checked only ask for."""
        self.ui.species_tree.set_filter(self.ui.search_edit.text(), self.ui.checked_only_check.isChecked())
        self._update_status()

    def _update_counts(self) -> None:
        if self._loaded_for is None:
            listed = len(species_list_lines(self._text))
            self.ui.count_label.setText(f"{listed:,} listed" if listed else "")
        else:
            listed = self._model.listed_count()
            unknown = self._model.unknown_count()
            text = f"{listed - unknown:,} of {self._model.catalog_count():,} species"
            if unknown:
                text += f", {unknown:,} not recognised"
            self.ui.count_label.setText(text)
        self.ui.export_button.setEnabled(listed > 0)
        self.ui.uncheck_all_button.setEnabled(self._model.listed_count() > 0)

    def _update_status(self) -> None:
        text = ""
        if self._model.listed_count() == 0:
            text = "No species listed yet. Check the species to list."
        elif self.ui.checked_only_check.isChecked() and not self.ui.species_tree.model().rowCount():
            text = 'No listed species match. <a href="show">Search all species</a>'
        self._set_status(text)

    def _write_text(self) -> None:
        self._text = self._model.text()
        self._tree_written = True

    def _on_edited(self) -> None:
        self._write_text()
        self._update_counts()
        self._update_status()
        self.changed.emit()

    def _on_preselect(self) -> None:
        if (runner := self._runner()) is None:
            return
        dialog = PreselectSpeciesDialog(
            runner,
            location=self._preselect_location,
            list_empty=self._model.listed_count() == 0,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._preselect_location = dialog.location()
            self.preselect(dialog.species(), replace=dialog.replaces())
        dialog.deleteLater()

    def preselect(self, names: frozenset[str], *, replace: bool) -> None:
        """List names, in place of the listed species when replace, and show only the listed ones."""
        self._model.set_listed_names(names if replace else self._model.listed_names() | names)
        # Cleared so the whole new list shows, not the part a search left over from before
        with QSignalBlocker(self.ui.search_edit), QSignalBlocker(self.ui.checked_only_check):
            self.ui.search_edit.clear()
            self.ui.checked_only_check.setChecked(True)
        self._apply_filter()

    def _on_import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Add Species from File", "", FILE_FILTER)
        if path:
            self.add_file(Path(path))

    def add_file(self, path: Path) -> None:
        """Add the species a list file names to the list."""
        if (imported := read_list_file(self, path)) is None:
            return
        # Added to, not replaced, so lists combine. Uncheck all first to replace.
        self._show(f"{self._text}\n{imported}", tree_written=True)
        self.changed.emit()

    def _on_export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save Species List", "species_list.txt", FILE_FILTER)
        if not path:
            return
        try:
            Path(path).write_text(self.text(), encoding="utf-8")
        except OSError as exc:
            show_error_toast(self, "Could not save species list", f"{Path(path).name}: {exc}")

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        accept_list_file(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if path := accept_list_file(event):
            self.add_file(path)
