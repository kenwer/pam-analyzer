"""Smoke tests for the BirdNET panel."""

import dataclasses
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from pam_analyzer.app.services import Services
from pam_analyzer.domain import (
    AnalysisProgressSnapshot,
    AnalysisRunResult,
    Campaign,
    CampaignRunResult,
    DetectionStore,
    FilterMode,
    InstallProgress,
    LatLon,
    ProjectSettings,
    RunStatus,
)
from pam_analyzer.infrastructure.http_download import DownloadCancelled, DownloadError
from pam_analyzer.orchestrators import RunPhase
from pam_analyzer.ui.app_state import AppState
from pam_analyzer.ui.panels import birdnet_panel
from pam_analyzer.ui.panels.birdnet_panel import BirdNetPanel, _campaign_names_caption, ask_application_modal
from tests.conftest import ALT_MODEL_KEY, DEFAULT_MODEL_KEY, FAKE_MODEL_INFO

_MB = 1024 * 1024


class _FakeRunner:
    def __init__(self, model_key: str = DEFAULT_MODEL_KEY) -> None:
        self.model_key = model_key
        self.model_info = dataclasses.replace(
            FAKE_MODEL_INFO, name=f"{model_key} model", info_url=f"https://example.org/{model_key}"
        )
        self.download_bytes = 0
        self.release = threading.Event()  # lets install_model() finish
        self.download_error: str | None = None
        self.result = AnalysisRunResult(status=RunStatus.COMPLETED)

    def missing_download_bytes(self) -> int:
        return self.download_bytes

    def install_model(self, progress, cancelled) -> None:
        progress(3 * _MB, 10 * _MB)
        while not self.release.wait(0.01):
            if cancelled():
                raise DownloadCancelled
        if self.download_error is not None:
            raise DownloadError(self.download_error)
        self.download_bytes = 0

    def count_audio_files(self, campaign_dir: Path) -> int:
        return 0

    def available_locales(self) -> list[str]:
        return ["en", "de", "fr"]

    def run(self, **kwargs) -> AnalysisRunResult:
        return self.result


def _runners() -> dict[str, _FakeRunner]:
    """Both shipped engines, in the order the real app registers them.

    The first key is the panel's default selection, so keeping v3.0 first
    matches production and keeps the single-engine expectations in the tests
    below valid.
    """
    return {
        DEFAULT_MODEL_KEY: _FakeRunner(DEFAULT_MODEL_KEY),
        ALT_MODEL_KEY: _FakeRunner(ALT_MODEL_KEY),
    }


def _fake_runner(panel: BirdNetPanel) -> _FakeRunner:
    runner = panel._runner
    assert isinstance(runner, _FakeRunner)
    return runner


@pytest.fixture
def analysis_runners() -> dict[str, _FakeRunner]:
    """The services fixture's runners, the same objects every panel of the test gets."""
    return _runners()


@pytest.fixture
def make_panel(services: Services, analysis_runners: dict[str, _FakeRunner]) -> Callable[[AppState], BirdNetPanel]:
    """Builds a panel on the services' model installs, as the main window does."""

    def make(state: AppState) -> BirdNetPanel:
        return BirdNetPanel(state, services.project, analysis_runners, services.model_install, services.analysis)

    return make


def _assert_idle_controls(panel: BirdNetPanel, model_key: str) -> None:
    button = panel.ui.run_button
    assert button.text() == f"Run {model_key}"
    assert not button.isChecked()
    assert button.isEnabled()
    assert panel.ui.model_combo.isEnabled()
    assert panel.ui.campaign_combo.isEnabled()


@pytest.fixture
def project_and_campaigns(tmp_path: Path):
    project_folder = tmp_path / "proj"
    project_folder.mkdir()
    campaigns = [
        Campaign(
            name="alpha",
            folder=project_folder / "alpha",
            species_filter_mode=FilterMode.LOCATION,
            location=LatLon(48.0, 11.0),
        ),
        Campaign(
            name="beta",
            folder=project_folder / "beta",
            species_filter_mode=FilterMode.LIST,
        ),
    ]
    for c in campaigns:
        c.create()
    proj = ProjectSettings(folder=project_folder)
    proj.save()
    return proj, campaigns


@pytest.fixture
def state(services, project_and_campaigns) -> AppState:
    return AppState(services.project.inventory, services.project.campaigns)


@pytest.fixture
def panel(qtbot, state: AppState, project_and_campaigns, load_project, make_panel) -> BirdNetPanel:
    proj, _ = project_and_campaigns
    p = make_panel(state)
    qtbot.addWidget(p)
    load_project(state, proj.folder)
    return p


