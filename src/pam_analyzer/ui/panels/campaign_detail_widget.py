"""Detail widget: view, create, edit, and delete a single campaign.

States cycle through a QStackedWidget:
    empty   -> nothing selected
    view    -> show selected campaign (compact summary + audio inventory)
    new     -> form for a fresh campaign
    edit    -> form for an existing campaign (entered via Edit on view)
    confirm -> delete confirmation

The widget emits intent signals (createRequested, updateRequested,
deleteRequested) and lets CampaignsPanel orchestrate service calls. Cancel
from edit/confirm returns to view; cancel from new emits 'cancelled' so the
panel can clear the list selection.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from PySide6.QtCore import QMimeData, QSignalBlocker, QTimer, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QFileDialog,
    QHeaderView,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...domain import AudioInventory, Campaign, FilterMode, LatLon
from ...domain.species_filter import species_list_lines
from ...orchestrators import AudioImportOrchestrator
from ...session import Project
from ...widgets import MapPickerWidget
from ..models.audio_inventory_tree_model import AudioInventoryTreeModel
from ..models.campaign_overview import CampaignOverviewEntry, render_overview
from ..text import format_location, format_size, plural
from .audio_import_controls import AudioImportControls
from .ui_campaign_detail_widget import Ui_CampaignDetailWidget

_Mode = Literal["empty", "view", "new", "edit", "confirm"]


class CampaignDetailWidget(QWidget):
    # name, mode, location|None, species_text, must_have_text
    createRequested = Signal(str, object, object, str, str)
    # existing campaign, new_name, mode, location|None, species_text, must_have_text
    updateRequested = Signal(object, str, object, object, str, str)
    # campaign to delete (after user confirmed on the confirm page)
    deleteRequested = Signal(object)
    # User clicked Delete on the view page. The panel fetches the filter texts
    # and calls show_delete_confirm to enter the confirm page.
    deleteConfirmRequested = Signal(object)
    # User backed out of new/confirm in a way that should drop the selection.
    cancelled = Signal()
    editingChanged = Signal(bool)

    def __init__(
        self,
        project: Project,
        audio_import: AudioImportOrchestrator,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_CampaignDetailWidget()
        self.ui.setupUi(self)

        self._campaigns = project.campaigns
        self._inventory = project.inventory
        self._campaign: Campaign | None = None
        self._species_text: str = ""
        self._must_have_text: str = ""
        self._mode: _Mode = "empty"
        self._location_set = False
        self._import_controls = AudioImportControls(self.ui, audio_import, self)

        self._map = MapPickerWidget()
        map_layout = QVBoxLayout(self.ui.map_container)
        map_layout.setContentsMargins(0, 0, 0, 0)
        map_layout.addWidget(self._map)

        # Folder import has no dedicated button; dropping folders anywhere on
        # this widget while viewing a campaign is the only entry point.
        self.setAcceptDrops(True)

        self._setup_spinboxes()
        self._configure_view_page()
        self._wire_signals()
        self.set_overview([])
        self.show_empty()

    def _setup_spinboxes(self) -> None:
        self.ui.lat_spin.setRange(-90.0, 90.0)
        self.ui.lat_spin.setDecimals(6)
        self.ui.lat_spin.setSingleStep(0.1)
        self.ui.lon_spin.setRange(-180.0, 180.0)
        self.ui.lon_spin.setDecimals(6)
        self.ui.lon_spin.setSingleStep(0.1)

    def _configure_view_page(self) -> None:
        """Hook up the runtime-only pieces of the view page (model, header,
        button clicks, initial stylesheet). The structure itself lives in
        campaign_detail_widget.ui.
        """
        self._inventory_model = AudioInventoryTreeModel(self)
        self.ui.inventory_tree.setModel(self._inventory_model)
        header = self.ui.inventory_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)

        self.ui.view_edit_button.clicked.connect(self._on_edit_clicked)
        self.ui.view_delete_button.clicked.connect(self._on_view_delete_clicked)

    def _wire_signals(self) -> None:
        self._map.locationPicked.connect(self._on_map_location_picked)
        self.ui.lat_spin.valueChanged.connect(self._on_spinbox_changed)
        self.ui.lon_spin.valueChanged.connect(self._on_spinbox_changed)

        self.ui.mode_location_radio.toggled.connect(self._on_mode_toggled)

        self.ui.species_import_button.clicked.connect(self._on_import_species)
        self.ui.species_text.textChanged.connect(self._validate)

        self.ui.must_have_group.toggled.connect(self._on_must_have_toggled)
        self.ui.must_have_import_button.clicked.connect(self._on_import_must_have)

        self.ui.name_edit.textChanged.connect(self._validate)

        self.ui.save_button.clicked.connect(self._on_save)
        self.ui.cancel_button.clicked.connect(self._on_form_cancel)

        self.ui.delete_button.clicked.connect(self._on_delete)
        self.ui.confirm_cancel_button.clicked.connect(self._on_confirm_cancel)

        self._inventory.audioChanged.connect(self._on_audio_inventory_changed)

        _attach_text_drop_handler(self.ui.species_text, self._on_text_dropped)
        _attach_text_drop_handler(self.ui.must_have_text, self._on_must_have_dropped)

    # state transitions

    def show_empty(self) -> None:
        self._mode = "empty"
        self._campaign = None
        self._import_controls.set_campaign(None)
        self.ui.stack.setCurrentWidget(self.ui.empty_page)
        self.editingChanged.emit(False)

    def is_showing_overview(self) -> bool:
        """True while the empty-state campaign overview is the active page."""
        return self._mode == "empty"

    def is_showing_view(self) -> bool:
        """True while a campaign's read-only details page is active (not editing)."""
        return self._mode == "view"

    def set_overview(self, entries: list[CampaignOverviewEntry]) -> None:
        """Render the empty-state overview text and toggle its empty fallback."""
        has_entries = bool(entries)
        self.ui.overview_title_label.setVisible(has_entries)
        self.ui.overview_summary_label.setVisible(has_entries)
        self.ui.overview_scroll.setVisible(has_entries)
        self.ui.no_campaigns_label.setVisible(not has_entries)
        summary_html, campaigns_html = render_overview(entries) if has_entries else ("", "")
        self.ui.overview_summary_label.setText(summary_html)
        self.ui.overview_label.setText(campaigns_html)

    def open_view(
        self,
        campaign: Campaign,
        species_text: str = "",
        must_have_text: str = "",
    ) -> None:
        self._mode = "view"
        self._campaign = campaign
        self._species_text = species_text
        self._must_have_text = must_have_text
        self._render_view()
        self.ui.stack.setCurrentWidget(self.ui.view_page)
        self._refresh_inventory()
        self._import_controls.set_campaign(campaign)
        self.editingChanged.emit(False)

    def open_new(self) -> None:
        self._mode = "new"
        self._campaign = None
        self._import_controls.set_campaign(None)
        self._species_text = ""
        self._must_have_text = ""
        self._location_set = False
        self._reset_form(None, "", "")
        self._on_mode_toggled()
        self.ui.stack.setCurrentWidget(self.ui.form_page)
        QTimer.singleShot(0, self._map, self._map.clear)
        self.ui.name_edit.setFocus()
        self.editingChanged.emit(True)

    def open_edit(
        self,
        campaign: Campaign,
        species_text: str = "",
        must_have_text: str = "",
    ) -> None:
        self._mode = "edit"
        self._campaign = campaign
        self._import_controls.set_campaign(None)
        self._species_text = species_text
        self._must_have_text = must_have_text
        self._location_set = campaign.location is not None
        self._reset_form(campaign, species_text, must_have_text)
        self._on_mode_toggled()
        self.ui.stack.setCurrentWidget(self.ui.form_page)
        self.editingChanged.emit(True)

        if campaign.species_filter_mode == FilterMode.LOCATION and campaign.location:
            loc = campaign.location
            QTimer.singleShot(0, self._map, lambda: self._map.set_location(loc.latitude, loc.longitude))
        else:
            QTimer.singleShot(0, self._map, self._map.clear)

    def show_delete_confirm(
        self,
        campaign: Campaign,
        species_text: str | None = None,
        must_have_text: str | None = None,
    ) -> None:
        self._mode = "confirm"
        self._campaign = campaign
        self._import_controls.set_campaign(None)
        if species_text is not None:
            self._species_text = species_text
        if must_have_text is not None:
            self._must_have_text = must_have_text
        msg = f'Move campaign "{campaign.name}" to the Trash?'
        inventory = self._inventory.audio.for_campaign(campaign.name)
        if inventory is not None and inventory.file_count:
            msg += (
                f"\nThe Trash keeps its {plural(inventory.file_count, 'audio file')} "
                f"({format_size(inventory.total_bytes)}) until you empty it."
            )
        self.ui.confirm_label.setText(msg)
        self.ui.stack.setCurrentWidget(self.ui.confirm_page)

    # view-mode handlers

    def _on_edit_clicked(self) -> None:
        if self._campaign is None:
            return
        self.open_edit(
            self._campaign, self._species_text, self._must_have_text
        )

    def _on_view_delete_clicked(self) -> None:
        if self._campaign is not None:
            self.deleteConfirmRequested.emit(self._campaign)

    def _on_form_cancel(self) -> None:
        if self._mode == "edit" and self._campaign is not None:
            self.open_view(
                self._campaign, self._species_text, self._must_have_text
            )
        else:
            # mode == "new": panel clears selection + shows empty.
            self.cancelled.emit()

    def _on_confirm_cancel(self) -> None:
        if self._campaign is not None:
            self.open_view(
                self._campaign, self._species_text, self._must_have_text
            )
        else:
            self.cancelled.emit()

    def _render_view(self) -> None:
        if self._campaign is None:
            return
        self.ui.view_name_label.setText(self._campaign.name)
        self.ui.view_filter_label.setText(self._filter_summary_text(self._campaign))

    def _filter_summary_text(self, campaign: Campaign) -> str:
        if campaign.species_filter_mode == FilterMode.LOCATION and campaign.location is not None:
            loc = campaign.location
            summary = f"● Location  {format_location(loc)}"
            must_have_count = len(species_list_lines(self._must_have_text))
            if must_have_count:
                summary += f"  ·  +{must_have_count} must-have species"
            return summary
        species_count = len(species_list_lines(self._species_text))
        if species_count:
            return f"● Species list  ·  {species_count} species"
        return "● Species list"

    # form helpers

    def _reset_form(
        self, campaign: Campaign | None, species_text: str, must_have_text: str
    ) -> None:
        """Populate every field. campaign=None gives the 'new' defaults."""
        mode = campaign.species_filter_mode if campaign else FilterMode.LOCATION
        location = campaign.location if campaign else None
        with (
            QSignalBlocker(self.ui.name_edit),
            QSignalBlocker(self.ui.lat_spin),
            QSignalBlocker(self.ui.lon_spin),
            QSignalBlocker(self.ui.species_text),
        ):
            self.ui.name_edit.setText(campaign.name if campaign else "")
            self.ui.lat_spin.setValue(location.latitude if location else 0.0)
            self.ui.lon_spin.setValue(location.longitude if location else 0.0)
            self.ui.species_text.setPlainText(species_text)
            self.ui.species_label.clear()
            if mode == FilterMode.LOCATION:
                self.ui.mode_location_radio.setChecked(True)
            else:
                self.ui.mode_list_radio.setChecked(True)
        self.ui.must_have_text.setPlainText(must_have_text)
        self.ui.must_have_label.clear()
        # Auto-expand the section when a saved must-have list exists; an
        # empty list stays collapsed (the default location-only behavior).
        self.ui.must_have_group.setChecked(bool(must_have_text.strip()))
        self._on_must_have_toggled()

    # event handlers

    def _on_map_location_picked(self, lat: float, lon: float) -> None:
        self._location_set = True
        with QSignalBlocker(self.ui.lat_spin), QSignalBlocker(self.ui.lon_spin):
            self.ui.lat_spin.setValue(lat)
            self.ui.lon_spin.setValue(lon)
        self._validate()

    def _on_spinbox_changed(self, _value: float) -> None:
        self._location_set = True
        self._map.set_location(self.ui.lat_spin.value(), self.ui.lon_spin.value())
        self._validate()

    def _on_mode_toggled(self) -> None:
        is_location = self.ui.mode_location_radio.isChecked()
        self.ui.location_group.setVisible(is_location)
        self.ui.species_group.setVisible(not is_location)
        self._validate()

    def _on_must_have_toggled(self) -> None:
        # The checkable QGroupBox only disables children when unchecked; we
        # also hide them so the section visibly collapses to its title.
        self.ui.must_have_content.setVisible(self.ui.must_have_group.isChecked())

    def _on_import_species(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import species list", "", "Text files (*.txt)")
        if path:
            self._load_species_file(Path(path))

    def _on_text_dropped(self, path: Path) -> None:
        self._load_species_file(path)

    def _load_species_file(self, path: Path) -> None:
        try:
            text = _read_species_file(path)
        except OSError:
            return
        self.ui.species_text.setPlainText(text)
        self.ui.species_label.setText(path.name)

    def _on_import_must_have(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Import must-have species", "", "Text files (*.txt)"
        )
        if path:
            self._load_must_have_file(Path(path))

    def _on_must_have_dropped(self, path: Path) -> None:
        self._load_must_have_file(path)

    def _load_must_have_file(self, path: Path) -> None:
        try:
            text = _read_species_file(path)
        except OSError:
            return
        self.ui.must_have_text.setPlainText(text)
        self.ui.must_have_label.setText(path.name)

    def _on_save(self) -> None:
        name = self.ui.name_edit.text().strip()
        is_loc = self.ui.mode_location_radio.isChecked()
        mode = FilterMode.LOCATION if is_loc else FilterMode.LIST
        location: LatLon | None = LatLon(self.ui.lat_spin.value(), self.ui.lon_spin.value()) if is_loc else None
        species_text = "" if is_loc else self.ui.species_text.toPlainText()
        must_have_text = (
            self.ui.must_have_text.toPlainText()
            if is_loc and self.ui.must_have_group.isChecked()
            else ""
        )

        if self._mode == "new":
            self.createRequested.emit(name, mode, location, species_text, must_have_text)
        elif self._mode == "edit" and self._campaign is not None:
            self.updateRequested.emit(
                self._campaign, name, mode, location, species_text, must_have_text
            )

    def _on_delete(self) -> None:
        if self._campaign is not None:
            self.deleteRequested.emit(self._campaign)

    # inventory display

    def _on_audio_inventory_changed(self, _inventory: AudioInventory) -> None:
        # Repaint whenever the global inventory changes (e.g. after an import
        # finishes). We always re-query rather than diff because the slice we
        # display is small and the cost is negligible.
        self._refresh_inventory()

    def _refresh_inventory(self) -> None:
        if self._mode != "view" or self._campaign is None:
            self._inventory_model.set_campaign(None)
            return
        campaign_inv = self._inventory.audio.for_campaign(self._campaign.name)
        if campaign_inv is None or campaign_inv.file_count == 0:
            self.ui.inventory_label.setText("Audio inventory:  (no files imported yet)")
            self._inventory_model.set_campaign(None)
            return
        n = campaign_inv.file_count
        size = format_size(campaign_inv.total_bytes)
        cards = len(campaign_inv.cards)
        self.ui.inventory_label.setText(
            f"Audio inventory:  {plural(cards, 'ARU')}  ·  {plural(n, 'file')}  ·  {size}"
        )
        self._inventory_model.set_campaign(campaign_inv)
        tree = self.ui.inventory_tree
        # Expand everything invisibly so resizeColumnToContents measures file
        # rows (depth 2), which are wider than card/week labels due to indentation.
        tree.setUpdatesEnabled(False)
        tree.expandAll()
        tree.resizeColumnToContents(0)
        tree.collapseAll()
        tree.expandToDepth(0)
        tree.setUpdatesEnabled(True)

    # folder drops

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._import_controls.accepts_folders() and _dropped_folder_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = _dropped_folder_paths(event.mimeData())
        if not self._import_controls.accepts_folders() or not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        self._import_controls.scan_folders(paths)

    # validation

    def _validate(self) -> None:
        self.ui.save_button.setEnabled(self._is_valid())

    def _is_valid(self) -> bool:
        name = self.ui.name_edit.text().strip()
        # In edit mode, the campaign's own name is allowed, in new mode it isn't
        renaming = self._campaign if self._mode == "edit" else None
        if self._campaigns.name_error(name, renaming=renaming) is not None:
            return False
        if self.ui.mode_location_radio.isChecked():
            return self._location_set
        return bool(species_list_lines(self.ui.species_text.toPlainText()))


def _dropped_folder_paths(mime_data: QMimeData) -> list[Path]:
    """Local directory paths among the dropped URLs; files and remote URLs are ignored."""
    if not mime_data.hasUrls():
        return []
    paths = (Path(url.toLocalFile()) for url in mime_data.urls() if url.isLocalFile())
    return [p for p in paths if p.is_dir()]


def _read_species_file(path: Path) -> str:
    """The text of a species list file, in UTF-8 or else the Windows ANSI code page.

    Lists saved by Windows Notepad or Excel in a German locale are often ANSI.
    Only the scientific names, which are ASCII, decide the filter, so a wrong
    guess can only garble a common name.
    """
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _attach_text_drop_handler(edit: QPlainTextEdit, on_drop) -> None:
    """Wire drag-and-drop of a single .txt file onto a QPlainTextEdit."""
    edit.setAcceptDrops(True)

    def drag_enter(event):
        urls = event.mimeData().urls() if event.mimeData().hasUrls() else []
        if len(urls) == 1 and urls[0].toLocalFile().endswith(".txt"):
            event.acceptProposedAction()
        else:
            event.ignore()

    def drop(event):
        urls = event.mimeData().urls()
        if not urls:
            return
        path = Path(urls[0].toLocalFile())
        on_drop(path)
        event.acceptProposedAction()

    edit.dragEnterEvent = drag_enter  # type: ignore[method-assign]
    edit.dropEvent = drop  # type: ignore[method-assign]
