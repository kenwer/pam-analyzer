"""Campaigns panel: master/detail list for creating and editing campaigns."""

import logging

from PySide6.QtCore import QModelIndex, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QActionGroup,
    QDesktopServices,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QInputDialog,
    QMenu,
    QMessageBox,
    QWidget,
)

from ...domain import Campaign, FilterMode, LatLon
from ...orchestrators import AudioImportOrchestrator, ImportState
from ...session import CampaignPartlyCreated, CampaignPartlyUpdated, Project, TrashUnavailable
from ..models.campaign_overview import CampaignOverviewEntry
from ..models.campaign_sort_proxy import SORT_ORDER_LABELS, CampaignSortOrder, CampaignSortProxy
from ..settings import AppSettings
from .campaign_detail_widget import CampaignDetailWidget
from .ui_campaigns_panel import Ui_CampaignsPanel

_log = logging.getLogger(__name__)


class CampaignsPanel(QWidget):
    def __init__(
        self,
        project: Project,
        audio_import: AudioImportOrchestrator,
        settings: AppSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_CampaignsPanel()
        self.ui.setupUi(self)
        self.ui.splitter.setSizes([220, 780])
        for button in (self.ui.overview_button, self.ui.new_button):
            button.setFont(QApplication.font())  # Give the QToolButtons the regular UI font

        # The panel only reads a campaign's files (species lists, audio
        # counts). Every mutation goes through the model, which re-reads the
        # campaign folders afterwards.
        self._project = project
        self._campaigns = campaigns = project.campaigns
        self._inventory = project.inventory
        self._audio_import = audio_import
        self._settings = settings
        try:
            sort_order = CampaignSortOrder(settings.campaign_sort_order)
        except ValueError:
            sort_order = CampaignSortOrder.NAME_ASC
        self._model = CampaignSortProxy(campaigns, sort_order, self)
        # Set true while we revert a selection programmatically so the
        # selectionChanged handler ignores the synthetic event.
        self._reverting_selection = False
        # Set true while the edit or new form is open; disables the list and
        # new button so the user cannot switch campaigns mid-edit.
        self._list_locked = False
        # Guards a pending debounced overview refresh; see _refresh_overview_if_visible.
        self._overview_refresh_pending = False

        self._detail = CampaignDetailWidget(
            project,
            audio_import,
            self.ui.detail_container,
        )
        self.ui.detail_layout.addWidget(self._detail)

        # campaign_list is a DeselectableListView (promoted in the .ui): clicking
        # empty space clears the selection, which returns to the overview via
        # _on_selection_changed.
        self.ui.campaign_list.setModel(self._model)
        self.ui.campaign_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

        self._wire_signals()
        self._setup_shortcuts()

    def _wire_signals(self) -> None:
        # A reset model drops the selection silently, so land on the overview
        self._project.opened.connect(self._return_to_overview)
        self._project.closed.connect(self._return_to_overview)
        # Keep the empty-state overview fresh while it is the visible page
        # (e.g. after an import finishes or a campaign is added elsewhere).
        for signal in (
            self._campaigns.modelReset,
            self._campaigns.rowsInserted,
            self._campaigns.rowsRemoved,
            self._campaigns.dataChanged,
            self._inventory.audioChanged,
            self._project.opened,
            self._project.closed,
        ):
            signal.connect(self._refresh_overview_if_visible)

        self.ui.new_button.clicked.connect(self._on_new)
        self.ui.overview_button.clicked.connect(self._on_overview_clicked)
        selection = self.ui.campaign_list.selectionModel()
        selection.selectionChanged.connect(self._on_selection_changed)
        self.ui.campaign_list.customContextMenuRequested.connect(self._on_context_menu)
        self.ui.campaign_list.clicked.connect(self._on_list_clicked)

        self._detail.editingChanged.connect(self._set_list_locked)
        self._detail.createRequested.connect(self._on_create_requested)
        self._detail.updateRequested.connect(self._on_update_requested)
        self._detail.deleteRequested.connect(self._on_delete_requested)
        self._detail.deleteConfirmRequested.connect(self._show_delete_confirm)
        self._detail.cancelled.connect(self._on_detail_cancelled)

    def _setup_shortcuts(self) -> None:
        # Delete is the convention on Windows and Linux, Backspace on macOS, whose keyboards lack a Delete key
        for key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            QShortcut(QKeySequence(key), self).activated.connect(self._on_delete_shortcut)
        QShortcut(QKeySequence(Qt.Key.Key_F2), self).activated.connect(self._on_rename_shortcut)
        QShortcut(QKeySequence("Shift+Ctrl+N"), self).activated.connect(self._on_new)
        # Esc leaves a campaign's details and returns to the overview. Scoped to this panel so it doesn't shadow Esc elsewhere in the window
        esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        esc.activated.connect(self._on_escape)

    # empty-state overview

    def _show_overview(self) -> None:
        """Enter the empty page, first refreshing its all-campaigns overview."""
        self._detail.set_overview(self._overview_entries())
        self._detail.show_empty()

    def _return_to_overview(self) -> None:
        """Deselect the list and show the overview, building it only once."""
        if self.ui.campaign_list.selectionModel().hasSelection():
            self.ui.campaign_list.clearSelection()  # routes through _on_selection_changed
        else:
            self._show_overview()

    def _refresh_overview_if_visible(self, *_args) -> None:
        # A project load resets the model and announces the inventory in the
        # same tick, and each rebuild does a filesystem check per campaign, so
        # debounce to one rebuild per tick.
        if not self._detail.is_showing_overview():
            return
        if self._overview_refresh_pending:
            return
        self._overview_refresh_pending = True
        QTimer.singleShot(0, self, self._do_refresh_overview)

    def _do_refresh_overview(self) -> None:
        self._overview_refresh_pending = False
        entries = self._overview_entries()
        _log.debug(
            "_do_refresh_overview: entries=%s",
            [(e.name, e.inventory.file_count if e.inventory else None) for e in entries],
        )
        self._detail.set_overview(entries)

    def _overview_entries(self) -> list[CampaignOverviewEntry]:
        inventory = self._inventory.audio
        return [
            CampaignOverviewEntry(
                name=c.name,
                filter_text=self._overview_filter_text(c),
                inventory=inventory.for_campaign(c.name),
            )
            for c in self._sorted_campaigns()
        ]

    def _sorted_campaigns(self) -> list[Campaign]:
        campaigns = (self._model.campaign(self._model.index(row, 0)) for row in range(self._model.rowCount()))
        return [c for c in campaigns if c is not None]

    def _overview_filter_text(self, campaign: Campaign) -> str:
        if campaign.species_filter_mode != FilterMode.LOCATION:
            return "Species list"
        loc = campaign.location
        if loc is None:
            return "Location"
        ns = "N" if loc.latitude >= 0 else "S"
        ew = "E" if loc.longitude >= 0 else "W"
        text = f"{abs(loc.latitude):.4f}°{ns}, {abs(loc.longitude):.4f}°{ew}"
        if campaign.has_must_have_species():
            text += " · +must-have"
        return text

    # new / selection

    def _on_new(self) -> None:
        if self._list_locked:
            return
        if self._audio_import.state is not ImportState.IDLE:
            if not self._confirm_stop_import():
                return
            self._audio_import.stop()
        self.ui.campaign_list.clearSelection()
        self._detail.open_new()

    def _on_selection_changed(self, _selected, deselected) -> None:
        # Driven by the selection, not currentChanged: when the list gains focus
        # Qt makes the first row current without selecting it, and that must not
        # open the campaign over the overview.
        if self._reverting_selection:
            return
        campaign = self._selected_campaign()
        if campaign is None:
            self._show_overview()
            return
        importing = self._audio_import.state is not ImportState.IDLE
        if importing and campaign.name != self._audio_import.campaign_name:
            if not self._confirm_stop_import():
                self._revert_selection(deselected)
                return
            self._audio_import.stop()
        self._open_view(campaign)

    def _revert_selection(self, deselected) -> None:
        previous = deselected.indexes()
        self._reverting_selection = True
        try:
            if previous:
                self.ui.campaign_list.setCurrentIndex(previous[0])
            else:
                self.ui.campaign_list.clearSelection()
        finally:
            self._reverting_selection = False

    def _open_view(self, campaign: Campaign) -> None:
        self._detail.open_view(
            campaign,
            self._species_text_for(campaign),
            self._must_have_text_for(campaign),
        )

    def _open_edit(self, campaign: Campaign) -> None:
        self._detail.open_edit(
            campaign,
            self._species_text_for(campaign),
            self._must_have_text_for(campaign),
        )

    def _species_text_for(self, campaign: Campaign) -> str:
        if campaign.species_filter_mode != FilterMode.LIST:
            return ""
        return campaign.load_species_filter().list_text

    def _must_have_text_for(self, campaign: Campaign) -> str:
        if campaign.species_filter_mode != FilterMode.LOCATION:
            return ""
        return campaign.load_species_filter().must_have_text

    def _on_create_requested(
        self,
        name: str,
        mode: FilterMode,
        location: LatLon | None,
        species_text: str,
        must_have_text: str,
    ) -> None:
        try:
            row = self._campaigns.create(name, mode, location, species_text, must_have_text)
        except FileExistsError:
            QMessageBox.warning(
                self,
                "Create campaign",
                f'A folder named "{name}" already exists.',
            )
            return
        except CampaignPartlyCreated as exc:
            # The folder exists, so the form must still close below. Leaving
            # it open would make the next Save fail with a confusing "already exists".
            QMessageBox.warning(
                self,
                "Create campaign",
                f"Campaign created, but writing the species file failed: {exc.reason}",
            )
            row = exc.row
        self._select_row(row)

    def _on_update_requested(
        self,
        existing: Campaign,
        new_name: str,
        mode: FilterMode,
        location: LatLon | None,
        species_text: str,
        must_have_text: str,
    ) -> None:
        try:
            self._campaigns.update(existing, new_name, mode, location, species_text, must_have_text)
        except CampaignPartlyUpdated as exc:
            # The form still names the old folder, so it must close, as after a partly created campaign
            QMessageBox.warning(
                self, "Save campaign", f'Campaign renamed to "{exc.name}", but saving its settings failed: {exc.reason}'
            )
            self._select_row(exc.row)
            return
        except OSError as exc:
            QMessageBox.warning(self, "Save campaign", f"Could not save the campaign: {exc}")
            return
        self._select_row(self._campaigns.row_of(new_name))

    def _on_delete_requested(self, campaign: Campaign) -> None:
        try:
            self._campaigns.move_to_trash(campaign)
        except TrashUnavailable:
            if self._confirm_permanent_delete(campaign):
                self._delete_permanently(campaign)
        self._show_overview()

    def _confirm_permanent_delete(self, campaign: Campaign) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Delete campaign?")
        box.setText(f'"{campaign.name}" could not be moved to the Trash, as its drive may have none.')
        box.setInformativeText("Delete it and everything in it permanently? This cannot be undone.")
        delete_btn = box.addButton("Delete Permanently", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Cancel))
        box.exec()
        return box.clickedButton() is delete_btn

    def _delete_permanently(self, campaign: Campaign) -> None:
        try:
            self._campaigns.delete(campaign)
        except OSError as exc:
            QMessageBox.warning(self, "Delete campaign", f'Could not delete all of "{campaign.name}": {exc}')

    def _on_detail_cancelled(self) -> None:
        # Cancel closes the detail view and deselects the list item,
        # returning to the overview. Re-clicking the same item re-opens
        # the view page via _on_list_clicked.
        self._return_to_overview()

    def _on_list_clicked(self, index) -> None:
        # Re-open the view page when the user clicks on an already-selected
        # item (currentChanged doesn't fire in that case). A Ctrl/Cmd+click
        # that deselects the item leaves it unselected, so skip and let
        # _on_selection_changed keep the overview shown.
        if not self.ui.campaign_list.selectionModel().isSelected(index):
            return
        campaign = self._campaign_at(index)
        if campaign is not None:
            self._open_view(campaign)

    # context menu & keyboard shortcuts

    def _on_context_menu(self, pos) -> None:
        index = self.ui.campaign_list.indexAt(pos)
        campaign = self._campaign_at(index)
        menu = QMenu(self)
        menu.addAction("New Campaign…").triggered.connect(self._on_new)
        if campaign is not None:
            menu.addSeparator()
            menu.addAction("Edit").triggered.connect(lambda: self._open_edit(campaign))
            menu.addAction("Rename…").triggered.connect(lambda: self._rename_campaign(campaign))
            menu.addAction("Open Campaign Folder").triggered.connect(
                lambda: self._open_campaign_folder(campaign)
            )
            menu.addAction("Delete…").triggered.connect(lambda: self._show_delete_confirm(campaign))
        menu.addSeparator()
        menu.addMenu(self._build_sort_menu(menu))
        menu.exec(self.ui.campaign_list.viewport().mapToGlobal(pos))

    def _build_sort_menu(self, parent: QMenu) -> QMenu:
        submenu = QMenu("Sort Campaign List By", parent)
        group = QActionGroup(submenu)
        group.setExclusive(True)
        for order, label in SORT_ORDER_LABELS.items():
            action = submenu.addAction(label)
            action.setCheckable(True)
            action.setChecked(order == self._model.order)
            action.triggered.connect(lambda _checked=False, o=order: self._set_sort_order(o))
            group.addAction(action)
        return submenu

    def _set_sort_order(self, order: CampaignSortOrder) -> None:
        if order == self._model.order:
            return
        self._model.set_order(order)
        self._settings.campaign_sort_order = order.value

    def _open_campaign_folder(self, campaign: Campaign) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(campaign.folder)))

    def _on_delete_shortcut(self) -> None:
        if self._list_locked:
            return
        campaign = self._selected_campaign()
        if campaign:
            self._show_delete_confirm(campaign)

    def _on_rename_shortcut(self) -> None:
        if self._list_locked:
            return
        campaign = self._selected_campaign()
        if campaign:
            self._rename_campaign(campaign)

    def _on_escape(self) -> None:
        # Only from a campaign's read-only details; leave editing/confirm and
        # the already-shown overview untouched. Clearing the selection routes
        # back to the overview via _on_selection_changed.
        if self._detail.is_showing_view():
            self.ui.campaign_list.clearSelection()

    def _on_overview_clicked(self) -> None:
        # The edit and new forms lock the list, so leaving them goes through Save or Cancel
        if self._list_locked:
            return
        self._return_to_overview()

    def _show_delete_confirm(self, campaign: Campaign) -> None:
        audio_count, audio_bytes = campaign.audio_totals()
        self._detail.show_delete_confirm(
            campaign,
            audio_count,
            audio_bytes,
            species_text=self._species_text_for(campaign),
            must_have_text=self._must_have_text_for(campaign),
        )

    def _rename_campaign(self, campaign: Campaign) -> None:
        new_name, ok = QInputDialog.getText(self, "Rename campaign", "New name:", text=campaign.name)
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or new_name == campaign.name:
            return
        error = self._campaigns.name_error(new_name, renaming=campaign)
        if error is not None:
            QMessageBox.warning(self, "Rename", error)
            return
        try:
            self._campaigns.rename(campaign, new_name)
        except OSError as exc:
            QMessageBox.warning(self, "Rename failed", str(exc))
            return
        self._select_row(self._campaigns.row_of(new_name))

    def _confirm_stop_import(self) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Switch campaign?")
        box.setText(
            f'An audio import into "{self._audio_import.campaign_name}" is running. Switching campaigns will stop it.'
        )
        switch_btn = box.addButton("Switch campaign", QMessageBox.ButtonRole.DestructiveRole)
        keep_btn = box.addButton("Keep running", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep_btn)
        box.exec()
        return box.clickedButton() is switch_btn

    def _set_list_locked(self, locked: bool) -> None:
        self._list_locked = locked
        self.ui.campaign_list.setEnabled(not locked)
        self.ui.new_button.setEnabled(not locked)

    # helpers

    def _selected_campaign(self) -> Campaign | None:
        indexes = self.ui.campaign_list.selectedIndexes()
        return self._campaign_at(indexes[0]) if indexes else None

    def _campaign_at(self, index: QModelIndex) -> Campaign | None:
        return self._model.campaign(index)

    def _select_row(self, row: int) -> None:
        """Select row of the campaign model and show it, or the overview for -1."""
        if row < 0:
            # The filesystem changed the typed name beyond normalization, so close the form
            self._return_to_overview()
            return
        index = self._model.mapFromSource(self._campaigns.index(row))
        if self.ui.campaign_list.selectionModel().isSelected(index):
            # No selectionChanged, but the campaign itself may have changed
            campaign = self._campaign_at(index)
            if campaign is not None:
                self._open_view(campaign)
            return
        self.ui.campaign_list.setCurrentIndex(index)
