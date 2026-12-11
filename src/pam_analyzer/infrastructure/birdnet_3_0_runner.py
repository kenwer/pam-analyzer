"""BirdNET v3.0 infrastructure adapter.

Birdnet30Runner is the AnalysisRunner implementation, backed by BirdNET v3.0
on the ONNX backend via the birdnet>=1.5 library. Audio I/O, 3 s window
framing, batched inference, sigmoid scoring, and the confidence threshold
all live inside the lib's predict_session pipeline. Per-campaign
sequencing, progress reporting, species filtering, and CSV writing come
from BaseAnalysisRunner and CampaignAnalysis. BaseAnalysisRunner also
supplies BirdNET's scoring options and decodes the lib's
'Scientific_Common' result rows, so this module supplies only loading.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from ..domain import ModelInfo
from . import birdnet_3_0_taxonomy, birdnet_geo_4_0
from .base_analysis_runner import BaseAnalysisRunner
from .birdnet_lib_files import MODEL_PRECISION, model_artifact
from .model_store import Artifact, ModelPackage

if TYPE_CHECKING:
    from .base_analysis_runner import AcousticModel

# Hardcoded rather than derived from the library because this string is part of
# the CSV filename on the user's disk. The version suffix has to name the release
# the library ships, which test_model_identity.py checks.
MODEL_KEY = "BirdNET-3.0"


def _artifacts() -> tuple[Artifact, ...]:
    """The acoustic v3.0 and the geo 4.0 model, each with its label file."""
    from birdnet.acoustic.models.v3_0.onnx import models

    return (
        model_artifact("acoustic", birdnet_3_0_taxonomy.VERSION, models),
        *birdnet_geo_4_0.artifacts(),
        *birdnet_3_0_taxonomy.label_artifacts(),
    )


class Birdnet30Runner(BaseAnalysisRunner):
    """AnalysisRunner implementation backed by BirdNET v3.0 (ONNX).

    Loads the model once per run and reuses it across campaigns. Writes
    <campaign>/detections-<MODEL_KEY>.csv plus the per-week species-list
    TXT files.

    It scores with the base class's BirdNET options. v3.0 bakes the sigmoid
    into the ONNX graph, so apply_sigmoid=True is the lib's documented way of
    saying 'return those probabilities unchanged' rather than a request for a
    second squashing. sigmoid_sensitivity stays at 1.0, which leaves those
    probabilities as the model emits them. apply_softmax is rejected
    outright, because the raw logits a softmax would need are not exported.

    The threshold bounds the result's width (see _predict_session). Over a
    243-file February campaign and a 350-file dawn-chorus sample, at most
    10 classes clear the min confidence slider's 0.10 floor in any one
    segment, and at most 5 clear the 0.25 default. ProjectSettings raises
    a lower min_conf to that floor, because the width keeps growing below
    it: in the densest dawn segment 134 classes clear 0.01.

    n_workers stays at the lib's default of one worker per physical core
    (fewer if memory runs short), and the lib gives each session
    cores // n_workers threads, so one each. v3.0 measured fastest that way,
    losing about 20% on a cold machine when the same threads were regrouped
    into fewer, wider workers.
    """

    model_key: str = MODEL_KEY
    log_prefix: ClassVar[str] = "birdnet3.0"
    taxonomy = birdnet_3_0_taxonomy.TAXONOMY
    package: ClassVar[ModelPackage] = ModelPackage(
        info=ModelInfo(
            name="BirdNET v3.0",
            info_url="https://zenodo.org/records/24362980",
            licence="Apache 2.0",
        ),
        artifacts=_artifacts,
        prepare=birdnet_3_0_taxonomy.prepare_labels,
    )

    def _load_model(self) -> AcousticModel:
        """Load BirdNET v3.0 on the ONNX backend.

        Loaded with en_us so result rows carry English common names in the
        'Sci_Common' species_name string. The preferred language comes from
        a locale_label_map() lookup in BaseAnalysisRunner.
        """
        import birdnet

        from .onnx_telemetry import disable_in_workers

        return disable_in_workers(
            birdnet.load("acoustic", birdnet_3_0_taxonomy.VERSION, "onnx", lang="en_us", precision=MODEL_PRECISION)
        )
