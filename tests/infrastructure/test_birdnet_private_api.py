"""The birdnet internals this app builds on, pinned in one place.

pyproject.toml caps birdnet below the next minor release because these names
are not public API. Before raising that cap, run this file first. Each test
names the app module that relies on what it checks, so a failure says which
module to fix. Everything here runs offline and without model files.

Two internals are pinned elsewhere, by tests that need the downloaded files:
the v3.0 raw label file's taxon_group column (test_upstream_label_facts) and
the onnxruntime backends producing the same scores as the lib's own
(test_birdnet_2_4_onnx, test_perch_onnx).
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Literal, get_args, get_protocol_members

import pytest
from birdnet.acoustic.models.v3_0 import onnx as acoustic_v3_0_onnx
from birdnet.acoustic.models.v3_0.onnx import AcousticOnnxDownloaderV3_0
from birdnet.core.backends import OnnxBackend, VersionedAcousticBackendProtocol, VersionedGeoBackendProtocol
from birdnet.geo.models.v4_0 import onnx as geo_v4_0_onnx
from birdnet.geo.models.v4_0.onnx import GeoOnnxDownloaderV4_0
from birdnet.globals import ACOUSTIC_MODEL_VERSIONS, GEO_MODEL_VERSIONS, MODEL_PRECISIONS
from birdnet.utils.local_data import get_birdnet_app_data_folder, get_lang_dir, get_model_path
from birdnet.utils.species_lists import read_official_labels

from pam_analyzer.infrastructure import birdnet_2_4_convert, birdnet_2_4_onnx, perch_onnx
from pam_analyzer.infrastructure.birdnet_lib_files import MODEL_PRECISION

_SHA256 = re.compile(r"[0-9a-f]{64}")


@pytest.fixture
def app_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("BIRDNET_APP_DATA", str(tmp_path))
    return tmp_path


def test_app_data_folder_reads_the_env_var_on_each_call(app_data: Path) -> None:
    """model_store, birdnet_2_4_convert and perch_onnx build their paths on it.

    The lib also keeps an import-time copy, APP_DIR, which would miss a
    variable set after birdnet was first imported.
    """
    assert get_birdnet_app_data_folder().resolve() == app_data.resolve()


@pytest.mark.parametrize("kind", ["acoustic", "geo"])
def test_v2_4_conversion_writes_where_the_lib_path_helper_points(app_data: Path, kind: Literal["acoustic", "geo"]) -> None:
    """birdnet_2_4_convert spells out the layout that birdnet_2_4_onnx resolves with get_model_path."""
    assert birdnet_2_4_onnx.model_path(kind).parent == birdnet_2_4_convert._onnx_dir(kind)


def test_v2_4_label_dir_sits_beside_the_model(app_data: Path) -> None:
    """birdnet_2_4_onnx.labels reads from get_lang_dir, the converter writes next to the weights."""
    for kind in ("acoustic", "geo"):
        assert get_lang_dir(kind, "2.4", "onnx") == get_model_path(kind, "2.4", "onnx", MODEL_PRECISION).parent / "labels"


def test_perch_weights_sit_in_the_lib_perch_folder(app_data: Path) -> None:
    """perch_onnx.model_path spells out the folder the lib's own Perch backend uses."""
    assert perch_onnx.model_path().is_relative_to(app_data / "acoustic-models" / "perch-v2")


def test_tagged_model_file_matches_the_stale_glob(app_data: Path) -> None:
    """birdnet_lib_files.model_artifact deletes superseded weights with this glob."""
    path = get_model_path("acoustic", "3.0", "onnx", MODEL_PRECISION, content_tag="abc123")
    assert path.match(f"model-{MODEL_PRECISION}*.onnx")
    assert path.name != get_model_path("acoustic", "3.0", "onnx", MODEL_PRECISION).name


@pytest.mark.parametrize(
    "models", [acoustic_v3_0_onnx.models, geo_v4_0_onnx.models], ids=["acoustic v3.0", "geo v4.0"]
)
def test_onnx_model_tables_pin_each_download(models) -> None:
    """birdnet_lib_files.model_artifact turns one entry into a verified download."""
    info = models[MODEL_PRECISION]
    assert info.dl_url.startswith("https://")
    assert info.file_size > 0
    assert info.sha256 is not None and _SHA256.fullmatch(info.sha256)
    assert isinstance(info.content_tag, str)


def test_version_literals_name_the_versions_the_app_loads() -> None:
    """birdnet_lib_files annotates with these, so pyright checks the versions passed in."""
    assert {"2.4", "3.0"} <= set(get_args(ACOUSTIC_MODEL_VERSIONS))
    assert {"2.4", "4.0"} <= set(get_args(GEO_MODEL_VERSIONS))
    assert MODEL_PRECISION in get_args(MODEL_PRECISIONS)


