"""Base class for AnalysisRunner implementations.

BaseAnalysisRunner is the engine half of a run: it loads the model once,
opens one inference session per campaign, and reads the model's names.
Subclasses supply _load_model and a `taxonomy` binding for their model's
species axis, geo filter and locale set. A model whose scores or result rows
are not BirdNET's also overrides _scoring_options and _parse_row.

Everything else about a campaign, from finding its files to writing its
CSV, is CampaignAnalysis, and turning rows into detections is
CampaignDetections.
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from ..domain import (
    AnalysisProgress,
    AnalysisSettings,
    Campaign,
    CancelledError,
    ModelInfo,
)
from ..domain.analysis_run_result import AnalysisRunResult, CampaignRunResult, RunStatus
from . import model_store
from ._analysis_helpers import RunGlobalProgress, count_audio_files
from .birdnet_errors import failure_message
from .campaign_analysis import CampaignAnalysis
from .campaign_detections import ParsedRow
from .http_download import DownloadError
from .model_store import ModelPackage
from .species_names import canonical_set
from .taxonomy_services import TaxonomyServices, normalize_lang_code, split_sci_common

if TYPE_CHECKING:
    from birdnet import (
        AcousticFilePredictionResult,
        AcousticModelPerchV2,
        AcousticModelV2_4,
        AcousticModelV3_0,
        AcousticPredictionSession,
        AcousticProgressStats,
    )

    type AcousticModel = AcousticModelV2_4 | AcousticModelV3_0 | AcousticModelPerchV2


class BaseAnalysisRunner(ABC):
    """Shared scaffold for AnalysisRunner implementations.

    The public interface (run, count_audio_files, available_locales)
    matches what AnalysisRunner callers expect. Concrete subclasses provide
    model-specific behaviour via _load_model, and may override
    _scoring_options and _parse_row.
    """

    model_key: str
    log_prefix: ClassVar[str]
    taxonomy: ClassVar[TaxonomyServices]  # The label axis, geo filter and locale set of the model this runner loads
    package: ClassVar[ModelPackage]  # The files this engine downloads on its first run

    @property
    def model_info(self) -> ModelInfo:
        return self.package.info

    def missing_download_bytes(self) -> int:
        """Bytes install_model() has to download, 0 when everything is in place."""
        return model_store.missing_bytes(self.package.artifacts())

    def install_model(self, progress: Callable[[int, int], None], cancelled: Callable[[], bool]) -> None:
        """Download this engine's missing files.

        Raises DownloadCancelled, or DownloadError with a message for the user.
        """
        try:
            model_store.install(self.package, progress, cancelled)
        except DownloadError as exc:
            # str(): a record holding exc would keep its traceback, and the calling task, alive
            logging.warning("%s: download failed: %s", self.log_prefix, str(exc))
            raise DownloadError(
                f"Downloading {self.model_info.name} failed: {str(exc).rstrip('.')}. "
                "Check the internet connection and try again."
            ) from exc

    def count_audio_files(self, campaign_dir: Path) -> int:
        return count_audio_files(campaign_dir)

    def available_locales(self) -> list[str]:
        return list(self.taxonomy.available_locales())

    def run(
        self,
        *,
        campaigns: list[Campaign],
        settings: AnalysisSettings,
        preferred_lang: str,
        progress: AnalysisProgress,
    ) -> AnalysisRunResult:
        t0 = time.monotonic()

        # Project files saved under the old birdnet_analyzer locale scheme
        # used short codes ('en', 'de'). The new lib uses 'en_us' / 'en_uk'
        # / 'de'. Normalise so a stale 'en' degrades to 'en_us' silently.
        preferred_lang = normalize_lang_code(preferred_lang)

        logging.info("%s: loading model...", self.log_prefix)
        model = self._load_model()
        logging.info("%s: model loaded.", self.log_prefix)

        per_campaign_totals = [count_audio_files(c.folder) for c in campaigns]
        run_total = sum(per_campaign_totals)
        run_progress = RunGlobalProgress(progress, run_total)

        # Each finished campaign has already written its CSV to disk, so a
        # cancel or a mid-batch failure must not throw the completed ones
        # away. Instead of raising past `results`, the loop stops and the
        # accumulated campaigns are returned with the outcome that ended it.
        results: list[CampaignRunResult] = []
        total = len(campaigns)
        files_completed = 0
        status = RunStatus.COMPLETED
        error: str | None = None
        for i, (campaign, campaign_total) in enumerate(
            zip(campaigns, per_campaign_totals, strict=True), start=1
        ):
            if progress.is_cancelled():
                status = RunStatus.CANCELLED
                break
            run_progress.start_campaign(files_completed)
            try:
                results.append(
                    self._run_campaign(
                        campaign,
                        settings,
                        preferred_lang,
                        run_progress,
                        i,
                        total,
                        model,
                    )
                )
            except CancelledError:
                status = RunStatus.CANCELLED
                break
            except Exception as exc:
                logging.exception(
                    "%s: campaign %s failed: %s", self.log_prefix, campaign.name, exc
                )
                status = RunStatus.FAILED
                error = failure_message(exc)
                break
            files_completed += campaign_total

        return AnalysisRunResult(
            status=status,
            campaigns=tuple(results),
            elapsed=time.monotonic() - t0,
            error=error,
        )

    def _run_campaign(
        self,
        campaign: Campaign,
        settings: AnalysisSettings,
        preferred_lang: str,
        progress: AnalysisProgress,
        campaign_index: int,
        total_campaigns: int,
        model: AcousticModel,
    ) -> CampaignRunResult:
        return CampaignAnalysis(
            self, model, campaign, settings, preferred_lang, progress, campaign_index, total_campaigns
        ).run()

    def _predict_session(
        self,
        model: AcousticModel,
        settings: AnalysisSettings,
        *,
        files_total: int,
        on_stats: Callable[[AcousticProgressStats], None],
        on_file: Callable[[AcousticFilePredictionResult], None],
    ) -> AcousticPredictionSession:
        """Open the inference session for one campaign.

        The options every model shares live here, and _scoring_options adds
        the ones that differ.

        custom_species_list is None because the per-week allow-list is applied
        to the result rows instead. The lib's mask is fixed for a session, so
        one session plus row-level checks gives the output of one session per
        week without warming the model up for each.

        top_k=None keeps every class that clears the threshold. The lib's
        result arrays are shaped (n_segments, width) at 7 bytes per slot, and
        since birdnet 1.7 width is the most classes that clear the threshold in
        any one segment, so the threshold bounds memory. Before that, None
        meant one column per class and the runners capped top_k at 50. No cap
        means nothing is cut before the allow-list. A cap could fill with
        out-of-region names and drop an in-region species ranked below them.

        keep_result=False hands each finished file to on_file and keeps no
        combined result. That result would pad every file to the longest one,
        so one day-long recording among thousands of short ones would need
        tens of GB.

        device="CPU" because the CoreML path runs slower than the CPU worker
        pool on every Mac measured.
        """
        return model.predict_session(
            custom_species_list=None,
            overlap_duration_s=settings.overlap,
            top_k=None,
            n_producers=1,
            device="CPU",
            show_stats="progress",
            progress_callback=on_stats,
            on_file_complete=on_file,
            keep_result=False,
            max_n_files=files_total,
            **self._scoring_options(settings),
        )

    def _known_output_species(self) -> AbstractSet[str]:
        """Every canonical species name this runner's model can emit.

        Canonicalised here rather than in TaxonomyServices because a runner
        may override _model_classes with a label set that never passes
        through it. It classifies a filter drop and it settles how a
        species-list line is read, and both compare against canonical names.
        """
        return canonical_set(self._model_classes())

    def _model_classes(self) -> AbstractSet[str]:
        """This model's own class labels, before canonicalisation.

        Defaults to the bound taxonomy's set. Overridden by a runner that
        borrows another generation's taxonomy for geo lookups and locale
        labels while emitting its own, wider set of classes.
        """
        return self.taxonomy.known_species_scientific()

    def _resolve_list_names(self, lines: frozenset[str]) -> frozenset[str]:
        """The domain's ResolveNames port for this runner.

        Reads each line the way this engine spells a list entry, then
        canonicalises it. Both sides of the comparison are canonical, so a
        name typed under either BirdNET generation matches whichever model
        runs without the set having to carry every spelling.
        """
        known = self._known_output_species()
        return canonical_set(self._read_list_entry(line, known) for line in lines)

    @staticmethod
    def _read_list_entry(line: str, known: AbstractSet[str]) -> str:
        """Read one line of a user's species list as a name this model emits.

        A line that already names one of the model's classes is that class,
        which is what keeps Perch's underscored sound events ('Acoustic_guitar')
        whole. Anything else came from a BirdNET species list, which spells one
        entry 'Scientific_Common', and loses its common-name half. That is also
        the right reading for a typo.

        One rule for every engine rather than one per engine: a line without an
        underscore splits to itself, so the two branches can only disagree
        about an underscored line, which is exactly what the axis settles.

        known is _known_output_species(), built once per list by the caller.
        """
        return line if line in known else line.split("_", 1)[0].strip()

    @abstractmethod
    def _load_model(self) -> AcousticModel:
        """Load the model once at the start of run().

        Called once per run(). The returned object must support
        predict_session(...) with the options _predict_session passes.
        """

    def _scoring_options(self, settings: AnalysisSettings) -> dict[str, Any]:
        """The predict_session options that differ between models.

        The confidence threshold in the model's units, its sigmoid handling,
        and the worker and batch sizes measured fastest for it. This default
        is BirdNET's: a threshold already on the 0-1 scale, the lib's
        sigmoid at neutral sensitivity, its default worker count and batches
        of 8. The BirdNET runners' docstrings record why.
        """
        return {
            "default_confidence_threshold": settings.min_conf,
            "apply_sigmoid": True,
            "sigmoid_sensitivity": 1.0,
            "n_workers": None,
            "batch_size": 8,
        }

    def _parse_row(self, raw_row: Any) -> ParsedRow:
        """Decode one raw lib result row.

        This default reads BirdNET's 'Scientific_Common' species_name and a
        confidence that is already a probability. A model whose labels or
        scores differ overrides it.
        """
        sci, common_en = split_sci_common(str(raw_row["species_name"]))
        return ParsedRow(
            start_time=float(raw_row["start_time"]),
            end_time=float(raw_row["end_time"]),
            label=sci,
            confidence=float(raw_row["confidence"]),
            emitted_en=common_en,
        )
