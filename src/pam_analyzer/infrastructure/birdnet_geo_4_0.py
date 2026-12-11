"""BirdNET's geo model 4.0, the location filter of BirdNET v3.0 and Perch 2.0 runs.

The acoustic v3.0 model was released with a geo model 3.0. The app filters
with 4.0 instead, which has an entry for all but 54 of the acoustic v3.0
model's animal classes, where 3.0 lacked 782. BirdNET v2.4 keeps the geo
model of its own release, in birdnet_2_4_onnx.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

from .birdnet_lib_files import MODEL_PRECISION, labels_artifact, model_artifact
from .model_store import Artifact

# The version the lib loads and lays out its app-data directory under.
VERSION: Final = "4.0"

# Geo 4.0 scores an encounter rate, and 0.005 is about 1 in 5,800 eBird
# checklists. Its authors' 0.1 (1 in 330) drops rare local species a
# monitoring study looks for. 0.005 keeps about as many as 3.0 did at 0.03.
MIN_CONFIDENCE: Final = 0.005


def _downloader():
    from birdnet.geo.models.v4_0.onnx import GeoOnnxDownloaderV4_0

    return GeoOnnxDownloaderV4_0


def _require_file(path: Path, what: str) -> Path:
    """Fail with a readable message where the lib would fail deep inside a read."""
    if not path.is_file():
        raise FileNotFoundError(f"BirdNET geo model v{VERSION} {what} is missing at {path}")
    return path


def labels():
    """The 'Scientific_Common' entries in output order, with English names.

    Built from the raw label file, the same lines the lib writes to its en_us
    file. Its other locales need the 77 MB BirdNET+ Taxonomy zip for their
    translations, and the app only reads scientific names from the geo model.
    """
    import birdnet
    from ordered_set import OrderedSet

    downloader = _downloader()
    raw = _require_file(label_file().dest, "label file").read_bytes()
    entries = OrderedSet(f"{sci}_{common}" for _id, sci, common in downloader._parse_labels(raw))
    n_classes = birdnet.GeoModelV4_0.get_n_classes()
    if len(entries) != n_classes:
        raise RuntimeError(f"geo model v{VERSION} label file has {len(entries)} distinct labels, expected {n_classes}")
    return entries


def load() -> Any:
    """Loaded from the files artifacts() downloads, with labels().

    birdnet.load would also generate every locale's label file, for which it
    downloads the taxonomy zip labels() avoids. The backend classes are
    internal birdnet API, exercised by the slow location filter tests.
    """
    import birdnet
    from birdnet.geo.models.v4_0 import onnx

    from .onnx_telemetry import disable_in_workers

    backend = {
        "fp32": onnx.GeoOnnxBackendFP32V4_0,
        "fp16": onnx.GeoOnnxBackendFP16V4_0,
        "int8": onnx.GeoOnnxBackendInt8V4_0,
    }[MODEL_PRECISION]
    path = _require_file(weights().dest, "weights file")
    return disable_in_workers(birdnet.GeoModelV4_0.load(path, labels(), backend_type=backend, backend_kwargs={}))


def weights() -> Artifact:
    from birdnet.geo.models.v4_0.onnx import models

    return model_artifact("geo", VERSION, models)


def label_file() -> Artifact:
    """The raw label file, which labels() reads."""
    return labels_artifact(_downloader(), "geo", VERSION)


def artifacts() -> tuple[Artifact, ...]:
    return weights(), label_file()
