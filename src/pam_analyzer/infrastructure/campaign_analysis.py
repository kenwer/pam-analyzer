"""One campaign's analysis, from finding its audio files to writing its CSV.

    preparing   find the files, resolve the species filter, write the applied lists
    analyzing   session.run(files), the lib handing each finished file to
                CampaignDetections through on_file_complete
    saving      write the CSV once
    done
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ..domain import (
    AnalysisPhase,
    AnalysisProgress,
    AnalysisProgressSnapshot,
    AnalysisSettings,
    Campaign,
    CancelledError,
    FilterMode,
    ResolvedSpeciesFilter,
    paths,
)
from ..domain import detection_schema as schema
from ..domain.analysis_run_result import CampaignRunResult
from ..domain.detection_store import write_detections_csv
from ._analysis_helpers import list_audio_files, write_species_list_files
from .birdnet_errors import session_log_path
from .campaign_detections import CampaignDetections
from .species_taxa import read_list_names

if TYPE_CHECKING:
    from birdnet import AcousticFilePredictionResult, AcousticPredictionSession, AcousticProgressStats

    from .base_analysis_runner import AcousticModel, BaseAnalysisRunner


class CampaignAnalysis:
    """Runs one campaign on an already loaded model. Use once."""

    def __init__(
        self,
        runner: BaseAnalysisRunner,
        model: AcousticModel,
        campaign: Campaign,
        settings: AnalysisSettings,
        preferred_lang: str,
        progress: AnalysisProgress,
        campaign_index: int,
        total_campaigns: int,
    ) -> None:
        self._runner = runner
        self._model = model
        self._campaign = campaign
        self._settings = settings
        self._preferred_lang = preferred_lang
        self._progress = progress
        self._campaign_index = campaign_index
        self._total_campaigns = total_campaigns
        self._log_prefix = runner.log_prefix
        self._session: AcousticPredictionSession | None = None
        self._files_total = 0

    def run(self) -> CampaignRunResult:
        t0 = time.monotonic()
        self._report("preparing", detail="Finding audio files")
        files = list_audio_files(self._campaign.folder)
        self._files_total = len(files)
        resolved = self._resolve_species_filter(files)
        detections = CampaignDetections(
            self._campaign,
            resolved,
            known_species=self._runner._known_output_species(),
            preferred_lang_map=self._runner.taxonomy.locale_label_map(self._preferred_lang),
            min_conf=self._settings.min_conf,
            model_key=self._runner.model_key,
        )
        unreadable = self._analyze(files, detections) if files else []

        csv_path = schema.campaign_csv_for_model(self._campaign.folder, self._runner.model_key)
        self._report("saving", files_done=self._files_total, detail=f"Saving {len(detections):,} detections")
        write_detections_csv(csv_path, detections.in_order(), list(schema.COLUMN_NAMES))
        detections.log_summary(self._log_prefix)
        self._report("done", files_done=self._files_total)
        return CampaignRunResult(
            campaign_name=self._campaign.name,
            detections_csv=csv_path,
            detection_count=len(detections),
            wav_count=self._files_total,
            aru_count=detections.aru_count,
            elapsed=time.monotonic() - t0,
            warnings=(f"{len(unreadable):,} file(s) could not be read as audio. The log names them.",) if unreadable else (),
        )

    def _resolve_species_filter(self, files: list[Path]) -> ResolvedSpeciesFilter:
        """Resolve the allow-lists and write them next to the CSV.

        Resolved before the session opens, so LOCATION mode pays for the geo
        model during 'preparing'. The written lists mark must-haves with a
        comment the list parser ignores, so lines can be pasted back into a
        campaign's species_list.txt.
        """
        species_filter = self._campaign.load_species_filter()
        by_location = species_filter.mode is FilterMode.LOCATION and species_filter.location is not None
        self._report(
            "preparing",
            detail="Looking up the species expected at this location" if by_location else "Reading the species list",
        )
        resolved = species_filter.resolve(
            files,
            self._runner.taxonomy.region_species_scientific,
            resolve_names=read_list_names,
        )
        write_species_list_files(self._campaign.folder, resolved.per_week_allowed, resolved.must_haves)
        return resolved

    def _analyze(self, files: list[Path], detections: CampaignDetections) -> list[Path]:
        """Run the session over files and return the ones the lib could not read as audio."""
        # The lib's first stats callback replaces this detail with the ETA
        self._report("analyzing", detail="Starting workers")

        def on_file(result: AcousticFilePredictionResult) -> None:
            rows = map(self._runner._parse_row, result.to_structured_array())
            detections.add_file(Path(str(result.inputs[0])), rows)

        name = self._campaign.name
        logging.info("%s: opening predict session for campaign %s (%d files)...", self._log_prefix, name, len(files))
        with self._runner._predict_session(
            self._model, self._settings, files_total=len(files), on_stats=self._on_stats, on_file=on_file
        ) as session:
            self._session = session
            try:
                result = session.run(files)
            except Exception as exc:
                logging.info("%s: session.run() raised for campaign %s: %s", self._log_prefix, name, exc)
                self._save_birdnet_session_log(session_log_path(exc))
                # A Stop reaches here as the RuntimeError of session.cancel(). A raising
                # on_file arrives as a RuntimeError too, but without a pending cancel.
                if isinstance(exc, RuntimeError) and self._progress.is_cancelled():
                    raise CancelledError() from exc
                raise
            self._report("analyzing", files_done=len(files), detail="Stopping workers")
        logging.info("%s: predict session closed for campaign %s.", self._log_prefix, name)
        if self._progress.is_cancelled():
            raise CancelledError()
        unreadable = sorted(Path(str(p)) for p in result.get_unprocessed_files())
        for path in unreadable:
            logging.warning("%s: could not read as audio: %s", self._log_prefix, path)
        return unreadable

    def _on_stats(self, stats: AcousticProgressStats) -> None:
        """Forward the lib's progress, and stop the session once the user cancels.

        files_done comes from the share of segments done rather than a count of
        finished files, which would stall on a long recording and then jump.
        """
        if self._progress.is_cancelled():
            if self._session is None:
                return  # the next callback cancels, once the session is set
            try:
                self._session.cancel()
            except RuntimeError:
                pass  # the session is already torn down
            return
        eta = stats.est_remaining_time_hhmmss
        self._report(
            "analyzing",
            files_done=min(self._files_total, round(stats.progress_pct / 100.0 * self._files_total)),
            detail=f"Campaign ETA {eta}" if eta else None,
        )

    def _report(self, phase: AnalysisPhase, *, files_done: int = 0, detail: str | None = None) -> None:
        # files_total is 0 while preparing, which the UI shows as a busy bar
        self._progress.report(
            AnalysisProgressSnapshot(
                campaign=self._campaign.name,
                campaign_index=self._campaign_index,
                total_campaigns=self._total_campaigns,
                files_done=files_done,
                files_total=0 if phase == "preparing" else self._files_total,
                phase=phase,
                phase_detail=detail,
            )
        )

    def _save_birdnet_session_log(self, birdnet_log: Path | None) -> None:
        """Copy birdnet's session log next to ours as soon as an error surfaces.

        birdnet writes it into the temp dir and renames it only at the end of
        session.__exit__, which a teardown that raises or blocks never reaches.
        """
        if birdnet_log is None or not birdnet_log.exists():
            return
        dest = paths.log_dir() / f"birdnet-session-{self._log_prefix}-{self._campaign.name}-crash.log"
        try:
            shutil.copyfile(birdnet_log, dest)
            logging.info("%s: copied birdnet session log to %s", self._log_prefix, dest)
        except Exception as exc:  # best-effort: never shadow the real error
            logging.warning("%s: failed to copy birdnet session log: %s", self._log_prefix, exc)
