"""BirdNET v3.0's taxonomy: its label files, its geo model and the files behind them.

Everything here is what TaxonomyServices reads for v3.0. The acoustic weights
are not, and belong to birdnet_3_0_runner. Perch and BirdNET v2.4 reuse parts
of this module, Perch for its geo filter and common names, v2.4 for its common
names only, so their packages download the files listed here too.

The location filter is the geo model 4.0, not the 3.0 one released with the
acoustic model. It has an entry for all but 54 of the acoustic model's animal
classes, where 3.0 lacked 782.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import cached_property
from typing import Any, Literal

from .birdnet_taxonomy import MODEL_PRECISION, TaxonomyServices
from .model_store import Artifact
from .species_names import canonical_set

# The version the lib loads and lays out its app-data directory under.
VERSION = "3.0"
GEO_VERSION = "4.0"

# The taxon_group values BirdNET+ Taxonomy gives classes that are a sound
# rather than an animal (engine, siren, rain, speech). Read from the raw v3.0
# label file here and from the taxonomy CSV by scripts/build_species_aliases.py.
SOUND_CLASS_GROUPS = frozenset({"Anthropogenic", "Geophony", "Human", "Music", "Soundscape"})


def _acoustic_downloader():
    from birdnet.acoustic.models.v3_0.onnx import AcousticOnnxDownloaderV3_0

    return AcousticOnnxDownloaderV3_0


def _geo_downloader():
    from birdnet.geo.models.v4_0.onnx import GeoOnnxDownloaderV4_0

    return GeoOnnxDownloaderV4_0


def labels(lang: str):
    """The acoustic model's 'Scientific_Common' entries for one locale, in output order.

    Label files only: the lib generates them from its label download on first
    use, and the model weights are never touched.
    """
    import birdnet
    from birdnet.utils.species_lists import read_official_labels

    downloader = _acoustic_downloader()
    downloader.ensure_labels_available()
    return read_official_labels(
        downloader.get_lang_file(lang), birdnet.AcousticModelV3_0.get_n_classes(), "acoustic model v3.0"
    )


def geo_labels():
    """The geo model's 'Scientific_Common' entries in output order, with English names.

    Built from the raw label file, the same lines the lib writes to its en_us
    file. Its other locales need the 77 MB BirdNET+ Taxonomy zip for their
    translations, and the app only reads scientific names from the geo model.
    """
    import birdnet
    from ordered_set import OrderedSet

    raw = _geo_downloader()._labels_input().path.read_bytes()
    entries = OrderedSet(f"{sci}_{common}" for _id, sci, common in _geo_downloader()._parse_labels(raw))
    n_classes = birdnet.GeoModelV4_0.get_n_classes()
    if len(entries) != n_classes:
        raise RuntimeError(f"geo model v{GEO_VERSION} label file has {len(entries)} distinct labels, expected {n_classes}")
    return entries


class _Taxonomy(TaxonomyServices):
    # Geo 4.0 scores an encounter rate, and 0.005 is about 1 in 5,800 eBird
    # checklists. Its authors' 0.1 (1 in 330) drops rare local species a
    # monitoring study looks for. 0.005 keeps about as many as 3.0 did at 0.03.
    geo_min_confidence = 0.005

    def available_locales(self) -> tuple[str, ...]:
        import birdnet

        return tuple(sorted(birdnet.VALID_MODEL_LANGUAGES_V3_0))

    def _label_entries(self, lang: str) -> Sequence[str]:
        return labels(lang)

    def _load_geo_model(self) -> Any:
        """Loaded from the file geo_artifact() downloads, with geo_labels().

        birdnet.load would also generate every locale's label file, for which
        it downloads the taxonomy zip geo_labels() avoids.
        """
        import birdnet
        from birdnet.geo.models.v4_0.onnx import GeoOnnxBackendFP32V4_0

        from .onnx_telemetry import disable_in_workers

        path = geo_artifact().dest
        if not path.is_file():
            raise FileNotFoundError(f"BirdNET geo model v{GEO_VERSION} is missing at {path}")
        return disable_in_workers(
            birdnet.GeoModelV4_0.load(path, geo_labels(), backend_type=GeoOnnxBackendFP32V4_0, backend_kwargs={})
        )

    @cached_property
    def _sound_class_names(self) -> frozenset[str]:
        """Read from the raw label file, the only one that carries taxon_group."""
        import csv

        downloader = _acoustic_downloader()
        downloader.ensure_labels_available()
        path = downloader._labels_input().path
        with open(path, encoding="utf-8-sig", newline="") as f:
            return canonical_set(
                row["scientific_name"].strip() for row in csv.DictReader(f) if row["taxon_group"] in SOUND_CLASS_GROUPS
            )

    def _sound_classes(self) -> frozenset[str]:
        return self._sound_class_names


TAXONOMY: TaxonomyServices = _Taxonomy()


def model_artifact(kind: Literal["acoustic", "geo"]) -> Artifact:
    """The acoustic v3.0 or geo v4.0 weights, pinned by the lib, at the path the lib looks in.

    Serves the acoustic model too, so the runner's download follows the same
    lib pins as the geo model here.
    """
    from birdnet.utils.local_data import get_model_path

    if kind == "acoustic":
        from birdnet.acoustic.models.v3_0.onnx import models

        version = VERSION
    else:
        from birdnet.geo.models.v4_0.onnx import models

        version = GEO_VERSION
    info = models[MODEL_PRECISION]
    if info.sha256 is None:
        raise ValueError(f"birdnet pins no sha256 for its v{version} {kind} model")
    return Artifact(
        id=f"birdnet-{version}-{kind}",
        url=info.dl_url,
        size=info.file_size,
        sha256=info.sha256,
        dest=get_model_path(kind, version, "onnx", MODEL_PRECISION, content_tag=info.content_tag),
        stale_glob=f"model-{MODEL_PRECISION}*.onnx",
    )


def geo_artifact() -> Artifact:
    """BirdNET's geo model, also the location filter of Perch runs."""
    return model_artifact("geo")


def label_artifacts() -> tuple[Artifact, ...]:
    """The raw label files of the acoustic and the geo model.

    Downloaded to the paths the lib reads, so prepare_labels() finds them
    verified in place and fetches nothing itself. _labels_input() is private
    birdnet API, pinned by test_label_inputs_download_to_the_lib_paths.
    """
    inputs = {
        f"birdnet-{VERSION}-acoustic-labels": _acoustic_downloader()._labels_input(),
        f"birdnet-{GEO_VERSION}-geo-labels": _geo_downloader()._labels_input(),
    }
    return tuple(
        Artifact(id=key, url=i.url, size=i.size, sha256=i.sha256, dest=i.path) for key, i in inputs.items()
    )


def prepare_labels() -> None:
    """Generate the acoustic model's per-locale label files from its downloaded raw file.

    Returns at once when the lib's manifest says the files are current. The
    geo labels need no step, geo_labels() reads the raw file directly.
    """
    _acoustic_downloader().ensure_labels_available()
