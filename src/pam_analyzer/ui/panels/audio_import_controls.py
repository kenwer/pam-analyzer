"""The audio import section of a campaign's view page."""

from pathlib import Path

from PySide6.QtCore import QObject, Slot
from PySide6.QtWidgets import QDialog, QWidget

from ...domain import Campaign
from ...domain.audio_import import CardImportResult, ConflictReport, DetectedCard, ImportProgress, ImportSource
from ...orchestrators import AudioImportOrchestrator, ImportState
from ..dialogs.folder_import_dialog import FolderImportDialog
from ..dialogs.import_conflict_dialog import ImportConflictDialog
from ..text import format_bytes, plural
from ..toasts import open_in_file_manager, show_error_toast, show_info_toast, show_success_toast, show_warning_toast
from .ui_campaign_detail_widget import Ui_CampaignDetailWidget


class AudioImportControls(QObject):
    """Drives the import widgets of CampaignDetailWidget's view page from the AudioImportOrchestrator.

    The detail widget says which campaign is on show through set_campaign, and
    hands over dropped folders through scan_folders. Everything else, the
    watch button, options, progress, queue, conflicts and result toasts, lives here.
    """

    def __init__(self, ui: Ui_CampaignDetailWidget, audio_import: AudioImportOrchestrator, parent: QWidget) -> None:
        super().__init__(parent)
        self._ui = ui
        self._parent = parent
        self._audio_import = audio_import
        self._campaign: Campaign | None = None
        # The campaign dropped folders were scanned for, until foldersScanned answers
        self._scanning_for: Campaign | None = None

        ui.watch_button.clicked.connect(self._on_watch_clicked)
        ui.overwrite_check.stateChanged.connect(self._on_options_changed)
        ui.clear_check.stateChanged.connect(self._on_options_changed)
        audio_import.stateChanged.connect(self._apply_state)
        audio_import.progress.connect(self._on_progress)
        audio_import.cardFinished.connect(self._on_card_finished)
        audio_import.conflictDetected.connect(self._on_conflict_detected)
        audio_import.queueChanged.connect(self._on_queue_changed)
        audio_import.foldersScanned.connect(self._on_folders_scanned)
        self._apply_state()

    def set_campaign(self, campaign: Campaign | None) -> None:
        """The campaign whose view page is on show, None while no view page is."""
        self._campaign = campaign
        self._apply_state()

    @property
    def running(self) -> bool:
        return self._audio_import.state is not ImportState.IDLE

    def accepts_folders(self) -> bool:
        return self._campaign is not None and not self.running

    def scan_folders(self, paths: list[Path]) -> None:
        """Look for cards in dropped folders. The import dialog follows once the scan answers."""
        if not self.accepts_folders():
            return
        self._scanning_for = self._campaign
        self._audio_import.scan_folders(tuple(paths))

    def _on_watch_clicked(self) -> None:
        if self.running:
            self._audio_import.stop()
            return
        if self._campaign is None:
            return
        self._on_options_changed()
        if not self._audio_import.start_watching(self._campaign):
            self._apply_state()  # undo the button's own toggle

    @Slot(object, object)
    def _on_folders_scanned(self, cards: tuple[DetectedCard, ...], file_counts: tuple[int, ...]) -> None:
        campaign, self._scanning_for = self._scanning_for, None
        # The user may have moved on while the scan ran
        if campaign is None or self._campaign is None or campaign.name != self._campaign.name:
            return
        if self.running:
            return
        if not cards:
            show_info_toast(
                self._parent.window(), "Import from folder", "No importable audio files were found in that folder."
            )
            return
        dialog = FolderImportDialog(list(cards), list(file_counts), self._parent)
        if dialog.exec() == QDialog.DialogCode.Rejected:
            return
        self._audio_import.set_options(self._ui.overwrite_check.isChecked(), dialog.clear_after())
        self._audio_import.start_folder_import(campaign, tuple(dialog.result_cards()))

    def _on_options_changed(self) -> None:
        self._audio_import.set_options(self._ui.overwrite_check.isChecked(), self._ui.clear_check.isChecked())

    @Slot(object)
    def _on_progress(self, snap: ImportProgress) -> None:
        self._ui.card_name_label.setText(snap.card.name)
        self._ui.progress_bar.setRange(0, snap.files_total or 1)
        self._ui.progress_bar.setValue(snap.files_done)
        self._ui.files_label.setText(f"{snap.files_done} / {snap.files_total} files")
        if snap.elapsed > 1 and snap.files_done > 0:
            remaining = snap.elapsed / snap.files_done * (snap.files_total - snap.files_done)
            mins, secs = divmod(int(remaining), 60)
            self._ui.eta_label.setText(f"{mins}m {secs:02d}s" if mins else f"{secs}s")
        else:
            self._ui.eta_label.clear()

    @Slot(object)
    def _on_card_finished(self, result: CardImportResult) -> None:
        toast_import_result(self._parent.window(), result)

    @Slot(object, object)
    def _on_conflict_detected(self, _card: DetectedCard, report: ConflictReport) -> None:
        dialog = ImportConflictDialog(list(report.conflicts), self._parent)
        if dialog.exec() == QDialog.DialogCode.Rejected:
            self._audio_import.skip_card()
            return
        self._audio_import.resolve_conflict(dialog.result_resolutions())

    @Slot(object)
    def _on_queue_changed(self, pending: tuple[DetectedCard, ...]) -> None:
        if not pending:
            self._ui.queue_label.clear()
            return
        names = ", ".join(c.name for c in pending[:6])
        if len(pending) > 6:
            names += f", +{len(pending) - 6} more"
        # "Next in queue" for one card, so a multi-slot reader's queue reads at a glance
        if len(pending) == 1:
            self._ui.queue_label.setText(f"Next in queue: {names}")
        else:
            self._ui.queue_label.setText(f"{len(pending)} cards queued: {names}")

    @Slot()
    def _apply_state(self) -> None:
        ui = self._ui
        state = self._audio_import.state
        running = state is not ImportState.IDLE
        folder = running and self._audio_import.source is ImportSource.FOLDER
        copying = state is ImportState.COPYING

        # watch_button doubles as the folder import's cancel control (there is
        # no dedicated button for that), so it must stay enabled while a
        # folder import is running rather than being disabled by it.
        ui.watch_button.setEnabled(self._campaign is not None or running)
        if folder:
            ui.watch_button.setText("Cancel Folder Import")
        elif running:
            ui.watch_button.setText("Stop SD import")
        else:
            ui.watch_button.setText("Start SD import")
        ui.watch_button.setChecked(running)

        ui.overwrite_check.setEnabled(not copying)
        ui.clear_check.setEnabled(not copying)
        for w in (ui.card_name_label, ui.progress_bar, ui.files_label, ui.eta_label):
            w.setVisible(copying)
        if folder:
            hint = "Importing ARU data from folder:"
        elif running:
            hint = "Once all imports are finished, stop the SD import to prevent unintended copies."
        else:
            hint = (
                "Start the SD import to copy audio files when a card is inserted, "
                "or drag a folder onto this panel to import from your hard drive."
            )
        ui.import_hint_label.setText(hint)


def toast_import_result(parent: QWidget, result: CardImportResult) -> None:
    """Report one card's import outcome."""
    name = result.card.name
    copied = plural(result.files_copied, "file")
    dest = result.dest_dir
    links = [("Show in file manager", lambda: open_in_file_manager(dest))] if dest is not None else []
    if result.cancelled:
        show_info_toast(parent, "Import cancelled", f"{name}: copied {copied} before cancelling.", links=links)
    elif result.error:
        title = "Import incomplete" if result.files_copied else "Import failed"
        show_error_toast(parent, title, f"{name}: copied {copied}. First error: {result.error}")
    else:
        text = f"{name}: copied {copied} ({format_bytes(result.bytes_copied)})"
        if result.files_skipped:
            text += f", skipped {result.files_skipped:,} already imported"
        if result.files_empty:
            text += f", left out {plural(result.files_empty, 'empty recording')} without audio"
        if result.warnings:
            more = len(result.warnings) - 1
            text += f". {result.warnings[0]}" + (f" (and {more:,} more, see the log)" if more else "")
        if result.warnings or result.files_empty:
            show_warning_toast(parent, "Import finished with warnings", text + ".", links=links)
        else:
            show_success_toast(parent, "Import finished", text + ".", links=links)
