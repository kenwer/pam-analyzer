"""pytest-qt smoke tests for the Campaigns panel."""

import dataclasses
import os
import time
import unicodedata
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDropEvent, QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from pam_analyzer.domain import Campaign, FilterMode, LatLon, ProjectSettings
from pam_analyzer.domain.audio_import import DetectedCard
from pam_analyzer.domain.species_filter import species_list_lines
from pam_analyzer.orchestrators import ImportState
from pam_analyzer.runtime import TaskScope
from pam_analyzer.session import InventoryStore, Project, inventory_store
from pam_analyzer.ui import list_files
from pam_analyzer.ui.panels.campaigns_panel import (
    CampaignSortOrder,
    CampaignsPanel,
)
from pam_analyzer.ui.text import SIZE_PENDING
from tests.conftest import FakeScanner, ImporterUntilCancelled, wait_until_cancelled
from tests.ui.conftest import make_campaigns_panel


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
def state(services, project_with_campaign) -> Project:
    return services.project


def _wait_campaign_files(qtbot, inventory: InventoryStore, name: str, count: int) -> None:
    """Wait for an async refresh to land a campaign with the expected file count.

    refresh_audio rebuilds off the UI thread and hands back the size-less
    tree first, so the file count (which the structure walk already knows) is visible
    before per-file sizes resolve. Every assertion here is structure-level, so waiting
    on the count is enough."""
    qtbot.waitUntil(
        lambda: (inv := inventory.audio.for_campaign(name)) is not None
        and inv.file_count == count,
        timeout=2000,
    )


def _rediscover(panel: CampaignsPanel) -> None:
    """Pick up campaign folders a test made behind the model's back, as a project load would."""
    model = panel._campaigns
    assert model.folder is not None
    model.reset(Campaign.discover(model.folder), model.folder)


def _names(panel: CampaignsPanel) -> list[str]:
    return [panel._model.index(r, 0).data() for r in range(panel._model.rowCount())]


def _index_of(panel: CampaignsPanel, name: str):
    return next(panel._model.index(r, 0) for r in range(panel._model.rowCount()) if panel._model.index(r, 0).data() == name)


@pytest.fixture
def panel(qtbot, services, state: Project, project_with_campaign, load_project) -> CampaignsPanel:
    proj, _ = project_with_campaign
    p = make_campaigns_panel(services)
    qtbot.addWidget(p)
    load_project(proj.folder)
    return p


def test_panel_shows_empty_on_no_project(qtbot, services):
    p = make_campaigns_panel(services)
    qtbot.addWidget(p)
    assert p._detail.ui.stack.currentWidget() is p._detail.ui.empty_page


def test_panel_populates_list_on_project_load(panel: CampaignsPanel):
    assert panel._model.rowCount() == 1
    assert _names(panel) == ["alpha"]


def test_selecting_campaign_opens_view_page(qtbot, panel: CampaignsPanel):
    """Default landing after selecting a campaign is the view page, not the form."""
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    assert panel._detail.ui.view_name_label.text() == "alpha"
    # Filter summary should describe the location-mode campaign.
    assert "Location" in panel._detail.ui.view_filter_label.text()


def _sizes_until_cancelled(inventory, is_cancelled):
    wait_until_cancelled(is_cancelled)
    return inventory


def test_selecting_campaign_with_pending_sizes_does_not_crash(
    qtbot, services, project_with_campaign, load_project, monkeypatch
):
    """Opening a project applies a size-less inventory (total_bytes None) until
    the InventoryStore's size pass finishes. Selecting a campaign with
    audio in that window must render the size placeholder, not crash on
    format_bytes(None).

    The size pass blocks until cancelled, so the pending window is
    deterministic instead of racing the real task.
    """
    proj, campaign = project_with_campaign
    card = campaign.folder / "MSD-TEST" / "week_01"
    card.mkdir(parents=True)
    (card / "20240101_120000.WAV").write_bytes(b"\x00" * 2048)

    monkeypatch.setattr(inventory_store, "resolve_audio_sizes", _sizes_until_cancelled)
    panel = make_campaigns_panel(services)
    qtbot.addWidget(panel)
    load_project(proj.folder)  # structure-only pass: sizes stay pending
    assert panel._inventory.audio.sizes_pending is True

    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )

    text = panel._detail.ui.inventory_label.text()
    assert "1 file " in text  # count renders immediately
    assert SIZE_PENDING in text  # summary shows the pending placeholder, not bytes


