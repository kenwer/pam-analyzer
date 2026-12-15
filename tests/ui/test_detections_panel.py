"""pytest-qt smoke tests for the Detections panel."""

import csv
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QItemSelectionModel, QModelIndex, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import (
    QAction,
    QColor,
    QImage,
    QKeySequence,
    QPainter,
    QPalette,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QLineEdit,
    QMenu,
    QProgressDialog,
    QPushButton,
    QStyle,
    QStyleOptionViewItem,
    QTabWidget,
    QWidget,
)

from pam_analyzer.domain import (
    BestDetections,
    Campaign,
    ColumnFilter,
    Detection,
    DetectionsView,
    FilterMode,
    LatLon,
    ProjectSettings,
    SortColumn,
    SpreadKey,
    TableViewState,
    VerifiedState,
    paths,
)
from pam_analyzer.domain import detection_store as detection_store_module
from pam_analyzer.domain.detection_schema import COLUMN_NAMES
from pam_analyzer.domain.filter_ops import FilterOp, default_op, label_for
from pam_analyzer.session import Project
from pam_analyzer.ui.detection_table import DetectionTable
from pam_analyzer.ui.models.detections_table_model import COLUMNS_BY_NAME, DetectionsTableModel
from pam_analyzer.ui.panels.detections_panel import DetectionsPanel
from pam_analyzer.ui.settings import AppSettings
from pam_analyzer.widgets.combo_delegate import ComboDelegate
from pam_analyzer.widgets.filter_popups import SetPopup
from pam_analyzer.widgets.spectrogram import SpectrogramWidget
from tests.conftest import DEFAULT_MODEL_KEY, FlakySave
from tests.ui.conftest import make_main_window


def _detection(panel: DetectionsPanel, row: int) -> Detection:
    detection = panel._model.detection_at(row)
    assert detection is not None
    return detection


def _visible(panel: DetectionsPanel) -> list[Detection]:
    return [_detection(panel, r) for r in range(panel._model.rowCount())]

_HEADERS = [
    "Campaign",
    "ARU",
    "Week",
    "Species",
    "Scientific_Name",
    "Confidence",
    "Start_Time",
    "End_Time",
    "Rank",
    "File",
    "Recording_Time",
    "Verified",
    "Corrected_Species",
    "Comment",
]


@pytest.fixture
def project(tmp_path: Path) -> ProjectSettings:
    project_folder = tmp_path / "proj"
    project_folder.mkdir()

    for name, aru in (("alpha", "MSD-1"), ("beta", "MSD-2")):
        folder = project_folder / name
        folder.mkdir()
        Campaign(
            name=name,
            folder=folder,
            species_filter_mode=FilterMode.LOCATION,
            location=LatLon(48.0, 11.0),
        ).save()
        csv_path = folder / f"detections-{DEFAULT_MODEL_KEY}.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(_HEADERS)
            for i in range(3):
                w.writerow(
                    [
                        name,
                        aru,
                        "24",
                        "Robin",
                        "Erithacus rubecula",
                        f"{0.5 + i * 0.1}",
                        f"{i * 3.0}",
                        f"{i * 3.0 + 3.0}",
                        str(i + 1),
                        "f.wav",
                        # Distinct date and time-of-day per row so the
                        # date/time filter tests can slice the rows.
                        f"2026-04-{25 + i:02d}T{4 + i:02d}:00:00",
                        "",
                        "",
                        "",
                    ]
                )

    proj = ProjectSettings(folder=project_folder)
    proj.save()
    return proj


@pytest.fixture
def panel(qtbot, services, project: ProjectSettings, load_project) -> DetectionsPanel:
    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    qtbot.addWidget(panel)
    load_project(project.folder)
    # DetectionsPanel coalesces its campaign reload onto a single-shot timer, so pump
    # the event loop once to let the detections load before the test inspects them.
    QCoreApplication.processEvents()
    return panel


def _read_detections(qtbot, panel: DetectionsPanel) -> None:
    """Read the CSVs again, as a finished analysis does, and wait for the store."""
    with qtbot.waitSignal(panel._project.review.storeChanged):
        panel._read_detections()


def _pick_campaign(panel: DetectionsPanel, name: str | None) -> None:
    """Pick a campaign, or All campaigns for None, as a user would from the combo's list."""
    combo = panel.ui.campaign_combo
    index = panel._campaigns.row_of(name)
    combo.setCurrentIndex(index)
    combo.activated.emit(index)


def _spread_to(combo: QComboBox, key: SpreadKey | None) -> None:
    """Pick the combo item for a spread key, as a user would from the list."""
    combo.setCurrentIndex(next(i for i in range(combo.count()) if combo.itemData(i) == key))


def _cap(panel: DetectionsPanel, n: int) -> None:
    """Set the Top N cap through the UI, 0 turning it off."""
    if n:
        panel.ui.best_box.ui.max_per_spin.setValue(n)
    panel.ui.best_box.setChecked(bool(n))


def test_panel_loads_detections_for_first_campaign(panel: DetectionsPanel) -> None:
    # "All campaigns" is selected by default, so 3 rows * 2 campaigns = 6.
    assert panel._model.rowCount() == 6
    assert panel.ui.campaign_combo.count() == 3  # All + alpha + beta
    assert panel.ui.info_label.text() == "6 detections"
    # Nothing narrows the rows, so the count line shows no later steps.
    assert panel.ui.filters_step_label.isHidden()
    assert panel.ui.clear_filters_button.isHidden()
    assert panel.ui.best_step_label.isHidden()
    assert panel.ui.clear_best_button.isHidden()
    # A single model run carries no breakdown (it would just repeat the count).
    assert panel.ui.breakdown_label.text() == ""


def test_info_label_breaks_down_counts_by_model(
    qtbot, panel: DetectionsPanel, project: ProjectSettings, monkeypatch
) -> None:
    """A campaign with two model runs shows a per-model total after the count."""
    # A campaign switch selects a row, which schedules a deferred audio prepare
    # that would try to open the dummy f.wav. Patch the presentation call it
    # ends up in (the timer is already bound to the real _do_prepare, so
    # patching that method wouldn't take). This test is about label text, not
    # playback.
    monkeypatch.setattr(panel.ui.detections_table, "_present", lambda *a, **k: None)

    # Alpha ends up with a current run plus a CSV from the retired Perch
    # model, which is what a campaign analyzed before the upgrade looks like.
    # The base fixture omits the Model column, so its rows would load as model
    # "" and show up as a third "unknown" group. Overwrite that same file with
    # one that names its model, matching what a real runner writes.
    _write_model_csv(
        project.folder / "alpha" / f"detections-{DEFAULT_MODEL_KEY}.csv", "alpha", "MSD-1", DEFAULT_MODEL_KEY, rows=3
    )
    _write_model_csv(project.folder / "alpha" / "detections-Perch-2.0.csv", "alpha", "MSD-1", "Perch-2.0", rows=2)

    # Read the rewritten CSVs, as a finished analysis does, then narrow to
    # alpha, which excludes beta's model-less rows so the breakdown is a
    # clean two-model split.
    _read_detections(qtbot, panel)
    _pick_campaign(panel, "alpha")

    # alpha only: 3 current + 2 Perch = 5. Unfiltered, so every cell collapses
    # to a single number.
    assert panel.ui.info_label.text() == "5 detections"
    assert f"[{DEFAULT_MODEL_KEY}: 3]   [Perch-2.0: 2]" in panel.ui.breakdown_label.text()

    # Two models bring up the model choice, ranking each model on its own,
    # so a cap of 1 keeps each model's best row.
    assert not panel.ui.best_box.ui.spread_model_combo.isHidden()
    _cap(panel, 1)
    assert panel.ui.best_step_label.text() == ">  2 shown (best 1)"
    assert f"[{DEFAULT_MODEL_KEY}: 1 of 3]   [Perch-2.0: 1 of 2]" in panel.ui.breakdown_label.text()

    # All models ranks them together. The best row is a current-model one
    # (conf 0.7 > any Perch row), so Perch drops to 0 of 2 but stays listed
    # (order and membership come from the totals).
    _spread_to(panel.ui.best_box.ui.spread_model_combo, None)
    assert panel.ui.best_step_label.text() == ">  1 shown (best 1)"
    assert f"[{DEFAULT_MODEL_KEY}: 1 of 3]   [Perch-2.0: 0 of 2]" in panel.ui.breakdown_label.text()


def test_count_line_shows_each_narrowing_step_in_order(panel: DetectionsPanel) -> None:
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "MSD-1", FilterOp.EQUALS)
    _cap(panel, 1)
    ui = panel.ui
    assert ui.info_label.text() == "6 detections"
    assert ui.filters_step_label.text() == ">  3 match filters"
    assert ui.best_step_label.text() == ">  1 shown (best 1)"
    assert not ui.clear_filters_button.isHidden()
    assert not ui.clear_best_button.isHidden()


def test_count_line_skips_the_filter_step_without_filters(panel: DetectionsPanel) -> None:
    _cap(panel, 1)
    assert panel.ui.filters_step_label.isHidden()
    assert panel.ui.best_step_label.text() == ">  2 shown (best 1)"


def test_count_line_skips_the_best_step_while_best_detections_is_off(panel: DetectionsPanel) -> None:
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "MSD-1", FilterOp.EQUALS)
    assert panel.ui.filters_step_label.text() == ">  3 match filters"
    assert panel.ui.best_step_label.isHidden()


def test_clear_filters_button_drops_every_column_filter(panel: DetectionsPanel) -> None:
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "MSD-1", FilterOp.EQUALS)
    _cap(panel, 1)

    panel.ui.clear_filters_button.click()

    assert not panel._model.has_filters()
    assert panel.ui.filters_step_label.isHidden()
    assert panel.ui.best_box.isChecked()


def test_clear_best_button_turns_off_best_detections_and_keeps_the_number(panel: DetectionsPanel) -> None:
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "MSD-1", FilterOp.EQUALS)
    _cap(panel, 1)

    panel.ui.clear_best_button.click()

    assert not panel.ui.best_box.isChecked()
    assert panel.ui.best_box.ui.max_per_spin.value() == 1
    assert panel.ui.best_step_label.isHidden()
    assert panel._model.has_filters()