def test_panel_loads_disabled_without_project(qtbot, services, make_panel):
    state = AppState(services.project.inventory, services.project.campaigns)
    p = make_panel(state)
    qtbot.addWidget(p)

    assert not p.ui.run_button.isEnabled()
    assert not p.ui.campaign_combo.isEnabled()


def test_campaign_combo_populates_on_project_load(panel: BirdNetPanel, project_and_campaigns):
    _proj, campaigns = project_and_campaigns
    combo = panel.ui.campaign_combo
    # "All campaigns" item + one per campaign
    assert combo.count() == len(campaigns) + 1
    assert combo.itemText(0) == f"All campaigns ({len(campaigns)})"


def test_campaign_caption_shows_location_for_location_campaign(panel: BirdNetPanel):
    # Discover order is most-recent first, so "beta" (LIST) is index 1, "alpha" (LOCATION) is 2.
    combo = panel.ui.campaign_combo
    alpha_idx = combo.findText("alpha")
    combo.setCurrentIndex(alpha_idx)
    assert "Location" in panel.ui.campaign_caption_label.text()


def test_campaign_caption_shows_species_list_for_list_campaign(panel: BirdNetPanel):
    combo = panel.ui.campaign_combo
    beta_idx = combo.findText("beta")
    combo.setCurrentIndex(beta_idx)
    assert "Species list" in panel.ui.campaign_caption_label.text()


def _make_completed_outcome(state: AppState, count: int = 42) -> AnalysisRunResult:
    """Plant a real CSV inside the alpha campaign folder so the disk-discovery
    after the run picks it up, and return a matching COMPLETED
    AnalysisRunResult for the run that produced it."""
    project = state.project
    assert project is not None
    campaign_dir = project.folder / "alpha"
    campaign_dir.mkdir(parents=True, exist_ok=True)
    (campaign_dir / "campaign.toml").touch()
    csv_path = campaign_dir / f"detections-{DEFAULT_MODEL_KEY}.csv"
    csv_path.write_text(
        "Species,Confidence\n" + "Robin,0.9\n" * count,
        encoding="utf-8",
    )
    return AnalysisRunResult(
        status=RunStatus.COMPLETED,
        campaigns=(
            CampaignRunResult(
                campaign_name="alpha",
                detections_csv=csv_path,
                detection_count=count,
                wav_count=10,
                aru_count=2,
                elapsed=1.5,
            ),
        ),
        elapsed=1.5,
    )


def _run(qtbot, panel: BirdNetPanel, outcome: AnalysisRunResult) -> None:
    """Run the selected campaigns to outcome with the Run button and wait for runFinished."""
    runner = _fake_runner(panel)
    runner.result = outcome
    runner.release.set()
    with qtbot.waitSignal(panel._analysis.runFinished, timeout=5000):
        panel.ui.run_button.click()


def _finish(qtbot, panel: BirdNetPanel, outcome: AnalysisRunResult) -> None:
    """Run to outcome and wait for the analysis inventory refresh the run starts."""
    with qtbot.waitSignal(panel._inventory.analysisChanged, timeout=5000):
        _run(qtbot, panel, outcome)


def _busy(panel: BirdNetPanel) -> bool:
    return panel._analysis.phase is not RunPhase.IDLE


def test_a_finished_run_switches_to_results_page(qtbot, panel: BirdNetPanel, state: AppState):
    result = _make_completed_outcome(state)
    _finish(qtbot, panel, result)

    assert panel.ui.status_stack.currentIndex() == 2  # page_results
    assert "42" in panel.ui.summary_label.text()


def test_completed_run_toasts_with_a_link_to_the_results(qtbot, panel: BirdNetPanel, state: AppState, toasts):
    _finish(qtbot, panel, _make_completed_outcome(state, count=1234))

    [(kind, _title, text, kwargs)] = toasts
    assert kind == "success"
    assert "1,234 detections in 1 campaign." in text
    assert kwargs["duration"] == 0
    requested: list[bool] = []
    panel.showResultsRequested.connect(lambda: requested.append(True))
    dict(kwargs["links"])["Show results"]()
    assert requested == [True]