def test_edit_button_switches_to_form(qtbot, panel: CampaignsPanel):
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel._detail.ui.view_edit_button.click()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.form_page
    assert panel._detail.ui.name_edit.text() == "alpha"


def test_form_cancel_returns_to_view_when_editing(qtbot, panel: CampaignsPanel):
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel._detail.ui.view_edit_button.click()
    panel._detail.ui.cancel_button.click()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page


def test_inventory_tree_reflects_imported_files(
    qtbot, panel: CampaignsPanel, state: Project, project_with_campaign
):
    """The inventory tree on the view page should populate from disk content."""
    _proj, campaign = project_with_campaign

    # Drop some files into the campaign folder, then ask the inventory to rescan.
    card = campaign.folder / "MSD-TEST"
    (card / "week_01").mkdir(parents=True)
    (card / "week_01" / "20240101_120000.WAV").write_bytes(b"\x00" * 2048)
    (card / "week_01" / "20240102_120000.WAV").write_bytes(b"\x00" * 1024)
    panel._inventory.refresh_audio()
    _wait_campaign_files(qtbot, panel._inventory, "alpha", 2)

    # Select the campaign so the detail lands on the view page.
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )

    model = panel._detail._inventory_model
    assert model.rowCount() == 1  # one card
    card_item = model.item(0, 0)
    assert card_item.text() == "MSD-TEST"
    # One week under the card. Under that week, two files.
    assert card_item.rowCount() == 1
    assert card_item.child(0, 0).text() == "Week 01"
    assert card_item.child(0, 0).rowCount() == 2

    # Headline label mentions file count and ARU count.
    text = panel._detail.ui.inventory_label.text()
    assert "2" in text
    assert "ARU" in text


def test_watch_button_lives_on_view_page(qtbot, panel: CampaignsPanel):
    """After step 3 the import controls moved into the campaign view."""
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    # _watch_button lives on the view page, isEnabled is the right check
    # because isVisible is False until the parent widget is show()n.
    assert panel._detail.ui.watch_button.isEnabled()
    assert panel._audio_import.state is ImportState.IDLE


def test_starting_watch_begins_the_activity_and_renders_the_watching_state(
    qtbot, panel: CampaignsPanel, services
):
    """The activity locks the tabs and gives MainWindow its persistent status."""
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel._detail.ui.watch_button.click()
    assert panel._audio_import.state is ImportState.WATCHING
    assert panel._audio_import.campaign_name == "alpha"
    assert services.tasks.exclusive_activity == "SD-card watcher"
    assert panel._detail.ui.watch_button.text() == "Stop SD import"
    assert panel._detail.ui.watch_button.isChecked()

    panel._detail.ui.watch_button.click()
    assert services.tasks.exclusive_activity == ""
    assert not panel._detail.ui.watch_button.isChecked()


def test_starting_watch_is_refused_while_another_exclusive_activity_runs(
    qtbot, panel: CampaignsPanel, services
):
    infos: list[str] = []
    services.notifier.info.connect(lambda _title, text: infos.append(text))
    activity = services.tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert activity is not None
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page, timeout=1000)

    panel._detail.ui.watch_button.click()

    assert infos == ["Cannot start the SD-card watcher while the analysis is running."]
    assert panel._audio_import.state is ImportState.IDLE
    assert not panel._detail.ui.watch_button.isChecked()
    activity.end()


@pytest.mark.parametrize("audio_importer", [ImporterUntilCancelled], indirect=True)
def test_queue_label_shows_pending_cards(
    qtbot, panel: CampaignsPanel, sd_scanner: FakeScanner, project_with_campaign, tmp_path: Path, services
):
    """A multi-slot reader (cards inserted at once) should surface the queue."""

    # Prepare three card folders so the scanner can offer them all in one scan.
    cards = []
    for name in ("MSD-A", "MSD-B", "MSD-C"):
        card_dir = tmp_path / name
        card_dir.mkdir()
        (card_dir / "20240101_120000.WAV").write_bytes(b"\x00" * 16)
        cards.append(DetectedCard(name=name, mountpoint=card_dir, device=f"/dev/{name}"))
    sd_scanner.cards = cards

    # Land on the view page for 'alpha' and start watching.
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel._detail.ui.watch_button.click()

    # Drive one poll. The first card pops and starts listing, leaving two behind in the queue.
    audio_import = panel._audio_import
    audio_import._poll_timer.stop()
    audio_import._on_poll()

    qtbot.waitUntil(lambda: len(audio_import.queue) == 2, timeout=1000)
    text = panel._detail.ui.queue_label.text()
    assert "2 cards queued" in text
    # Both pending card names should appear in the label.
    assert "MSD-B" in text
    assert "MSD-C" in text

    audio_import.stop()
    # The stopped card's return must not start the next queued card.
    qtbot.waitUntil(lambda: audio_import._task is None)
    assert [c.name for c in audio_import.queue] == ["MSD-B", "MSD-C"]
    # The task's result arrives before its pool thread stops counting it
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0)


