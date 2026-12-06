"""BirdNET panel: configure analysis settings, run, and review results."""

import html
from collections.abc import Mapping
from enum import IntEnum
from pathlib import Path

from PySide6.QtCore import QModelIndex, QPoint, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QMenu,
    QMessageBox,
    QStyle,
    QStyleOptionComboBox,
    QWidget,
)

from ...domain import (
    AnalysisInventory,
    AnalysisProgressSnapshot,
    AnalysisRunner,
    AnalysisRunResult,
    Campaign,
    FilterMode,
    InstallProgress,
    ModelInfo,
    ProjectSettings,
    RunStatus,
)
from ...orchestrators import AnalysisOrchestrator, ModelInstallOrchestrator, RunPhase
from ...session import Project
from ...widgets.no_hover_style import disable_item_hover
from ..links import link
from ..models.all_campaigns_proxy import AllCampaignsProxy
from ..models.birdnet_results_model import PATH_ROLE, BirdnetResultsModel
from ..toasts import show_success_toast, show_warning_toast
from .model_status_widget import ModelStatusWidget, to_mb
from .ui_birdnet_panel import Ui_BirdNetPanel

_CAPTION_CAMPAIGN_NAMES = 3


class _StatusPage(IntEnum):
    IDLE = 0
    PROGRESS = 1
    RESULTS = 2


