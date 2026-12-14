"""Detections panel: review detections in a multi-column-sort table."""

from collections import Counter
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QAction, QShowEvent
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QLabel,
    QMenu,
    QProgressDialog,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from ...domain import (
    DetectionsView,
    ProjectSettings,
    SnippetExportResult,
    SnippetJob,
    SortColumn,
    TableViewState,
    export_detections,
    snippet_filename,
    unique_snippet_filename,
)
from ...orchestrators import SnippetExportOrchestrator
from ...session import Project
from ..models.all_campaigns_proxy import AllCampaignsProxy
from ..models.detections_table_model import DetectionsTableModel
from ..settings import AppSettings
from ..text import plural
from ..toasts import open_in_file_manager, show_error_toast, show_info_toast, show_success_toast, show_warning_toast
from .ui_detections_panel import Ui_DetectionsPanel

# Groups rows by ARU and species and surfaces high-confidence hits first.
_DEFAULT_SORT = (SortColumn("ARU"), SortColumn("Species"), SortColumn("Confidence", descending=True))


class DetectionsPanel(QWidget):
    def __init__(
        self,
        project: Project,
        snippet_export: SnippetExportOrchestrator,
        settings: AppSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_DetectionsPanel()
        self.ui.setupUi(self)

        self._project = project
        self._snippet_export = snippet_export
        self._snippet_progress: QProgressDialog | None = None
        self._campaigns = AllCampaignsProxy(project.campaigns, self)
        self.ui.campaign_combo.setModel(self._campaigns)
        self._settings = settings
        self._review = project.review
        self._model = DetectionsTableModel(self._review.set_annotations, self)
        self._project_folder: Path | None = None
        self._table = self.ui.detections_table.table()

        self.ui.detections_table.setModel(self._model)
        # Projects without hidden columns of their own use those an older version saved.
        self._table.setDefaultViewState(
            TableViewState(_DEFAULT_SORT, hidden_columns=frozenset(settings.detections_hidden_columns))
        )

        # Wider glyphs need a bit more breathing room than the default tool
        # button width. Apply once for all three icon buttons.
        for btn in (
            self.ui.padding_button,
            self.ui.columns_button,
            self.ui.export_button,
        ):
            btn.setMinimumWidth(28)

        self._build_padding_menu()
        self._build_columns_menu()
        self._build_export_menu()

        self._set_controls_enabled(False)
        self._wire_signals()
        self._on_settings_changed(project.settings)
        self._reload_detections()

    def showEvent(self, event: QShowEvent) -> None:
        """Arm the table shortcuts when the user navigates to this panel.

        Loading a project pre-selects a row and primes the player, but the
        selection carries no focus (see DetectionTable._sync_player), so
        Space would go to whatever widget the tab switch left focused.
        """
        super().showEvent(event)
        self.ui.detections_table.focusTable()

    def _wire_signals(self) -> None:
        self._project.settingsChanged.connect(self._on_settings_changed)
        # Not on modelReset: a shown combo whose model goes from empty to filled
        # picks its first row after every modelReset slot connected later than setModel.
        self._project.opened.connect(self._show_saved_campaign)
        for signal in (self._campaigns.rowsInserted, self._campaigns.rowsRemoved, self._campaigns.dataChanged):
            signal.connect(self._show_saved_campaign)

        # Not currentIndexChanged, which a model change also emits (invariant 3)
        self.ui.campaign_combo.activated.connect(self._on_campaign_selected)
        self.ui.best_box.changed.connect(self._on_best_detections_changed)
        self.ui.clear_filters_button.clicked.connect(self._table.clearFilters)
        self.ui.clear_best_button.clicked.connect(lambda: self.ui.best_box.setChecked(False))
        self.pad_before_spin.valueChanged.connect(self._on_padding_changed)
        self.pad_after_spin.valueChanged.connect(self._on_padding_changed)
        self._table.viewStateChanged.connect(lambda: self._save_view(table=self._table.viewState()))
        self.ui.detections_table.statusChanged.connect(self._on_detection_count_changed)
        self.ui.detections_table.bindPlaybackSettings(self._settings)
        self._review.storeChanged.connect(self._reload_detections)
        self._review.readingChanged.connect(self._on_reading_changed)
        self._snippet_export.busyChanged.connect(self._on_snippet_export_busy_changed)
        self._snippet_export.progress.connect(self._on_snippet_progress)
        self._snippet_export.exportFinished.connect(self._on_snippets_exported)

    # popups
    def _build_padding_menu(self) -> None:
        """QMenu wrapping a small QFormLayout popup for the padding spinboxes."""
        popup = QWidget()
        outer = QVBoxLayout(popup)
        outer.setContentsMargins(8, 6, 8, 8)
        outer.setSpacing(4)

        title = QLabel("Playback padding", popup)
        title_font = title.font()
        title_font.setBold(True)
        title.setFont(title_font)
        outer.addWidget(title)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(4)
        # Joined to its parent before the rows go in, see AudioPlayerPanel._build_ui.
        outer.addLayout(form)
        self.pad_before_spin = self._make_padding_spin(popup)
        self.pad_after_spin = self._make_padding_spin(popup)
        form.addRow("Before (s)", self.pad_before_spin)
        form.addRow("After (s)", self.pad_after_spin)

        menu = QMenu(self.ui.padding_button)
        action = QWidgetAction(menu)
        action.setDefaultWidget(popup)
        menu.addAction(action)
        self.ui.padding_button.setMenu(menu)

    @staticmethod
    def _make_padding_spin(parent: QWidget) -> QDoubleSpinBox:
        spin = QDoubleSpinBox(parent)
        spin.setRange(0.0, 30.0)
        spin.setSingleStep(0.5)
        spin.setDecimals(1)
        return spin

    def _build_columns_menu(self) -> None:
        self.ui.columns_button.setMenu(self._table.makeColumnsMenu(self.ui.columns_button))

    def _build_export_menu(self) -> None:
        menu = QMenu(self.ui.export_button)
        csv_action = QAction("Export CSV…", menu)
        csv_action.triggered.connect(self._on_export_csv_clicked)
        snip_action = QAction("Export audio snippets…", menu)
        snip_action.triggered.connect(self._on_export_snippets_clicked)
        menu.addAction(csv_action)
        menu.addAction(snip_action)
        self.ui.export_button.setMenu(menu)
        self._export_actions = (csv_action, snip_action)

        selected_action = QAction("Export Selected as Audio Snippets…", self)
        selected_action.triggered.connect(lambda: self._export_snippets(self.ui.detections_table.selectedRows()))
        self.ui.detections_table.addRowMenuAction(selected_action)

    # state observers

    @Slot(object)
    def _on_settings_changed(self, settings: ProjectSettings | None) -> None:
        """Show settings, touching only what differs, so the widget that made an edit is left alone."""
        folder = settings.folder if settings is not None else None
        if folder != self._project_folder:
            # As the settings arrive, before the campaigns, so a pending filter
            # input cannot save the old project's view into the new one.
            # Leaving the old project cleared the review, so the table is empty.
            self._project_folder = folder
            self._restore_view()
            self._set_controls_enabled(settings is not None)
            self.ui.detections_table.setAudioRoot(folder)
        before = float(settings.snippet_padding_before or 0.0) if settings is not None else 0.0
        after = float(settings.snippet_padding_after or 0.0) if settings is not None else 0.0
        if (self.pad_before_spin.value(), self.pad_after_spin.value()) != (before, after):
            self._set_padding_widgets(before, after)
            self.ui.detections_table.setPlaybackPadding(before, after)

    @Slot()
    def _show_saved_campaign(self) -> None:
        # A saved campaign that no longer exists falls back to All campaigns,
        # but stays saved until the user picks another one. A rename or
        # delete has already updated the saved campaign.
        index = self._campaigns.row_of(self._view().campaign)
        self.ui.campaign_combo.setCurrentIndex(index)
        self._narrow_to_campaign(index)
        # A project was opened, or the model re-read the folders and a rename or delete dropped the review's store.
        # An open has read the store already.
        folder = self._project.folder
        if folder is None or not self._review.holds(folder):
            self._read_detections()

    @Slot()
    def _read_detections(self) -> None:
        """Read every campaign's detections into the review, or clear it while there are no campaigns."""
        folder = self._project.folder
        if folder is None or self._campaigns.rowCount() == 0:
            self._review.clear()
        else:
            self._review.read(folder)

    def show_campaign(self, name: str) -> None:
        """Pick the campaign called name as the user would, which keeps the column filters and sort.

        An unknown name or the campaign already shown changes nothing.
        """
        # Asked of the source, as the proxy maps an unknown name to "All campaigns"
        if self._project.campaigns.row_of(name) < 0:
            return
        row = self._campaigns.row_of(name)
        if row == self.ui.campaign_combo.currentIndex():
            return
        self.ui.campaign_combo.setCurrentIndex(row)
        self._on_campaign_selected(row)

    # handlers

    def _on_campaign_selected(self, index: int) -> None:
        campaign = self._campaigns.campaign(index)
        self._save_view(campaign=campaign.name if campaign is not None else None)
        self._narrow_to_campaign(index)
        self._return_focus_to_table(self.ui.campaign_combo)

    def _narrow_to_campaign(self, index: int) -> None:
        """Show the rows of the campaign at index, or every row for All campaigns."""
        campaign = self._campaigns.campaign(index)
        self._model.set_campaign(campaign.folder if campaign is not None else None)
        self._show_model_choice()
        self._table.resizeColumnsToContents()

    def _show_model_choice(self) -> None:
        """Offer the Best detections model choice only while the campaign shown has several models."""
        self.ui.best_box.setModelChoiceVisible(len(self._model.campaign_model_counts()) > 1)

    def _reload_detections(self) -> None:
        """Load the current store into the model. The table keeps its view state."""
        store = self._review.store
        self._model.set_store(store)
        self._show_model_choice()
        self._push_best_detections()
        # Refresh the Corrected_Species combo choices from the loaded data.
        species = store.frame["Species"].unique().to_list()
        self.ui.detections_table.setSpeciesChoices(sorted(s for s in species if s))
        self._table.resizeColumnsToContents()

    # saved view

    def _view(self) -> DetectionsView:
        settings = self._project.settings
        return settings.detections_view if settings is not None else DetectionsView()

    def _restore_view(self) -> None:
        view = self._view()
        self._table.setViewState(view.table)
        self.ui.best_box.setValue(view.best)
        self._push_best_detections()

    def _save_view(self, **changes: object) -> None:
        self._project.edit(detections_view=replace(self._view(), **changes))

    def _on_best_detections_changed(self) -> None:
        self._push_best_detections()
        self._table.resizeColumnsToContents()
        self._save_view(best=self.ui.best_box.value())
        self._return_focus_to_table(self.ui.best_box)

    def _return_focus_to_table(self, source: QWidget) -> None:
        """Give focus back to the table after a change made in *source*.

        The playback and verification shortcuts only fire while the table has
        focus. A click that moved focus elsewhere keeps it there.
        """
        focused = self.window().focusWidget()
        if focused is not None and (focused is source or source.isAncestorOf(focused)):
            self.ui.detections_table.focusTable()

    def _push_best_detections(self) -> None:
        """Push the Best detections box to the model. Filters and sort stay as they are."""
        self._model.set_max_per(self.ui.best_box.maxPer())
        self._model.set_spread(self.ui.best_box.spread())

    @Slot(bool)
    def _on_reading_changed(self, reading: bool) -> None:
        self._model.set_editable(not reading)
        self._update_count_line(self._model.rowCount())

    def _on_detection_count_changed(self, shown: int) -> None:
        for action in self._export_actions:
            action.setEnabled(shown > 0)
        self._update_count_line(shown)

    def _update_count_line(self, shown: int) -> None:
        """Show the row count after each step, in the order the steps apply.

        Campaign, then column filters, then Best detections. Steps that are
        off drop out, so an untouched table shows just the total.
        """
        ui = self.ui
        reading = "  (loading, read-only)" if self._review.reading else ""
        ui.info_label.setText(f"{self._model.campaign_row_count():,} detections{reading}")
        filtered = self._model.has_filters()
        ui.filters_step_label.setText(f">  {self._model.filtered_row_count():,} match filters")
        ui.filters_step_label.setVisible(filtered)
        ui.clear_filters_button.setVisible(filtered)
        max_per = self.ui.best_box.maxPer()
        ui.best_step_label.setText(f">  {shown:,} shown (best {max_per})")
        ui.best_step_label.setVisible(max_per > 0)
        ui.clear_best_button.setVisible(max_per > 0)
        ui.breakdown_label.setText(self._model_breakdown())

    def _model_breakdown(self) -> str:
        """Per-model split shown after the count line when the loaded rows span
        more than one model run (BirdNET and Perch in one campaign, or any mix
        across all campaigns). Suppressed for a single model, where the
        breakdown would just repeat the headline.

        Each cell shows that model's shown-of-total, collapsing to a single
        number when nothing is filtered out of it (see _fmt_count). The shown
        halves sum to the shown rows and track the filters, while the totals
        stay fixed at the full-campaign figures."""
        totals = self._model.campaign_model_counts()
        if len(totals) < 2:
            return ""
        shown_by_model = Counter(dict(self._model.visible_column("Model").value_counts().iter_rows()))
        order = sorted(totals, key=lambda m: (-totals[m], m))
        breakdown = "]   [".join(
            f"{m or 'unknown'}: {_fmt_count(shown_by_model.get(m, 0), totals[m])}"
            for m in order
        )
        return f"[{breakdown}]"

    def _on_padding_changed(self) -> None:
        before = float(self.pad_before_spin.value())
        after = float(self.pad_after_spin.value())
        self.ui.detections_table.setPlaybackPadding(before, after)
        self._project.edit(snippet_padding_before=before, snippet_padding_after=after)

    # export

    def _on_export_csv_clicked(self) -> None:
        rows = self._model.visible_frame()
        if rows.is_empty():
            return
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export CSV",
            str(Path(self._settings.csv_export_directory) / "detections.csv"),
            "CSV files (*.csv)",
        )
        if not path_str:
            return
        path = Path(path_str)
        if path.suffix.lower() != ".csv":
            path = path.with_suffix(".csv")
        self._settings.csv_export_directory = str(path.parent)
        try:
            export_detections(path, rows, self._visible_column_names())
        except Exception as exc:
            show_error_toast(self.window(), "CSV export failed", str(exc))
            return
        folder = path.parent
        show_success_toast(
            self.window(),
            "CSV exported",
            f"Exported {plural(rows.height, 'row')} to {path.name}.",
            links=[("Show in file manager", lambda: open_in_file_manager(folder))],
        )

    def _on_export_snippets_clicked(self) -> None:
        self._export_snippets(list(range(self._model.rowCount())))

    def _export_snippets(self, rows: list[int]) -> None:
        """Export one audio snippet per model row in *rows* on a background task."""
        project = self._project.settings
        if project is None or not rows or self._snippet_export.busy:
            return
        folder_str = QFileDialog.getExistingDirectory(
            self,
            "Choose folder for audio snippets",
            self._settings.snippet_export_directory,
        )
        if not folder_str:
            return
        self._settings.snippet_export_directory = folder_str
        folder = Path(folder_str)
        pad_before = float(project.snippet_padding_before or 0.0)
        pad_after = float(project.snippet_padding_after or 0.0)
        jobs: list[SnippetJob] = []
        used_names: set[str] = set()
        for row in rows:
            d = self._model.detection_at(row)
            if d is None:
                continue
            start = max(0.0, d.start_time - pad_before)
            end = d.end_time + pad_after
            target = folder / unique_snippet_filename(snippet_filename(d, start, end), used_names)
            jobs.append(SnippetJob(project.folder / d.file, start, end, target, d.file))
        if not self._snippet_export.start(folder, tuple(jobs)):
            return

        progress = QProgressDialog("Exporting audio snippets...", "Cancel", 0, len(jobs), self.window())
        progress.setWindowTitle("Export audio snippets")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(500)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.canceled.connect(self._snippet_export.cancel)
        self._snippet_progress = progress

    @Slot(int, int)
    def _on_snippet_progress(self, done: int, _total: int) -> None:
        if self._snippet_progress is not None:
            self._snippet_progress.setValue(done)

    @Slot(bool)
    def _on_snippet_export_busy_changed(self, busy: bool) -> None:
        # Not on exportFinished, which a stopped export never emits
        if busy:
            return
        progress, self._snippet_progress = self._snippet_progress, None
        if progress is not None:
            progress.canceled.disconnect(self._snippet_export.cancel)
            progress.close()
            progress.deleteLater()

    @Slot(object)
    def _on_snippets_exported(self, result: SnippetExportResult) -> None:
        ok, total, folder = result.exported, result.total, result.folder
        links = [("Show in file manager", lambda: open_in_file_manager(folder))] if ok else []
        if result.errors:
            show_warning_toast(
                self.window(),
                "Snippet export incomplete",
                f"Exported {ok} of {plural(total, 'snippet')}, {len(result.errors)} failed. First error: {result.errors[0]}",
                links=links,
            )
        elif result.cancelled:
            show_info_toast(
                self.window(),
                "Snippet export cancelled",
                f"Exported {ok} of {plural(total, 'snippet')} before cancelling.",
                links=links,
            )
        else:
            show_success_toast(
                self.window(),
                "Snippets exported",
                f"Exported {plural(ok, 'snippet')} to {folder.name}.",
                links=links,
            )

    # helpers

    def _set_controls_enabled(self, enabled: bool) -> None:
        for w in (
            self.ui.campaign_combo,
            self.ui.best_box,
            self.ui.padding_button,
            self.ui.columns_button,
            self.ui.export_button,
        ):
            w.setEnabled(enabled)

    def _set_padding_widgets(self, before: float, after: float) -> None:
        """Push values into the spinboxes without triggering a save back."""
        for spin, value in (
            (self.pad_before_spin, before),
            (self.pad_after_spin, after),
        ):
            spin.blockSignals(True)
            try:
                spin.setValue(value)
            finally:
                spin.blockSignals(False)

    def _visible_column_names(self) -> list[str]:
        hidden = set(self._table.hiddenColumnNames())
        return [name for name in self._model.column_names() if name not in hidden]


def _fmt_count(shown: int, total: int) -> str:
    """Render a shown-of-total pair for the info label.

    Collapses to a single number when nothing is filtered out (shown == total),
    so 'X of Y' only appears when the two actually differ.
    """
    if shown == total:
        return f"{total:,}"
    return f"{shown:,} of {total:,}"