def test_failed_run_stays_modal(qtbot, panel: BirdNetPanel, monkeypatch, toasts):
    warnings: list[tuple] = []
    monkeypatch.setattr("pam_analyzer.ui.panels.birdnet_panel.QMessageBox.warning", lambda *a: warnings.append(a))
    alerted: list[object] = []
    monkeypatch.setattr("pam_analyzer.ui.panels.birdnet_panel.QApplication.alert", lambda w, *_a: alerted.append(w))
    _run(qtbot, panel, AnalysisRunResult(status=RunStatus.FAILED, error="out of memory"))

    assert [w[1:] for w in warnings] == [("Analysis failed", "out of memory")]
    assert toasts == []
    assert alerted == [panel.window()]


def _write_reviewed_csv(campaign_folder: Path, model_key: str, verified: list[str]) -> None:
    rows = "".join(f"{campaign_folder.name},Robin,{v}\r\n" for v in verified)
    path = campaign_folder / f"detections-{model_key}.csv"
    path.write_text("Campaign,Species,Verified\r\n" + rows, encoding="utf-8", newline="")


@pytest.fixture
def questions(monkeypatch):
    """Records each replace-reviews question as (parent, title, text) and answers with answers[0], Yes if True."""
    asked: list[tuple] = []
    answers = [False]

    def question(*args):
        asked.append(args)
        return answers[0]

    monkeypatch.setattr(birdnet_panel, "ask_application_modal", question)
    return asked, answers


def test_the_replace_reviews_question_is_application_modal(qtbot, panel: BirdNetPanel) -> None:
    """No detection can be edited while it is open, so the count the user agrees to stays exact."""
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox

    seen: list[tuple] = []

    def answer() -> None:
        box = QApplication.activeModalWidget()
        assert isinstance(box, QMessageBox)
        seen.append((box.windowModality(), box.text()))
        box.button(QMessageBox.StandardButton.Yes).click()

    QTimer.singleShot(0, answer)
    assert ask_application_modal(panel, "Replace reviewed detections?", "Run anyway?")
    assert seen == [(Qt.WindowModality.ApplicationModal, "Run anyway?")]


def _select_campaign(panel: BirdNetPanel, name: str) -> None:
    panel.ui.campaign_combo.setCurrentIndex(panel.ui.campaign_combo.findText(name))


def test_run_over_reviewed_detections_asks_first_and_cancel_keeps_them(
    panel: BirdNetPanel, project_and_campaigns, questions
):
    _, campaigns = project_and_campaigns
    _write_reviewed_csv(campaigns[0].folder, DEFAULT_MODEL_KEY, ["true", "", "false"])
    asked, _ = questions
    _select_campaign(panel, "alpha")

    panel.ui.run_button.click()

    [(_parent, title, text, *_)] = asked
    assert title == "Replace reviewed detections?"
    assert "alpha (2 reviewed)" in text
    assert DEFAULT_MODEL_KEY in text
    assert not _busy(panel)
    _assert_idle_controls(panel, DEFAULT_MODEL_KEY)


def test_no_campaigns_run_leaves_the_controls_idle(panel: BirdNetPanel, toasts):
    # The combo has campaigns to offer, but none is selected
    panel.ui.campaign_combo.setCurrentIndex(-1)

    panel.ui.run_button.click()

    assert [title for _kind, title, *_ in toasts] == [DEFAULT_MODEL_KEY]
    _assert_idle_controls(panel, DEFAULT_MODEL_KEY)


def test_stop_disables_the_button_until_the_run_ends(qtbot, missing_panel: BirdNetPanel):
    button = missing_panel.ui.run_button

    button.click()
    assert button.text() == f"Stop {DEFAULT_MODEL_KEY}"
    assert button.isChecked()
    assert button.isEnabled()
    assert not missing_panel.ui.model_combo.isEnabled()

    button.click()
    assert _busy(missing_panel)
    assert button.isChecked()
    assert not button.isEnabled()
    assert missing_panel.ui.progress_label.text().startswith("Cancelling")

    qtbot.waitUntil(lambda: not _busy(missing_panel), timeout=5000)
    _assert_idle_controls(missing_panel, DEFAULT_MODEL_KEY)


def test_campaign_change_during_a_run_keeps_stop_enabled(qtbot, services, missing_panel: BirdNetPanel):
    button = missing_panel.ui.run_button
    button.click()

    campaigns = services.project.campaigns
    campaigns.reset(campaigns.campaigns, campaigns.folder)

    assert button.text() == f"Stop {DEFAULT_MODEL_KEY}"
    assert button.isEnabled()
    assert not missing_panel.ui.campaign_combo.isEnabled()
    button.click()
    qtbot.waitUntil(lambda: not _busy(missing_panel), timeout=5000)


