"""BirdNET v3.0's taxonomy: the acoustic model's label files and its location filter.

Everything here is what TaxonomyServices reads for v3.0. The acoustic weights
are not, and belong to birdnet_3_0_runner. The location filter is the geo
model 4.0, in birdnet_geo_4_0. Perch 2.0 reuses this taxonomy for its common
names and location filter, and BirdNET v2.4 for its common names, so their
packages download label_artifacts() too.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import cached_property
from typing import Any, Final

from . import birdnet_geo_4_0
from .birdnet_lib_files import labels_artifact
from .model_store import Artifact
from .species_names import canonical_set
from .taxonomy_services import TaxonomyServices

# The version the lib loads and lays out its app-data directory under.
VERSION: Final = "3.0"

# The taxon_group values BirdNET+ Taxonomy gives classes that are a sound
# rather than an animal (engine, siren, rain, speech). Read from the raw v3.0
# label file here and from the taxonomy CSV by scripts/build_species_aliases.py.
SOUND_CLASS_GROUPS = frozenset({"Anthropogenic", "Geophony", "Human", "Music", "Soundscape"})


def _downloader():
    from birdnet.acoustic.models.v3_0.onnx import AcousticOnnxDownloaderV3_0

    return AcousticOnnxDownloaderV3_0


def labels(lang: str):
    """The acoustic model's 'Scientific_Common' entries for one locale, in output order.

    Label files only: the lib generates them from its label download on first
    use, and the model weights are never touched.
    """
    import birdnet
    from birdnet.utils.species_lists import read_official_labels

    downloader = _downloader()
    downloader.ensure_labels_available()
    return read_official_labels(
        downloader.get_lang_file(lang), birdnet.AcousticModelV3_0.get_n_classes(), "acoustic model v3.0"
    )


class _Taxonomy(TaxonomyServices):
    geo_min_confidence = birdnet_geo_4_0.MIN_CONFIDENCE

    def available_locales(self) -> tuple[str, ...]:
        import birdnet

        return tuple(sorted(birdnet.VALID_MODEL_LANGUAGES_V3_0))

    def _label_entries(self, lang: str) -> Sequence[str]:
        return labels(lang)

    def _load_geo_model(self) -> Any:
        return birdnet_geo_4_0.load()

    @cached_property
    def _sound_class_names(self) -> frozenset[str]:
        """Read from the raw label file, the only one that carries taxon_group."""
        import csv

        downloader = _downloader()
        downloader.ensure_labels_available()
        path = downloader._labels_input().path
        with open(path, encoding="utf-8-sig", newline="") as f:
            return canonical_set(
                row["scientific_name"].strip() for row in csv.DictReader(f) if row["taxon_group"] in SOUND_CLASS_GROUPS
            )

    def _sound_classes(self) -> frozenset[str]:
        return self._sound_class_names


TAXONOMY: TaxonomyServices = _Taxonomy()


def label_artifacts() -> tuple[Artifact, ...]:
    """The acoustic model's raw label file, where every engine's common names come from."""
    return (labels_artifact(_downloader(), "acoustic", VERSION),)


def prepare_labels() -> None:
    """Generate the acoustic model's per-locale label files from its downloaded raw file.

    Returns at once when the lib's manifest says the files are current.
    """
    _downloader().ensure_labels_available()
