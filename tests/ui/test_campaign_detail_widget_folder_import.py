"""End-to-end pytest-qt coverage for folder import via drag-and-drop: drives
the real dragEnterEvent/dropEvent handlers and the real FolderImportDialog,
and confirms files land in campaign_folder/<card>/week_NN/ exactly like an SD
import. There is no dedicated button. Dropping a folder onto the widget while
viewing a campaign is the only entry point.

FolderImportDialog's exec() is monkeypatched in every test: a real exec()
would block on a Qt event loop that nothing in an offscreen test session can
dismiss (QApplication.activeModalWidget() is not reliably populated under
QT_QPA_PLATFORM=offscreen, so a QTimer-based "click OK once the dialog
appears" approach can hang forever).
"""

from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QDialog, QWidget

from pam_analyzer.domain import Campaign, FilterMode, LatLon, ProjectSettings
from pam_analyzer.domain.audio_import import CardImportResult, DetectedCard
from pam_analyzer.orchestrators import ImportState
from pam_analyzer.ui.app_state import AppState
from pam_analyzer.ui.dialogs.folder_import_dialog import FolderImportDialog
from pam_analyzer.ui.panels.campaign_detail_widget import _toast_import_result
from pam_analyzer.ui.panels.campaigns_panel import CampaignsPanel
from pam_analyzer.ui.settings import AppSettings
from tests.conftest import FakeScanner, ImporterUntilCancelled

SR = 48_000
STAMP = "20260619_073000"  # parses to a recording time, so week bucketing is exercised