def test_campaign_switch_while_watching_prompts(
    qtbot, panel: CampaignsPanel, project_with_campaign, monkeypatch
):
    """Selecting a different campaign while a watch is active asks the user."""
    # Add a second campaign so a switch is possible.
    proj, _ = project_with_campaign
    second = Campaign(
        name="beta",
        folder=proj.folder / "beta",
        species_filter_mode=FilterMode.LOCATION,
        location=LatLon(50.0, 8.0),
    )
    second.create()
    _rediscover(panel)

    # Select 'alpha' and start watching.
    alpha_idx = _index_of(panel, "alpha")
    panel.ui.campaign_list.setCurrentIndex(alpha_idx)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel._detail.ui.watch_button.click()
    assert panel._audio_import.state is ImportState.WATCHING

    # User declines to switch -> selection should revert to alpha.
    monkeypatch.setattr(panel, "_confirm_stop_import", lambda: False)
    beta_idx = _index_of(panel, "beta")
    panel.ui.campaign_list.setCurrentIndex(beta_idx)
    current_name = panel.ui.campaign_list.currentIndex().data()
    assert current_name == "alpha"
    assert panel._audio_import.state is ImportState.WATCHING

    # Now accept the switch -> selection moves, watch stops.
    monkeypatch.setattr(panel, "_confirm_stop_import", lambda: True)
    panel.ui.campaign_list.setCurrentIndex(beta_idx)
    current_name = panel.ui.campaign_list.currentIndex().data()
    assert current_name == "beta"
    assert panel._audio_import.state is ImportState.IDLE


def test_the_switch_prompt_names_the_campaign_being_imported_into(
    qtbot, panel: CampaignsPanel, monkeypatch
):
    panel.ui.campaign_list.setCurrentIndex(_index_of(panel, "alpha"))
    panel._detail.ui.watch_button.click()
    texts: list[str] = []

    def decline(box: QMessageBox) -> int:
        texts.append(box.text())
        return 0

    monkeypatch.setattr(QMessageBox, "exec", decline)

    panel.ui.new_button.click()

    assert texts == ['An audio import into "alpha" is running. Switching campaigns will stop it.']
    assert panel._audio_import.state is ImportState.WATCHING
    panel._audio_import.stop()


def test_reselecting_the_campaign_being_imported_into_does_not_prompt(
    qtbot, panel: CampaignsPanel, monkeypatch
):
    panel.ui.campaign_list.setCurrentIndex(_index_of(panel, "alpha"))
    panel._detail.ui.watch_button.click()
    asked: list[bool] = []
    monkeypatch.setattr(panel, "_confirm_stop_import", lambda: asked.append(True) or False)

    panel.ui.campaign_list.clearSelection()
    panel.ui.campaign_list.setCurrentIndex(_index_of(panel, "alpha"))

    assert asked == []
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page
    assert panel._detail.ui.watch_button.text() == "Stop SD import"
    panel._audio_import.stop()


def _add_campaign(proj: ProjectSettings, name: str) -> Campaign:
    campaign = Campaign(
        name=name,
        folder=proj.folder / name,
        species_filter_mode=FilterMode.LOCATION,
        location=LatLon(50.0, 8.0),
    )
    campaign.create()
    return campaign


def test_default_sort_order_is_name_ascending(panel: CampaignsPanel, project_with_campaign):
    """A fresh AppSettings store (no persisted choice) should default to A-Z, not mtime."""
    proj, _ = project_with_campaign
    _add_campaign(proj, "zulu")
    _rediscover(panel)
    names = _names(panel)
    assert names == ["alpha", "zulu"]


