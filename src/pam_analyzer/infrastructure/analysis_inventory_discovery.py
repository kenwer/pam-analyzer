"""Synthesize AnalysisInventory from on-disk artifacts of previous runs.

Used at project load and after every run: the panel asks for a fresh on-disk
snapshot, so anything the user has accumulated under
<project>/<campaign>/detections-<model>.csv shows up. This is the disk view,
not a run event, so it carries no outcome.
"""

import threading
from pathlib import Path

import polars as pl

from ..domain import AnalysisInventory, AnalysisInventoryEntry, paths
from ..domain import detection_schema as schema

# Row count per CSV path with the (size, mtime_ns) it was counted at. Shared by
# the project load and every refresh, which run on worker threads.
_row_counts: dict[Path, tuple[tuple[int, int], int]] = {}
_row_counts_lock = threading.Lock()


def discover_analysis_inventory(project_folder: Path) -> AnalysisInventory | None:
    """Build an AnalysisInventory view from campaign CSVs under the project folder.

    Returns None when no campaign detection CSV is found (a clean project, or
    one where analysis has never been run). A missing species-list file is
    not an error. It is recorded as None.

    One AnalysisInventoryEntry is emitted per CSV so multiple model runs of the
    same campaign coexist as sibling entries tagged with model_key.
    """
    campaigns: list[AnalysisInventoryEntry] = []
    for folder in paths.campaign_folders(project_folder):
        for csv_path in schema.campaign_csvs(folder):
            campaigns.append(_synthesize_campaign(folder, csv_path))

    if not campaigns:
        return None

    return AnalysisInventory(campaigns=tuple(campaigns))


def _synthesize_campaign(campaign_folder: Path, csv_path: Path) -> AnalysisInventoryEntry:
    """Build an AnalysisInventoryEntry for one on-disk detection CSV.

    model_key is inferred from the filename: detections-<key>.csv.
    """
    return AnalysisInventoryEntry(
        campaign_name=campaign_folder.name,
        output_dir=campaign_folder,
        detections_csv=csv_path,
        species_list_txt=_optional(paths.applied_species_list_file(campaign_folder)),
        detection_count=_count_csv_rows(csv_path),
        model_key=schema.model_key_from_csv_name(csv_path.name) or "",
    )


def _optional(path: Path) -> Path | None:
    return path if path.exists() else None


def _count_csv_rows(path: Path) -> int:
    """Count data rows (excludes header) as read_detections_csv parses them.

    A comment edited in the Examine grid can hold newlines inside a quoted
    field, so counting physical lines would overstate the detections. That
    makes a count a full read of the file, so it is kept until the file's
    size or modification time changes, and a refresh over unchanged CSVs
    costs one stat each.
    """
    try:
        stat = path.stat()
        if stat.st_size == 0:
            return 0
        stamp = (stat.st_size, stat.st_mtime_ns)
        with _row_counts_lock:
            cached = _row_counts.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        frame = pl.scan_csv(path, infer_schema=False, truncate_ragged_lines=True)
        count = frame.select(pl.len()).collect().item()
    except (OSError, pl.exceptions.PolarsError):
        return 0
    # A rewrite during the read stores the count under the old stamp, which the next stat no longer matches
    with _row_counts_lock:
        _row_counts[path] = (stamp, count)
    return count