def _write_wav(path: Path) -> None:
    rng = np.random.default_rng(0)
    audio = rng.integers(-32768, 32767, size=SR // 4, dtype=np.int16)
    sf.write(path, audio, SR, subtype="PCM_16")


class _DropEvent(QDropEvent):
    """A QDropEvent that keeps its QMimeData alive.

    QDropEvent doesn't take Python ownership of the mime data, so without a
    kept reference it gets garbage collected once the event is built, and
    event.mimeData() then dereferences a dangling pointer (segfault) the
    moment dropEvent() calls it.
    """

    def __init__(self, mime: QMimeData) -> None:
        super().__init__(
            QPointF(0, 0),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.mime = mime


def _drop_event(paths: list[Path]) -> QDropEvent:
    """A QDropEvent carrying *paths* as local file URLs, for feeding straight
    into CampaignDetailWidget.dropEvent() without simulating a real mouse drag
    (real DnD simulation is flaky under pytest-qt/offscreen).
    """
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    return _DropEvent(mime)


@pytest.fixture
def project_with_campaign(tmp_path: Path) -> tuple[ProjectSettings, Campaign]:
    project_folder = tmp_path / "proj"
    project_folder.mkdir()
    campaign = Campaign(
        name="alpha",
        folder=project_folder / "alpha",
        species_filter_mode=FilterMode.LOCATION,
        location=LatLon(48.0, 11.0),
    )
    campaign.create()
    proj = ProjectSettings(folder=project_folder)
    proj.save()
    return proj, campaign


@pytest.fixture
def panel(qtbot, services, project_with_campaign, load_project) -> CampaignsPanel:
    proj, _ = project_with_campaign
    state = AppState(services.project.campaigns)
    p = CampaignsPanel(state, services.project, services.audio_import, AppSettings())
    qtbot.addWidget(p)
    load_project(state, proj.folder)
    return p


def _open_view_page(qtbot, panel: CampaignsPanel) -> None:
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page, timeout=1000
    )


def _drop(qtbot, panel: CampaignsPanel, paths: list[Path]) -> None:
    """Drop paths on the detail widget and wait for the folder scan, whose answer shows the dialog."""
    with qtbot.waitSignal(panel._audio_import.foldersScanned, timeout=5000):
        panel._detail.dropEvent(_drop_event(paths))


def _wait_idle(qtbot, panel: CampaignsPanel) -> None:
    qtbot.waitUntil(lambda: panel._audio_import.state is ImportState.IDLE, timeout=5000)


def test_import_hint_mentions_drag_and_drop(qtbot, panel: CampaignsPanel):
    _open_view_page(qtbot, panel)
    detail = panel._detail
    assert "drag a folder" in detail.ui.import_hint_label.text()


def test_single_card_folder_import_writes_week_folder(
    qtbot, panel: CampaignsPanel, project_with_campaign, sd_scanner: FakeScanner, tmp_path, monkeypatch
):
    _, campaign = project_with_campaign
    _open_view_page(qtbot, panel)

    source = tmp_path / "OldRecordings"
    source.mkdir()
    _write_wav(source / f"{STAMP}.WAV")

    # Auto-accept the confirmation dialog without editing names or opening a
    # real modal event loop (see module docstring for why).
    monkeypatch.setattr(FolderImportDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    _drop(qtbot, panel, [source])

    _wait_idle(qtbot, panel)

    dest = campaign.folder / "OldRecordings" / "week_23"  # birdnet_week(2026-06-19) == 23
    qtbot.waitUntil(lambda: dest.exists() and any(dest.iterdir()), timeout=5000)
    assert any(f.suffix == ".flac" for f in dest.iterdir())
    # The safety fix under test: a folder-sourced import must never eject.
    assert sd_scanner.ejected == []


def test_batch_subfolder_import_creates_one_card_per_subfolder(
    qtbot, panel: CampaignsPanel, project_with_campaign, sd_scanner: FakeScanner, tmp_path, monkeypatch
):
    """Dropping a folder with no audio at its root but two subfolders that each
    hold audio should import each subfolder as its own card (discover_folder_cards'
    batch branch), landing as two independent card folders under the campaign.
    """
    _, campaign = project_with_campaign
    _open_view_page(qtbot, panel)

    source = tmp_path / "OffloadedCards"
    source.mkdir()
    card_a = source / "CardA"
    card_a.mkdir()
    _write_wav(card_a / f"{STAMP}.WAV")
    card_b = source / "CardB"
    card_b.mkdir()
    _write_wav(card_b / f"{STAMP}.WAV")

    def fake_exec(self) -> QDialog.DialogCode:
        # Two rows are expected (one per subfolder). Leave names as proposed.
        assert self.ui.card_table.rowCount() == 2
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(FolderImportDialog, "exec", fake_exec)
    _drop(qtbot, panel, [source])

    _wait_idle(qtbot, panel)

    for name in ("CardA", "CardB"):
        dest = campaign.folder / name / "week_23"
        qtbot.waitUntil(lambda dest=dest: dest.exists() and any(dest.iterdir()), timeout=5000)
        assert any(f.suffix == ".flac" for f in dest.iterdir())
    assert sd_scanner.ejected == []


def test_dropping_multiple_folders_imports_each_as_its_own_card(
    qtbot, panel: CampaignsPanel, project_with_campaign, sd_scanner: FakeScanner, tmp_path, monkeypatch
):
    """Dropping two separate top-level folders at once (as opposed to one
    folder containing subfolders) must import each as its own card too --
    discover_folder_cards runs once per dropped root and the results
    concatenate, so this needs no dedicated batching logic of its own."""
    _, campaign = project_with_campaign
    _open_view_page(qtbot, panel)

    card_a = tmp_path / "MSD-11111"
    card_a.mkdir()
    _write_wav(card_a / f"{STAMP}.WAV")
    card_b = tmp_path / "MSD-22222"
    card_b.mkdir()
    _write_wav(card_b / f"{STAMP}.WAV")

    def fake_exec(self) -> QDialog.DialogCode:
        assert self.ui.card_table.rowCount() == 2
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(FolderImportDialog, "exec", fake_exec)
    _drop(qtbot, panel, [card_a, card_b])

    _wait_idle(qtbot, panel)

    for name in ("MSD-11111", "MSD-22222"):
        dest = campaign.folder / name / "week_23"
        qtbot.waitUntil(lambda dest=dest: dest.exists() and any(dest.iterdir()), timeout=5000)
    assert sd_scanner.ejected == []


def test_folder_import_deletes_source_when_clear_after_checked(
    qtbot, panel: CampaignsPanel, project_with_campaign, sd_scanner: FakeScanner, tmp_path, monkeypatch
):
    """clear_after is a checkbox inside FolderImportDialog itself (scoped to
    the batch being confirmed), not the SD-only clear_check next to
    watch_button, since 'clear card after copy' reads oddly for a folder."""
    _open_view_page(qtbot, panel)

    source = tmp_path / "OldRecordings"
    source.mkdir()
    src_file = source / f"{STAMP}.WAV"
    _write_wav(src_file)

    def fake_exec(self) -> QDialog.DialogCode:
        self.ui.clear_after_check.setChecked(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(FolderImportDialog, "exec", fake_exec)
    _drop(qtbot, panel, [source])

    _wait_idle(qtbot, panel)
    qtbot.waitUntil(lambda: not src_file.exists(), timeout=5000)


@pytest.mark.parametrize("audio_importer", [ImporterUntilCancelled], indirect=True)
def test_watch_button_becomes_cancel_during_folder_import(
    qtbot, panel: CampaignsPanel, audio_importer: ImporterUntilCancelled, tmp_path, monkeypatch
):
    """There is no dedicated folder-import button, so watch_button doubles as
    its cancel control: it relabels to 'Cancel Folder Import' and stays
    enabled (rather than being disabled, as it is while an SD watch runs)."""
    detail = panel._detail
    _open_view_page(qtbot, panel)

    source = tmp_path / "OldRecordings"
    source.mkdir()
    _write_wav(source / f"{STAMP}.WAV")

    monkeypatch.setattr(FolderImportDialog, "exec", lambda self: QDialog.DialogCode.Accepted)

    assert detail.ui.watch_button.text() == "Start SD import"
    assert detail.ui.watch_button.isEnabled()

    _drop(qtbot, panel, [source])
    qtbot.waitUntil(lambda: audio_importer.imported == ["OldRecordings"])
    assert detail.ui.watch_button.text() == "Cancel Folder Import"
    assert detail.ui.watch_button.isEnabled()

    detail.ui.watch_button.click()
    _wait_idle(qtbot, panel)
    assert detail.ui.watch_button.text() == "Start SD import"


def test_dropping_a_folder_without_audio_warns_once_the_scan_answers(
    qtbot, panel: CampaignsPanel, tmp_path, monkeypatch, toasts
):
    _open_view_page(qtbot, panel)
    empty = tmp_path / "Empty"
    empty.mkdir()
    opened: list[object] = []
    monkeypatch.setattr(FolderImportDialog, "exec", lambda self: opened.append(self) or QDialog.DialogCode.Rejected)

    _drop(qtbot, panel, [empty])

    assert opened == []
    assert [(kind, title) for kind, title, _text, _kwargs in toasts] == [("warning", "Import from folder")]
    assert panel._audio_import.state is ImportState.IDLE


def _card_result(
    tmp_path: Path,
    *,
    copied: int,
    skipped: int = 0,
    error: str = "",
    warnings: tuple[str, ...] = (),
    empty: int = 0,
) -> CardImportResult:
    return CardImportResult(
        card=DetectedCard(name="MSD-1", mountpoint=tmp_path, device=""),
        files_copied=copied,
        files_skipped=skipped,
        bytes_copied=copied * 2_000_000,
        elapsed=1.0,
        error=error,
        dest_dir=tmp_path if copied or skipped else None,
        warnings=warnings,
        files_empty=empty,
    )


def test_import_success_toast_links_to_the_destination(qtbot, tmp_path: Path, monkeypatch, toasts) -> None:
    opened: list[Path] = []
    monkeypatch.setattr("pam_analyzer.ui.panels.campaign_detail_widget.open_in_file_manager", opened.append)
    parent = QWidget()
    qtbot.addWidget(parent)
    _toast_import_result(parent, _card_result(tmp_path, copied=3, skipped=2))

    [(kind, _title, text, kwargs)] = toasts
    assert kind == "success"
    assert text == "MSD-1: copied 3 files (6.0 MB), skipped 2 already imported."
    dict(kwargs["links"])["Show in file manager"]()
    assert opened == [tmp_path]


def test_import_with_warnings_toasts_a_sticky_warning(qtbot, tmp_path: Path, toasts) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    warnings = ("a.WAV: GUANO time differs", "b.WAV: GUANO time differs", "c.WAV: GUANO time differs")
    _toast_import_result(parent, _card_result(tmp_path, copied=3, warnings=warnings))

    [(kind, title, text, kwargs)] = toasts
    assert (kind, title) == ("warning", "Import finished with warnings")
    assert text == "MSD-1: copied 3 files (6.0 MB). a.WAV: GUANO time differs (and 2 more, see the log)."
    assert kwargs["duration"] == 0
    assert "Show in file manager" in dict(kwargs["links"])


def test_import_with_empty_recordings_toasts_a_sticky_warning(qtbot, tmp_path: Path, toasts) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    _toast_import_result(parent, _card_result(tmp_path, copied=3, empty=2))

    [(kind, title, text, kwargs)] = toasts
    assert (kind, title) == ("warning", "Import finished with warnings")
    assert text == "MSD-1: copied 3 files (6.0 MB), left out 2 empty recordings without audio."
    assert kwargs["duration"] == 0


def test_import_cancel_toasts_a_warning(qtbot, tmp_path: Path, toasts) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    _toast_import_result(parent, _card_result(tmp_path, copied=1, error="Cancelled"))

    [(kind, title, text, _kwargs)] = toasts
    assert (kind, title) == ("warning", "Import cancelled")
    assert text == "MSD-1: copied 1 file before cancelling."


def test_import_error_toast_is_sticky(qtbot, tmp_path: Path, toasts) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    _toast_import_result(parent, _card_result(tmp_path, copied=0, error="card removed"))

    [(kind, title, text, kwargs)] = toasts
    assert (kind, title) == ("error", "Import failed")
    assert "card removed" in text
    assert kwargs["duration"] == 0
