"""Where a species or sound class sits in the taxonomy, and which models emit it."""

from __future__ import annotations

from dataclasses import dataclass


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
