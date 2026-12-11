"""The model and label files the birdnet lib pins, as Artifacts at the paths the lib reads.

The model store downloads them, so the lib finds each file verified in place
and fetches nothing itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, Literal

from .model_store import Artifact

if TYPE_CHECKING:
    from birdnet.globals import ACOUSTIC_MODEL_VERSIONS, GEO_MODEL_VERSIONS, MODEL_PRECISIONS
    from birdnet.utils.downloads import ModelInfo

# FP32 over FP16: onnxruntime's CPU provider upcasts FP16 per-op, so the
# smaller download would cost throughput on the hardware this app targets.
MODEL_PRECISION: Final = "fp32"


def model_artifact(
    kind: Literal["acoustic", "geo"],
    version: ACOUSTIC_MODEL_VERSIONS | GEO_MODEL_VERSIONS,
    models: dict[MODEL_PRECISIONS, ModelInfo],
) -> Artifact:
    """One model's weights from the lib's precision table, at the path the lib looks in."""
    from birdnet.utils.local_data import get_model_path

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


def labels_artifact(
    downloader: Any, kind: Literal["acoustic", "geo"], version: ACOUSTIC_MODEL_VERSIONS | GEO_MODEL_VERSIONS
) -> Artifact:
    """A model's raw label file, which the lib generates its locale files from.

    _labels_input() is private birdnet API, pinned by
    test_label_inputs_download_to_the_lib_paths.
    """
    i = downloader._labels_input()
    return Artifact(id=f"birdnet-{version}-{kind}-labels", url=i.url, size=i.size, sha256=i.sha256, dest=i.path)