def _write_model_csv(path: Path, campaign: str, aru: str, model: str, rows: int) -> None:
    """Write a detections CSV that includes a populated Model column."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([*_HEADERS, "Model"])
        for i in range(rows):
            w.writerow(
                [
                    campaign,
                    aru,
                    "24",
                    "Robin",
                    "Erithacus rubecula",
                    f"{0.5 + i * 0.1}",
                    f"{i * 3.0}",
                    f"{i * 3.0 + 3.0}",
                    str(i + 1),
                    "f.wav",
                    f"2026-04-{25 + i:02d}T{4 + i:02d}:00:00",
                    "",
                    "",
                    "",
                    model,
                ]
            )


def test_max_per_filter_truncates_displayed_rows(panel: DetectionsPanel) -> None:
    _cap(panel, 1)
    # 1 per (ARU, Species) per campaign, so 1 * 2 campaigns = 2 rows
    assert panel._model.rowCount() == 2


def test_best_detections_box_gates_the_cap_and_keeps_the_number(panel: DetectionsPanel) -> None:
    ui = panel.ui
    assert panel._model.rowCount() == 6

    ui.best_box.setChecked(True)
    ui.best_box.ui.max_per_spin.setValue(1)
    assert panel._model.rowCount() == 2

    ui.best_box.setChecked(False)
    assert panel._model.rowCount() == 6
    assert ui.best_box.ui.max_per_spin.value() == 1


def test_column_filter_survives_max_per_change(panel: DetectionsPanel) -> None:
    """Regression: adjusting Max per ARU/Species must not drop an active column filter."""
    aru_col = COLUMNS_BY_NAME["ARU"]
    panel.ui.detections_table.table().setColumnFilter(aru_col, "MSD-1", FilterOp.EQUALS)
    assert panel._model.rowCount() == 3  # only the alpha/MSD-1 rows

    _cap(panel, 1)
    # Filter first (3 MSD-1 Robin rows), then cap to the single best by confidence.
    assert panel._model.rowCount() == 1
    conf_col = panel._model.index_of("Confidence")
    assert float(panel._model.data(panel._model.index(0, conf_col))) == pytest.approx(0.7)

    # Turning the cap back off must reveal all three MSD-1 rows again, proving
    # the ARU filter stayed active throughout rather than being cleared.
    _cap(panel, 0)
    assert panel._model.rowCount() == 3


def _filter_input(panel: DetectionsPanel, name: str):
    return panel.ui.detections_table.table()._filter_row._slots[panel._model.index_of(name)]


@pytest.mark.parametrize("reload", ["campaign switch", "inventory refresh"])
def test_loading_detections_keeps_the_filters_and_their_inputs(qtbot, panel: DetectionsPanel, reload: str) -> None:
    table = panel.ui.detections_table
    table.table().setColumnFilter(panel._model.index_of("ARU"), "MSD-1", FilterOp.EQUALS)
    table.table().setColumnFilter(panel._model.index_of("Verified"), "", FilterOp.BLANK)
    assert panel._model.rowCount() == 3

    if reload == "campaign switch":
        _pick_campaign(panel, "beta")
        assert panel._model.rowCount() == 0
    else:
        _read_detections(qtbot, panel)
        assert panel._model.rowCount() == 3

    aru, verified = _filter_input(panel, "ARU"), _filter_input(panel, "Verified")
    assert (aru.edit.text(), aru.op, aru.active) == ("MSD-1", FilterOp.EQUALS, True)
    assert verified.op is FilterOp.BLANK
    assert verified.active
    assert not verified.edit.isEnabled()


def _new_panel(qtbot, services, load_project, folder: Path, settings: AppSettings | None = None) -> DetectionsPanel:
    """A second panel on the project, as after an app restart."""
    panel = DetectionsPanel(services.project, services.snippet_export, settings or AppSettings())
    qtbot.addWidget(panel)
    load_project(folder)
    QCoreApplication.processEvents()
    return panel


def _change_view(panel: DetectionsPanel) -> None:
    table = panel.ui.detections_table
    table.table().setColumnFilter(panel._model.index_of("ARU"), "MSD-1", FilterOp.EQUALS)
    table.table().setSortPriority([(panel._model.index_of("Confidence"), Qt.SortOrder.DescendingOrder)])
    _cap(panel, 2)
    _spread_to(panel.ui.best_box.ui.spread_when_combo, SpreadKey.WEEK)
    _spread_to(panel.ui.best_box.ui.spread_model_combo, None)


def test_the_view_is_restored_when_the_project_is_opened_again(
    qtbot, services, panel: DetectionsPanel, project: ProjectSettings, load_project
) -> None:
    _change_view(panel)
    panel._project.flush()

    reopened = _new_panel(qtbot, services, load_project, project.folder)

    assert _filter_input(reopened, "ARU").edit.text() == "MSD-1"
    assert reopened.ui.detections_table.table().viewState().sort == (SortColumn("Confidence", descending=True),)
    assert reopened.ui.best_box.isChecked()
    assert reopened.ui.best_box.ui.max_per_spin.value() == 2
    assert reopened.ui.best_box.ui.spread_when_combo.currentData() is SpreadKey.WEEK
    assert reopened.ui.best_box.ui.spread_model_combo.currentData() is None
    assert [d.confidence for d in _visible(reopened)] == pytest.approx([0.7, 0.6])


def test_the_view_does_not_carry_over_to_another_project(
    panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, load_project
) -> None:
    default_sort = panel.ui.detections_table.table().sortPriority()
    _change_view(panel)
    panel._project.flush()
    saved = paths.project_toml(project.folder).read_text()
    other = ProjectSettings.create(tmp_path / "other")
    other_toml = paths.project_toml(other.folder).read_text()

    load_project(other.folder)
    QCoreApplication.processEvents()

    assert not panel._model.has_filters()
    assert _filter_input(panel, "ARU").edit.text() == ""
    assert panel.ui.detections_table.table().sortPriority() == default_sort
    assert not panel.ui.best_box.isChecked()
    assert panel.ui.best_box.ui.max_per_spin.value() == 3
    # Opening a project writes neither file.
    assert paths.project_toml(project.folder).read_text() == saved
    assert paths.project_toml(other.folder).read_text() == other_toml


def test_a_filter_being_typed_is_not_saved_into_the_next_project(
    qtbot, panel: DetectionsPanel, tmp_path: Path, load_project
) -> None:
    other = ProjectSettings.create(tmp_path / "other")
    cell = _filter_input(panel, "ARU")
    qtbot.keyClicks(cell.edit, "MSD")
    assert cell.timer.isActive()

    load_project(other.folder)

    assert not cell.timer.isActive()
    assert ProjectSettings.load(other.folder).detections_view.table.filters == ()


def test_opening_a_project_without_campaigns_shows_no_detections(
    panel: DetectionsPanel, tmp_path: Path, load_project
) -> None:
    assert panel._model.rowCount() == 6
    other = ProjectSettings.create(tmp_path / "other")
    load_project(other.folder)
    QCoreApplication.processEvents()
    assert panel._model.rowCount() == 0
    assert panel.ui.info_label.text() == "0 detections"


def test_removing_the_last_campaign_shows_no_detections(services, panel: DetectionsPanel) -> None:
    campaigns = services.project.campaigns
    for campaign in campaigns.campaigns:
        campaigns.delete(campaign)
    QCoreApplication.processEvents()
    assert panel._model.rowCount() == 0


def test_editing_a_project_setting_keeps_the_loaded_detections(panel: DetectionsPanel) -> None:
    store = panel._project.review.store
    assert panel._project.settings is not None
    panel._project.edit(preferred_species_lang="de")
    assert panel._project.review.store is store
    assert panel._model.rowCount() == 6


def test_clearing_the_filters_is_saved(panel: DetectionsPanel, project: ProjectSettings) -> None:
    _change_view(panel)
    panel._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.table.filters
    panel.ui.clear_filters_button.click()
    panel._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.table.filters == ()


def test_hiding_a_filtered_column_saves_both_changes(panel: DetectionsPanel, project: ProjectSettings) -> None:
    _change_view(panel)
    panel.ui.detections_table.table().setColumnVisible(panel._model.index_of("ARU"), False)
    panel._project.flush()
    view = ProjectSettings.load(project.folder).detections_view
    assert view.table.filters == ()
    assert view.table.hidden_columns is not None and "ARU" in view.table.hidden_columns


def test_entries_for_absent_columns_outlive_changes_to_present_ones(
    qtbot, services, project: ProjectSettings, load_project
) -> None:
    absent = ColumnFilter("Species_de", FilterOp.CONTAINS, "Rot")
    view = DetectionsView(TableViewState(filters=(absent,), hidden_columns=frozenset({"Species_fr"})))
    replace(project, detections_view=view).save()
    panel = _new_panel(qtbot, services, load_project, project.folder)
    assert panel._model.rowCount() == 6

    table = panel.ui.detections_table
    table.table().setColumnFilter(panel._model.index_of("ARU"), "MSD-1", FilterOp.EQUALS)
    table.table().setColumnVisible(panel._model.index_of("Rank"), False)

    panel._project.flush()
    saved = ProjectSettings.load(project.folder).detections_view
    assert saved.table.filters == (absent, ColumnFilter("ARU", FilterOp.EQUALS, "MSD-1"))
    assert saved.table.hidden_columns == {"Rank", "Species_fr"}

    # Clearing one filter leaves the absent one alone. Clear all drops it too.
    table.table().setColumnFilter(panel._model.index_of("ARU"), "", FilterOp.EQUALS)
    panel._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.table.filters == (absent,)
    table.table().clearFilters()
    panel._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.table.filters == ()


def test_the_chosen_campaign_is_restored_on_reopening(qtbot, services, panel: DetectionsPanel, project: ProjectSettings, load_project) -> None:
    _pick_campaign(panel, "beta")
    panel._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.campaign == "beta"

    reopened = _new_panel(qtbot, services, load_project, project.folder)
    assert reopened.ui.campaign_combo.currentText() == "beta"
    assert reopened._model.rowCount() == 3

    _pick_campaign(reopened, None)
    reopened._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.campaign is None


def test_show_campaign_picks_it_and_keeps_the_filters(panel: DetectionsPanel, project: ProjectSettings) -> None:
    table = panel.ui.detections_table.table()
    table.setColumnFilter(COLUMNS_BY_NAME["ARU"], "MSD-2", FilterOp.EQUALS)

    panel.show_campaign("beta")
    panel._project.flush()

    assert panel.ui.campaign_combo.currentText() == "beta"
    assert ProjectSettings.load(project.folder).detections_view.campaign == "beta"
    assert panel._model.has_filters()
    assert panel._model.filtered_row_count() == 3


def test_show_campaign_ignores_an_unknown_name(panel: DetectionsPanel) -> None:
    before = panel.ui.campaign_combo.currentIndex()
    panel.show_campaign("gone")
    assert panel.ui.campaign_combo.currentIndex() == before


def test_the_chosen_campaign_is_restored_into_a_shown_panel(
    qtbot, services, project: ProjectSettings, load_project
) -> None:
    replace(project, detections_view=DetectionsView(campaign="beta")).save()
    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    qtbot.addWidget(panel)
    with qtbot.waitExposed(panel):
        panel.show()

    load_project(project.folder)
    QCoreApplication.processEvents()

    assert panel.ui.campaign_combo.currentText() == "beta"
    assert panel._model.rowCount() == 3


def test_the_chosen_campaign_follows_a_rename(
    qtbot, services, panel: DetectionsPanel, project: ProjectSettings
) -> None:
    state = panel._project
    combo = panel.ui.campaign_combo
    _pick_campaign(panel, "beta")
    campaigns = services.project.campaigns
    beta = campaigns.campaign(campaigns.row_of("beta"))

    campaigns.rename(beta, "gamma")

    assert combo.currentText() == "gamma"
    # The rename dropped the store, which is read again off the UI thread
    qtbot.waitUntil(lambda: panel._model.rowCount() == 3)
    state.flush()
    assert ProjectSettings.load(project.folder).detections_view.campaign == "gamma"


def test_deleting_the_chosen_campaign_forgets_it(services, panel: DetectionsPanel, project: ProjectSettings) -> None:
    state = panel._project
    combo = panel.ui.campaign_combo
    _pick_campaign(panel, "beta")
    campaigns = services.project.campaigns
    beta = campaigns.campaign(campaigns.row_of("beta"))

    campaigns.delete(beta)
    QCoreApplication.processEvents()

    assert combo.currentIndex() == 0
    state.flush()
    assert ProjectSettings.load(project.folder).detections_view.campaign is None


def _record_view_saves(state: Project, monkeypatch) -> list[dict[str, object]]:
    """Record every settings write the panel asks for, still applying it."""
    saves: list[dict[str, object]] = []
    save = state.edit

    def record(**fields: object) -> None:
        saves.append(fields)
        save(**fields)

    monkeypatch.setattr(state, "edit", record)
    return saves


def test_invariant_3_a_campaign_inserted_above_the_selection_writes_no_settings(
    services, panel: DetectionsPanel, monkeypatch
) -> None:
    _pick_campaign(panel, "beta")
    combo = panel.ui.campaign_combo
    row = combo.currentIndex()
    saves = _record_view_saves(panel._project, monkeypatch)

    services.project.campaigns.create("gamma", FilterMode.LOCATION, LatLon(48.0, 11.0), "", "")
    QCoreApplication.processEvents()

    assert combo.currentIndex() == row + 1
    assert combo.currentText() == "beta"
    assert saves == []


def test_invariant_3_deleting_the_chosen_campaign_moves_the_selection_but_writes_no_view(
    services, panel: DetectionsPanel, monkeypatch
) -> None:
    _pick_campaign(panel, "beta")
    saves = _record_view_saves(panel._project, monkeypatch)
    campaigns = services.project.campaigns

    campaigns.delete(campaigns.campaign(campaigns.row_of("beta")))
    QCoreApplication.processEvents()

    assert panel.ui.campaign_combo.currentIndex() == 0
    assert saves == []


def test_a_saved_campaign_that_no_longer_exists_shows_all_campaigns(
    qtbot, services, project: ProjectSettings, load_project
) -> None:
    replace(project, detections_view=DetectionsView(campaign="gone")).save()
    panel = _new_panel(qtbot, services, load_project, project.folder)
    assert panel.ui.campaign_combo.currentIndex() == 0
    assert panel._model.rowCount() == 6
    panel._project.flush()
    assert ProjectSettings.load(project.folder).detections_view.campaign == "gone"


def test_a_saved_operator_the_column_does_not_offer_is_skipped(qtbot, services, project: ProjectSettings, load_project) -> None:
    view = DetectionsView(TableViewState(filters=(ColumnFilter("ARU", FilterOp.DATE_RANGE, "x"),)))
    replace(project, detections_view=view).save()
    panel = _new_panel(qtbot, services, load_project, project.folder)
    assert not panel._model.has_filters()
    assert panel._model.rowCount() == 6


def test_a_saved_count_beyond_the_spin_box_is_clamped(qtbot, services, project: ProjectSettings, load_project) -> None:
    replace(project, detections_view=DetectionsView(best=BestDetections(count=10**12))).save()
    panel = _new_panel(qtbot, services, load_project, project.folder)
    spin = panel.ui.best_box.ui.max_per_spin
    assert spin.value() == spin.maximum()
    assert panel._model.rowCount() == 6


def test_restoring_best_detections_announces_no_change(panel: DetectionsPanel) -> None:
    box = panel.ui.best_box
    best = BestDetections(True, 2, frozenset({SpreadKey.DAY}))
    changes: list[BestDetections] = []
    box.changed.connect(lambda: changes.append(box.value()))
    box.setValue(best)
    assert changes == []
    assert box.value() == best
    combo = box.ui.spread_when_combo
    assert combo.toolTip() == combo.currentData(Qt.ItemDataRole.ToolTipRole)


@pytest.mark.usefixtures("short_save_delays")
def test_a_view_that_cannot_be_saved_still_applies_and_reports_one_error(
    qtbot, services, panel: DetectionsPanel, flaky_save: FlakySave
) -> None:
    flaky_save.failures = 999
    errors: list[str] = []
    services.notifier.error.connect(lambda _title, text: errors.append(text))
    _change_view(panel)
    assert errors == []
    assert panel._model.rowCount() == 2
    assert panel._project.settings is not None
    assert panel._project.settings.detections_view.table.filters
    qtbot.waitUntil(lambda: errors != [])
    panel.ui.clear_filters_button.click()
    qtbot.wait(100)
    assert len(errors) == 1


def test_filter_input_text_survives_a_reset_that_keeps_the_store(qtbot, panel: DetectionsPanel) -> None:
    """Text typed but not yet applied must outlive a sort or cap change."""
    aru = _filter_input(panel, "ARU")
    qtbot.keyClicks(aru.edit, "MSD")
    _cap(panel, 1)
    assert aru.edit.text() == "MSD"


def test_max_per_caps_after_column_filter(panel: DetectionsPanel) -> None:
    """The cap ranks only rows that survive the column filters (filter first, then cap)."""
    aru_col = COLUMNS_BY_NAME["ARU"]
    conf_col = COLUMNS_BY_NAME["Confidence"]
    panel.ui.detections_table.table().setColumnFilter(aru_col, "MSD-1", FilterOp.EQUALS)
    # Exclude the overall-best 0.7 row, leaving 0.5 and 0.6.
    panel.ui.detections_table.table().setColumnFilter(conf_col, "0.7", FilterOp.LESS_THAN)
    _cap(panel, 1)
    # Cap-first would rank 0.7 top then drop it (0 rows). Filter-first keeps 0.6.
    assert panel._model.rowCount() == 1
    assert float(panel._model.data(panel._model.index(0, conf_col))) == pytest.approx(0.6)


def test_best_detections_box_is_off_by_default_and_disables_its_controls(panel: DetectionsPanel) -> None:
    ui = panel.ui
    controls = (ui.best_box.ui.max_per_spin, ui.best_box.ui.spread_where_combo, ui.best_box.ui.spread_when_combo)
    assert not ui.best_box.isChecked()
    assert not any(w.isEnabled() for w in controls)

    ui.best_box.setChecked(True)
    assert all(w.isEnabled() for w in controls)


def test_model_choice_hidden_for_a_single_model(panel: DetectionsPanel) -> None:
    # The base fixture has one (unnamed) model, where a Model grouping is a no-op.
    assert panel.ui.best_box.ui.spread_model_combo.isHidden()
    assert panel.ui.best_box.ui.spread_model_label.isHidden()
    assert SpreadKey.MODEL not in panel.ui.best_box.spread()


def test_spread_defaults_to_each_aru_for_all_time(panel: DetectionsPanel) -> None:
    assert panel.ui.best_box.ui.spread_where_combo.currentData() == SpreadKey.ARU
    assert panel.ui.best_box.ui.spread_when_combo.currentData() is None
    assert panel.ui.best_box.spread() == {SpreadKey.ARU}


def test_spread_when_choice_caps_per_period(panel: DetectionsPanel) -> None:
    _cap(panel, 1)
    assert panel._model.rowCount() == 2
    # Each fixture row of a campaign sits on its own day.
    _spread_to(panel.ui.best_box.ui.spread_when_combo, SpreadKey.DAY)
    assert panel._model.rowCount() == 6
    # All fixture rows share Week 24, so each week caps like all time.
    _spread_to(panel.ui.best_box.ui.spread_when_combo, SpreadKey.WEEK)
    assert panel._model.rowCount() == 2
    _spread_to(panel.ui.best_box.ui.spread_when_combo, None)
    assert panel._model.rowCount() == 2


def test_spread_all_arus_caps_study_wide(panel: DetectionsPanel) -> None:
    _cap(panel, 1)
    _spread_to(panel.ui.best_box.ui.spread_where_combo, None)
    # One Robin row across both ARUs.
    assert panel._model.rowCount() == 1


def test_spread_choice_leaves_sort_alone(panel: DetectionsPanel) -> None:
    panel.ui.best_box.setChecked(True)
    before = panel.ui.detections_table.table().sortPriority()
    _spread_to(panel.ui.best_box.ui.spread_when_combo, SpreadKey.DAY)
    assert panel.ui.detections_table.table().sortPriority() == before


def test_edit_verified_marks_row_dirty(panel: DetectionsPanel) -> None:
    col = COLUMNS_BY_NAME["Verified"]
    idx = panel._model.index(0, col)
    assert panel._model.setData(idx, "true")
    assert len(panel._project.review.store._dirty) == 1
    assert _detection(panel, 0).verified.value == "true"


@pytest.mark.usefixtures("short_save_delays")
def test_autosave_debounces_and_persists(qtbot, panel: DetectionsPanel, project) -> None:
    """Editing a Verified cell should auto-save to disk after the debounce."""
    col = COLUMNS_BY_NAME["Verified"]
    idx = panel._model.index(0, col)
    # Pick the row whose campaign we'll re-read after the save.
    detection = panel._model.detection_at(0)
    assert detection is not None
    csv_path = project.folder / detection.campaign / f"detections-{DEFAULT_MODEL_KEY}.csv"

    panel._model.setData(idx, "true")
    # Auto-save runs after the debounce window. Wait for the timer to fire and
    # the CSV write to land.
    qtbot.waitUntil(lambda: "true" in csv_path.read_text(encoding="utf-8"), timeout=2000)

    # The autosave consumed the pending edits.
    assert len(panel._project.review.store._dirty) == 0


@pytest.mark.usefixtures("short_save_delays")
def test_autosave_preserves_unedited_rows(qtbot, panel: DetectionsPanel, project) -> None:
    """Auto-save must rewrite the campaign CSV with the FULL row set, not just
    the dirty rows. Regression test: an earlier version passed only the dirty rows
    to the repo, which overwrote the file with one row and dropped the others.
    """
    col = COLUMNS_BY_NAME["Verified"]
    idx = panel._model.index(0, col)
    detection = panel._model.detection_at(0)
    assert detection is not None
    csv_path = project.folder / detection.campaign / f"detections-{DEFAULT_MODEL_KEY}.csv"

    rows_before = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(rows_before) == 4  # header + 3 fixture rows

    panel._model.setData(idx, "true")
    qtbot.waitUntil(lambda: "true" in csv_path.read_text(encoding="utf-8"), timeout=2000)

    rows_after = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(rows_after) == 4, "auto-save dropped unedited rows"


def _mark_first_row_true(panel: DetectionsPanel, project: ProjectSettings) -> Path:
    """Set Verified on the first row, leaving the save pending. Returns its CSV."""
    detection = panel._model.detection_at(0)
    assert detection is not None
    assert panel._model.setData(panel._model.index(0, COLUMNS_BY_NAME["Verified"]), "true")
    assert panel._project.review.store._dirty
    return project.folder / detection.campaign / f"detections-{DEFAULT_MODEL_KEY}.csv"


def test_editing_a_file_with_locale_columns_keeps_them_and_its_annotations(
    qtbot, panel: DetectionsPanel, project
) -> None:
    path = project.folder / "alpha" / f"detections-{DEFAULT_MODEL_KEY}.csv"
    rows = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    at = rows[0].index("Species") + 1
    for i, row in enumerate(rows):
        row[at:at] = ["Species_de", "Species_fr"] if i == 0 else [f"Rotkehlchen {i}", f"Rougegorge {i}"]
    header = rows[0]
    rows[1][header.index("Corrected_Species")] = "Wren"
    rows[2][header.index("Comment")] = "far away"
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)
    _read_detections(qtbot, panel)
    _pick_campaign(panel, "alpha")
    assert panel._model.column_names() == list(COLUMN_NAMES)

    row = next(r for r in range(panel._model.rowCount()) if _detection(panel, r).start_time == 6.0)
    assert panel._model.setData(panel._model.index(row, panel._model.index_of("Verified")), "true")
    assert panel._project.review.flush(wait=True)

    saved = list(csv.reader(path.read_text(encoding="utf-8").splitlines()))
    assert saved[0] == header
    by_column = [dict(zip(header, r, strict=True)) for r in saved[1:]]
    assert [r["Species_de"] for r in by_column] == ["Rotkehlchen 1", "Rotkehlchen 2", "Rotkehlchen 3"]
    assert [r["Species_fr"] for r in by_column] == ["Rougegorge 1", "Rougegorge 2", "Rougegorge 3"]
    assert [r["Corrected_Species"] for r in by_column] == ["Wren", "", ""]
    assert [r["Comment"] for r in by_column] == ["", "far away", ""]
    assert [r["Verified"] for r in by_column] == ["", "", "true"]


def test_switching_campaigns_keeps_the_store_and_its_pending_edit(panel: DetectionsPanel, project) -> None:
    store = panel._project.review.store
    _mark_first_row_true(panel, project)

    _pick_campaign(panel, "beta")
    _pick_campaign(panel, None)

    assert panel._project.review.store is store
    assert store._dirty


def test_closing_the_project_saves_a_pending_edit(panel: DetectionsPanel, project) -> None:
    csv_path = _mark_first_row_true(panel, project)
    panel._project.close()
    assert "true" in csv_path.read_text(encoding="utf-8")


def test_quitting_saves_a_pending_edit(qtbot, services, project, load_project) -> None:
    window = make_main_window(services)
    qtbot.addWidget(window)
    load_project(project.folder)
    QCoreApplication.processEvents()
    csv_path = _mark_first_row_true(window._detections_panel, project)
    window.close()
    assert "true" in csv_path.read_text(encoding="utf-8")


@pytest.mark.usefixtures("short_save_delays")
def test_autosave_rewrites_only_the_edited_campaign(qtbot, panel: DetectionsPanel, project) -> None:
    """With All campaigns loaded, an edit must leave the other campaigns' CSVs alone.

    Rewriting every CSV per edit froze the UI for seconds on a 600k-row project.
    """
    detection = panel._model.detection_at(0)
    assert detection is not None
    other = next(c for c in ("alpha", "beta") if c != detection.campaign)
    other_csv = project.folder / other / f"detections-{DEFAULT_MODEL_KEY}.csv"
    # A marker only a rewrite would drop, since the rewritten content is otherwise identical.
    other_csv.write_text(other_csv.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    marked = other_csv.read_bytes()

    panel._model.setData(panel._model.index(0, COLUMNS_BY_NAME["Verified"]), "true")
    edited_csv = project.folder / detection.campaign / f"detections-{DEFAULT_MODEL_KEY}.csv"
    qtbot.waitUntil(lambda: "true" in edited_csv.read_text(encoding="utf-8"), timeout=2000)

    assert other_csv.read_bytes() == marked


def test_combo_delegate_choices_for_verified(panel: DetectionsPanel) -> None:
    """The Verified column delegate must offer the four canonical values."""

    delegate = panel.ui.detections_table.table().itemDelegateForColumn(COLUMNS_BY_NAME["Verified"])
    assert isinstance(delegate, ComboDelegate)
    idx = panel._model.index(0, COLUMNS_BY_NAME["Verified"])
    editor = delegate.createEditor(panel.ui.detections_table.table(), QStyleOptionViewItem(), idx)
    assert isinstance(editor, QComboBox)
    assert [editor.itemText(i) for i in range(editor.count())] == [
        "",
        "true",
        "false",
        "uncertain",
        "recheck",
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.5, 0.5), (1.0, 1.0), (1.7, 1.0), (0.0, 0.0), (-0.2, 0.0), (float("nan"), 0.0), ("", 0.0)],
)
def test_confidence_bar_fills_the_cell_in_proportion_to_the_value(panel: DetectionsPanel, value, expected) -> None:
    delegate = panel.ui.detections_table.table().itemDelegateForColumn(COLUMNS_BY_NAME["Confidence"])
    model = QStandardItemModel(1, 1)
    item = QStandardItem()
    item.setData(value, Qt.ItemDataRole.DisplayRole)
    model.setItem(0, 0, item)
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Base, QColor("white"))
    palette.setColor(QPalette.ColorRole.Accent, QColor("blue"))
    # Transparent text leaves only the bar on the scanline.
    palette.setColor(QPalette.ColorRole.Text, QColor(0, 0, 0, 0))
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 204, 24)
    option.palette = palette
    option.state = QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_Active
    image = QImage(option.rect.size(), QImage.Format.Format_ARGB32)
    image.fill(QColor("white"))
    painter = QPainter(image)
    delegate.paint(painter, option, model.index(0, 0))
    painter.end()

    filled = sum(image.pixelColor(x, 12).blue() > image.pixelColor(x, 12).red() for x in range(image.width()))

    # The tolerance absorbs the bar's small inset from the cell edges.
    assert filled / image.width() == pytest.approx(expected, abs=0.03)


def test_single_click_opens_the_dropdown_of_an_unselected_row(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    monkeypatch.setattr(panel.ui.detections_table, "_present", lambda *a, **k: None)
    with qtbot.waitExposed(panel):
        panel.show()
    view = panel.ui.detections_table.table()

    verified = view.model().index(2, panel._model.index_of("Verified"))
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(verified).center())
    qtbot.waitUntil(lambda: isinstance(QApplication.activePopupWidget(), QWidget))
    assert isinstance(view.indexWidget(verified), QComboBox)
    popup = QApplication.activePopupWidget()
    assert popup is not None
    popup.close()
    QCoreApplication.processEvents()


def test_single_click_on_comment_accepts_typing_until_return(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    monkeypatch.setattr(panel.ui.detections_table, "_present", lambda *a, **k: None)
    with qtbot.waitExposed(panel):
        panel.show()
    view = panel.ui.detections_table.table()

    comment = view.model().index(2, panel._model.index_of("Comment"))
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(comment).center())
    editor = view.indexWidget(comment)
    assert isinstance(editor, QLineEdit)
    qtbot.keyClicks(editor, "two calls")
    qtbot.keyClick(editor, Qt.Key.Key_Return)

    qtbot.waitUntil(lambda: view.state() != QAbstractItemView.State.EditingState)
    assert comment.data() == "two calls"
    QCoreApplication.processEvents()


def test_padding_spinboxes_init_from_project(qtbot, services, project: ProjectSettings, load_project) -> None:
    """Loading a project populates the padding spinboxes from its TOML values."""
    # Bake non-zero padding into the project file.
    p = replace(project, snippet_padding_before=1.5, snippet_padding_after=2.0)
    p.save()

    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    qtbot.addWidget(panel)
    load_project(p.folder)

    assert panel.pad_before_spin.value() == pytest.approx(1.5)
    assert panel.pad_after_spin.value() == pytest.approx(2.0)


def test_changing_padding_persists_to_project_toml(panel: DetectionsPanel, project: ProjectSettings) -> None:
    """Editing a padding spinbox writes the new value back to pam-analyzer.toml."""
    panel.pad_before_spin.setValue(3.5)
    panel.pad_after_spin.setValue(0.5)
    panel._project.flush()

    reloaded = ProjectSettings.load(project.folder)
    assert reloaded.snippet_padding_before == pytest.approx(3.5)
    assert reloaded.snippet_padding_after == pytest.approx(0.5)


def test_project_toml_without_padding_loads_with_zero(
    qtbot, services, tmp_path: Path, load_project
) -> None:
    """A pam-analyzer.toml written before snippet_padding_* existed must still load."""
    paths.project_toml(tmp_path).write_text(
        '[project]\nsdcard_name_pattern = "^X-"\n',
        encoding="utf-8",
    )

    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    qtbot.addWidget(panel)
    load_project(tmp_path)

    assert panel.pad_before_spin.value() == 0.0
    assert panel.pad_after_spin.value() == 0.0


def test_hidden_columns_are_saved_per_project(
    qtbot, services, panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, load_project
) -> None:
    rank_col = COLUMNS_BY_NAME["Rank"]
    panel.ui.detections_table.table().setColumnVisible(rank_col, False)
    panel._project.flush()

    reopened = _new_panel(qtbot, services, load_project, project.folder)
    assert reopened.ui.detections_table._table.isColumnHidden(rank_col)

    other = ProjectSettings.create(tmp_path / "other")
    load_project(other.folder)
    QCoreApplication.processEvents()
    assert not reopened.ui.detections_table._table.isColumnHidden(rank_col)


def test_a_project_without_hidden_columns_uses_those_an_older_version_saved(
    qtbot, services, project: ProjectSettings, load_project
) -> None:
    settings = AppSettings()
    settings._settings.setValue("examine/hidden_columns", ["Rank"])
    panel = _new_panel(qtbot, services, load_project, project.folder, settings)
    assert panel.ui.detections_table.table().hiddenColumnNames() == ["Rank"]


def _trigger_export_action(panel: DetectionsPanel, label: str) -> None:
    """Trigger the QAction in the export menu whose text starts with *label*."""
    menu = panel.ui.export_button.menu()
    assert menu is not None, "export button has no menu attached"
    for action in menu.actions():
        if action.text().startswith(label):
            action.trigger()
            return
    raise AssertionError(f"export menu has no action labelled {label!r}")


def test_export_csv_writes_visible_rows(panel: DetectionsPanel, tmp_path: Path, monkeypatch) -> None:
    """Export CSV must write the currently visible rows to the chosen path."""
    out = tmp_path / "exported.csv"
    monkeypatch.setattr(
        "pam_analyzer.ui.panels.detections_panel.QFileDialog.getSaveFileName",
        lambda *_a, **_k: (str(out), "CSV files (*.csv)"),
    )
    _trigger_export_action(panel, "Export CSV")

    assert out.exists()
    rows = out.read_text(encoding="utf-8").splitlines()
    # 6 rows in fixture (3 per campaign × 2 campaigns) + header
    assert len(rows) == 7


def test_export_csv_toasts_success_with_folder_link(
    panel: DetectionsPanel, tmp_path: Path, monkeypatch, toasts
) -> None:
    out = tmp_path / "exported.csv"
    monkeypatch.setattr(
        "pam_analyzer.ui.panels.detections_panel.QFileDialog.getSaveFileName",
        lambda *_a, **_k: (str(out), "CSV files (*.csv)"),
    )
    opened: list[Path] = []
    monkeypatch.setattr("pam_analyzer.ui.panels.detections_panel.open_in_file_manager", opened.append)
    _trigger_export_action(panel, "Export CSV")

    [(kind, _title, text, kwargs)] = toasts
    assert kind == "success"
    assert "6 rows" in text
    dict(kwargs["links"])["Show in file manager"]()
    assert opened == [tmp_path]


def test_export_actions_disabled_when_no_rows_are_shown(panel: DetectionsPanel) -> None:
    actions = panel.ui.export_button.menu().actions()
    assert all(a.isEnabled() for a in actions)

    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "no-such-aru", FilterOp.EQUALS)
    assert not any(a.isEnabled() for a in actions)

    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "", FilterOp.EQUALS)
    assert all(a.isEnabled() for a in actions)


def test_export_csv_toasts_error_on_write_failure(
    panel: DetectionsPanel, tmp_path: Path, monkeypatch, toasts
) -> None:
    out = tmp_path / "missing_dir" / "exported.csv"
    monkeypatch.setattr(
        "pam_analyzer.ui.panels.detections_panel.QFileDialog.getSaveFileName",
        lambda *_a, **_k: (str(out), "CSV files (*.csv)"),
    )
    _trigger_export_action(panel, "Export CSV")

    assert [t[0] for t in toasts] == ["error"]


def test_export_csv_skips_hidden_columns(panel: DetectionsPanel, tmp_path: Path, monkeypatch) -> None:
    """Hidden columns must not appear in the exported CSV header."""
    rank_col = COLUMNS_BY_NAME["Rank"]
    panel.ui.detections_table.table().setColumnVisible(rank_col, False)

    out = tmp_path / "exported.csv"
    monkeypatch.setattr(
        "pam_analyzer.ui.panels.detections_panel.QFileDialog.getSaveFileName",
        lambda *_a, **_k: (str(out), "CSV files (*.csv)"),
    )
    _trigger_export_action(panel, "Export CSV")

    header = out.read_text(encoding="utf-8").splitlines()[0]
    assert "Rank" not in header.split(",")
    assert "Campaign" in header.split(",")


def test_export_snippets_uses_padding(
    qtbot, panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch, toasts
) -> None:
    """Export snippets must call the extractor with start/end padded by the
    project's snippet_padding_before/_after."""
    # Set padding to a known non-zero value via the in-memory project.
    panel.pad_before_spin.setValue(0.5)
    panel.pad_after_spin.setValue(1.0)

    folder = _prepare_snippet_export(panel, project, tmp_path, monkeypatch)
    # Stub the extractor so the test doesn't need real WAVs on disk.
    calls: list[tuple[Path, float, float, Path]] = []

    def fake_extract(src, start, end, dst):
        calls.append((src, start, end, dst))

    monkeypatch.setattr(_EXTRACT, fake_extract)
    _trigger_export_action(panel, "Export audio snippets")
    qtbot.waitUntil(lambda: bool(toasts))

    # Each visible detection should have produced one extract call.
    assert len(calls) == panel._model.rowCount()
    # Verify the start/end were padded.
    sample = calls[0]
    src, start, end, dst = sample
    detection = next(d for d in _visible(panel) if d.file in src.as_posix())
    assert start == pytest.approx(max(0.0, detection.start_time - 0.5))
    assert end == pytest.approx(detection.end_time + 1.0)
    assert dst.parent == folder
    assert dst.suffix == ".flac"


