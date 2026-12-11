"""Composes the filesystem reads needed to open a project folder.

Kept Qt-free and separate from Project so the same sequence can run either
synchronously (tests, scripts) or on a background task (Project.open)
without duplicating the read order in two places.
"""

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from ..domain import AnalysisInventory, AudioInventory, Campaign, DetectionStore, ProjectSettings
from .analysis_inventory_discovery import discover_analysis_inventory
from .audio_inventory_discovery import discover_audio_structure

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectLoadResult:
    project: ProjectSettings
    campaigns: list[Campaign]
    audio_inventory: AudioInventory
    analysis_inventory: AnalysisInventory | None
    unreadable_campaigns: tuple[str, ...] = ()  # one error per campaign left out
    # What the Detections panel shows first, None if nothing was read here. See ReviewSession.adopt.
    store: DetectionStore | None = None


def load_project(folder: Path) -> ProjectLoadResult:
    """Read a project folder and everything derived from it.

    Each step is a separate filesystem pass over `folder`, which is what
    makes this slow enough on a network-mounted (e.g. CIFS) folder to be
    worth running off the UI thread. Per-step timing is logged at DEBUG to
    make that kind of slowdown diagnosable after the fact.

    The audio pass here is discover_audio_structure, not the fully sized
    discover_audio_inventory: it reads counts, the tree, and date ranges but
    leaves per-file sizes unresolved (total_bytes is None). Statting every
    file is the slowest part on a network mount, so the caller resolves sizes
    afterward on a separate thread (see session.InventoryStore.reset,
    given this already-walked inventory) and lets the UI show the tree in the
    meantime.

    The detections the Detections panel shows are read here too, and the
    analysis inventory takes their row counts from them, so each detection
    CSV is read once.
    """
    dbg = _log.isEnabledFor(logging.DEBUG)
    t0 = time.perf_counter() if dbg else 0.0

    t = t0
    project = ProjectSettings.load(folder)
    if dbg:
        t, prev = time.perf_counter(), t
        _log.debug("load_project: load project %.2fs", t - prev)

    unreadable: list[str] = []
    campaigns = Campaign.discover(project.folder, unreadable)
    if dbg:
        t, prev = time.perf_counter(), t
        _log.debug("load_project: discover campaigns %.2fs", t - prev)

    audio_inventory = discover_audio_structure(project.folder)
    if dbg:
        t, prev = time.perf_counter(), t
        _log.debug("load_project: discover_audio_structure %.2fs", t - prev)

    store = _read_detections(project.folder) if campaigns else None
    if dbg:
        t, prev = time.perf_counter(), t
        _log.debug("load_project: read detections %.2fs", t - prev)

    known_counts = store.rows_per_file() if store is not None else None
    analysis_inventory = discover_analysis_inventory(project.folder, known_counts)
    if dbg:
        t, prev = time.perf_counter(), t
        _log.debug("load_project: discover_analysis_inventory %.2fs", t - prev)
        _log.debug("load_project: total %.2fs", t - t0)

    return ProjectLoadResult(
        project=project,
        campaigns=campaigns,
        audio_inventory=audio_inventory,
        analysis_inventory=analysis_inventory,
        unreadable_campaigns=tuple(unreadable),
        store=store,
    )


def _read_detections(folder: Path) -> DetectionStore | None:
    """Every campaign's detections, as the Detections panel shows them, None if they could not be read."""
    try:
        return DetectionStore.load_combined(folder)
    except Exception:
        # The Detections panel reads them again, and that read reports the error
        _log.debug("load_project: detections unreadable", exc_info=True)
        return None
