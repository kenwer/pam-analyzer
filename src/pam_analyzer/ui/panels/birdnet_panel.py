"""BirdNET panel: configure analysis settings, run, and review results."""

import html
from collections import Counter
from collections.abc import Mapping
from enum import Enum, IntEnum, auto
from pathlib import Path

from PySide6.QtCore import QCoreApplication, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QMessageBox,
    QStyle,
    QStyleOptionComboBox,
    QToolButton,
    QWidget,
)

from ...domain import (
    AnalysisInventory,
    AnalysisProgressSnapshot,
    AnalysisRunner,
    AnalysisRunResult,
    Campaign,
    FilterMode,
    ModelInfo,
    ProjectSettings,
    RunStatus,
)
from ...domain import detection_schema as schema
from ...domain.detection_store import annotated_row_count
from ...orchestrators import ModelInstallOrchestrator
from ...widgets.no_hover_style import disable_item_hover
from ...workers import AnalysisWorker
from ..app_state import AppState
from ..links import link
from ..models.birdnet_results_model import BirdnetResultsModel
from ..toasts import show_success_toast, show_warning_toast
from .model_status_widget import ModelStatusWidget, to_mb
from .ui_birdnet_panel import Ui_BirdNetPanel

_ALL_CAMPAIGNS_LABEL = "All campaigns"
_ALL_CAMPAIGNS_DATA = "__all__"
_CAPTION_CAMPAIGN_NAMES = 3


class _StatusPage(IntEnum):
    IDLE = 0
    PROGRESS = 1
    RESULTS = 2


class _RunPhase(Enum):
    """Where the panel's analysis run stands.

    IDLE -> RUNNING when a run starts, RUNNING -> CANCELLING on Stop, and
    either of those -> IDLE when the worker reports its outcome.
    """

    IDLE = auto()
    RUNNING = auto()
    CANCELLING = auto()