# Where the export task looks the extractor up, on its pool thread
_EXTRACT = "pam_analyzer.infrastructure.audio_extractor.extract_snippet"


def _prepare_snippet_export(panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch) -> Path:
    """Point the folder dialog at a fresh folder and create the audio files the rows reference."""
    folder = tmp_path / "snips"
    folder.mkdir()
    monkeypatch.setattr(
        "pam_analyzer.ui.panels.detections_panel.QFileDialog.getExistingDirectory",
        lambda *_a, **_k: str(folder),
    )
    for rel in panel._project.review.store.frame["File"].unique().to_list():
        f = project.folder / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"")  # presence check only, the extractor is stubbed
    return folder


def test_export_snippets_toasts_success(
    qtbot,
    panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch, toasts
) -> None:
    folder = _prepare_snippet_export(panel, project, tmp_path, monkeypatch)
    monkeypatch.setattr(_EXTRACT, lambda *_a: None)
    opened: list[Path] = []
    monkeypatch.setattr("pam_analyzer.ui.panels.detections_panel.open_in_file_manager", opened.append)
    _trigger_export_action(panel, "Export audio snippets")
    qtbot.waitUntil(lambda: bool(toasts))

    [(kind, _title, text, kwargs)] = toasts
    assert kind == "success"
    assert "6 snippets" in text
    dict(kwargs["links"])["Show in file manager"]()
    assert opened == [folder]