class BirdNetPanel(QWidget):
    showResultsRequested = Signal()  # the finished-run toast's link
    campaignActivated = Signal(str)  # a double-clicked results row, by campaign name

    def __init__(
        self,
        project: Project,
        runners: Mapping[str, AnalysisRunner],
        model_install: ModelInstallOrchestrator,
        analysis: AnalysisOrchestrator,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_BirdNetPanel()
        self.ui.setupUi(self)

        if not runners:
            raise ValueError("BirdNetPanel requires at least one analysis runner")
        self._project = project
        self._inventory = project.inventory
        self._campaigns = AllCampaignsProxy(project.campaigns, self)
        self.ui.campaign_combo.setModel(self._campaigns)
        self._runners = runners
        self._runner_key: str = next(iter(runners))
        self._runner: AnalysisRunner = runners[self._runner_key]
        self._analysis = analysis
        self._results_model = BirdnetResultsModel(self)
        self.ui.results_table.setModel(self._results_model)
        self.ui.results_table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        disable_item_hover(self.ui.results_table)

        self._model_status = ModelStatusWidget(self.ui.model_status_host)
        self.ui.model_status_layout.addWidget(self._model_status)
        self._model_install = model_install
        # Two lines reserved so a longer caption does not shift the Run button and table
        for combo, caption in (
            (self.ui.model_combo, self.ui.model_caption_label),
            (self.ui.campaign_combo, self.ui.campaign_caption_label),
        ):
            caption.setMinimumHeight(caption.fontMetrics().lineSpacing() * 2)
            caption.setContentsMargins(_combo_text_inset(combo), 0, 0, 0)

        self._populate_model_combo()
        self._select_runner(self._runner_key)
        self._wire_signals()
        self._set_status_page(_StatusPage.IDLE)
        self._render_settings(project.settings)
        self._on_campaigns_reset()
        self._render_analysis_inventory()

    def _populate_model_combo(self) -> None:
        combo = self.ui.model_combo
        combo.blockSignals(True)
        combo.clear()
        for key in self._runners:
            combo.addItem(key, key)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)

    def _select_runner(self, key: str) -> None:
        self._runner_key = key
        self._runner = self._runners[key]
        self._render_run_controls()
        self.ui.model_caption_label.setText(_model_caption_html(self._runner.model_info))
        self._refresh_model_status()

    def _refresh_model_status(self) -> None:
        if (progress := self._model_install.install_progress(self._runner_key)) is not None:
            self._model_status.show_download(*progress)
        else:
            self._model_status.show_model(self._runner.missing_download_bytes())

    def _on_download_changed(self, key: str) -> None:
        if key == self._runner_key:
            self._refresh_model_status()

    def _on_download_failed(self, _key: str, error: str) -> None:
        # The message names the model already
        show_warning_toast(self.window(), "Model download failed", error)

    def _render_run_controls(self) -> None:
        """Derive the Run/Stop button and the settings combos from the phase.

        The only writer of their text, look and enabled state, so every
        transition and every project or campaign change ends here.
        """
        phase = self._analysis.phase
        idle = phase is RunPhase.IDLE
        loaded = self._project.settings is not None
        can_start = idle and loaded and self.ui.campaign_combo.count() > 0
        button = self.ui.run_button
        button.setText(f"{'Run' if idle else 'Stop'} {self._runner_key}")
        button.setChecked(not idle)
        button.setEnabled(phase is RunPhase.RUNNING or can_start)
        for combo in (self.ui.model_combo, self.ui.campaign_combo):
            combo.setEnabled(idle and loaded)

    def _wire_signals(self) -> None:
        self._project.settingsChanged.connect(self._render_settings)
        self._campaigns.modelReset.connect(self._on_campaigns_reset)
        for signal in (self._campaigns.rowsInserted, self._campaigns.rowsRemoved, self._campaigns.dataChanged):
            signal.connect(self._render_campaign_caption)
        self._inventory.analysisChanged.connect(self._on_analysis_inventory_changed)
        # The table has a row per campaign, the caption above follows the proxy
        source = self._project.campaigns
        for signal in (source.rowsInserted, source.rowsRemoved, source.dataChanged):
            signal.connect(self._render_analysis_inventory)
        # A reset inventory is not announced, so render it once the project is in place
        self._project.opened.connect(self._render_analysis_inventory)
        self._project.closed.connect(self._render_analysis_inventory)

        # Renders every selection change, saves only the user's (invariant 3)
        self.ui.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.ui.model_combo.activated.connect(self._on_model_activated)
        self.ui.campaign_combo.currentIndexChanged.connect(self._render_campaign_caption)
        self.ui.run_button.clicked.connect(self._on_run_clicked)
        self.ui.results_table.customContextMenuRequested.connect(self._on_results_context_menu)
        self.ui.results_table.doubleClicked.connect(self._on_result_double_clicked)
        self._analysis.phaseChanged.connect(self._on_phase_changed)
        self._analysis.progress.connect(self._on_progress)
        self._analysis.installProgress.connect(self._on_install_progress)
        self._analysis.runFinished.connect(self._on_run_finished)
        self._model_status.downloadRequested.connect(lambda: self._model_install.start(self._runner_key))
        self._model_status.cancelRequested.connect(lambda: self._model_install.cancel(self._runner_key))
        self._model_install.changed.connect(self._on_download_changed)
        self._model_install.failed.connect(self._on_download_failed)

    @Slot(int)
    def _on_model_changed(self, index: int) -> None:
        if index < 0:
            return
        key = str(self.ui.model_combo.itemData(index))
        if key in self._runners and key != self._runner_key:
            self._select_runner(key)

    @Slot(int)
    def _on_model_activated(self, index: int) -> None:
        if index >= 0:
            self._project.edit(analysis_model=str(self.ui.model_combo.itemData(index)))

    @Slot(object)
    def _render_settings(self, settings: ProjectSettings | None) -> None:
        if settings is None:
            self._set_status_page(_StatusPage.IDLE)
            self._render_run_controls()
            return
        self._restore_model_from_settings(settings)

    def _restore_model_from_settings(self, settings: ProjectSettings) -> None:
        """Select the model the project was last saved with, if still available and not selected already.

        A project saved with a model that no longer ships (renamed, removed)
        keeps whatever is currently selected, and its saved value stays as it
        is, since only the user's choice of a model is saved.
        """
        idx = self.ui.model_combo.findData(settings.analysis_model)
        if idx >= 0 and idx != self.ui.model_combo.currentIndex():
            self.ui.model_combo.setCurrentIndex(idx)

    def _on_campaigns_reset(self) -> None:
        # A new project starts on "All campaigns"
        self.ui.campaign_combo.setCurrentIndex(0 if self._campaigns.rowCount() else -1)
        self._render_campaign_caption()

    def _render_campaign_caption(self) -> None:
        """Describe the selected campaigns below the combo. Saves nothing, a model change also lands here."""
        index = self.ui.campaign_combo.currentIndex()
        if self._project.settings is None:
            self._set_campaign_caption("")
        elif index < 0:
            self._set_campaign_caption("No campaigns found")
        elif index == 0:
            names = [c.name for c in self._campaigns.selected_campaigns(0)]
            tooltip = "\n".join(names) if len(names) > _CAPTION_CAMPAIGN_NAMES else ""
            self._set_campaign_caption(_campaign_names_caption(names), tooltip)
        else:
            self._set_campaign_caption(self._campaign_info_text(self._campaigns.campaign(index)))
        self._render_run_controls()

    def _set_campaign_caption(self, text: str, tooltip: str = "") -> None:
        self.ui.campaign_caption_label.setText(text)
        self.ui.campaign_caption_label.setToolTip(tooltip)

    def _campaign_info_text(self, campaign: Campaign | None) -> str:
        if campaign is None:
            return ""
        if campaign.species_filter_mode == FilterMode.LOCATION and campaign.location:
            loc = campaign.location
            ns = "N" if loc.latitude >= 0 else "S"
            ew = "E" if loc.longitude >= 0 else "W"
            return f"● Location  {abs(loc.latitude):.2f}°{ns}, {abs(loc.longitude):.2f}°{ew}"
        return "● Species list"

    def _on_run_clicked(self) -> None:
        phase = self._analysis.phase
        if phase is RunPhase.RUNNING:
            self._analysis.cancel()
        elif phase is RunPhase.IDLE and not self._start_run():
            self._render_run_controls()  # undo the click's check

    def _start_run(self) -> bool:
        index = self.ui.campaign_combo.currentIndex()
        names = tuple(c.name for c in self._campaigns.selected_campaigns(index))
        preparation = self._analysis.prepare(self._runner_key, names)
        if preparation.refusal:
            show_warning_toast(self.window(), self._runner_key, preparation.refusal)
            return False
        if preparation.reviewed and not self._confirm_replacing_reviews(preparation.reviewed):
            return False
        return self._analysis.start(self._runner_key, names)

    def _confirm_replacing_reviews(self, reviewed: tuple[tuple[str, int], ...]) -> bool:
        """Ask before a run rewrites detection CSVs that hold review work.

        Application-modal, so no detection can be edited while it is open and
        the count the user agrees to is still exact when the run starts.
        """
        listed = ", ".join(f"{name} ({n:,} reviewed)" for name, n in reviewed)
        return ask_application_modal(
            self,
            "Replace reviewed detections?",
            f"Running {self._runner_key} replaces its detections in {listed}. "
            "Their Verified, Corrected_Species and Comment entries will be lost.\n\nRun anyway?",
        )

    @Slot(object)
    def _on_phase_changed(self, phase: RunPhase) -> None:
        self._render_run_controls()
        if phase is RunPhase.RUNNING:
            self._model_status.hide()  # the progress page shows the run's own download
            self._set_status_page(_StatusPage.PROGRESS)
            self.ui.progress_bar.setRange(0, 0)  # indeterminate while preparing
            self.ui.progress_label.setText("Preparing…")
        elif phase is RunPhase.CANCELLING:
            self.ui.progress_label.setText("Cancelling… (waiting for current file)")
        else:
            self._model_status.show()
            self._refresh_model_status()
            # The results it already had, the refresh after the run adds the new ones
            self._render_analysis_inventory()

    @Slot(object)
    def _on_progress(self, snap: AnalysisProgressSnapshot) -> None:
        if snap.files_total > 0:
            self.ui.progress_bar.setRange(0, snap.files_total)
            self.ui.progress_bar.setValue(min(snap.files_done, snap.files_total))
        else:
            self.ui.progress_bar.setRange(0, 0)
        prefix = (
            f"Campaign {snap.campaign_index}/{snap.total_campaigns}: {snap.campaign}"
            if snap.total_campaigns > 1
            else snap.campaign
        )
        parts = [p for p in (prefix, snap.phase) if p]
        if snap.files_total > 0 and snap.phase == "analyzing":
            parts.append(f"{snap.files_done}/{snap.files_total}")
        if snap.phase_detail:
            parts.append(snap.phase_detail)
        self.ui.progress_label.setText("  ·  ".join(parts))

    @Slot(object)
    def _on_install_progress(self, install: InstallProgress) -> None:
        """The run's own download of missing model files, before the analysis starts."""
        done, total = install.done, install.total
        if done >= total:
            self.ui.progress_bar.setRange(0, 0)
            self.ui.progress_label.setText("Preparing…")
            return
        self.ui.progress_bar.setRange(0, to_mb(total))
        self.ui.progress_bar.setValue(to_mb(done))
        self.ui.progress_label.setText(f"Downloading {self._runner.model_info.name}  ·  {to_mb(done)} / {to_mb(total)} MB")

    @Slot(object)
    def _on_run_finished(self, outcome: AnalysisRunResult) -> None:
        """The phase is already idle and the progress page left. Reports how the run ended."""
        # A run can take hours, so a failure stays modal until acknowledged and a success toast stays until dismissed
        if outcome.status is RunStatus.FAILED:
            QMessageBox.warning(self, "Analysis failed", outcome.error or "unknown error")
        elif outcome.status is RunStatus.COMPLETED:
            detections = sum(c.detection_count for c in outcome.campaigns)
            campaigns = len(outcome.campaigns)
            show_success_toast(
                self.window(),
                "Analysis finished",
                f"{detections:,} detection{'s' if detections != 1 else ''} "
                f"in {campaigns} campaign{'s' if campaigns != 1 else ''}.",
                links=[("Show results", self.showResultsRequested.emit)],
                duration=0,
            )
        QApplication.alert(self.window())

    def _render_analysis_inventory(self) -> None:
        self._on_analysis_inventory_changed(self._inventory.analysis)

    def _on_analysis_inventory_changed(self, results: AnalysisInventory) -> None:
        # A run in progress owns the status page
        if self._analysis.phase is not RunPhase.IDLE:
            return
        if not results.campaigns:
            self._results_model.set_result((), results, ())
            self.ui.summary_label.clear()
            self._set_status_page(_StatusPage.IDLE)
        else:
            self._render_results(results)
            self._set_status_page(_StatusPage.RESULTS)

    def _render_results(self, result: AnalysisInventory) -> None:
        campaigns = ((c.name, c.folder) for c in self._project.campaigns.campaigns)
        self._results_model.set_result(campaigns, result, self._runners)
        table = self.ui.results_table
        header = table.horizontalHeader()
        # A refilled model is unsorted, while the header still shows the user's last sort
        column = header.sortIndicatorSection()
        column = column if 0 <= column < self._results_model.columnCount() else 0
        table.sortByColumn(column, header.sortIndicatorOrder())
        table.resizeColumnsToContents()
        self.ui.summary_label.setText(_build_summary(result))

    def _results_menu(self, index: QModelIndex) -> QMenu | None:
        """The menu of a results cell, None for a cell without a path."""
        path = index.data(PATH_ROLE)
        if path is None:
            return None
        menu = QMenu(self)
        if index.column() == 0:
            menu.addAction("Open Folder", lambda: self._open_path(path))
            return menu
        menu.addAction("Open CSV", lambda: self._open_path(path))
        menu.addSeparator()
        campaign = index.siblingAtColumn(0).data()
        model_key = self._results_model.headerData(index.column(), Qt.Orientation.Horizontal)
        menu.addAction("Move CSV to Trash…", lambda: self._trash_csv(path, campaign, model_key))
        return menu

    def _trash_csv(self, csv: Path, campaign: str, model_key: str) -> None:
        text = f"Move the {model_key} detections of {campaign} to the trash?"
        if reviewed := self._project.save_and_count_reviews(csv):
            text += f"\n\nThe file holds {_plural(reviewed, 'reviewed detection')}."
        if not ask_application_modal(self, "Move CSV to Trash?", text):
            return
        try:
            self._project.trash_detections_csv(csv)
        except OSError as exc:
            show_warning_toast(self.window(), "Move CSV to Trash", str(exc))

    @Slot(QPoint)
    def _on_results_context_menu(self, pos: QPoint) -> None:
        table = self.ui.results_table
        if (menu := self._results_menu(table.indexAt(pos))) is not None:
            menu.exec(table.viewport().mapToGlobal(pos))
            menu.deleteLater()

    @Slot(QModelIndex)
    def _on_result_double_clicked(self, index: QModelIndex) -> None:
        self.campaignActivated.emit(index.siblingAtColumn(0).data())

    def _open_path(self, path: Path | None) -> None:
        if path is None:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _set_status_page(self, page: _StatusPage) -> None:
        self.ui.status_stack.setCurrentIndex(page)


