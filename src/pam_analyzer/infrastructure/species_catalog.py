"""The SpeciesCatalog the species list editor shows: every class of species_taxa, named from the label files on disk."""

from __future__ import annotations

from collections.abc import Iterable

from ..domain.species_catalog import CatalogSpecies, ListReading
from . import birdnet_2_4_convert, birdnet_2_4_taxonomy, birdnet_3_0_taxonomy, model_store
from .species_taxa import read_list_lines, taxa

V3_0_LABELS = "BirdNET v3.0"
V2_4_LABELS = "BirdNET v2.4"


class LocalSpeciesCatalog:
    """Every model's classes, named from the label files already on disk.

    The v3.0 labels name every model's species. Once v2.4 is installed, its
    labels fill in the names they leave empty. Neither depends on the
    project's model, so a species reads the same whichever model it runs.
    """

    def species(self, lang: str) -> list[CatalogSpecies]:
        """Common is empty for a species with no common name, as the label files repeat the scientific one."""
        common = self._common_names(lang)
        return [
            CatalogSpecies(name, "" if common.get(name) == name else common.get(name, ""), taxon)
            for name, taxon in sorted(taxa().items())
        ]

    def name_sources(self) -> tuple[str, ...]:
        """v2.4's labels count only with the v3.0 ones, as reading them reads the v3.0 ones too."""
        if model_store.missing_bytes(birdnet_3_0_taxonomy.label_artifacts()):
            return ()
        if model_store.missing_bytes(birdnet_2_4_convert.artifacts()):
            return (V3_0_LABELS,)
        return (V3_0_LABELS, V2_4_LABELS)

    def read_list_lines(self, lines: Iterable[str]) -> ListReading:
        return read_list_lines(lines)

    def _common_names(self, lang: str) -> dict[str, str]:
        """Read only from label files on disk, as reading a missing one would download it."""
        sources = self.name_sources()
        if not sources:
            return {}
        fallback = birdnet_2_4_taxonomy.TAXONOMY.locale_label_map(lang) if V2_4_LABELS in sources else {}
        reference = birdnet_3_0_taxonomy.TAXONOMY.locale_label_map(lang)
        return fallback | {name: label for name, label in reference.items() if label}