def test_export_snippets_toasts_warning_on_partial_failure(
    qtbot,
    panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch, toasts
) -> None:
    _prepare_snippet_export(panel, project, tmp_path, monkeypatch)
    calls = 0

    def flaky_extract(*_a):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")

    monkeypatch.setattr(_EXTRACT, flaky_extract)
    _trigger_export_action(panel, "Export audio snippets")
    qtbot.waitUntil(lambda: bool(toasts))

    [(kind, _title, text, kwargs)] = toasts
    assert kind == "warning"
    assert "Exported 5 of 6 snippets" in text
    assert "disk full" in text
    # Sticky, so the error stays readable until dismissed.
    assert kwargs["duration"] == 0


def test_export_snippets_cancel_stops_before_the_next_snippet(
    qtbot, panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch, toasts
) -> None:
    _prepare_snippet_export(panel, project, tmp_path, monkeypatch)
    calls = 0
    second_started = threading.Event()
    release = threading.Event()

    def pausing_extract(*_a):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_started.set()
            release.wait(5)

    monkeypatch.setattr(_EXTRACT, pausing_extract)
    _trigger_export_action(panel, "Export audio snippets")
    qtbot.waitUntil(second_started.is_set)
    progress = panel.window().findChild(QProgressDialog)
    assert progress is not None
    # The button, as cancel() only resets the dialog without emitting canceled
    cancel_button = progress.findChild(QPushButton)
    assert cancel_button is not None
    cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: bool(toasts))

    assert calls == 2
    [(kind, title, text, _kwargs)] = toasts
    assert kind == "information"
    assert "cancelled" in title
    assert "Exported 2 of 6 snippets" in text