def test_run_over_reviewed_detections_runs_when_confirmed(
    qtbot, panel: BirdNetPanel, project_and_campaigns, questions
):
    _, campaigns = project_and_campaigns
    _write_reviewed_csv(campaigns[1].folder, DEFAULT_MODEL_KEY, ["uncertain"])
    asked, answers = questions
    answers[0] = True
    panel.ui.campaign_combo.setCurrentIndex(0)
    _fake_runner(panel).release.set()

    panel.ui.run_button.click()

    [(_parent, _title, text, *_)] = asked
    assert "beta (1 reviewed)" in text
    assert "alpha" not in text
    assert _busy(panel)
    qtbot.waitUntil(lambda: not _busy(panel), timeout=5000)


def test_run_does_not_ask_without_reviews_of_the_selected_model(
    qtbot, panel: BirdNetPanel, project_and_campaigns, questions
):
    _, campaigns = project_and_campaigns
    _write_reviewed_csv(campaigns[0].folder, DEFAULT_MODEL_KEY, ["", ""])
    # Another model's reviews survive this run, so they are no reason to ask
    _write_reviewed_csv(campaigns[0].folder, ALT_MODEL_KEY, ["true"])
    asked, _ = questions
    _select_campaign(panel, "alpha")
    _fake_runner(panel).release.set()

    panel.ui.run_button.click()

    assert asked == []
    assert _busy(panel)
    qtbot.waitUntil(lambda: not _busy(panel), timeout=5000)


def test_run_saves_pending_detection_edits_before_asking_about_reviews(
    panel: BirdNetPanel, state: AppState, project_and_campaigns, questions
):
    _, campaigns = project_and_campaigns
    _write_reviewed_csv(campaigns[0].folder, DEFAULT_MODEL_KEY, ["", ""])
    state.review.load_campaign(campaigns[0].folder)
    state.review.store.set_annotation(0, "Verified", "true")
    state.review.mark_edited()
    asked, _ = questions
    _select_campaign(panel, "alpha")

    panel.ui.run_button.click()

    assert len(asked) == 1  # the pending edit counts as a review
    assert not _busy(panel)


@pytest.mark.usefixtures("short_save_delays")
def test_run_is_refused_while_detection_edits_cannot_be_saved(
    panel: BirdNetPanel, state: AppState, project_and_campaigns, questions, toasts, monkeypatch
):
    def fail(_store: DetectionStore) -> int:
        raise PermissionError("read-only")

    _, campaigns = project_and_campaigns
    _write_reviewed_csv(campaigns[0].folder, DEFAULT_MODEL_KEY, [""])
    state.review.load_campaign(campaigns[0].folder)
    monkeypatch.setattr(DetectionStore, "save_dirty", fail)
    state.review.store.set_annotation(0, "Verified", "true")
    state.review.mark_edited()
    errors: list[str] = []
    state.errorOccurred.connect(errors.append)
    asked, _ = questions
    _select_campaign(panel, "alpha")

    panel.ui.run_button.click()

    assert asked == []
    assert not _busy(panel)
    assert errors == ["Could not save the detection edits: read-only"]
    assert [kind for kind, *_ in toasts] == ["warning"]


def test_cancelled_run_still_shows_completed_campaigns(qtbot, panel: BirdNetPanel, state: AppState):
    """A cancelled run must surface the campaigns that finished before the
    cancel. Their CSVs are already on disk, so the panel shows the results
    page, not a blank idle page. Regression test for the original bug: a
    cancel over a multi-campaign run wiped the summary of the completed ones.
    """
    _make_completed_outcome(state, count=7)
    # The runner stopped early: it carries no in-memory campaigns, only the
    # CANCELLED outcome. The completed work is discovered from disk.
    _finish(qtbot, panel, AnalysisRunResult(status=RunStatus.CANCELLED))

    assert panel.ui.status_stack.currentIndex() == 2  # page_results
    assert "7" in panel.ui.summary_label.text()


def test_cancelled_before_any_csv_returns_to_idle(qtbot, panel: BirdNetPanel, state: AppState):
    """A cancel before any campaign wrote a CSV (and nothing on disk from a
    prior run) drops back to the idle page rather than lingering on progress.
    """
    pages: list[int] = []
    panel._analysis.runFinished.connect(lambda _r: pages.append(panel.ui.status_stack.currentIndex()))
    _finish(qtbot, panel, AnalysisRunResult(status=RunStatus.CANCELLED))

    # Before the inventory refresh lands, which renders the same empty inventory again
    assert pages == [0]  # page_idle
    assert panel.ui.status_stack.currentIndex() == 0


