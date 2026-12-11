"""Supporting pieces for the analysis runner.

File discovery, run-wide progress, worker sizing, and the per-week
species-list TXT writer.

Module-level functions rather than methods on the runner by design: nothing
here touches per-run state, and keeping them as plain functions keeps them
callable from non-runner code (e.g. counting files before a run starts).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ..domain import (
    AnalysisProgress,
    AnalysisProgressSnapshot,
    paths,
)
from ..domain.audio_import import WEEK_YEAR_ROUND


def count_audio_files(campaign_dir: Path) -> int:
    return len(list_audio_files(campaign_dir))


def list_audio_files(campaign_dir: Path) -> list[Path]:
    return sorted(
        f for f in campaign_dir.rglob("*")
        if paths.is_audio_file_name(f.name) and f.is_file()
    )


def workers_for(threads_per_worker: int) -> int:
    """Inference workers that give each one `threads_per_worker` physical cores.

    birdnet sizes every worker's onnxruntime session at cores // n_workers
    threads, so the worker count is the only lever a runner has. Physical
    rather than logical cores, the same count the lib divides.
    """
    import psutil

    cores = psutil.cpu_count(logical=False) or 1
    return max(1, cores // threads_per_worker)


class RunGlobalProgress:
    """Rewrite per-campaign snapshots so a multi-campaign run shows monotonic progress.

    Without this adapter the UI progress bar would refill to 0% at every
    campaign boundary. We carry a baseline offset and rewrite files_done /
    files_total to run-global counts, leaving phase and campaign untouched
    so the label still tells the user which campaign is active.
    """

    def __init__(self, inner: AnalysisProgress, run_total: int) -> None:
        self._inner = inner
        self._run_total = run_total
        self._baseline = 0

    def start_campaign(self, files_done_so_far: int) -> None:
        self._baseline = files_done_so_far

    def report(self, snapshot: AnalysisProgressSnapshot) -> None:
        global_done = min(self._baseline + snapshot.files_done, self._run_total)
        self._inner.report(
            replace(snapshot, files_done=global_done, files_total=self._run_total)
        )

    def is_cancelled(self) -> bool:
        return self._inner.is_cancelled()


def write_species_list_files(
    output_dir: Path,
    per_week_allowed: dict[int, frozenset[str]],
    must_haves: frozenset[str],
) -> Path | None:
    """Write the per-week applied species list as plain text.

    Each file contains the merged list (geo + must-haves) the runner
    actually filtered against, with `  # must-have` appended to lines whose
    species came from the user's must-have input. One file per week when
    week_NN folders are present, or a single applied-species-list.txt
    when they are not. In the single-file case that path is returned and later
    rediscovered as AnalysisInventoryEntry.species_list_txt. Filenames carry no campaign name so
    a campaign folder rename never orphans them, and the 'applied-' prefix
    keeps them apart from the user inputs species_list.txt and
    must_have_species.txt.
    """
    if not per_week_allowed:
        return None

    output_dir.mkdir(parents=True, exist_ok=True)
    weeks = sorted(per_week_allowed)
    if weeks == [WEEK_YEAR_ROUND]:
        single_path = paths.applied_species_list_file(output_dir)
        single_path.write_text(
            _format_species_lines(per_week_allowed[WEEK_YEAR_ROUND], must_haves),
            encoding="utf-8",
        )
        return single_path

    for w, species in per_week_allowed.items():
        if w == WEEK_YEAR_ROUND:
            # Files without a week_NN segment in a campaign that does have
            # week folders are rare; fall back to a 'no-week' file so the
            # list is still preserved.
            paths.applied_species_list_file(output_dir).write_text(
                _format_species_lines(species, must_haves), encoding="utf-8"
            )
        else:
            (output_dir / f"applied-species-list-week-{w:02d}.txt").write_text(
                _format_species_lines(species, must_haves), encoding="utf-8"
            )
    return None


def _format_species_lines(species: frozenset[str], must_haves: frozenset[str]) -> str:
    """Format one species list with a `# must-have` marker for user-added entries."""
    lines = []
    for name in sorted(species):
        if name in must_haves:
            lines.append(f"{name}  # must-have")
        else:
            lines.append(name)
    return "\n".join(lines) + "\n"