def test_leaving_the_project_stops_a_snippet_export_without_a_toast(
    qtbot, services, panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch, toasts
) -> None:
    _prepare_snippet_export(panel, project, tmp_path, monkeypatch)
    started = threading.Event()
    release = threading.Event()

    def pausing_extract(*_a):
        started.set()
        release.wait(5)

    monkeypatch.setattr(_EXTRACT, pausing_extract)
    _trigger_export_action(panel, "Export audio snippets")
    qtbot.waitUntil(started.is_set)
    assert services.tasks.activity_labels() == ("audio snippet export",)

    release.set()
    assert services.project.close()

    assert not services.snippet_export.busy
    assert panel._snippet_progress is None
    qtbot.wait(800)  # past the dialog's minimum duration, when Qt would show it unasked
    assert not [d for d in panel.window().findChildren(QProgressDialog) if d.isVisible()]
    assert toasts == []


def test_combo_delegate_species_choices_reflect_data(panel: DetectionsPanel) -> None:
    """Corrected_Species choices must include every loaded species (deduped, sorted)."""

    delegate = panel.ui.detections_table.table().itemDelegateForColumn(COLUMNS_BY_NAME["Corrected_Species"])
    assert isinstance(delegate, ComboDelegate)
    idx = panel._model.index(0, COLUMNS_BY_NAME["Corrected_Species"])
    editor = delegate.createEditor(panel.ui.detections_table.table(), QStyleOptionViewItem(), idx)
    assert isinstance(editor, QComboBox)
    items = [editor.itemText(i) for i in range(editor.count())]
    assert items[0] == ""
    # Fixture creates a single 'Robin' species across rows.
    assert "Robin" in items


def test_filter_inputs_visible_when_mounted_in_hidden_tab(
    qtbot, services, project: ProjectSettings, load_project
) -> None:
    """All filter inputs must be visible after switching to a tab that was hidden at setModel time."""

    # Mount DetectionsPanel in a QTabWidget but keep a different tab active first.
    tabs = QTabWidget()
    dummy = QWidget()
    tabs.addTab(dummy, "Other")
    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    tabs.addTab(panel, "Detections")
    qtbot.addWidget(tabs)
    with qtbot.waitExposed(tabs):
        tabs.show()
    tabs.setCurrentIndex(0)  # Detections tab is hidden

    # Load project while DetectionsPanel is not visible. This triggers setModel.
    load_project(project.folder)

    # Switch to Detections tab and let Qt settle geometry.
    tabs.setCurrentIndex(1)
    QCoreApplication.processEvents()

    detection_table = panel.ui.detections_table
    filter_row = detection_table.table()._filter_row
    col_count = panel._model.columnCount()
    # Find the rightmost non-suppressed, non-hidden column and assert its filter is visible.
    rightmost = None
    for col in range(col_count - 1, -1, -1):
        if not detection_table._table.isColumnHidden(col) and filter_row._slots[col].edit.isVisible():
            rightmost = col
            break
    assert rightmost is not None, "No visible, non-suppressed column found"
    assert filter_row._slots[rightmost].edit.isVisible(), (
        f"Filter input for column {rightmost} is not visible after switching to a previously-hidden tab"
    )


def test_numeric_filter_greater_than(panel: DetectionsPanel) -> None:
    # Fixture confidences are 0.5, 0.6, 0.7 per campaign. > 0.55 keeps 4 rows.
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["Confidence"], "0.55", FilterOp.GREATER_THAN)
    rows = _visible(panel)
    assert len(rows) == 4
    assert all(r.confidence > 0.55 for r in rows)


def test_clear_filter_via_empty_text_with_default_op(panel: DetectionsPanel) -> None:
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "MSD-1", FilterOp.CONTAINS)
    assert panel._model.rowCount() == 3
    panel.ui.detections_table.table().setColumnFilter(COLUMNS_BY_NAME["ARU"], "", FilterOp.CONTAINS)
    assert panel._model.rowCount() == 6