def ask_application_modal(parent: QWidget, title: str, text: str) -> bool:
    """Ask a Yes or Cancel question that blocks every window, not only parent's. True on Yes."""
    box = QMessageBox(
        QMessageBox.Icon.Question,
        title,
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        parent,
    )
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    box.setWindowModality(Qt.WindowModality.ApplicationModal)
    try:
        return box.exec() == QMessageBox.StandardButton.Yes
    finally:
        box.deleteLater()


def _build_summary(result: AnalysisInventory) -> str:
    """Total detections and CSV count over every campaign and model. One CSV per campaign and model."""
    total = sum(c.detection_count for c in result.campaigns)
    return f"{_plural(total, 'detection')}, {_plural(len(result.campaigns), 'CSV file')}"


def _plural(n: int, noun: str) -> str:
    """Format a count with its noun, adding a trailing 's' unless n is 1."""
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"


def _campaign_names_caption(names: list[str]) -> str:
    """The first few names and a count of the rest, so a large project keeps the caption short."""
    shown = ", ".join(names[:_CAPTION_CAMPAIGN_NAMES])
    rest = len(names) - _CAPTION_CAMPAIGN_NAMES
    return f"{shown} +{rest} more" if rest > 0 else shown


def _model_caption_html(info: ModelInfo) -> str:
    """Licence and info link on one line, for the caption under the model combo."""
    # A word joiner after each slash stops Qt breaking the link text there. Qt ignores CSS nowrap on spans.
    label = info.info_url.removeprefix("https://").replace("/", "/\u2060")
    return f"{html.escape(info.licence)} · {link(info.info_url, label)}"


def _combo_text_inset(combo: QComboBox) -> int:
    """Left offset of the combo's text, so a caption below lines up with it under any style."""
    combo.ensurePolished()
    opt = QStyleOptionComboBox()
    combo.initStyleOption(opt)
    field = combo.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, opt, QStyle.SubControl.SC_ComboBoxEditField, combo)
    return field.left()