def test_sort_by_date_modified(panel: CampaignsPanel, project_with_campaign):
    """Date-modified order reflects folder mtime, independent of the name sort."""
    proj, alpha = project_with_campaign
    zulu = _add_campaign(proj, "zulu")

    # Give 'zulu' an older mtime than 'alpha' so it sorts last despite its name.
    now = time.time()
    os.utime(alpha.folder, (now, now))
    os.utime(zulu.folder, (now - 100, now - 100))
    _rediscover(panel)

    panel._set_sort_order(CampaignSortOrder.DATE_MODIFIED_DESC)
    names = _names(panel)
    assert names == ["alpha", "zulu"]

    panel._set_sort_order(CampaignSortOrder.DATE_MODIFIED_ASC)
    names = _names(panel)
    assert names == ["zulu", "alpha"]


def test_sort_order_preserves_selection(panel: CampaignsPanel, project_with_campaign):
    proj, _ = project_with_campaign
    _add_campaign(proj, "zulu")
    _rediscover(panel)
    panel.ui.campaign_list.setCurrentIndex(_index_of(panel, "zulu"))

    panel._set_sort_order(CampaignSortOrder.NAME_DESC)

    assert panel.ui.campaign_list.currentIndex().data() == "zulu"


def test_context_menu_offers_new_campaign_without_selection(panel: CampaignsPanel):
    captured = {}

    def close_popup():
        popup = QApplication.activePopupWidget()
        if popup is not None:
            captured["actions"] = [a.text() for a in popup.actions()]
            popup.close()

    panel.ui.campaign_list.clearSelection()
    QTimer.singleShot(0, close_popup)
    panel._on_context_menu(QPoint(0, 0))

    assert "New Campaign…" in captured["actions"]


def test_context_menu_new_campaign_action_triggers_on_new(
    panel: CampaignsPanel, project_with_campaign, monkeypatch
):
    called = []
    monkeypatch.setattr(panel, "_on_new", lambda: called.append(True))
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)

    captured = {}

    def trigger_new_campaign():
        popup = QApplication.activePopupWidget()
        if popup is None:
            return
        captured["actions"] = [a.text() for a in popup.actions()]
        for action in popup.actions():
            if action.text() == "New Campaign…":
                action.trigger()
        popup.close()

    QTimer.singleShot(0, trigger_new_campaign)
    panel._on_context_menu(panel.ui.campaign_list.visualRect(index).center())

    assert "New Campaign…" in captured["actions"]
    assert called == [True]


def test_open_campaign_folder_opens_it_in_the_file_manager(
    panel: CampaignsPanel, project_with_campaign, monkeypatch
):
    _, campaign = project_with_campaign
    opened = []
    monkeypatch.setattr("pam_analyzer.ui.panels.campaigns_panel.open_in_file_manager", opened.append)
    panel._open_campaign_folder(campaign)
    assert opened == [campaign.folder]


def test_inventory_clears_when_project_switches(
    qtbot, panel: CampaignsPanel, state: Project, project_with_campaign, tmp_path: Path,
    load_project,
):
    _proj, campaign = project_with_campaign
    (campaign.folder / "MSD-X" / "week_01").mkdir(parents=True)
    (campaign.folder / "MSD-X" / "week_01" / "a.WAV").write_bytes(b"\x00" * 16)
    panel._inventory.refresh_audio()
    _wait_campaign_files(qtbot, panel._inventory, "alpha", 1)

    other = ProjectSettings(folder=tmp_path / "other")
    other.save()
    load_project(other.folder)

    assert panel._inventory.audio.campaigns == ()


def test_new_button_shows_form_and_disables_while_editing(qtbot, panel: CampaignsPanel):
    panel.ui.new_button.click()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.form_page
    assert panel._detail.ui.name_edit.text() == ""
    assert not panel.ui.new_button.isEnabled()


def test_project_close_clears_list(panel: CampaignsPanel):
    panel._project.close()
    assert panel._model.rowCount() == 0
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_create_campaign_appears_in_list(qtbot, panel: CampaignsPanel, project_with_campaign):
    panel.ui.new_button.click()
    panel._detail.ui.name_edit.setText("beta")
    panel._detail.ui.location_picker.lat_spin.setValue(48.52)
    assert panel._detail.ui.save_button.isEnabled()
    panel._detail.ui.save_button.click()
    qtbot.waitUntil(lambda: panel._model.rowCount() == 2, timeout=2000)
    names = _names(panel)
    assert "beta" in names