def test_finished_run_leaves_the_progress_page_before_the_refresh_lands(
    qtbot, panel: BirdNetPanel, state: AppState
):
    """The previous results show at once, and the refresh then adds the new run's CSV."""
    _finish(qtbot, panel, _make_completed_outcome(state, count=7))
    _make_completed_outcome(state, count=9)
    seen: list[tuple[int, str]] = []
    panel._analysis.runFinished.connect(
        lambda _r: seen.append((panel.ui.status_stack.currentIndex(), panel.ui.summary_label.text()))
    )

    _run(qtbot, panel, AnalysisRunResult(status=RunStatus.CANCELLED))

    [(page, summary)] = seen
    assert page == 2  # page_results
    assert "7 detections" in summary
    qtbot.waitUntil(lambda: "9 detections" in panel.ui.summary_label.text(), timeout=5000)


def test_loads_previous_results_from_disk(qtbot, services, tmp_path: Path, load_project, make_panel):
    """Opening a project that already has detection CSVs should surface them
    in the BirdNET panel without the user re-running analysis."""
    proj = ProjectSettings(folder=tmp_path / "loaded")
    proj.save()

    campaign_dir = proj.folder / "alpha"
    campaign_dir.mkdir(parents=True)
    (campaign_dir / "campaign.toml").touch()
    csv_path = campaign_dir / f"detections-{DEFAULT_MODEL_KEY}.csv"
    csv_path.write_text(
        "Species,Confidence\nRobin,0.9\nSparrow,0.8\nCrow,0.7\n",
        encoding="utf-8",
    )

    state = AppState(services.project.inventory, services.project.campaigns)
    panel = make_panel(state)
    qtbot.addWidget(panel)

    load_project(state, proj.folder)

    assert panel.ui.status_stack.currentIndex() == 2  # page_results
    assert len(services.project.inventory.analysis.campaigns) == 1
    # A single model carries no per-model breakdown (it would repeat the total).
    assert "3 detections" in panel.ui.summary_label.text()
    assert "[" not in panel.ui.summary_label.text()


def test_panel_shows_csvs_from_models_no_longer_shipped(qtbot, services, tmp_path: Path, load_project, make_panel):
    """All CSVs in a campaign are listed at once, whatever produced them.

    A campaign analyzed before the move to BirdNET v3.0 still holds its
    BirdNET-2.4 and Perch-2.0 files. Those are never rewritten, so the panel
    has to keep reading them. The Model column and the filename suffix are
    what tell the user which model each row came from.
    """
    proj = ProjectSettings(folder=tmp_path / "dual")
    proj.save()

    campaign_dir = proj.folder / "alpha"
    campaign_dir.mkdir(parents=True)
    (campaign_dir / "campaign.toml").touch()
    bn = campaign_dir / "detections-BirdNET-2.4.csv"
    bn.write_text("Species,Confidence\nRobin,0.9\n", encoding="utf-8")
    pc = campaign_dir / "detections-Perch-2.0.csv"
    pc.write_text("Species,Confidence\nCrow,0.7\nJay,0.6\n", encoding="utf-8")

    state = AppState(services.project.inventory, services.project.campaigns)
    panel = make_panel(state)
    qtbot.addWidget(panel)
    load_project(state, proj.folder)

    # Both rows visible: 1 (BirdNET 2.4) + 2 (Perch) = 3 detections, even
    # though neither model ships any more.
    assert "3 detections" in panel.ui.summary_label.text()
    assert panel._results_model.rowCount() == 2


