"""Ports and value objects for the BirdNET analysis boundary.

AnalysisRunner is the structural seam for analysis: Birdnet30Runner
implements it for production, and tests supply a FakeRunner that satisfies
the protocol structurally (duck typing).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from .analysis_run_result import AnalysisRunResult
from .values import AnalysisSettings, LatLon

if TYPE_CHECKING:
    from .campaign import Campaign


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """Static facts about one engine's model, shown under the model combo."""

    name: str
    info_url: str
    licence: str


class CancelledError(Exception):
    """Raised by AnalysisRunner when progress.is_cancelled() flips to True."""


AnalysisPhase = Literal["preparing", "analyzing", "saving", "done"]


@dataclass(frozen=True, slots=True)
class AnalysisProgressSnapshot:
    """A single progress update from the runner.

    files_total may be 0 before counting completes.
    phase_detail carries an optional extra string (e.g. current file basename)
    that the UI may render alongside the phase.
    """

    campaign: str
    campaign_index: int  # 1-based
    total_campaigns: int
    files_done: int
    files_total: int
    phase: AnalysisPhase
    phase_detail: str | None = None


@dataclass(frozen=True, slots=True)
class InstallProgress:
    """Bytes of the missing model files a run has downloaded before it analyses."""

    done: int
    total: int


class AnalysisProgress(Protocol):
    def report(self, snapshot: AnalysisProgressSnapshot) -> None: ...
    def is_cancelled(self) -> bool: ...


class AnalysisRunner(Protocol):
    # Short filesystem-safe identifier for this runner. Used as a suffix
    # on output CSV filenames so multiple model runs can coexist in one
    # campaign directory, and as the per-row Model column value so the
    # repo can route edits back to the right file.
    @property
    def model_key(self) -> str: ...

    @property
    def model_info(self) -> ModelInfo: ...

    def missing_download_bytes(self) -> int: ...
    def install_model(self, progress: Callable[[int, int], None], cancelled: Callable[[], bool]) -> None: ...
    def count_audio_files(self, campaign_dir: Path) -> int: ...
    def available_locales(self) -> list[str]: ...

    def expected_species(self, location: LatLon) -> frozenset[str]:
        """The animals this model emits that the geo model expects at location in any week.

        Runs the geo model, so call it only once the model is installed. It
        answers within tens of milliseconds, fast enough for the UI thread.
        """
        ...

    def run(
        self,
        *,
        campaigns: list[Campaign],
        settings: AnalysisSettings,
        preferred_lang: str,
        progress: AnalysisProgress,
    ) -> AnalysisRunResult: ...


def shared_locales(runners: Iterable[AnalysisRunner]) -> tuple[str, ...]:
    """Locale codes every shipped model can localize into.

    The project's language setting is model-independent and one campaign may
    be analyzed by several models, so offering a code only some of them ship
    would put the same bird under two names in the Species column. The
    intersection is what the setting can promise for any run.
    """
    sets = [set(runner.available_locales()) for runner in runners]
    if not sets:
        return ()
    return tuple(sorted(set.intersection(*sets)))
