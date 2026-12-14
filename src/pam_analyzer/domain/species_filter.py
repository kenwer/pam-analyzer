"""The Species filter: a campaign's rule for which species a run may emit.

Two modes (FilterMode): LOCATION derives the allow-list from coordinates
(optionally merged with a must-have list), LIST supplies an explicit species
list. A SpeciesFilter is a value object that loads and saves its own sidecar
files and resolves itself into a ResolvedSpeciesFilter, the per-week allow-list
the analysis runner filters detections against.

Resolution needs a region_species lookup: given lat, lon, and a birdnet week,
which species occur there. That lookup reaches the birdnet lib, so it is passed
in as a plain callable rather than imported here, keeping this module Qt-free
and infrastructure-free. Reading a user's list lines into names arrives the
same way, for the same reason: this module owns the file format, not what a
name on the running model is.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .atomic_write import atomic_write
from .audio_import import WEEK_YEAR_ROUND, week_from_path
from .enums import FilterMode
from .values import LatLon

RegionSpecies = Callable[[float, float, int], frozenset[str]]
"""Given (latitude, longitude, birdnet week), the scientific names that occur there."""

ResolveNames = Callable[[frozenset[str]], frozenset[str]]
"""Turn a user's species-list lines into names to match model output against.

A callable because reading a line takes the table of every model's classes,
which lives in infrastructure: 'Turdus merula_Blackbird' is one BirdNET entry
with a common name attached, while 'Car_passing_by' is one whole Perch label.
Once a line is read as a name, it is canonicalised on the same side, so it
matches model output in the one namespace every engine's labels are mapped
into, without needing to carry every spelling of a renamed species.
"""


def species_list_lines(text: str) -> frozenset[str]:
    """Strip comments and blank lines from a user-supplied species blob.

    Everything after a '#' on a line is treated as a comment.
    Reading a line into a name is ResolveNames' job.
    """
    out: set[str] = set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.add(line)
    return frozenset(out)


def format_species_list(names: Iterable[str], common: Mapping[str, str], unknown: Iterable[str] = ()) -> str:
    """A species list file naming each species once by its scientific name, sorted, one per line.

    Where common has a name for a species it follows as a comment, for people
    reading the file. Runs ignore comments, so the file reads the same in any
    language. unknown lines, which no model could read, are written back as
    they came.
    """
    lines = {f"{name}  # {common[name]}" if common.get(name) else name for name in names}
    lines.update(unknown)
    return "".join(f"{line}\n" for line in sorted(lines, key=str.casefold))


@dataclass(frozen=True, slots=True)
class ResolvedSpeciesFilter:
    """The applied allow-list a SpeciesFilter produces for one run.

    allowed_for(path) returns the set a detection's species must belong to, or
    None to keep every row (no filtering). LIST mode uses one fixed set for
    every file. LOCATION mode looks the file's week up in per_week_allowed.
    per_week_allowed and must_haves feed the applied-species-list sidecar the
    runner writes, so a user can see exactly what was filtered against.
    """

    location: LatLon | None
    fixed_allowed: frozenset[str] | None
    per_week_allowed: dict[int, frozenset[str]]
    must_haves: frozenset[str]

    def allowed_for(self, path: Path) -> frozenset[str] | None:
        if self.fixed_allowed is not None:
            return self.fixed_allowed
        if not self.per_week_allowed:
            return None
        week = week_from_path(path)
        return self.per_week_allowed.get(week if week is not None else WEEK_YEAR_ROUND)


@dataclass(frozen=True, slots=True)
class SpeciesFilter:
    """A campaign's rule for which species a run may emit.

    Holds the mode and its inputs: a location for LOCATION mode, the list text
    for LIST mode, and the optional must-have text merged on top in LOCATION
    mode. Reads and writes its own sidecar files under the campaign folder.
    """

    mode: FilterMode
    location: LatLon | None = None
    list_text: str = ""
    must_have_text: str = ""

    @classmethod
    def load(cls, folder: Path, mode: FilterMode, location: LatLon | None) -> SpeciesFilter:
        """Load the filter for a campaign, reading only the sidecar its mode uses."""
        list_text = ""
        must_have_text = ""
        if mode == FilterMode.LIST:
            list_text = _read(paths.species_list_file(folder))
        elif mode == FilterMode.LOCATION:
            must_have_text = _read(paths.must_have_species_file(folder))
        return cls(mode=mode, location=location, list_text=list_text, must_have_text=must_have_text)

    def save(self, folder: Path) -> None:
        """Persist the filter to the sidecar file its mode uses."""
        if self.mode == FilterMode.LIST:
            _write(paths.species_list_file(folder), self.list_text)
        elif self.mode == FilterMode.LOCATION:
            _write(paths.must_have_species_file(folder), self.must_have_text)

    def resolve(
        self,
        wav_files: list[Path],
        region_species: RegionSpecies,
        resolve_names: ResolveNames,
    ) -> ResolvedSpeciesFilter:
        """Compute the allow-list this filter applies to a run's audio files.

        LIST mode yields one fixed set for every file. LOCATION mode computes a
        per-week set (the region's species for each week present, merged with
        the must-have list) so a run against week_NN folders filters each week
        against its own seasonal list. Any other case (LIST with no species,
        LOCATION with no location) yields an empty filter that keeps every row.

        The per-week sets are computed eagerly here so a geo download happens
        during the runner's 'preparing' phase, not mid-inference.

        The user-authored lines (the LIST text and the must-have text) go
        through resolve_names, which reads each one as a name and canonicalises
        it, so a bird typed under any spelling matches whichever model runs.
        region_species returns canonical names too, so both sides of the
        match, the user's lines and the region's species, speak the same one
        namespace.
        """
        if self.mode == FilterMode.LIST and (lines := species_list_lines(self.list_text)):
            return ResolvedSpeciesFilter(None, resolve_names(lines), {}, frozenset())
        if self.mode == FilterMode.LOCATION and self.location is not None:
            lat, lon = self.location.latitude, self.location.longitude
            must_haves = resolve_names(species_list_lines(self.must_have_text))
            weeks_present: set[int] = set()
            for f in wav_files:
                week = week_from_path(f)
                weeks_present.add(week if week is not None else WEEK_YEAR_ROUND)
            per_week = {w: region_species(lat, lon, w) | must_haves for w in weeks_present}
            return ResolvedSpeciesFilter(self.location, None, per_week, must_haves)
        return ResolvedSpeciesFilter(None, None, {}, frozenset())


def read_species_list(path: Path) -> str:
    """The text of a species list file, in UTF-8 or else the Windows ANSI code page.

    Lists saved by Windows Notepad or Excel in a German locale are often ANSI.
    Only the scientific names, which are ASCII, decide the filter, so a wrong
    guess can only garble a common name. Line endings become "\\n".
    """
    data = path.read_bytes()
    try:
        # -sig drops the BOM Notepad and Excel can write, which would hide the first species
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _read(path: Path) -> str:
    return read_species_list(path) if path.exists() else ""


def _write(path: Path, text: str) -> None:
    with atomic_write(path) as tmp:
        tmp.write_text(text, encoding="utf-8")