def test_fresh_run_keeps_legacy_model_csvs_visible(qtbot, services, tmp_path: Path, load_project, make_panel):
    """A finished run leaves CSVs from retired models visible alongside it.

    Regression test: the in-memory result used to be replaced with only the
    fresh run's rows, so sibling CSVs vanished from the view. It also covers
    the upgrade path, where a campaign carries detections from BirdNET 2.4
    and Perch 2.0 that the app can still read but can no longer produce.
    """
    proj = ProjectSettings(folder=tmp_path / "seq")
    proj.save()
    campaign_dir = proj.folder / "alpha"
    campaign_dir.mkdir(parents=True)
    (campaign_dir / "campaign.toml").touch()
    # The on-disk artifact BirdNET would have written.
    (campaign_dir / "detections-BirdNET-2.4.csv").write_text(
        "Species,Confidence\nRobin,0.9\nWren,0.8\n", encoding="utf-8"
    )
    # And the artifact Perch wrote during its run.
    perch_csv = campaign_dir / "detections-Perch-2.0.csv"
    perch_csv.write_text("Species,Confidence\nCrow,0.7\n", encoding="utf-8")

    state = AppState(services.project.inventory, services.project.campaigns)
    panel = make_panel(state)
    qtbot.addWidget(panel)
    load_project(state, proj.folder)

    # Simulate Perch finishing: the runner has already written its CSV, and
    # The finished run triggers a fresh on-disk discovery.
    fresh_perch = AnalysisRunResult(
        status=RunStatus.COMPLETED,
        campaigns=(
            CampaignRunResult(
                campaign_name="alpha",
                detections_csv=perch_csv,
                detection_count=1,
                wav_count=1,
                aru_count=1,
                elapsed=0.5,
            ),
        ),
        elapsed=0.5,
    )
    _finish(qtbot, panel, fresh_perch)

    # Both CSVs are present: 2 BirdNET detections + 1 Perch = 3.
    assert panel.ui.status_stack.currentIndex() == 2  # page_results
    assert panel._results_model.rowCount() == 2
    # The summary breaks the totals down per model (ordered by count), and
    # singularizes "1 detection" / "1 CSV".
    text = panel.ui.summary_label.text()
    assert "3 detections  ·  2 CSVs" in text
    assert "[BirdNET-2.4: 2 detections, 1 CSV]   [Perch-2.0: 1 detection, 1 CSV]" in text


def test_project_switch_clears_stale_results(
    qtbot, panel: BirdNetPanel, state: AppState, tmp_path: Path, load_project
):
    """Opening a different project must drop the previous project's results.

    This locks in the cure for the original bug: panels showed stale BirdNET
    results from the previously opened project.
    """
    _finish(qtbot, panel, _make_completed_outcome(state))
    assert panel.ui.status_stack.currentIndex() == 2  # page_results
    assert panel._inventory.analysis.campaigns

    # Build a second project on disk and switch to it.
    other = ProjectSettings(folder=tmp_path / "other")
    other.save()
    load_project(state, other.folder)

    assert panel._inventory.analysis.campaigns == ()
    assert panel.ui.status_stack.currentIndex() == 0  # page_idle
    assert panel._results_model.rowCount() == 0
    assert panel.ui.summary_label.text() == ""


def test_model_combo_lists_both_engines(panel: BirdNetPanel):
    combo = panel.ui.model_combo
    assert [combo.itemData(i) for i in range(combo.count())] == [
        DEFAULT_MODEL_KEY,
        ALT_MODEL_KEY,
    ]
    # First entry wins for a project that names no model.
    assert panel.ui.run_button.text() == f"Run {DEFAULT_MODEL_KEY}"


def test_selecting_a_model_switches_runner_and_persists(panel: BirdNetPanel, project_and_campaigns):
    """Picking an engine has to survive reopening the project.

    The panel writes the choice straight to the project TOML rather than to
    app settings, so the model travels with the study folder.
    """
    proj, _ = project_and_campaigns
    _choose_model(panel, ALT_MODEL_KEY)

    assert panel._runner.model_key == ALT_MODEL_KEY
    assert panel.ui.run_button.text() == f"Run {ALT_MODEL_KEY}"
    panel._app_state.flush()
    assert ProjectSettings.load(proj.folder).analysis_model == ALT_MODEL_KEY


def _choose_model(panel: BirdNetPanel, key: str) -> None:
    """Pick a model as the user does, which emits activated as well."""
    index = panel.ui.model_combo.findData(key)
    panel.ui.model_combo.setCurrentIndex(index)
    panel.ui.model_combo.activated.emit(index)


def test_invariant_3_a_model_selected_by_code_writes_no_settings(
    qtbot, panel: BirdNetPanel, project_and_campaigns, tmp_path: Path, services, load_project
):
    """Restoring a project's model, or any other programmatic selection, renders it but saves nothing."""
    proj, _ = project_and_campaigns
    other = ProjectSettings(folder=tmp_path / "other", analysis_model=ALT_MODEL_KEY)
    other.save()
    load_project(panel._app_state, other.folder)
    assert panel._runner.model_key == ALT_MODEL_KEY

    combo = panel.ui.model_combo
    combo.setCurrentIndex(combo.findData(DEFAULT_MODEL_KEY))
    assert panel._runner.model_key == DEFAULT_MODEL_KEY
    panel._app_state.flush()

    assert ProjectSettings.load(other.folder).analysis_model == ALT_MODEL_KEY
    assert ProjectSettings.load(proj.folder).analysis_model == proj.analysis_model