def test_not_blank_filter_can_be_switched_back_from_the_funnel(qtbot, panel: DetectionsPanel) -> None:
    """The funnel must stay clickable while a value-less op grays out the input."""

    with qtbot.waitExposed(panel):
        panel.show()
    filter_row = panel.ui.detections_table.table()._filter_row
    col = panel._model.index_of("Comment")
    slot = filter_row._slots[col]
    original_op = default_op(slot.kind)

    filter_row.set_filter(col, "", FilterOp.NOT_BLANK)
    assert panel._model.rowCount() == 0
    assert not slot.edit.isEnabled()

    def _pick_original_op() -> None:
        menu = QApplication.activePopupWidget()
        if menu is None:
            # A dead funnel opens no menu. The asserts below report it.
            return
        action = next(a for a in menu.actions() if a.text() == label_for(original_op))
        action.trigger()
        menu.close()

    QTimer.singleShot(0, _pick_original_op)
    qtbot.mouseClick(slot.button, Qt.MouseButton.LeftButton)
    QCoreApplication.processEvents()

    assert filter_row._slots[col].op is original_op
    assert slot.edit.isEnabled()
    assert panel._model.rowCount() == 6


def test_hiding_a_column_resets_its_blank_filter(panel: DetectionsPanel) -> None:
    detection_table = panel.ui.detections_table
    filter_row = detection_table.table()._filter_row
    col = panel._model.index_of("Comment")
    slot = filter_row._slots[col]
    original_op = filter_row._slots[col].op

    filter_row.set_filter(col, "", FilterOp.NOT_BLANK)
    assert panel._model.rowCount() == 0

    detection_table.table().setColumnVisible(col, False)
    detection_table.table().setColumnVisible(col, True)

    assert panel._model.rowCount() == 6
    assert filter_row._slots[col].op is original_op
    assert slot.edit.isEnabled()
    QCoreApplication.processEvents()


def test_picking_the_checked_not_blank_again_lifts_the_filter(panel: DetectionsPanel) -> None:
    filter_row = panel.ui.detections_table.table()._filter_row
    col = panel._model.index_of("Comment")
    slot = filter_row._slots[col]
    original_op = filter_row._slots[col].op

    def _pick_not_blank() -> None:
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        action = next(a for a in menu.actions() if a.text() == label_for(FilterOp.NOT_BLANK))
        action.trigger()
        menu.close()

    QTimer.singleShot(0, _pick_not_blank)
    filter_row._show_op_menu(col)
    assert filter_row._slots[col].op is FilterOp.NOT_BLANK
    assert panel._model.rowCount() == 0

    QTimer.singleShot(0, _pick_not_blank)
    filter_row._show_op_menu(col)
    assert filter_row._slots[col].op is original_op
    assert slot.edit.isEnabled()
    assert not slot.button._active
    assert panel._model.rowCount() == 6
    QCoreApplication.processEvents()


def test_time_of_day_filter_wraps_midnight(panel: DetectionsPanel) -> None:
    col = panel._model.index_of("Recording_Time")
    panel.ui.detections_table.table().setColumnFilter(col, "22:00 - 04:30", FilterOp.TIME_OF_DAY_RANGE)
    rows = _visible(panel)
    assert len(rows) == 2
    assert all("T04:00" in r.recording_time for r in rows)


def test_distinct_values_for_set_popup(panel: DetectionsPanel) -> None:
    assert panel._model.distinct_values(panel._model.index_of("ARU")) == ["MSD-1", "MSD-2"]
    # The play column never offers values.
    assert panel._model.distinct_values(0) == []


def test_distinct_values_are_those_of_the_campaign_shown(panel: DetectionsPanel) -> None:
    _pick_campaign(panel, "beta")

    assert panel._model.distinct_values(panel._model.index_of("ARU")) == ["MSD-2"]


def test_funnel_menu_is_one_of_flow(panel: DetectionsPanel) -> None:
    """End-to-end: pick "Is one of..." in the funnel menu, check a value in
    the set popup, apply, and see the canonical text and filtered rows.

    QMenu.exec blocks, so both popups are driven from single-shot timers
    (monkeypatching QMenu.exec on the class does not intercept in PySide6).
    The set popup opens via its own deferred single-shot after the op menu
    closes, so the second handler retries until it appears.
    """

    detection_table = panel.ui.detections_table
    filter_row = detection_table.table()._filter_row
    col = panel._model.index_of("ARU")

    def _handle_set_popup(attempts: int = 0) -> None:
        popup_menu = QApplication.activePopupWidget()
        set_popup = popup_menu.findChild(SetPopup) if popup_menu else None
        if set_popup is None:
            assert attempts < 50, "set popup never appeared"
            QTimer.singleShot(20, lambda: _handle_set_popup(attempts + 1))
            return
        set_popup._list.item(0).setCheckState(Qt.CheckState.Checked)
        apply_button = next(
            b for b in set_popup.findChildren(QPushButton) if b.text() == "Apply"
        )
        apply_button.click()

    def _pick_is_one_of() -> None:
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        action = next(a for a in menu.actions() if a.text() == "Is one of...")
        QTimer.singleShot(20, _handle_set_popup)
        action.trigger()
        menu.close()

    QTimer.singleShot(0, _pick_is_one_of)
    filter_row._show_op_menu(col)
    QCoreApplication.processEvents()

    assert filter_row._slots[col].edit.text() == "MSD-1"
    assert filter_row._slots[col].op is FilterOp.IS_ANY_OF
    rows = _visible(panel)
    assert rows and all(r.aru == "MSD-1" for r in rows)


def test_typing_a_filter_keeps_focus_in_the_filter_input(qtbot, panel: DetectionsPanel) -> None:
    """Filtering out the selected row must not move focus to the table,
    where the armed shortcuts would swallow the rest of the typing."""
    with qtbot.waitExposed(panel):
        panel.show()
    filter_row = panel.ui.detections_table.table()._filter_row
    edit = filter_row._slots[panel._model.index_of("ARU")].edit
    edit.setFocus()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is edit)

    qtbot.keyClicks(edit, "MSD-2")
    # Wait out the debounce until the filter has applied (row selection and
    # player sync included).
    qtbot.waitUntil(lambda: panel._model.rowCount() == 3)
    QCoreApplication.processEvents()

    assert QApplication.focusWidget() is edit


def test_enter_in_filter_input_applies_and_focuses_table(qtbot, panel: DetectionsPanel) -> None:
    with qtbot.waitExposed(panel):
        panel.show()
    detection_table = panel.ui.detections_table
    edit = detection_table.table()._filter_row._slots[panel._model.index_of("ARU")].edit
    edit.setFocus()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is edit)

    qtbot.keyClicks(edit, "MSD-2")
    qtbot.keyClick(edit, Qt.Key.Key_Return)

    # Applied immediately, without waiting out the 300 ms debounce.
    assert panel._model.rowCount() == 3
    focused = QApplication.focusWidget()
    assert focused in (detection_table._table, detection_table._table.viewport())
    # Drain the deferred player prepare (armed by the row auto-select) inside
    # the test. Firing during teardown would touch half-destroyed widgets.
    QCoreApplication.processEvents()


def test_column_menu_no_qaction_error(panel: DetectionsPanel) -> None:
    """Column header context menu must not raise NameError (B1 regression: QAction removed from imports)."""
    detection_table = panel.ui.detections_table
    # Close the popup in the next event-loop tick so exec() unblocks.
    QTimer.singleShot(0, lambda: (w := QApplication.activePopupWidget()) and w.close())
    detection_table.table()._show_column_menu(QPoint(100, 10))
    assert detection_table._model is not None
    assert detection_table._model.columnCount() > 1


def test_showing_the_panel_focuses_the_table(qtbot, panel: DetectionsPanel) -> None:
    """Navigating to the panel must hand focus to the table.

    The single-key shortcuts (Space, T/F/U, ...) are WidgetShortcut-scoped to
    the inner table, so a pre-selected row alone leaves Space going nowhere.
    """
    table = panel.ui.detections_table.table()
    with qtbot.waitExposed(panel):
        panel.show()

    qtbot.waitUntil(lambda: QApplication.focusWidget() in (table, table.viewport()))
    # Drain the deferred player prepare armed by the row auto-select.
    QCoreApplication.processEvents()