def test_create_campaign_with_nfd_folder_name_closes_form(
    qtbot, panel: CampaignsPanel, monkeypatch
):
    """HFS+ style drives hand back NFD-normalized folder names. The typed NFC
    name must still match so the form closes and the new campaign is shown."""
    real_discover = Campaign.discover  # bound classmethod

    def nfd_discover(cls, folder):
        return [
            dataclasses.replace(c, name=unicodedata.normalize("NFD", c.name))
            for c in real_discover(folder)
        ]

    monkeypatch.setattr(Campaign, "discover", classmethod(nfd_discover))

    panel.ui.new_button.click()
    panel._detail.ui.name_edit.setText("S\u00fcd")  # NFC, single u-umlaut codepoint
    panel._detail.ui.location_picker.lat_spin.setValue(48.52)
    assert panel._detail.ui.save_button.isEnabled()
    panel._detail.ui.save_button.click()

    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page
    shown = unicodedata.normalize("NFC", panel._detail.ui.view_name_label.text())
    assert shown == "S\u00fcd"


def test_create_campaign_falls_back_to_overview_when_name_mangled(
    qtbot, panel: CampaignsPanel, monkeypatch
):
    """Even if the filesystem mangles the folder name beyond a normalization
    difference, the form must close instead of trapping the user in a state
    where the next Save reports "already exists"."""
    real_discover = Campaign.discover  # bound classmethod

    def mangling_discover(cls, folder):
        return [
            dataclasses.replace(c, name="BETA-mangled") if c.name == "beta" else c
            for c in real_discover(folder)
        ]

    monkeypatch.setattr(Campaign, "discover", classmethod(mangling_discover))

    panel.ui.new_button.click()
    panel._detail.ui.name_edit.setText("beta")
    panel._detail.ui.location_picker.lat_spin.setValue(48.52)
    panel._detail.ui.save_button.click()

    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page
    assert panel.ui.new_button.isEnabled()
    assert panel.ui.campaign_list.isEnabled()


def test_rename_rejects_windows_hostile_name(
    panel: CampaignsPanel, project_with_campaign, monkeypatch
):
    """The rename dialog applies the same name policy as the creation form."""
    _, campaign = project_with_campaign
    monkeypatch.setattr(
        QInputDialog, "getText", staticmethod(lambda *a, **k: ("Site A.", True))
    )
    warnings = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(a))
    )

    panel._rename_campaign(campaign)

    assert len(warnings) == 1
    assert campaign.folder.exists()  # folder untouched


def test_rename_campaign_rekeys_audio_inventory(
    qtbot, services, state: Project, project_with_campaign, load_project
):
    """Renaming rebuilds the audio inventory, not just the campaign list.

    The inventory is keyed by campaign name, so a rename that refreshed only
    the list would strand the renamed campaign's file count under its old name
    (the same class of stale-count bug as a delete or create). Guards that
    a rename's row change reaches the audio inventory refresh. The rebuild is
    async, and it replaces the inventory whole, so once "beta" appears "alpha" is
    already gone.
    """
    _proj, campaign = project_with_campaign
    (campaign.folder / "20240101_120000.WAV").write_bytes(b"\x00" * 2048)
    load_project(_proj.folder)
    assert services.project.inventory.audio.for_campaign("alpha") is not None

    services.project.campaigns.rename(campaign, "beta")

    qtbot.waitUntil(
        lambda: services.project.inventory.audio.for_campaign("beta") is not None, timeout=2000
    )
    assert services.project.inventory.audio.for_campaign("alpha") is None


def test_duplicate_name_check_ignores_unicode_normalization(panel: CampaignsPanel):
    """Typing the NFC spelling of an existing NFD-named campaign is a duplicate."""
    nfd_name = unicodedata.normalize("NFD", "S\u00fcd")
    folder = panel._campaigns.folder
    assert folder is not None
    panel._campaigns.reset([Campaign(nfd_name, folder / nfd_name)], folder)
    panel._detail.open_new()
    panel._detail.ui.name_edit.setText("S\u00fcd")
    assert panel._detail._is_valid() is False


def test_delete_confirm_page_shows_the_inventory_count_and_size(
    qtbot, panel: CampaignsPanel, project_with_campaign
):
    _, campaign = project_with_campaign
    week = campaign.folder / "MSD-TEST" / "week_01"
    week.mkdir(parents=True)
    (week / "20240101_120000.WAV").write_bytes(b"\x00" * 2048)
    panel._inventory.refresh_audio()
    qtbot.waitUntil(lambda: (inv := panel._inventory.audio.for_campaign("alpha")) is not None and inv.total_bytes == 2048)

    panel._show_delete_confirm(campaign)

    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.confirm_page
    assert panel._detail.ui.confirm_label.text() == (
        'Move campaign "alpha" to the Trash?\nThe Trash keeps its 1 audio file (2.0 KB) until you empty it.'
    )