def test_project_saved_with_an_unknown_model_falls_back(qtbot, services, tmp_path, load_project, make_panel):
    """A project naming a retired engine (e.g. Perch) must still open.

    The stored value is left untouched rather than overwritten, so the
    project keeps its record of what actually produced the existing CSVs.
    """
    folder = tmp_path / "retired"
    folder.mkdir()
    ProjectSettings(folder=folder, analysis_model="Perch-2.0").save()

    state = AppState(services.project.inventory, services.project.campaigns)
    p = make_panel(state)
    qtbot.addWidget(p)
    load_project(state, folder)

    assert p._runner.model_key == DEFAULT_MODEL_KEY
    assert ProjectSettings.load(folder).analysis_model == "Perch-2.0"


def _snap(phase: str, done: int, total: int, detail: str | None = None) -> AnalysisProgressSnapshot:
    return AnalysisProgressSnapshot(
        campaign="",
        campaign_index=0,
        total_campaigns=2,
        files_done=done,
        files_total=total,
        phase=phase,
        phase_detail=detail,
    )


def test_model_caption_shows_selected_runner(panel: BirdNetPanel):
    assert f'href="https://example.org/{DEFAULT_MODEL_KEY}"' in panel.ui.model_caption_label.text()
    combo = panel.ui.model_combo
    combo.setCurrentIndex(combo.findData(ALT_MODEL_KEY))
    assert f'href="https://example.org/{ALT_MODEL_KEY}"' in panel.ui.model_caption_label.text()


def test_campaign_caption_lists_all_campaigns(panel: BirdNetPanel):
    assert panel.ui.campaign_combo.currentIndex() == 0
    caption = panel.ui.campaign_caption_label.text()
    assert "alpha" in caption and "beta" in caption
    assert panel.ui.campaign_caption_label.toolTip() == ""


def test_campaign_caption_shortens_a_long_list():
    names = [f"c{i}" for i in range(28)]
    assert _campaign_names_caption(names) == "c0, c1, c2 +25 more"
    assert _campaign_names_caption(names[:3]) == "c0, c1, c2"


def test_info_panel_not_downloaded_status(qtbot, state: AppState, analysis_runners, make_panel):
    analysis_runners[DEFAULT_MODEL_KEY].download_bytes = 5 * 1024 * 1024
    p = make_panel(state)
    qtbot.addWidget(p)
    assert p._model_status.status_label.text() == "Model not downloaded (5 MB)"


def test_run_download_updates_the_progress_page(panel: BirdNetPanel):
    panel._on_install_progress(InstallProgress(3 * _MB, 10 * _MB))
    assert panel.ui.progress_label.text() == f"Downloading {DEFAULT_MODEL_KEY} model  ·  3 / 10 MB"
    assert (panel.ui.progress_bar.value(), panel.ui.progress_bar.maximum()) == (3, 10)


def test_info_refreshes_after_run(qtbot, panel: BirdNetPanel):
    runner = _fake_runner(panel)
    runner.download_bytes = 5 * 1024 * 1024
    panel._refresh_model_status()
    assert panel._model_status.status_label.text().startswith("Model not downloaded")
    _run(qtbot, panel, AnalysisRunResult(status=RunStatus.CANCELLED))  # its install leaves nothing missing
    assert panel._model_status.status_label.text() == ""


def test_progress_page_prepares_once_the_run_download_completes(panel: BirdNetPanel):
    panel._on_install_progress(InstallProgress(3 * _MB, 10 * _MB))
    panel._on_install_progress(InstallProgress(10 * _MB, 10 * _MB))
    assert panel.ui.progress_label.text() == "Preparing…"
    assert panel.ui.progress_bar.maximum() == 0


@pytest.fixture
def missing_panel(qtbot, state: AppState, project_and_campaigns, load_project, services, analysis_runners, make_panel):
    """A panel whose two engines both still need 5 MB.

    Not handed to qtbot.addWidget: pytest-qt deletes those widgets before
    fixture teardown, and a deleted panel never receives the finished signal
    of a download still running.
    """
    for runner in analysis_runners.values():
        runner.download_bytes = 5 * 1024 * 1024
    p = make_panel(state)
    load_project(state, project_and_campaigns[0].folder)
    yield p
    for runner in analysis_runners.values():
        runner.release.set()
    qtbot.waitUntil(lambda: not services.tasks.activity_labels(), timeout=5000)
    p.deleteLater()


def _status(panel: BirdNetPanel) -> str:
    return panel._model_status.status_label.text()


