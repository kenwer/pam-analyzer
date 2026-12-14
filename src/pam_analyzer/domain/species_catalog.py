"""What the species list editor knows about the species of every model.

SpeciesCatalog returns these, so the editor can offer every model's species
by name and group and point out the lines of a list no model can read.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Taxon:
    """Where BirdNET+ Taxonomy, or the supplement for a class it lacks, places one class.

    group is its taxon_group ("Aves", "Insecta", "Anthropogenic"), family and
    genus its ranks, "" for a sound and where unknown. models names every
    model that emits the class, as its runner names its model. sound is true
    for a sound class rather than an animal (engine, siren, rain, speech).
    """

    group: str
    family: str
    genus: str
    models: tuple[str, ...] = ()
    sound: bool = False


@dataclass(frozen=True, slots=True)
class CatalogSpecies:
    """One class a model can emit, under its canonical name.

    common is in the requested language and "" where the model has none.
    """

    name: str
    common: str
    taxon: Taxon


@dataclass(frozen=True, slots=True)
class ListReading:
    """The lines of a species list, read against the classes of every model.

    names holds the canonical name of every line naming a class a model
    emits. unknown holds the other lines verbatim, so the editor can show a
    typo as typed and write it back unchanged.
    """

    names: frozenset[str]
    unknown: tuple[str, ...]


class SpeciesCatalog(Protocol):
    """The classes of every model, whichever model the project runs."""

    def species(self, lang: str) -> list[CatalogSpecies]:
        """Every class any model emits, sorted by name, with names in lang.

        Never downloads. Common names stay empty until name_sources() names a label set.
        """
        ...

    def name_sources(self) -> tuple[str, ...]:
        """The label sets on disk that species() takes common names from.

        The names change exactly when this does, so a caller compares it to tell a stale catalog.
        """
        ...

    def read_list_lines(self, lines: Iterable[str]) -> ListReading:
        """Species list lines read the way a run reads them, against the classes of every model."""
        ...
