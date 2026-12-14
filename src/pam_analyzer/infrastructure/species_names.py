"""Species identity: one namespace for the labels of every model.

A scientific name is only meaningful relative to the model that emitted it.
BirdNET v2.4 calls the Eurasian Goshawk Accipiter gentilis and v3.0 calls it
Astur gentilis, and Perch carries some species under two spellings. Comparing
raw labels across those sources is therefore unsound.

This module defines the one namespace the rest of the app works in: the
accepted scientific names of a pinned BirdNET+ Taxonomy release. The shipped
table maps every model label the taxonomy lists as an alias onto its accepted
name, lumps included, and scripts/build_species_tables.py regenerates it.
Names the taxonomy does not know, such as most of Perch's insects and sound
events, pass through untouched.

canonical() is applied at the boundary where a label enters the app, so no
code downstream needs to know which model produced a name. See
docs/one-species-namespace.md for why the previous design, which rewrote
names on the way out instead, could not be correct in both directions at
once.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import cache
from importlib.resources import files

from .species_csv import read_rows

_DATA_FILE = "species_aliases.csv"
_COLUMNS = ("superseded_name", "canonical_name")


def _parse_csv(text: str) -> dict[str, str]:
    """Parse the alias table into {superseded_name: canonical_name}.

    Blank lines and lines starting with '#' are skipped so the committed file
    can carry a provenance header above its column header.

    Raises ValueError if the two name spaces overlap, i.e. if some name is the
    superseded spelling of one pair and the canonical spelling of another.
    Such a chain would make canonical() depend on how many times it ran, so it
    fails loudly here rather than producing a name in neither space.
    """
    rows = read_rows(text)
    _, header = next(rows, (0, ()))
    if header != _COLUMNS:
        raise ValueError(f"{_DATA_FILE}: expected the columns {_COLUMNS}, got {header}")
    mapping: dict[str, str] = {}
    for lineno, fields in rows:
        if len(fields) != len(_COLUMNS):
            raise ValueError(f"{_DATA_FILE}:{lineno}: expected 2 columns, got {len(fields)}")
        superseded, current = fields
        if superseded in mapping and mapping[superseded] != current:
            raise ValueError(f"{_DATA_FILE}:{lineno}: conflicting alias for {superseded!r}")
        mapping[superseded] = current

    chained = sorted(set(mapping) & set(mapping.values()))
    if chained:
        raise ValueError(f"{_DATA_FILE}: name is both a superseded and a canonical spelling: {chained}")
    return mapping


@cache
def _load_map() -> dict[str, str]:
    text = files(__package__).joinpath("data", _DATA_FILE).read_text(encoding="utf-8")
    return _parse_csv(text)


def canonical(name: str) -> str:
    """The one name this app knows the given model label by.

    Total: a name with no recorded supersession is returned unchanged, so a
    caller can apply this to any label without knowing which model it came
    from. Idempotent, because _parse_csv rejects chained renames.
    """
    return _load_map().get(name, name)


def canonical_set(names: Iterable[str]) -> frozenset[str]:
    """canonical() over a collection.

    The result can be smaller than the input. Two labels of one model that
    denote the same bird collapse to one member, which is the point.
    """
    return frozenset(canonical(n) for n in names)