def _warnings(monkeypatch) -> list[str]:
    """Record the text of every warning box instead of showing it."""
    texts: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda _p, _title, text, *a, **k: texts.append(text)))
    return texts


def _answer_permanent_delete(panel: CampaignsPanel, monkeypatch, answer: bool) -> list[str]:
    """Answer the permanent delete question with answer, and return the names it was asked about."""
    asked: list[str] = []
    monkeypatch.setattr(panel, "_confirm_permanent_delete", lambda c: asked.append(c.name) or answer)
    return asked


def test_deleting_moves_the_campaign_to_the_trash_without_asking_again(
    panel: CampaignsPanel, project_with_campaign, trashed: list[Path], monkeypatch
):
    _, campaign = project_with_campaign
    asked = _answer_permanent_delete(panel, monkeypatch, True)
    warnings = _warnings(monkeypatch)
    panel._show_delete_confirm(campaign)
    # Without audio the question names only the campaign
    assert panel._detail.ui.confirm_label.text() == 'Move campaign "alpha" to the Trash?'

    panel._on_delete_requested(campaign)

    assert trashed == [campaign.folder]
    assert asked == []
    assert warnings == []
    assert _names(panel) == []


def test_cancelling_the_permanent_delete_keeps_a_campaign_the_trash_refused(
    panel: CampaignsPanel, project_with_campaign, no_trash: None, monkeypatch
):
    _, campaign = project_with_campaign
    asked = _answer_permanent_delete(panel, monkeypatch, False)
    panel._show_delete_confirm(campaign)

    panel._on_delete_requested(campaign)

    assert asked == ["alpha"]
    assert campaign.folder.exists()
    assert _names(panel) == ["alpha"]
    assert panel._detail.ui.stack.currentWidget() is not panel._detail.ui.confirm_page


def test_confirming_the_permanent_delete_removes_a_campaign_the_trash_refused(
    panel: CampaignsPanel, project_with_campaign, no_trash: None, monkeypatch
):
    _, campaign = project_with_campaign
    asked = _answer_permanent_delete(panel, monkeypatch, True)

    panel._on_delete_requested(campaign)

    assert asked == ["alpha"]
    assert not campaign.folder.exists()
    assert _names(panel) == []


def test_a_failed_permanent_delete_is_reported_and_leaves_the_confirm_page(
    panel: CampaignsPanel, project_with_campaign, no_trash: None, monkeypatch
):
    _, campaign = project_with_campaign

    def delete_in_use(self: Campaign) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(Campaign, "delete", delete_in_use)
    _answer_permanent_delete(panel, monkeypatch, True)
    warnings = _warnings(monkeypatch)
    panel._show_delete_confirm(campaign)

    panel._on_delete_requested(campaign)

    assert len(warnings) == 1
    assert "in use" in warnings[0]
    assert panel._detail.ui.stack.currentWidget() is not panel._detail.ui.confirm_page
    assert _names(panel) == ["alpha"]


def test_a_save_that_fails_after_the_rename_closes_the_form_on_the_renamed_campaign(
    panel: CampaignsPanel, project_with_campaign, monkeypatch
):
    _, campaign = project_with_campaign
    original_save = Campaign.save

    def locked_save(self: Campaign) -> None:
        raise PermissionError("locked by a sync client")

    monkeypatch.setattr(Campaign, "save", locked_save)
    warnings: list[tuple] = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(a)))
    panel._open_edit(campaign)

    panel._on_update_requested(campaign, "gamma", FilterMode.LIST, None, "", "")

    assert len(warnings) == 1
    assert "gamma" in warnings[0][2]
    assert _names(panel) == ["gamma"]
    selected = panel._selected_campaign()
    assert selected is not None and selected.name == "gamma"
    assert panel._detail.is_showing_view()

    # The next edit starts from the renamed campaign, so it saves
    monkeypatch.setattr(Campaign, "save", original_save)
    panel._on_update_requested(selected, "gamma", FilterMode.LIST, None, "Erithacus rubecula", "")
    assert len(warnings) == 1


# empty-state overview


