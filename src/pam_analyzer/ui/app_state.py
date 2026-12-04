"""Shared, observable application state.

A single instance is created in bootstrap and injected into every panel.
Replaces the module-level globals from the original NiceGUI app.
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, Signal

from ..domain import (
    AnalysisInventory,
    AudioInventory,
    Campaign,
    CardImportResult,
    FilterMode,
    LatLon,
    ProjectSettings,
)
from ..infrastructure import discover_analysis_inventory
from ..workers import AudioInventoryRefresher
from .auto_saver import AutoSaver
from .review_session import ReviewSession

_log = logging.getLogger(__name__)


class AppState(QObject):
    """The open project and the state derived from it, shared by every panel.

    AppState owns everything the user edits and decides when it is saved: the
    open ProjectSettings and the ReviewSession of the detections under review. Panels
    change the project only through update_project or save_project_fields,
    never with ProjectSettings.save(). Both write the change once edits pause.

    AppState saves pending changes before another project replaces the open
    one and before a campaign folder is renamed or deleted. Project calls
    flush_and_discard when it leaves the open project, the window calls flush
    when it loses focus, and flush_before_quitting.
    """

    projectChanged = Signal(object)  # ProjectSettings | None
    campaignsChanged = Signal(list)  # list[Campaign]
    statusMessage = Signal(str)
    errorOccurred = Signal(str)
    analysisStarted = Signal(str)  # model key of the runner that started
    analysisProgress = Signal(object)  # AnalysisProgressSnapshot
    analysisFinished = Signal(object)  # AnalysisRunResult
    analysisInventoryChanged = Signal(object)  # AnalysisInventory | None
    importStarted = Signal(str, object)  # campaign name, ImportSource (which flavor of import)
    importFinished = Signal()
    importResultsChanged = Signal(list)  # list[CardImportResult]
    audioInventoryChanged = Signal(object)  # AudioInventory

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        audio_refresher: AudioInventoryRefresher | None = None,
    ) -> None:
        super().__init__(parent)
        self._project: ProjectSettings | None = None
        self._campaigns: list[Campaign] = []
        self._analysis_inventory: AnalysisInventory | None = None
        self._import_results: list[CardImportResult] = []
        self._audio_inventory: AudioInventory = AudioInventory()
        self._audio_refresher = audio_refresher or AudioInventoryRefresher(self)
        self._audio_refresher.inventoryReady.connect(self.apply_resolved_audio_sizes)
        self._written_toml: bytes | None = None
        self._saver = AutoSaver(self._write_project, self)
        self._saver.saveFailed.connect(self._on_save_failed)
        self._review = ReviewSession(self)
        self._review.statusMessage.connect(self.statusMessage)
        self._review.errorOccurred.connect(self.errorOccurred)

    @property
    def project(self) -> ProjectSettings | None:
        return self._project

    @property
    def review(self) -> ReviewSession:
        return self._review

    @property
    def campaigns(self) -> list[Campaign]:
        return list(self._campaigns)

    @property
    def analysis_inventory(self) -> AnalysisInventory | None:
        return self._analysis_inventory

    @property
    def audio_inventory(self) -> AudioInventory:
        return self._audio_inventory

    def apply_loaded_project(
        self,
        project: ProjectSettings,
        campaigns: list[Campaign],
        audio_inventory: AudioInventory,
        analysis_inventory: AnalysisInventory | None,
    ) -> None:
        """Apply an already-loaded project bundle.

        The only entry point for a loaded project: Project runs load_project
        on a task and hands the results here to be applied on the UI thread.
        There is no synchronous alternative, so opening a project always goes
        through a real task, in the UI and in tests alike.

        The infrastructure load_project's audio pass is structure-only (see
        project_loader), so a bundle with audio arrives with sizes_pending
        true. apply_loaded_project is the single funnel every load goes
        through, so it is where the follow-up size resolution is triggered,
        rather than leaving each caller to remember to call
        resolve_pending_audio_sizes itself.
        """
        self._apply_project(project)
        self._apply_campaigns(campaigns)
        self._set_audio_inventory(audio_inventory)
        self.set_analysis_inventory(analysis_inventory)
        self.statusMessage.emit(f"Opened {project.name}")
        if audio_inventory.sizes_pending:
            self.resolve_pending_audio_sizes(project.folder, audio_inventory)

    def create_project(self, folder: Path) -> bool:
        """Initialize folder as a project and open it. False, after reporting why, if that failed."""
        try:
            project = ProjectSettings.create(folder)
        except Exception as exc:
            self.errorOccurred.emit(f"Failed to create {folder.name}: {exc}")
            return False
        self._apply_project(project)
        self.refresh_campaigns()
        self.statusMessage.emit(f"Created {project.name}")
        return True

    def update_project(self, project: ProjectSettings) -> None:
        """Apply a user edit of the open project and broadcast projectChanged.

        Deliberately does not go through _apply_project: that clears
        session-derived state (analysis results, inventory), which is only
        correct when switching projects. A settings edit cannot change the
        project folder, so nothing derived needs to be rebuilt.
        """
        if self._edit_project(project):
            self.projectChanged.emit(project)

    def close_project(self) -> None:
        """Write any pending project changes, then drop the in-memory project."""
        if self._project is None:
            return
        self._apply_project(None)
        self.refresh_campaigns()

    def save_project_fields(self, **fields: object) -> None:
        """Apply partial ProjectSettings edits and schedule a write, without a projectChanged broadcast.

        Used by settings editors (analysis model, min confidence, overlap,
        playback padding, the Examine view) that update their own widgets, so
        no other panel needs to react. Broadcasting on every slider tick would
        make every panel re-render mid-drag. The write is debounced, so a burst
        of edits becomes one write.
        """
        if self._project is not None:
            self._edit_project(replace(self._project, **fields))

    def flush(self, *, wait: bool = False) -> None:
        """Write the pending project changes and detection edits now. See AutoSaver.flush."""
        self._saver.flush(wait=wait)
        self._review.flush(wait=wait)

    def flush_and_discard(self) -> None:
        """Write the pending project changes and detection edits, then forget whatever failed to write."""
        self._saver.flush(wait=True)
        self._saver.discard()
        self._review.flush_and_discard()

    @contextmanager
    def moving_files(self) -> Generator[None]:
        """Write the pending edits before the block moves or deletes campaign files. See ReviewSession.moving_files."""
        self._saver.flush(wait=True)
        with self._review.moving_files():
            yield

    def flush_before_quitting(self) -> None:
        """Write the pending project changes and detection edits now, only logging a failure.

        An error message shown while the app quits could no longer be read.
        """
        with QSignalBlocker(self._saver), QSignalBlocker(self._review):
            self.flush(wait=True)

    def set_analysis_inventory(self, results: AnalysisInventory | None) -> None:
        if results is self._analysis_inventory:
            return
        self._analysis_inventory = results
        self.analysisInventoryChanged.emit(results)

    def refresh_analysis_inventory(self) -> None:
        """Rebuild the analysis results view from the on-disk CSV inventory.

        The panel calls this after every run (completed, cancelled, or
        failed) so sibling-model CSVs the user accumulated in earlier runs
        stay visible alongside the new one, and the campaigns that finished
        before a cancel or failure are surfaced too. Discovery is the only
        source of truth for what's been produced.
        """
        if self._project is None:
            self.set_analysis_inventory(None)
            return
        self.set_analysis_inventory(discover_analysis_inventory(self._project.folder))

    def append_import_result(self, result: CardImportResult) -> None:
        self._import_results.append(result)
        self.importResultsChanged.emit(list(self._import_results))
        # An import finished (success or error): files may have landed, so the
        # on-disk inventory probably changed. Re-scan rather than trying to
        # mutate the cached snapshot, since the diff is small and correctness
        # matters more than the rescan cost here.
        self.refresh_audio_inventory()

    def refresh_audio_inventory(self) -> None:
        """Rebuild the audio inventory from disk after the file set may have changed.

        The rebuild (structure walk plus per-file size stat) runs off the UI thread
        via the refresher, which walks the tree and stats every file. It hands the
        size-less tree back first, then the fully sized inventory, through
        apply_resolved_audio_sizes.
        """
        if self._project is None:
            self._set_audio_inventory(AudioInventory())
            return
        self._audio_refresher.refresh(self._project.folder)

    def resolve_pending_audio_sizes(self, folder: Path, inventory: AudioInventory) -> None:
        """Resolve per-file sizes for an inventory whose structure is already known.

        Used right after a project opens: load_project has already walked
        the tree (see project_loader), so the caller hands that size-less
        inventory back here rather than paying for a second walk. Runs off the
        UI thread through the same refresher as refresh_audio_inventory(). The
        result lands in apply_resolved_audio_sizes.
        """
        self._audio_refresher.refresh(folder, inventory)

    def create_campaign(
        self, campaign: Campaign, species_text: str, must_have_text: str
    ) -> None:
        """Create a campaign folder, write its species file, and rebuild derived state.

        Raises FileExistsError if the folder already exists (nothing is created
        or refreshed in that case). If the folder is created but writing the
        species file fails, derived state is still rebuilt and the OSError is
        re-raised so the caller can warn the user while treating the campaign as
        created.
        """
        campaign.create()
        try:
            campaign.write_species_filter(species_text, must_have_text)
        finally:
            self._reload_campaign_derived_state()

    def update_campaign(
        self,
        existing: Campaign,
        new_name: str,
        mode: FilterMode,
        location: LatLon | None,
        species_text: str,
        must_have_text: str,
    ) -> None:
        """Apply an edit to an existing campaign, then rebuild derived state.

        Performs an optional rename, saves the settings change, and rewrites the
        species file. A failed rename (OSError) propagates before anything else
        changes, so nothing is refreshed in that case.
        """
        campaign = self._rename(existing, new_name) if new_name != existing.name else existing
        updated = replace(campaign, species_filter_mode=mode, location=location)
        updated.save()
        updated.write_species_filter(species_text, must_have_text)
        self._reload_campaign_derived_state()

    def rename_campaign(self, campaign: Campaign, new_name: str) -> None:
        """Rename a campaign folder, then rebuild derived state.

        Routed through here, rather than the repo directly, so the audio
        inventory is rebuilt alongside the campaign list. A rename changes the
        on-disk folder name, and the inventory is keyed by name, so skipping the
        inventory rebuild would strand the renamed campaign's cached file count
        under its old name (the same stale-count bug as a delete or create).
        Propagates OSError on a failed rename before anything is refreshed.
        """
        self._rename(campaign, new_name)
        self._reload_campaign_derived_state()

    def _rename(self, campaign: Campaign, new_name: str) -> Campaign:
        with self.moving_files():
            renamed = campaign.rename(new_name)
        self._follow_campaign(campaign.name, new_name)
        return renamed

    def _follow_campaign(self, old_name: str, new_name: str | None) -> None:
        """Point the project's settings at a renamed or deleted (None) campaign.

        Runs before the campaign list is rebuilt, since the rebuild selects the
        saved campaign by name.
        """
        if self._project is not None:
            self._edit_project(self._project.follow_campaign(old_name, new_name))

    def delete_campaign(self, campaign: Campaign) -> None:
        """Delete a campaign folder and rebuild derived state."""
        with self.moving_files():
            campaign.delete()
        self._follow_campaign(campaign.name, None)
        self._reload_campaign_derived_state()

    def _reload_campaign_derived_state(self) -> None:
        """Rebuild everything derived from the set of campaign folders after a
        create, rename, or delete: the campaign list and the audio inventory.

        Centralized so a mutation cannot rebuild one and forget the other. That
        omission was the stale-file-count bug: a deleted campaign's cached
        inventory entry outlived the campaign and resurfaced under a reused name.
        """
        self.refresh_campaigns()
        self.refresh_audio_inventory()

    def apply_resolved_audio_sizes(self, folder: Path, inventory: AudioInventory) -> None:
        """Swap in an audio inventory a worker rebuilt off the UI thread.

        Two callers feed this slot, both through AudioInventoryRefresher. Project
        open applies a size-less inventory first (see load_project), and
        apply_loaded_project automatically calls resolve_pending_audio_sizes(),
        which resolves its sizes and hands them here. A post-import or
        post-mutation refresh_audio_inventory() call walks the tree from
        scratch and hands over the size-less tree and then the fully sized
        inventory.
        """
        if self._project is None or self._project.folder != folder:
            return
        self._set_audio_inventory(inventory)

    def _set_audio_inventory(self, inventory: AudioInventory) -> None:
        self._audio_inventory = inventory
        self.audioInventoryChanged.emit(inventory)

    def refresh_campaigns(self) -> None:
        campaigns = (
            Campaign.discover(self._project.folder)
            if self._project is not None
            else []
        )
        _log.debug("refresh_campaigns: %s", [c.name for c in campaigns])
        self._apply_campaigns(campaigns)

    def _apply_project(self, project: ProjectSettings | None) -> None:
        # Before the replacement, else the old project's pending changes are lost.
        self._saver.flush(wait=True)
        self._saver.discard()
        self._review.clear()
        self._project = project
        self._written_toml = project.to_toml() if project is not None else None
        # Clear session-scoped derived state before emitting projectChanged so
        # any panel that re-reads these properties during its render sees the
        # new (empty) session, not the previous project's results.
        if self._analysis_inventory is not None:
            self._analysis_inventory = None
            self.analysisInventoryChanged.emit(None)
        if self._import_results:
            self._import_results = []
            self.importResultsChanged.emit([])
        if self._audio_inventory.campaigns:
            self._audio_inventory = AudioInventory()
            self.audioInventoryChanged.emit(self._audio_inventory)
        self.projectChanged.emit(project)

    def _apply_campaigns(self, campaigns: list[Campaign]) -> None:
        self._campaigns = campaigns
        self.campaignsChanged.emit(list(campaigns))

    def _edit_project(self, project: ProjectSettings) -> bool:
        """Take project as the open project and schedule its write. False if nothing changed."""
        if self._project is None or project == self._project:
            return False
        self._project = project
        self._saver.schedule()
        return True

    def _write_project(self) -> None:
        """Save the open project, unless that would leave the file's bytes as they are."""
        assert self._project is not None
        data = self._project.to_toml()
        if data != self._written_toml:
            self._project.save()
            self._written_toml = data

    def _on_save_failed(self, error: str) -> None:
        self.errorOccurred.emit(f"Could not save the project settings: {error}")
