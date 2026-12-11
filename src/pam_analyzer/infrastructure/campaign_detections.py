"""Turns one campaign's decoded result rows into Detections, a file at a time.

No birdnet or Qt import: the rows arrive as ParsedRow, decoded by the runner
that knows its model's row layout, so filtering, ranking and naming can be
tested without a model or a session.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from pathlib import Path

from ..domain import Campaign, Detection, ResolvedSpeciesFilter, week_from_path
from ..domain.audio_import import WEEK_YEAR_ROUND, format_recording_time
from .audio_import import recording_time_of
from .species_names import canonical


@dataclass(frozen=True)
class ParsedRow:
    """One raw library result row of a file, decoded but not yet named."""

    start_time: float
    end_time: float
    label: str  # the model's scientific name, before canonicalisation
    confidence: float  # probability 0-1, after any per-model calibration
    emitted_en: str = ""  # English name the model printed with its label, if any


def common_name(name: str, emitted_en: str, preferred_lang_map: Mapping[str, str]) -> str:
    """The common name of one row in the preferred language.

    emitted_en is only a fallback: for a class the model lumped under a
    superseded name, it names the species as the model drew it, not the
    canonical one. `or` rather than a .get default, because locale_label_map
    keeps entries whose common name is blank, and a blank translation has to
    degrade the same way a missing key does.
    """
    return preferred_lang_map.get(name) or emitted_en or name


class CampaignDetections:
    """The detections of one campaign, collected as the lib finishes each file.

    Not locked: the lib calls on_file_complete on one thread, one file at a
    time, and session.run() returns only after the last call has returned.

    That thread is the lib's, while the run holds audio_io's lock, so nothing
    here may read audio through audio_io. Such a call would wait for the run,
    which waits for it.
    """

    def __init__(
        self,
        campaign: Campaign,
        resolved: ResolvedSpeciesFilter,
        *,
        known_species: AbstractSet[str],
        preferred_lang_map: Mapping[str, str],
        min_conf: float,
        model_key: str,
    ) -> None:
        self._campaign = campaign
        self._resolved = resolved
        self._known_species = known_species
        self._preferred_lang_map = preferred_lang_map
        self._min_conf = min_conf
        self._model_key = model_key
        self._by_file: dict[Path, list[Detection]] = {}
        self.dropped: Counter[str] = Counter()

    def __len__(self) -> int:
        return sum(map(len, self._by_file.values()))

    @property
    def aru_count(self) -> int:
        """ARUs with at least one detection."""
        return len({detections[0].aru for detections in self._by_file.values()})

    def add_file(self, file_path: Path, rows: Iterable[ParsedRow]) -> None:
        """Filter, rank and name the rows of one file.

        The lib sorts a file's rows by segment, then by descending score, so a
        species' first row in a segment is its strongest. A later row of the
        same species is a class the model carries twice for one bird, which
        canonicalisation collapses. Keeping the first, rather than summing,
        stays on the model's calibrated scale, and ranks count only kept rows.
        """
        allowed = self._resolved.allowed_for(file_path)
        kept: list[tuple[ParsedRow, str, int]] = []
        for _, segment in groupby(rows, key=attrgetter("start_time")):
            seen: set[str] = set()
            for row in segment:
                name = canonical(row.label)
                # A model can score degenerate input non-finite, as the first
                # BirdNET v3.0 files did for digital silence, and the CSV writer
                # cannot format it.
                if not math.isfinite(row.confidence):
                    self.dropped["non-finite"] += 1
                elif allowed is not None and name not in allowed:
                    # Apart, so a name the model cannot emit does not hide behind geography
                    self.dropped["out of region" if name in self._known_species else "not on the model's axis"] += 1
                elif name in seen:
                    self.dropped["merged duplicate"] += 1
                else:
                    seen.add(name)
                    kept.append((row, name, len(seen)))
        if kept:
            self._by_file[file_path] = self._detections(file_path, kept)

    def in_order(self) -> list[Detection]:
        """Every detection, files sorted as Paths, the order the lib's own exports use."""
        return [d for path in sorted(self._by_file) for d in self._by_file[path]]

    def log_summary(self, log_prefix: str) -> None:
        if self.dropped:
            reasons = ", ".join(f"{count:,} {reason}" for reason, count in sorted(self.dropped.items()))
            logging.info("%s: dropped %s. %d kept", log_prefix, reasons, len(self))

    def _detections(self, file_path: Path, kept: list[tuple[ParsedRow, str, int]]) -> list[Detection]:
        folder = self._campaign.folder
        try:
            relative = file_path.relative_to(folder)
            aru = relative.parts[0]
            # Project-relative like every in-memory row. write_detections_csv
            # strips the campaign folder again, so the folder can be renamed.
            file_rel = f"{folder.name}/{relative.as_posix()}"
        except ValueError:
            aru, file_rel = "", file_path.as_posix()
        week = week_from_path(file_path)
        recording_time = format_recording_time(recording_time_of(file_path))
        location = self._resolved.location
        return [
            Detection(
                campaign=self._campaign.name,
                aru=aru,
                week=week if week is not None else WEEK_YEAR_ROUND,
                species=common_name(name, row.emitted_en, self._preferred_lang_map),
                scientific_name=name,
                # float() turns the lib's numpy scalars into the plain floats the CSV writer formats
                confidence=round(float(row.confidence), 4),
                start_time=round(float(row.start_time), 1),
                end_time=round(float(row.end_time), 1),
                rank=rank,
                file=file_rel,
                recording_time=recording_time,
                lat=location.latitude if location else None,
                lon=location.longitude if location else None,
                min_conf=self._min_conf,
                model=self._model_key,
            )
            for row, name, rank in kept
        ]
