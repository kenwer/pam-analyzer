"""Every class a model emits, and how a run reads a species list line against them.

The shipped species_taxa.csv lists every class of every model under its
canonical name, and scripts/build_species_tables.py regenerates it with the
alias table, from the same pinned BirdNET+ Taxonomy release.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import cache
from importlib.resources import files

from ..domain.species_catalog import ListReading, Taxon
from .species_csv import read_rows
from .species_names import canonical

_TAXA_FILE = "species_taxa.csv"
# The columns before the one column per model, as scripts/build_species_tables.py writes them
RANK_COLUMNS = ("canonical_name", "record_type", "taxon_group", "family", "genus")


def _parse_taxa(text: str) -> dict[str, Taxon]:
    """Read the rows by the column header, whose columns after RANK_COLUMNS name the models."""
    rows = read_rows(text)
    _, header = next(rows, (0, ()))
    if header[: len(RANK_COLUMNS)] != RANK_COLUMNS:
        raise ValueError(f"{_TAXA_FILE}: expected the columns {RANK_COLUMNS} first, got {header}")
    models = header[len(RANK_COLUMNS) :]
    taxa: dict[str, Taxon] = {}
    for number, fields in rows:
        if len(fields) != len(header):
            raise ValueError(f"{_TAXA_FILE}:{number}: the row of {fields[0]!r} does not match the column header")
        row = dict(zip(header, fields, strict=True))
        emitted = tuple(model for model in models if row[model])
        taxa[row["canonical_name"]] = Taxon(
            row["taxon_group"], row["family"], row["genus"], emitted, sound=row["record_type"] == "sound_class"
        )
    return taxa


@cache
def taxa() -> Mapping[str, Taxon]:
    """Every class any model emits, by canonical name."""
    return _parse_taxa(files(__package__).joinpath("data", _TAXA_FILE).read_text(encoding="utf-8"))


@cache
def sound_classes() -> frozenset[str]:
    """The classes of any model that are a sound rather than an animal."""
    return frozenset(name for name, taxon in taxa().items() if taxon.sound)


def read_list_entry(line: str) -> str:
    """Read one line of a user's species list as a canonical name.

    A line that names a class of any model, under any spelling, is that
    class, which is what keeps Perch's underscored sound events
    ('Car_passing_by') whole. Anything else came from a BirdNET species list,
    which spells one entry 'Scientific_Common', and loses its common-name
    half. That is also the right reading for a typo.

    Every model's classes count, not only the running one's. Otherwise
    BirdNET would read Perch's 'Engine_starting' as its own 'Engine', a
    class the user did not list.
    """
    if (name := canonical(line)) in taxa():
        return name
    return canonical(line.split("_", 1)[0].strip())


def read_list_lines(lines: Iterable[str]) -> ListReading:
    """Read like a run, keeping apart the lines that name no class of any model."""
    names: set[str] = set()
    unknown: set[str] = set()
    for line in lines:
        if (name := read_list_entry(line)) in taxa():
            names.add(name)
        else:
            unknown.add(line)
    return ListReading(frozenset(names), tuple(sorted(unknown, key=str.casefold)))


def read_list_names(lines: Iterable[str]) -> frozenset[str]:
    """The domain's ResolveNames port, the same for every model.

    Both sides of the comparison are canonical, so a name typed under either
    BirdNET generation matches whichever model runs without the set having to
    carry every spelling.
    """
    return frozenset(read_list_entry(line) for line in lines)