def test_overview_lists_campaign_and_its_arus(
    qtbot, panel: CampaignsPanel, state: Project, project_with_campaign
):
    """With nothing selected, the overview text lists each campaign and its ARUs."""
    _proj, campaign = project_with_campaign
    card = campaign.folder / "ARU-7"
    (card / "week_01").mkdir(parents=True)
    (card / "week_01" / "20240101_120000.WAV").write_bytes(b"\x00" * 2048)
    (card / "week_01" / "20240103_120000.WAV").write_bytes(b"\x00" * 1024)
    panel._inventory.refresh_audio()
    # The overview rebuild is debounced by one event-loop tick (see
    # CampaignsPanel._refresh_overview_if_visible) so a project load that
    # fires a model reset and audioChanged together only rebuilds
    # once instead of twice.
    qtbot.waitUntil(lambda: "ARU-7" in panel._detail.ui.overview_label.text(), timeout=1000)

    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page
    assert panel._detail.ui.overview_scroll.isVisibleTo(panel._detail)
    text = panel._detail.ui.overview_label.text()
    assert "alpha" in text
    assert "ARU-7" in text
    assert "2 files" in text
    assert "2024-01-01 to 01-03" in text  # date range


def test_deselecting_campaign_returns_to_overview(qtbot, panel: CampaignsPanel):
    """Clearing the list selection (current item unchanged) shows the overview."""
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel.ui.campaign_list.clearSelection()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_clicking_empty_space_deselects_and_shows_overview(qtbot, panel: CampaignsPanel):
    """Clicking below the items clears the selection and shows the overview."""
    lst = panel.ui.campaign_list
    idx = panel._model.index(0, 0)
    lst.show()
    QTest.mouseClick(lst.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, lst.visualRect(idx).center())
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    empty_pt = QPoint(lst.viewport().width() // 2, lst.viewport().height() - 8)
    assert not lst.indexAt(empty_pt).isValid()
    QTest.mouseClick(lst.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, empty_pt)
    assert not lst.selectionModel().hasSelection()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_cmd_click_deselect_returns_to_overview(qtbot, panel: CampaignsPanel):
    """A Ctrl/Cmd+click that deselects the current item returns to the overview.

    Such a click clears the selection (-> overview) but also emits `clicked`;
    _on_list_clicked must not re-open the view for the now-deselected item.
    """
    idx = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(idx)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel.ui.campaign_list.clearSelection()  # the deselection half of the click
    panel._on_list_clicked(idx)  # the stray clicked signal half
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_escape_returns_to_overview_from_details(qtbot, panel: CampaignsPanel):
    """Esc from the read-only details view returns to the overview."""
    index = panel._model.index(0, 0)
    panel.ui.campaign_list.setCurrentIndex(index)
    qtbot.waitUntil(
        lambda: panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page,
        timeout=1000,
    )
    panel._on_escape()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_escape_ignored_while_editing(qtbot, panel: CampaignsPanel):
    """Esc does nothing on the edit/create form (guarded by view-mode check)."""
    panel.ui.new_button.click()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.form_page
    panel._on_escape()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.form_page


def test_list_focus_keeps_overview(qtbot, panel: CampaignsPanel):
    """Focusing the list makes the first row current without selecting it, which must not open it."""
    panel.show()
    panel.activateWindow()
    panel.ui.campaign_list.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(lambda: panel.ui.campaign_list.currentIndex().isValid(), timeout=1000)
    assert not panel.ui.campaign_list.selectionModel().hasSelection()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_loading_another_project_shows_overview(
    qtbot, panel: CampaignsPanel, state: Project, load_project, tmp_path: Path
):
    """A project load lands on the overview even if a campaign of the previous project was open."""
    panel.ui.campaign_list.setCurrentIndex(panel._model.index(0, 0))
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page

    other = tmp_path / "other"
    other.mkdir()
    ProjectSettings(folder=other).save()
    _add_campaign(ProjectSettings(folder=other), "gamma")
    load_project(other)

    assert _names(panel)[0] == "gamma"
    assert not panel.ui.campaign_list.selectionModel().hasSelection()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page
    qtbot.waitUntil(lambda: "gamma" in panel._detail.ui.overview_label.text(), timeout=1000)


def test_overview_button_returns_to_overview(qtbot, panel: CampaignsPanel):
    panel.show()
    panel.ui.campaign_list.setCurrentIndex(panel._model.index(0, 0))
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.view_page
    QTest.mouseClick(panel.ui.overview_button, Qt.MouseButton.LeftButton)
    assert not panel.ui.campaign_list.selectionModel().hasSelection()
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.empty_page


def test_overview_button_ignored_while_editing(qtbot, panel: CampaignsPanel):
    panel.show()
    panel.ui.new_button.click()
    QTest.mouseClick(panel.ui.overview_button, Qt.MouseButton.LeftButton)
    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.form_page


def test_overview_includes_campaign_without_audio(panel: CampaignsPanel):
    """A campaign with no imported audio still appears, flagged as empty."""
    text = panel._detail.ui.overview_label.text()
    assert "alpha" in text
    assert "no audio imported" in text


def test_overview_empty_without_project(qtbot, services):
    """No project loaded means empty overview text and the fallback state."""
    p = make_campaigns_panel(services)
    qtbot.addWidget(p)
    assert p._detail.ui.overview_label.text() == ""
    assert not p._detail.ui.overview_scroll.isVisibleTo(p._detail)
    assert p._detail.ui.no_campaigns_label.isVisibleTo(p._detail)


def test_new_campaign_shortcut_leaves_ctrl_n_to_new_project(panel: CampaignsPanel):
    keys = [shortcut.key() for shortcut in panel.findChildren(QShortcut)]
    assert QKeySequence("Shift+Ctrl+N") in keys
    assert QKeySequence("Ctrl+N") not in keys


@pytest.mark.parametrize("key", [Qt.Key.Key_Delete, Qt.Key.Key_Backspace])
def test_delete_key_asks_to_delete_the_selected_campaign(qtbot, panel: CampaignsPanel, key):
    with qtbot.waitExposed(panel):
        panel.show()
    panel.activateWindow()
    panel.ui.campaign_list.setFocus()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is panel.ui.campaign_list)
    panel.ui.campaign_list.setCurrentIndex(panel._model.index(0, 0))

    qtbot.keyClick(panel.ui.campaign_list, key)

    assert panel._detail.ui.stack.currentWidget() is panel._detail.ui.confirm_page