def test_space_toggles_the_player_after_navigating_to_the_panel(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    """End to end: the pre-selected row is playable with Space, no click first."""
    detection_table = panel.ui.detections_table
    monkeypatch.setattr(detection_table, "_present", lambda *a, **k: None)
    toggled: list[bool] = []
    monkeypatch.setattr(detection_table._player, "isVisible", lambda: True)
    monkeypatch.setattr(detection_table._player, "toggle", lambda: toggled.append(True))

    with qtbot.waitExposed(panel):
        panel.show()
    table = detection_table.table()
    qtbot.waitUntil(lambda: QApplication.focusWidget() in (table, table.viewport()))

    qtbot.keyClick(table, Qt.Key.Key_Space)
    assert toggled == [True]
    QCoreApplication.processEvents()


@pytest.mark.parametrize(
    ("key", "method"),
    [
        (Qt.Key.Key_W, "show_whole_file"),
        (Qt.Key.Key_Z, "show_detection"),
        (Qt.Key.Key_Plus, "zoom_in"),
        (Qt.Key.Key_Equal, "zoom_in"),
        (Qt.Key.Key_Minus, "zoom_out"),
    ],
)
def test_the_zoom_keys_reach_the_spectrogram(qtbot, panel: DetectionsPanel, monkeypatch, key, method) -> None:
    detection_table = panel.ui.detections_table
    monkeypatch.setattr(detection_table, "_present", lambda *a, **k: None)
    monkeypatch.setattr(detection_table._player, "isVisible", lambda: True)
    called: list[str] = []
    monkeypatch.setattr(SpectrogramWidget, method, lambda self: called.append(method))
    _show_with_table_focused(qtbot, panel)

    qtbot.keyClick(detection_table.table(), key)

    assert called == [method]
    QCoreApplication.processEvents()


def test_reload_does_not_steal_focus_from_a_filter_input(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    """A campaign switch reloads rows, but focus belongs to whatever the user
    is typing in, not the table."""
    monkeypatch.setattr(panel.ui.detections_table, "_present", lambda *a, **k: None)
    with qtbot.waitExposed(panel):
        panel.show()
    edit = panel.ui.detections_table.table()._filter_row._slots[panel._model.index_of("ARU")].edit
    edit.setFocus()
    qtbot.waitUntil(lambda: QApplication.focusWidget() is edit)

    _pick_campaign(panel, panel.ui.campaign_combo.itemText(1))
    qtbot.waitUntil(lambda: panel._model.rowCount() == 3)

    assert QApplication.focusWidget() is edit
    QCoreApplication.processEvents()


def test_edit_then_filter_sees_new_value(panel: DetectionsPanel) -> None:
    col = panel._model.index_of("Verified")
    assert panel._model.setData(panel._model.index(0, col), "true")
    panel.ui.detections_table.table().setColumnFilter(col, "true", FilterOp.EQUALS)
    assert panel._model.rowCount() == 1


def test_edit_then_sort_sees_new_value(panel: DetectionsPanel) -> None:
    col = panel._model.index_of("Comment")
    last = panel._model.rowCount() - 1
    target = panel._model.row_id_at(last)
    assert panel._model.setData(panel._model.index(last, col), "aaa")
    panel._model.sort_by_priority([(col, Qt.SortOrder.DescendingOrder)])
    assert panel._model.row_id_at(0) == target


def test_reload_does_not_reselect_an_unrelated_row(qtbot, panel: DetectionsPanel) -> None:
    """Row ids restart in every new store, so a reload must not match on id alone."""
    table = panel.ui.detections_table
    view = table.table()
    view.setCurrentIndex(view.model().index(3, 1))
    picked = panel._model.row_id_at(table._table.mapToSourceRow(3))
    # Loading already selected row 0, so wait for the deferred prepare of row 3.
    qtbot.waitUntil(lambda: table._current_row is not None and table._current_row[1] == picked, timeout=2000)

    _read_detections(qtbot, panel)
    QCoreApplication.processEvents()

    assert view.currentIndex().row() == 0


def test_context_detections_are_other_visible_rows_in_the_same_file(panel: DetectionsPanel) -> None:
    model = panel._model
    row_id, current = model.row_id_at(0), _detection(panel, 0)
    assert row_id is not None
    ctx = panel.ui.detections_table._context_detections_for(row_id, current)
    expected = [
        (d.start_time, d.end_time)
        for r, d in enumerate(_visible(panel))
        if d.file == current.file and model.row_id_at(r) != row_id
    ]
    assert sorted((region.start_s, region.end_s) for region in ctx) == sorted(expected)
    assert len(ctx) == 2  # the fixture has 3 rows per campaign, all in f.wav


def _quiet(panel: DetectionsPanel, monkeypatch) -> None:
    """Keep row selection from priming the player with the dummy f.wav."""
    monkeypatch.setattr(panel.ui.detections_table, "_present", lambda *a, **k: None)


def _select_rows(panel: DetectionsPanel, rows: list[int]) -> None:
    view = panel.ui.detections_table.table()
    flags = QItemSelectionModel.SelectionFlag
    view.selectionModel().clearSelection()
    for row in rows:
        view.selectionModel().select(view.model().index(row, 0), flags.Select | flags.Rows)


def _row_menu(panel: DetectionsPanel, row: int, column: str):
    """The context menu for a right click on *column* of visible *row*."""
    view = panel.ui.detections_table.table()
    return panel.ui.detections_table._build_row_menu(view.model().index(row, panel._model.index_of(column)))


def _find_action(menu: QMenu, text: str) -> QAction | None:
    for action in menu.actions():
        if action.text() == text:
            return action
        submenu = action.menu()
        if isinstance(submenu, QMenu):
            found = _find_action(submenu, text)
            if found is not None:
                return found
    return None


def _menu_action(menu: QMenu, text: str) -> QAction:
    action = _find_action(menu, text)
    assert action is not None
    return action


def _clipboard() -> str:
    return QApplication.clipboard().text()


def test_context_menu_copies_the_clicked_cell(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "ARU"), "Copy Cell").trigger()
    assert _clipboard() == "MSD-1"


def test_context_menu_copies_the_selected_row_as_tab_separated_text(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "ARU"), "Copy Row").trigger()

    fields = _clipboard().split("\t")
    # Default sort puts the highest confidence of alpha / MSD-1 first.
    assert fields[:2] == ["alpha", "MSD-1"]
    assert "0.7" in fields
    assert "\n" not in _clipboard()


def test_context_menu_copies_several_selected_rows(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0, 1, 3])
    _menu_action(_row_menu(panel, 1, "ARU"), "Copy 3 Rows").trigger()

    lines = _clipboard().split("\n")
    assert [line.split("\t")[:2] for line in lines] == [["alpha", "MSD-1"], ["alpha", "MSD-1"], ["beta", "MSD-2"]]


def test_context_menu_copies_rows_with_a_header_line(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "ARU"), "Copy Row with Headers").trigger()

    header, row = (line.split("\t") for line in _clipboard().split("\n"))
    assert header[:2] == ["Campaign", "ARU"]
    assert len(header) == len(row)
    # Hidden by default, and the play column has no content to copy.
    assert "Start_Time" not in header
    assert "" not in header


def test_copied_rows_have_the_exported_columns(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    panel.ui.detections_table.table().setColumnVisible(panel._model.index_of("ARU"), False)

    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "Species"), "Copy Row with Headers").trigger()

    names, row = (line.split("\t") for line in _clipboard().split("\n"))
    assert names == panel._visible_column_names()
    assert row[names.index("Species")] == "Robin"
    assert "ARU" not in names


def test_copied_rows_keep_one_line_per_row_when_a_comment_has_tabs_or_newlines(
    panel: DetectionsPanel, monkeypatch
) -> None:
    _quiet(panel, monkeypatch)
    panel._model.setData(panel._model.index(0, panel._model.index_of("Comment")), "two\tbirds\nfar away")
    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "ARU"), "Copy Row with Headers").trigger()

    header, row = (line.split("\t") for line in _clipboard().split("\n"))
    assert len(header) == len(row)
    assert "two birds far away" in row


def test_copy_shortcut_copies_the_selected_rows(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    with qtbot.waitExposed(panel):
        panel.show()
    table = panel.ui.detections_table.table()
    qtbot.waitUntil(lambda: QApplication.focusWidget() in (table, table.viewport()))
    _select_rows(panel, [3, 4])
    QApplication.clipboard().setText("stale")

    qtbot.keySequence(table, QKeySequence(QKeySequence.StandardKey.Copy))

    assert [line.split("\t")[0] for line in _clipboard().split("\n")] == ["beta", "beta"]
    QCoreApplication.processEvents()


def test_context_menu_copies_the_audio_file_path(panel: DetectionsPanel, project: ProjectSettings, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "ARU"), "Copy File Path").trigger()
    assert _clipboard() == str(project.folder / _detection(panel, 0).file)