@pytest.mark.parametrize("downloader", [AcousticOnnxDownloaderV3_0, GeoOnnxDownloaderV4_0], ids=["acoustic v3.0", "geo v4.0"])
def test_label_input_describes_one_verified_download(app_data: Path, downloader) -> None:
    """birdnet_lib_files.labels_artifact downloads it, birdnet_3_0_taxonomy reads the file at path."""
    i = downloader._labels_input()
    assert i.path.is_relative_to(app_data)
    assert i.url.startswith("https://")
    assert i.size > 0
    assert _SHA256.fullmatch(i.sha256)


def test_v3_0_label_downloader_generates_and_names_the_locale_files(app_data: Path) -> None:
    """birdnet_3_0_taxonomy.labels calls these two before reading a locale."""
    assert callable(AcousticOnnxDownloaderV3_0.ensure_labels_available)
    assert not inspect.signature(AcousticOnnxDownloaderV3_0.ensure_labels_available).parameters
    lang_file = AcousticOnnxDownloaderV3_0.get_lang_file("de")
    assert lang_file.name == "de.txt"
    assert lang_file.is_relative_to(app_data)


def test_geo_4_0_parses_its_raw_labels_into_id_scientific_common() -> None:
    """birdnet_geo_4_0.labels builds the en_us entries from these triples."""
    raw = b"id1\tParus major\tGreat Tit\r\nid2\tTurdus merula\tEurasian Blackbird\n"
    assert GeoOnnxDownloaderV4_0._parse_labels(raw) == [
        ("id1", "Parus major", "Great Tit"),
        ("id2", "Turdus merula", "Eurasian Blackbird"),
    ]


def test_read_official_labels_keeps_output_order_and_refuses_a_wrong_count(tmp_path: Path) -> None:
    """birdnet_2_4_onnx and birdnet_3_0_taxonomy pair each line with a model output by position."""
    labels = tmp_path / "en_us.txt"
    labels.write_text("Cc_Z\nAa_X\nBb_Y\n", encoding="utf-8")
    assert list(read_official_labels(labels, 3, "test model")) == ["Cc_Z", "Aa_X", "Bb_Y"]
    with pytest.raises(RuntimeError):
        read_official_labels(labels, 4, "test model")


def test_read_official_labels_repairs_a_repeated_line_from_the_english_file(tmp_path: Path) -> None:
    """birdnet_2_4_onnx relies on this for upstream's v2.4 pl.txt, which repeats a line."""
    (tmp_path / "en_us.txt").write_text("Aa_X\nBb_Y\nCc_Z\n", encoding="utf-8")
    polish = tmp_path / "pl.txt"
    polish.write_text("Aa_x\nAa_x\nCc_z\n", encoding="utf-8")
    assert list(read_official_labels(polish, 3, "test model")) == ["Aa_x", "Bb_Y", "Cc_z"]


@pytest.mark.parametrize(
    ("backend", "protocol"),
    [
        (birdnet_2_4_onnx.AcousticOnnxBackendFP32V2_4, VersionedAcousticBackendProtocol),
        (birdnet_2_4_onnx.GeoOnnxBackendFP32V2_4, VersionedGeoBackendProtocol),
        (perch_onnx.AcousticOnnxBackendFP32PerchV2, VersionedAcousticBackendProtocol),
        (geo_v4_0_onnx.GeoOnnxBackendFP32V4_0, VersionedGeoBackendProtocol),
    ],
    ids=["acoustic v2.4", "geo v2.4", "perch", "geo v4.0"],
)
def test_onnx_backend_is_complete(backend: type, protocol: type) -> None:
    """The lib builds the backend inside each worker process, so a gap only shows mid-run.

    The app's own backends live in birdnet_2_4_onnx and perch_onnx. The lib's
    geo 4.0 backend is listed because birdnet_geo_4_0.load passes it in by name.
    """
    assert issubclass(backend, OnnxBackend)
    assert not inspect.isabstract(backend), f"abstract: {sorted(getattr(backend, '__abstractmethods__', ()))}"
    assert {m for m in get_protocol_members(protocol) if not hasattr(backend, m)} == set()


@pytest.mark.parametrize(
    "backend",
    [birdnet_2_4_onnx.AcousticOnnxBackendFP32V2_4, birdnet_2_4_onnx.GeoOnnxBackendFP32V2_4, perch_onnx.AcousticOnnxBackendFP32PerchV2],
    ids=["acoustic v2.4", "geo v2.4", "perch"],
)
def test_app_backend_overrides_only_hooks_the_lib_defines(backend: type) -> None:
    """A hook renamed upstream would leave the app's override in place, never called."""
    lib_names = (
        set(dir(OnnxBackend))
        | get_protocol_members(VersionedAcousticBackendProtocol)
        | get_protocol_members(VersionedGeoBackendProtocol)
    )
    # Private names are typing's bookkeeping, such as _is_protocol
    own = {n for n in vars(backend) if not n.startswith("_")}
    assert own - lib_names == set()
