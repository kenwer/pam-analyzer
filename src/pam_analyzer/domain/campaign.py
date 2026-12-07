import logging
import shutil
import time
import tomllib
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

import tomli_w

from . import paths
from .atomic_write import atomic_write
from .enums import FilterMode
from .species_filter import SpeciesFilter
from .values import LatLon

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Campaign:
    """A time-bounded ARU deployment. Lives as a folder under the project folder.

    A campaign persists itself: its settings live in campaign.toml and its
    species filter in a sidecar text file, both inside its folder.
    """

    name: str
    folder: Path
    species_filter_mode: FilterMode = FilterMode.LOCATION
    location: LatLon | None = None  # required when mode == LOCATION

    @classmethod
    def load(cls, name: str, folder: Path) -> Campaign:
        """Read the campaign in folder.

        Raises ValueError naming the campaign's file when its contents cannot
        be read, as the parse errors alone do not say which campaign failed.
        """
        toml = paths.campaign_toml(folder)
        with open(toml, "rb") as f:
            try:
                data = tomllib.load(f)
                mode = FilterMode(data.get("species_filter_mode", FilterMode.LOCATION.value))
                location: LatLon | None = None
                if mode == FilterMode.LOCATION:
                    location = LatLon(
                        latitude=float(data.get("latitude", 0.0)),
                        longitude=float(data.get("longitude", 0.0)),
                    )
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{folder.name}/{toml.name}: {exc}") from exc
        return cls(name=name, folder=folder, species_filter_mode=mode, location=location)

    @classmethod
    def discover(cls, project_folder: Path, unreadable: list[str] | None = None) -> list[Campaign]:
        """Every readable campaign under a project folder, newest folder first.

        A campaign whose campaign.toml cannot be read is left out and logged,
        and its error is appended to unreadable when given, so one damaged
        file does not hide the other campaigns.
        """
        dbg = _log.isEnabledFor(logging.DEBUG)

        t0 = time.perf_counter() if dbg else 0.0
        candidates = paths.campaign_folders(project_folder)
        if dbg:
            _log.debug("Campaign.discover: %d candidates, scan %.2fs", len(candidates), time.perf_counter() - t0)

        t1 = time.perf_counter() if dbg else 0.0
        candidates.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        if dbg:
            _log.debug("Campaign.discover: sort (stat x%d) %.2fs", len(candidates), time.perf_counter() - t1)

        t2 = time.perf_counter() if dbg else 0.0
        result: list[Campaign] = []
        for d in candidates:
            try:
                result.append(cls.load(d.name, d))
            except (OSError, ValueError) as exc:
                _log.warning("Leaving out campaign %s: %s", d.name, exc)
                if unreadable is not None:
                    unreadable.append(str(exc))
        if dbg:
            _log.debug("Campaign.discover: load %d campaigns %.2fs", len(result), time.perf_counter() - t2)
        return result

    def save(self) -> None:
        data: dict = {"species_filter_mode": self.species_filter_mode.value}
        if self.species_filter_mode == FilterMode.LOCATION and self.location is not None:
            data["latitude"] = self.location.latitude
            data["longitude"] = self.location.longitude
        self.folder.mkdir(parents=True, exist_ok=True)
        with atomic_write(paths.campaign_toml(self.folder)) as tmp:
            tmp.write_bytes(tomli_w.dumps(data).encode())

    def create(self) -> None:
        if self.folder.exists():
            raise FileExistsError(self.folder)
        self.save()

    def delete(self) -> None:
        if self.folder.exists():
            shutil.rmtree(self.folder)

    def rename(self, new_name: str) -> Campaign:
        """Rename this campaign's folder and return the moved campaign.

        Returns a new instance because Campaign is frozen; the old one still
        points at the now-nonexistent folder and should be discarded.
        """
        new_folder = self.folder.parent / new_name
        self.folder.rename(new_folder)
        return replace(self, name=new_name, folder=new_folder)

    def load_species_filter(self) -> SpeciesFilter:
        """Load this campaign's species filter, reading its sidecar file(s)."""
        return SpeciesFilter.load(self.folder, self.species_filter_mode, self.location)

    def has_must_have_species(self) -> bool:
        """Whether a non-empty must-have list exists, via a stat (no file read).

        Kept as a stat rather than routing through load_species_filter() so the
        campaigns overview can render one line per campaign without reading a
        sidecar for each.
        """
        f = paths.must_have_species_file(self.folder)
        return f.exists() and f.stat().st_size > 0

    def write_species_filter(self, species_text: str, must_have_text: str) -> None:
        """Persist the species filter to the sidecar file for this campaign's mode."""
        SpeciesFilter(
            mode=self.species_filter_mode,
            location=self.location,
            list_text=species_text,
            must_have_text=must_have_text,
        ).save(self.folder)


# Names Windows refuses or silently alters. Enforced on every platform so a
# project folder stays portable between macOS and Windows machines.
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_WINDOWS_FORBIDDEN_CHARS = '<>:"|?*'


def campaign_key(name: str) -> str:
    """The form in which two names of one campaign compare equal."""
    # Some filesystems (HFS+, certain network mounts) hand back names in NFD form
    return unicodedata.normalize("NFC", name)


def _same_folder_key(name: str) -> str:
    """The form two names share when macOS and Windows would map them to one folder."""
    return campaign_key(name).casefold()


def campaign_name_error(name: str, taken_names: Iterable[str] = ()) -> str | None:
    """Why the (already stripped) name cannot be used as a campaign folder
    name, or None if it can. The message is suitable for showing to the user.

    Duplicates are compared NFC-normalized because some filesystems (HFS+,
    certain network mounts) store names in NFD form, which the OS treats as
    the same folder even though the strings compare unequal. They are also
    compared case-insensitively, as macOS and Windows store "Site A" and
    "site a" in one folder.
    """
    if not name:
        return "Campaign name must not be empty."
    if "/" in name or "\\" in name:
        return "Campaign name must not contain slashes."
    # Win32 strips trailing dots when creating a folder, so the name on disk
    # would differ from the typed one.
    if name.endswith("."):
        return "Campaign name must not end with a dot."
    if any(c in _WINDOWS_FORBIDDEN_CHARS or ord(c) < 32 for c in name):
        return f"Campaign name must not contain control characters or any of {' '.join(_WINDOWS_FORBIDDEN_CHARS)}."
    if name.split(".")[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f'"{name}" is a reserved name on Windows.'
    taken = {_same_folder_key(n) for n in taken_names}
    if _same_folder_key(name) in taken:
        return f'A campaign named "{name}" already exists.'
    return None