def test_context_menu_opens_the_audio_file_folder(panel: DetectionsPanel, project: ProjectSettings, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    opened: list[Path] = []
    monkeypatch.setattr("pam_analyzer.ui.detection_table.open_in_file_manager", opened.append)
    _select_rows(panel, [0])
    _menu_action(_row_menu(panel, 0, "ARU"), "Open Audio File Folder").trigger()
    assert opened == [(project.folder / _detection(panel, 0).file).parent]


def test_open_audio_file_folder_is_disabled_when_the_folder_is_missing(
    panel: DetectionsPanel, tmp_path: Path, monkeypatch
) -> None:
    _quiet(panel, monkeypatch)
    panel.ui.detections_table.setAudioRoot(tmp_path / "unplugged")
    _select_rows(panel, [0])
    assert not _menu_action(_row_menu(panel, 0, "ARU"), "Open Audio File Folder").isEnabled()


def test_context_menu_filters_by_the_clicked_value(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    col = panel._model.index_of("ARU")
    _menu_action(_row_menu(panel, 4, "ARU"), "Filter by This Value").trigger()

    assert {d.aru for d in _visible(panel)} == {"MSD-2"}
    filter_row = panel.ui.detections_table.table()._filter_row
    # The filter row shows the filter, so the user can see and edit it.
    assert filter_row._slots[col].edit.text() == "MSD-2"
    assert filter_row._slots[col].op is FilterOp.EQUALS
    QCoreApplication.processEvents()


def test_context_menu_filters_a_blank_cell_with_the_blank_operator(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    comment = panel._model.index_of("Comment")
    panel._model.setData(panel._model.index(0, comment), "keep")
    _menu_action(_row_menu(panel, 1, "Comment"), "Filter by This Value").trigger()

    assert panel._model.rowCount() == 5
    assert panel.ui.detections_table.table()._filter_row._slots[comment].op is FilterOp.BLANK
    QCoreApplication.processEvents()


def test_context_menu_clears_all_filters(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    assert not _menu_action(_row_menu(panel, 0, "ARU"), "Clear All Filters").isEnabled()
    _menu_action(_row_menu(panel, 4, "ARU"), "Filter by This Value").trigger()
    _menu_action(_row_menu(panel, 0, "Species"), "Filter by This Value").trigger()
    assert panel._model.rowCount() == 3

    _menu_action(_row_menu(panel, 0, "ARU"), "Clear All Filters").trigger()

    assert panel._model.rowCount() == 6
    filter_row = panel.ui.detections_table.table()._filter_row
    assert filter_row._slots[panel._model.index_of("ARU")].edit.text() == ""
    assert filter_row._slots[panel._model.index_of("Species")].op is FilterOp.CONTAINS
    QCoreApplication.processEvents()


def test_filter_row_clear_button_shows_every_row_again(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    aru_col = panel._model.index_of("ARU")
    filter_row = panel.ui.detections_table.table()._filter_row
    filter_row.set_filter(aru_col, "MSD-1", FilterOp.EQUALS)
    assert panel._model.rowCount() == 3

    filter_row._slots[aru_col].clear.click()

    assert panel._model.rowCount() == 6
    assert not panel._model.has_filters()


def test_context_menu_offers_no_cell_actions_on_the_play_column(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0])
    view = panel.ui.detections_table.table()
    menu = panel.ui.detections_table._build_row_menu(view.model().index(0, 0))
    assert not _menu_action(menu, "Copy Cell").isEnabled()
    assert not _menu_action(menu, "Filter by This Value").isEnabled()
    assert _menu_action(menu, "Copy Row").isEnabled()


def test_context_menu_below_the_last_row_only_offers_clearing_filters(panel: DetectionsPanel) -> None:
    menu = panel.ui.detections_table._build_row_menu(QModelIndex())
    assert [a.text() for a in menu.actions()] == ["Clear All Filters"]


def test_context_menu_marks_all_selected_rows(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0, 2])
    _menu_action(_row_menu(panel, 0, "ARU"), "True").trigger()
    assert [d.verified for d in _visible(panel)[:3]] == [VerifiedState.TRUE, VerifiedState.UNSET, VerifiedState.TRUE]

    _menu_action(_row_menu(panel, 0, "ARU"), "Recheck").trigger()
    assert [d.verified for d in _visible(panel)[:3]] == [
        VerifiedState.RECHECK, VerifiedState.UNSET, VerifiedState.RECHECK
    ]

    _menu_action(_row_menu(panel, 0, "ARU"), "Unset").trigger()
    assert {d.verified for d in _visible(panel)} == {VerifiedState.UNSET}


def test_verified_shortcut_marks_all_selected_rows(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [1, 2])
    panel.ui.detections_table._set_verified("false")
    assert [d.verified for d in _visible(panel)[:3]] == [VerifiedState.UNSET, VerifiedState.FALSE, VerifiedState.FALSE]


def test_r_key_marks_the_selected_rows_for_recheck(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    with qtbot.waitExposed(panel):
        panel.show()
    table = panel.ui.detections_table.table()
    qtbot.waitUntil(lambda: QApplication.focusWidget() in (table, table.viewport()))
    _select_rows(panel, [1, 2])

    qtbot.keySequence(table, QKeySequence("R"))

    assert [d.verified for d in _visible(panel)[:3]] == [
        VerifiedState.UNSET, VerifiedState.RECHECK, VerifiedState.RECHECK
    ]


def test_context_menu_exports_only_the_selected_rows_as_snippets(
    qtbot,
    panel: DetectionsPanel, project: ProjectSettings, tmp_path: Path, monkeypatch, toasts
) -> None:
    _quiet(panel, monkeypatch)
    _prepare_snippet_export(panel, project, tmp_path, monkeypatch)
    starts: list[float] = []
    monkeypatch.setattr(
        _EXTRACT, lambda _src, start, _end, _dst: starts.append(start)
    )
    _select_rows(panel, [0, 2])
    _menu_action(_row_menu(panel, 0, "ARU"), "Export Selected as Audio Snippets…").trigger()
    qtbot.waitUntil(lambda: bool(toasts))

    assert starts == [_detection(panel, 0).start_time, _detection(panel, 2).start_time]
    [(kind, _title, text, _kwargs)] = toasts
    assert kind == "success"
    assert "2 snippets" in text


def test_right_click_selects_an_unselected_row_but_keeps_a_multi_selection(
    qtbot, panel: DetectionsPanel, monkeypatch
) -> None:
    _quiet(panel, monkeypatch)
    with qtbot.waitExposed(panel):
        panel.show()
    view = panel.ui.detections_table.table()
    aru = panel._model.index_of("ARU")

    def right_click(row: int) -> None:
        pos = view.visualRect(view.model().index(row, aru)).center()
        qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=pos)

    right_click(4)
    assert panel.ui.detections_table.selectedRows() == [4]

    _select_rows(panel, [1, 2, 4])
    right_click(2)
    assert panel.ui.detections_table.selectedRows() == [1, 2, 4]
    QCoreApplication.processEvents()


def test_marking_several_rows_emits_one_data_change(panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    _select_rows(panel, [0, 2, 3])
    verified = panel._model.index_of("Verified")
    changes: list[tuple[int, int, int, int]] = []
    panel._model.dataChanged.connect(
        lambda top_left, bottom_right, _roles: changes.append(
            (top_left.row(), top_left.column(), bottom_right.row(), bottom_right.column())
        )
    )

    panel.ui.detections_table._set_verified("true")

    assert changes == [(0, verified, 3, verified)]
    assert [d.verified.value for d in _visible(panel)][:4] == ["true", "", "true", "true"]
    assert len(panel._project.review.store._dirty) == 3


def test_model_set_annotation_rejects_bad_input(panel: DetectionsPanel) -> None:
    assert not panel._model.set_annotation([0, 1], "Verified", "maybe")
    assert not panel._model.set_annotation([0, 1], "Species", "Crow")
    assert not panel._model.set_annotation([], "Verified", "true")
    assert not panel._model.set_annotation([0, 99], "Verified", "true")
    assert len(panel._project.review.store._dirty) == 0


def test_selected_rows_after_select_all_does_not_query_every_cell(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    class CountingModel(DetectionsTableModel):
        flags_calls = 0

        def flags(self, index):
            self.flags_calls += 1
            return super().flags(index)

    model = CountingModel()
    model.set_store(panel._model.store)
    table = DetectionTable()
    qtbot.addWidget(table)
    monkeypatch.setattr(table, "_present", lambda *a, **k: None)
    table.setModel(model)
    table.table().selectAll()
    model.flags_calls = 0

    assert table.selectedRows() == list(range(model.rowCount()))
    menu = table._build_row_menu(table.table().model().index(0, 1))
    assert f"Copy {model.rowCount()} Rows" in [action.text() for action in menu.actions()]
    assert model.flags_calls < model.rowCount()


def test_right_click_position_opens_the_menu_for_the_cell_under_it(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    _quiet(panel, monkeypatch)
    with qtbot.waitExposed(panel):
        panel.show()
    view = panel.ui.detections_table.table()
    _select_rows(panel, [1])
    seen: list[str] = []

    def _copy_cell_and_close() -> None:
        menu = QApplication.activePopupWidget()
        assert isinstance(menu, QMenu)
        seen.extend(a.text() for a in menu.actions())
        _menu_action(menu, "Copy Cell").trigger()
        menu.close()

    # QMenu.exec blocks, so the popup is driven from a single-shot timer.
    QTimer.singleShot(0, _copy_cell_and_close)
    view.customContextMenuRequested.emit(view.visualRect(view.model().index(1, panel._model.index_of("ARU"))).center())

    assert "Export Selected as Audio Snippets…" in seen
    assert _clipboard() == "MSD-1"
    QCoreApplication.processEvents()


def test_the_player_restores_and_saves_the_playback_settings(qtbot, services) -> None:
    AppSettings().playback_volume = (0.4, False)
    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    qtbot.addWidget(panel)
    menu = panel.ui.detections_table._player.output_menu
    assert menu._volume_slider.value() == 40

    menu._volume_slider.setValue(70)
    assert AppSettings().playback_volume == (0.7, False)


def test_opening_reads_each_csv_once_and_off_the_ui_thread(
    qtbot, services, project: ProjectSettings, load_project, monkeypatch
) -> None:
    replace(project, detections_view=DetectionsView(campaign="beta")).save()
    panel = DetectionsPanel(services.project, services.snippet_export, AppSettings())
    qtbot.addWidget(panel)
    reads: list[tuple[str, bool]] = []
    real_read = detection_store_module.read_detections_csv

    def recording_read(path: Path):
        reads.append((path.parent.name, threading.current_thread() is threading.main_thread()))
        return real_read(path)

    monkeypatch.setattr(detection_store_module, "read_detections_csv", recording_read)

    load_project(project.folder)
    QCoreApplication.processEvents()

    assert sorted(reads) == [("alpha", False), ("beta", False)]
    assert panel.ui.campaign_combo.currentText() == "beta"
    assert panel._model.rowCount() == 3


def test_creating_a_campaign_reads_no_csv(qtbot, services, panel: DetectionsPanel, monkeypatch) -> None:
    reads: list[Path] = []
    real_read = detection_store_module.read_detections_csv

    def recording_read(path: Path):
        reads.append(path)
        return real_read(path)

    monkeypatch.setattr(detection_store_module, "read_detections_csv", recording_read)

    with qtbot.waitSignal(services.project.inventory.analysisChanged, timeout=5000):
        services.project.campaigns.create("gamma", FilterMode.LOCATION, LatLon(48.0, 11.0), "", "")
    QCoreApplication.processEvents()

    assert reads == []
    assert panel._model.rowCount() == 6


def test_the_table_is_read_only_while_the_detections_are_read(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    release = threading.Event()
    real_load = detection_store_module.DetectionStore.load_combined

    def held_load(folder: Path):
        assert release.wait(10)
        return real_load(folder)

    monkeypatch.setattr(detection_store_module.DetectionStore, "load_combined", held_load)
    idx = panel._model.index(0, COLUMNS_BY_NAME["Verified"])
    assert panel._model.flags(idx) & Qt.ItemFlag.ItemIsEditable

    panel._read_detections()

    assert not panel._model.flags(idx) & Qt.ItemFlag.ItemIsEditable
    assert not panel._model.setData(idx, "true")
    assert panel.ui.info_label.text() == "6 detections  (loading, read-only)"
    with qtbot.waitSignal(panel._project.review.storeChanged, timeout=5000):
        release.set()
    assert panel._model.flags(idx) & Qt.ItemFlag.ItemIsEditable
    assert panel.ui.info_label.text() == "6 detections"


def _show_with_table_focused(qtbot, panel: DetectionsPanel) -> None:
    with qtbot.waitExposed(panel):
        panel.show()
    panel.activateWindow()
    table = panel.ui.detections_table.table()
    qtbot.waitUntil(lambda: QApplication.focusWidget() in (table, table.viewport()))


def _focus(qtbot, widget: QWidget) -> None:
    widget.setFocus(Qt.FocusReason.MouseFocusReason)
    qtbot.waitUntil(lambda: QApplication.focusWidget() is widget)


def _table_has_focus(panel: DetectionsPanel) -> bool:
    table = panel.ui.detections_table.table()
    return QApplication.focusWidget() in (table, table.viewport())


def test_space_plays_again_after_toggling_best_detections(qtbot, panel: DetectionsPanel, monkeypatch) -> None:
    """Space on the focused box toggles it, and the next Space reaches the player."""
    detection_table = panel.ui.detections_table
    monkeypatch.setattr(detection_table, "_present", lambda *a, **k: None)
    toggled: list[bool] = []
    monkeypatch.setattr(detection_table._player, "isVisible", lambda: True)
    monkeypatch.setattr(detection_table._player, "toggle", lambda: toggled.append(True))
    _show_with_table_focused(qtbot, panel)
    box = panel.ui.best_box
    _focus(qtbot, box)

    qtbot.keyClick(box, Qt.Key.Key_Space)
    assert box.isChecked()
    assert _table_has_focus(panel)

    qtbot.keyClick(QApplication.focusWidget(), Qt.Key.Key_Space)
    assert toggled == [True]
    QCoreApplication.processEvents()


def test_picking_a_spread_gives_focus_back_to_the_table(qtbot, panel: DetectionsPanel) -> None:
    _show_with_table_focused(qtbot, panel)
    box = panel.ui.best_box
    box.setChecked(True)
    combo = box.ui.spread_when_combo
    _focus(qtbot, combo)

    _spread_to(combo, SpreadKey.DAY)

    assert _table_has_focus(panel)
    QCoreApplication.processEvents()


def test_typing_a_count_keeps_focus_until_return(qtbot, panel: DetectionsPanel) -> None:
    _show_with_table_focused(qtbot, panel)
    box = panel.ui.best_box
    box.setChecked(True)
    spin = box.ui.max_per_spin
    _focus(qtbot, spin)
    spin.selectAll()

    qtbot.keyClicks(spin, "12")
    assert QApplication.focusWidget() is spin

    qtbot.keyClick(spin, Qt.Key.Key_Return)
    assert spin.value() == 12
    assert _table_has_focus(panel)
    QCoreApplication.processEvents()


def test_a_change_from_elsewhere_leaves_focus_where_it_is(qtbot, panel: DetectionsPanel) -> None:
    _show_with_table_focused(qtbot, panel)
    combo = panel.ui.campaign_combo
    _focus(qtbot, combo)

    panel.ui.best_box.setChecked(True)

    assert QApplication.focusWidget() is combo
    QCoreApplication.processEvents()


def test_picking_a_campaign_gives_focus_back_to_the_table(qtbot, panel: DetectionsPanel) -> None:
    _show_with_table_focused(qtbot, panel)
    _focus(qtbot, panel.ui.campaign_combo)

    _pick_campaign(panel, None)

    assert _table_has_focus(panel)
    QCoreApplication.processEvents()