def _select(panel: BirdNetPanel, key: str) -> None:
    panel.ui.model_combo.setCurrentIndex(panel.ui.model_combo.findData(key))


def test_download_link_downloads_in_the_background(qtbot, missing_panel: BirdNetPanel):
    missing_panel._model_status.downloadRequested.emit()
    qtbot.waitUntil(lambda: _status(missing_panel) == "Downloading model 3 / 10 MB", timeout=5000)
    assert missing_panel.ui.model_combo.isEnabled()
    assert missing_panel._model_status.action_button.text() == "Cancel"
    _fake_runner(missing_panel).release.set()
    qtbot.waitUntil(lambda: _status(missing_panel) == "", timeout=5000)
    assert missing_panel._model_status.action_button.isHidden()


def test_switching_engines_keeps_each_download_running(qtbot, missing_panel: BirdNetPanel):
    missing_panel._model_status.downloadRequested.emit()
    qtbot.waitUntil(lambda: _status(missing_panel) == "Downloading model 3 / 10 MB", timeout=5000)
    _select(missing_panel, ALT_MODEL_KEY)
    assert _status(missing_panel) == "Model not downloaded (5 MB)"
    missing_panel._model_status.downloadRequested.emit()
    qtbot.waitUntil(lambda: _status(missing_panel) == "Downloading model 3 / 10 MB", timeout=5000)
    _select(missing_panel, DEFAULT_MODEL_KEY)
    assert _status(missing_panel) == "Downloading model 3 / 10 MB"
    assert missing_panel._model_install.install_progress(ALT_MODEL_KEY) == (3 * _MB, 10 * _MB)


def test_cancel_link_stops_the_download(qtbot, missing_panel: BirdNetPanel):
    missing_panel._model_status.downloadRequested.emit()
    qtbot.waitUntil(lambda: _status(missing_panel) == "Downloading model 3 / 10 MB", timeout=5000)
    missing_panel._model_status.cancelRequested.emit()
    qtbot.waitUntil(lambda: _status(missing_panel) == "Model not downloaded (5 MB)", timeout=5000)
    assert missing_panel._model_install.install_progress(DEFAULT_MODEL_KEY) is None


def test_failed_download_toasts_and_offers_the_link_again(qtbot, missing_panel: BirdNetPanel, toasts):
    _fake_runner(missing_panel).download_error = "huggingface.co answered 503 Service Unavailable."
    missing_panel._model_status.downloadRequested.emit()
    _fake_runner(missing_panel).release.set()
    qtbot.waitUntil(lambda: bool(toasts), timeout=5000)
    [(kind, title, text, _kwargs)] = toasts
    assert kind == "warning"
    assert title == "Model download failed"
    assert "503" in text
    assert _status(missing_panel) == "Model not downloaded (5 MB)"
    assert missing_panel._model_status.action_button.text() == "Download now"


def test_run_takes_over_a_background_download(qtbot, missing_panel: BirdNetPanel):
    """Run cancels the background download and installs as its own first step, so Stop cancels it."""
    missing_panel._model_status.downloadRequested.emit()
    qtbot.waitUntil(lambda: _status(missing_panel) == "Downloading model 3 / 10 MB", timeout=5000)
    missing_panel.ui.run_button.click()
    qtbot.waitUntil(lambda: missing_panel._model_install.install_progress(DEFAULT_MODEL_KEY) is None, timeout=5000)
    expected = f"Downloading {DEFAULT_MODEL_KEY} model  ·  3 / 10 MB"
    qtbot.waitUntil(lambda: missing_panel.ui.progress_label.text() == expected, timeout=5000)
    _fake_runner(missing_panel).release.set()
    qtbot.waitUntil(lambda: not _busy(missing_panel), timeout=5000)


def test_caption_has_licence_and_link(panel: BirdNetPanel):
    info = panel._runner.model_info
    caption = panel.ui.model_caption_label.text()
    assert caption.startswith(f"{info.licence} · ")
    assert f'href="{info.info_url}"' in caption
    # Word joiners after slashes keep the link on one line
    assert f">{info.info_url.removeprefix('https://')}</a>" in caption.replace("\u2060", "")
    assert "/\u2060" in caption


def test_running_downloads_are_named_for_the_quit_prompt(qtbot, missing_panel: BirdNetPanel, services):
    assert services.tasks.activity_labels() == ()
    missing_panel._model_status.downloadRequested.emit()
    assert services.tasks.activity_labels() == (f"{DEFAULT_MODEL_KEY} model model download",)