class BirdNetPanel(QWidget):
    showResultsRequested = Signal()  # the finished-run toast's link

    def __init__(
        self,
        app_state: AppState,
        runners: Mapping[str, AnalysisRunner],
        model_install: ModelInstallOrchestrator,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_BirdNetPanel()
        self.ui.setupUi(self)

        if not runners:
            raise ValueError("BirdNetPanel requires at least one analysis runner")
        self._app_state = app_state
        self._runners = runners
        self._runner_key: str = next(iter(runners))
        self._runner: AnalysisRunner = runners[self._runner_key]
        self._phase = _RunPhase.IDLE
        self._thread: QThread | None = None
        self._worker: AnalysisWorker | None = None
        self._results_model = BirdnetResultsModel(self)
        self.ui.results_tree.setModel(self._results_model)
        self.ui.results_tree.header().setStretchLastSection(True)
        disable_item_hover(self.ui.results_tree)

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
        self._render_project(app_state.project)
        self._on_analysis_inventory_changed(app_state.analysis_inventory)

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

    def _set_phase(self, phase: _RunPhase) -> None:
        self._phase = phase
        self._render_run_controls()

    def _render_run_controls(self) -> None:
        """Derive the Run/Stop button and the settings combos from the phase.

        The only writer of their text, look and enabled state, so every
        transition and every project or campaign change ends here.
        """
        idle = self._phase is _RunPhase.IDLE
        loaded = self._app_state.project is not None
        can_start = idle and loaded and self.ui.campaign_combo.count() > 0
        button = self.ui.run_button
        button.setText(f"{'Run' if idle else 'Stop'} {self._runner_key}")
        button.setChecked(not idle)
        button.setEnabled(self._phase is _RunPhase.RUNNING or can_start)
        for combo in (self.ui.model_combo, self.ui.campaign_combo):
            combo.setEnabled(idle and loaded)

    def _wire_signals(self) -> None:
        self._app_state.projectChanged.connect(self._render_project)
        self._app_state.campaignsChanged.connect(self._rebuild_campaign_combo)
        self._app_state.analysisInventoryChanged.connect(self._on_analysis_inventory_changed)

        self.ui.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.ui.campaign_combo.currentIndexChanged.connect(self._on_campaign_changed)
        self.ui.run_button.clicked.connect(self._on_run_clicked)
        self._model_status.downloadRequested.connect(lambda: self._model_install.start(self._runner_key))
        self._model_status.cancelRequested.connect(lambda: self._model_install.cancel(self._runner_key))
        self._model_install.changed.connect(self._on_download_changed)
        self._model_install.failed.connect(self._on_download_failed)

    def _on_model_changed(self, index: int) -> None:
        if index < 0:
            return
        key = str(self.ui.model_combo.itemData(index))
        if key not in self._runners or key == self._runner_key:
            return
        self._select_runner(key)
        self._app_state.save_project_fields(analysis_model=key)

    def _render_project(self, project: ProjectSettings | None) -> None:
        if project is None:
            self.ui.campaign_combo.clear()
            self._set_campaign_caption("")
            self._set_status_page(_StatusPage.IDLE)
            self._render_run_controls()
            return
        self._restore_model_from_project(project)
        self._rebuild_campaign_combo(self._app_state.campaigns)

    def _restore_model_from_project(self, project: ProjectSettings) -> None:
        """Select the model the project was last saved with, if still available.

        A project saved with a model that no longer ships (renamed, removed)
        falls back to whatever is currently the default first key. The combo
        signal is blocked while we set the index so we do not trigger an
        immediate save-back that would overwrite a legitimate unknown value
        with our fallback.
        """
        target = project.analysis_model
        idx = self.ui.model_combo.findData(target)
        if idx < 0:
            return  # unknown key; keep the current selection (the first runner)
        if idx == self.ui.model_combo.currentIndex():
            return
        self.ui.model_combo.blockSignals(True)
        try:
            self.ui.model_combo.setCurrentIndex(idx)
        finally:
            self.ui.model_combo.blockSignals(False)
        self._select_runner(target)

    def _rebuild_campaign_combo(self, campaigns: list[Campaign]) -> None:
        combo = self.ui.campaign_combo
        combo.blockSignals(True)
        combo.clear()
        if campaigns:
            combo.addItem(
                f"{_ALL_CAMPAIGNS_LABEL} ({len(campaigns)})",
                _ALL_CAMPAIGNS_DATA,
            )
            for c in campaigns:
                combo.addItem(c.name, c.name)
        combo.blockSignals(False)
        if combo.count() > 0:
            combo.setCurrentIndex(0)
            self._on_campaign_changed(0)
        else:
            self._set_campaign_caption("No campaigns found")
            self._render_run_controls()

    def _on_campaign_changed(self, index: int) -> None:
        if index < 0:
            return
        data = self.ui.campaign_combo.itemData(index)
        if data == _ALL_CAMPAIGNS_DATA:
            names = [c.name for c in self._app_state.campaigns]
            tooltip = "\n".join(names) if len(names) > _CAPTION_CAMPAIGN_NAMES else ""
            self._set_campaign_caption(_campaign_names_caption(names), tooltip)
        else:
            campaign = self._campaign_by_name(str(data))
            self._set_campaign_caption(self._campaign_info_text(campaign))
        self._render_run_controls()

    def _set_campaign_caption(self, text: str, tooltip: str = "") -> None:
        self.ui.campaign_caption_label.setText(text)
        self.ui.campaign_caption_label.setToolTip(tooltip)

    def _campaign_by_name(self, name: str) -> Campaign | None:
        for c in self._app_state.campaigns:
            if c.name == name:
                return c
        return None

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
        if self._phase is _RunPhase.RUNNING:
            self._request_cancel()
        elif self._phase is _RunPhase.IDLE:
            self._start_run()

    def _start_run(self) -> None:
        project = self._app_state.project
        if project is None:
            return
        selected_data = self.ui.campaign_combo.currentData()
        if selected_data == _ALL_CAMPAIGNS_DATA:
            campaigns = list(self._app_state.campaigns)
        else:
            c = self._campaign_by_name(str(selected_data))
            if c is None:
                return
            campaigns = [c]
        if not campaigns:
            show_warning_toast(self.window(), self._runner_key, "No campaigns to run.")
            return
        # The run rewrites detection CSVs, and a later save of the edits would write the old rows back.
        if not self._app_state.review.flush(wait=True):
            show_warning_toast(self.window(), self._runner_key, "Run again once the detection edits are saved.")
            return
        if not self._confirm_replacing_reviews(campaigns):
            return

        settings = project.analysis_settings
        # The run's own install takes over, resuming the partial file, so its
        # progress page shows the download and its Stop cancels it
        self._model_install.cancel(self._runner_key)

        self._thread = QThread(self)
        self._worker = AnalysisWorker(self._runner, project, campaigns, settings)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.downloadProgress.connect(self._on_download_progress)
        self._worker.finished.connect(self._on_finished)
        # DirectConnection: quit() is called inline from the worker thread.
        # Without this, quit() is queued to the main thread, which is already
        # blocked in _teardown_worker's thread.wait(), causing a deadlock.
        self._worker.finished.connect(
            self._thread.quit, Qt.ConnectionType.DirectConnection
        )

        self._set_phase(_RunPhase.RUNNING)
        self._model_status.hide()  # the progress page shows the run's own download
        self._set_status_page(_StatusPage.PROGRESS)
        self.ui.progress_bar.setRange(0, 0)  # indeterminate while preparing
        self.ui.progress_label.setText("Preparing…")
        self._app_state.analysisStarted.emit(self._runner_key)
        self._thread.start()

    def _confirm_replacing_reviews(self, campaigns: list[Campaign]) -> bool:
        """Ask before a run rewrites detection CSVs that hold review work.

        A run replaces the selected model's CSV of each campaign, and the
        annotation columns live in that same file. Other models' CSVs are left
        alone, so only this model's reviews count.
        """
        reviewed = {
            c.name: n
            for c in campaigns
            if (n := annotated_row_count(schema.campaign_csv_for_model(c.folder, self._runner_key)))
        }
        if not reviewed:
            return True
        listed = ", ".join(f"{name} ({n:,} reviewed)" for name, n in reviewed.items())
        choice = QMessageBox.question(
            self,
            "Replace reviewed detections?",
            f"Running {self._runner_key} replaces its detections in {listed}. "
            "Their Verified, Corrected_Species and Comment entries will be lost.\n\nRun anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return choice == QMessageBox.StandardButton.Yes

    def _request_cancel(self) -> None:
        assert self._thread is not None
        self._thread.requestInterruption()
        self._set_phase(_RunPhase.CANCELLING)
        self.ui.progress_label.setText("Cancelling… (waiting for current file)")

    def request_shutdown(self) -> None:
        """Cancel any running analysis and wait. Called on project switch.
        processEvents() drains the worker's queued succeeded/failed/cancelled
        signal so it's handled while the panel is still in its current session,
        instead of leaking into the next one.
        """
        if self._phase is _RunPhase.RUNNING:
            self._request_cancel()
        if self._thread is not None:
            self._thread.quit()  # safe to call from main thread; stops the event loop
            self._thread.wait(5000)
            QCoreApplication.processEvents()

    def _on_progress(self, snap: AnalysisProgressSnapshot) -> None:
        self._app_state.analysisProgress.emit(snap)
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

    def _on_download_progress(self, done: int, total: int) -> None:
        """The run's own download of missing model files, before the analysis starts."""
        if done >= total:
            self.ui.progress_bar.setRange(0, 0)
            self.ui.progress_label.setText("Preparing…")
            return
        self.ui.progress_bar.setRange(0, to_mb(total))
        self.ui.progress_bar.setValue(to_mb(done))
        self.ui.progress_label.setText(f"Downloading {self._runner.model_info.name}  ·  {to_mb(done)} / {to_mb(total)} MB")

    def _on_finished(self, outcome: AnalysisRunResult) -> None:
        """Single terminal handler for every way a run can end.

        The disk is the source of truth for what was produced: each finished
        campaign writes its CSV before the run moves on, so a fresh discovery
        surfaces the completed work whether the run completed, was cancelled,
        or failed partway. refresh_analysis_inventory() drives the
        results page through analysisInventoryChanged. This handler only adds
        the status-specific message on top, and falls back to the idle page
        when nothing was produced.
        """
        self._teardown_worker()
        self._refresh_model_status()
        self._app_state.analysisFinished.emit(outcome)
        self._app_state.refresh_analysis_inventory()
        # When the discovery snapshot did not change (a cancel before any CSV
        # was written, over a project that had none to begin with), the signal
        # stays silent, so the progress page would otherwise linger.
        results = self._app_state.analysis_inventory
        if results is None or not results.campaigns:
            self._set_status_page(_StatusPage.IDLE)
        # A run can take hours, so a failure stays modal until acknowledged and a success toast stays until dismissed
        if outcome.status is RunStatus.FAILED:
            QMessageBox.warning(self, "Analysis failed", outcome.error or "unknown error")
        elif outcome.status is RunStatus.CANCELLED:
            self._app_state.statusMessage.emit("Analysis cancelled.")
        else:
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

    def _on_analysis_inventory_changed(self, results: AnalysisInventory | None) -> None:
        # A run currently in progress owns the status page; don't fight it.
        if self.is_busy():
            return
        if results is None or not results.campaigns:
            self._results_model.clear()
            self._results_model.setHorizontalHeaderLabels(["Name", "Files"])
            self.ui.summary_label.clear()
            self._set_status_page(_StatusPage.IDLE)
        else:
            self._render_results(results)
            self._set_status_page(_StatusPage.RESULTS)

    def is_busy(self) -> bool:
        return self._phase is not _RunPhase.IDLE

    def busy_label(self) -> str | None:
        return f"{self._runner_key} analysis" if self.is_busy() else None

    def _teardown_worker(self) -> None:
        self._model_status.show()
        if self._thread is not None:
            # wait() is safe here: quit() was already called via DirectConnection
            # from the worker thread, so the event loop stops without needing the
            # main thread to process it. wait() returns once the thread truly exits.
            self._thread.wait()
            self._thread.deleteLater()
            self._thread = None
        if self._worker is not None:
            self._worker.deleteLater()
            self._worker = None
        self._set_phase(_RunPhase.IDLE)

    def _render_results(self, result: AnalysisInventory) -> None:
        self._results_model.set_result(result)
        self.ui.results_tree.expandAll()
        self._populate_row_widgets()
        self.ui.summary_label.setText(self._build_summary(result))

    def _populate_row_widgets(self) -> None:
        """Attach file-button rows to column 1 of each tree row."""

        def files_widget(folder: Path, files: list[Path]) -> QWidget:
            container = QWidget(self.ui.results_tree)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            folder_btn = QToolButton(container)
            folder_btn.setText("📁")
            folder_btn.setToolTip(f"Open folder: {folder}")
            folder_btn.setAutoRaise(True)
            folder_btn.clicked.connect(lambda _=False, p=folder: self._open_path(p))
            layout.addWidget(folder_btn)
            for f in files:
                if not f.exists():
                    continue
                btn = QToolButton(container)
                btn.setText(f.name)
                btn.setAutoRaise(True)
                btn.setToolTip(str(f))
                btn.clicked.connect(lambda _=False, p=f: self._open_path(p))
                layout.addWidget(btn)
            layout.addStretch(1)
            return container

        for index, folder, files in self._results_model.iter_file_rows():
            self.ui.results_tree.setIndexWidget(index, files_widget(folder, files))
        self.ui.results_tree.resizeColumnToContents(0)

    def _build_summary(self, result: AnalysisInventory) -> str:
        total_det = sum(c.detection_count for c in result.campaigns)
        parts = [f"{total_det:,} detections"]
        if len(result.campaigns) > 1:
            parts.append(f"{len(result.campaigns)} CSVs")
        return "  ·  ".join(parts) + self._model_breakdown(result)

    def _model_breakdown(self, result: AnalysisInventory) -> str:
        """Per-model detections and CSV counts, appended when the results span
        more than one model (e.g. a campaign analyzed by both BirdNET and
        Perch). Suppressed for a single model, where each cell would just
        repeat the headline totals. Ordered by detection count, highest first.

        One CSV is written per campaign per model, so a model's CSV count is
        just how many campaign results carry its model_key.
        """
        det_by_model: Counter[str] = Counter()
        csv_by_model: Counter[str] = Counter()
        for c in result.campaigns:
            det_by_model[c.model_key] += c.detection_count
            csv_by_model[c.model_key] += 1
        if len(det_by_model) < 2:
            return ""
        order = sorted(det_by_model, key=lambda m: (-det_by_model[m], m))
        cells = "]   [".join(
            f"{m or 'unknown'}: {_plural(det_by_model[m], 'detection')}, {_plural(csv_by_model[m], 'CSV')}"
            for m in order
        )
        return f"        [{cells}]"

    def _open_path(self, path: Path | None) -> None:
        if path is None:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _set_status_page(self, page: _StatusPage) -> None:
        self.ui.status_stack.setCurrentIndex(page)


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