def test_dropped_species_lists_in_the_windows_ansi_code_page_are_read(panel: CampaignsPanel, tmp_path: Path):
    """German Windows saves lists as ANSI unless told otherwise, so 'ä' is not UTF-8."""
    path = tmp_path / "arten.txt"
    path.write_bytes("Buteo buteo_Mäusebussard\n".encode("cp1252"))

    panel._detail._species_editor.add_file(path)
    _drop_on_must_have(panel, path)

    assert species_list_lines(panel._detail._species_editor.text()) == {"Buteo buteo_Mäusebussard"}
    assert panel._detail.ui.must_have_text.toPlainText() == "Buteo buteo_Mäusebussard\n"


def _drop_on_must_have(panel: CampaignsPanel, path: Path) -> None:
    mime = QMimeData()  # kept until the drop is handled, as the event does not own it
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    event = QDropEvent(
        QPointF(0, 0), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    panel._detail.ui.must_have_text.dropEvent(event)


def test_a_must_have_list_with_an_uppercase_suffix_can_be_dropped(panel: CampaignsPanel, tmp_path: Path):
    path = tmp_path / "LIST.TXT"
    path.write_text("Parus major\n", encoding="utf-8")

    _drop_on_must_have(panel, path)

    assert panel._detail.ui.must_have_text.toPlainText() == "Parus major\n"


def test_an_unreadable_must_have_list_says_so_and_keeps_the_text(panel: CampaignsPanel, tmp_path: Path, monkeypatch):
    toasts: list[str] = []
    monkeypatch.setattr(list_files, "show_error_toast", lambda _parent, _title, text: toasts.append(text))
    panel._detail.ui.must_have_text.setPlainText("Parus major")

    _drop_on_must_have(panel, tmp_path / "missing.txt")

    assert len(toasts) == 1 and toasts[0].startswith("missing.txt: ")
    assert panel._detail.ui.must_have_text.toPlainText() == "Parus major"


def test_a_species_list_of_only_comments_cannot_be_saved(panel: CampaignsPanel, tmp_path: Path):
    comments = tmp_path / "comments.txt"
    comments.write_text("# one scientific name per line\n", encoding="utf-8")
    species = tmp_path / "species.txt"
    species.write_text("Parus major\n", encoding="utf-8")
    panel._detail.open_new()
    panel._detail.ui.name_edit.setText("beta")
    panel._detail.ui.mode_list_radio.setChecked(True)

    panel._detail._species_editor.add_file(comments)
    assert not panel._detail.ui.save_button.isEnabled()

    panel._detail._species_editor.add_file(species)
    assert panel._detail.ui.save_button.isEnabled()
