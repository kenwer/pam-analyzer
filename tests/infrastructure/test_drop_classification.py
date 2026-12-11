"""How the row loop classifies a detection the species filter drops.

Two counters are logged apart so a name absent from the model's own axis
does not hide behind ordinary geography: out-of-region (a class the model
knows, just not expected here) and not-on-axis (a name the model cannot
emit at all). Telling them apart needs the axis of the model that actually
ran, which for PerchRunner is not the BirdNET v3.0 axis it borrows for geo
lookups and locale labels.

The stub here runs a real campaign on a fake model, so no model is loaded
and nothing is downloaded.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from pam_analyzer.domain import AnalysisSettings, Campaign, FilterMode
from pam_analyzer.infrastructure.base_analysis_runner import BaseAnalysisRunner
from pam_analyzer.infrastructure.campaign_detections import ParsedRow
from pam_analyzer.infrastructure.model_store import ModelPackage
from pam_analyzer.infrastructure.taxonomy_services import TaxonomyServices
from tests.conftest import FAKE_MODEL_INFO
from tests.infrastructure.fake_birdnet import FakeModel

# The model's own axis is wider than the one it borrows for geo and locales,
# which is exactly PerchRunner's situation.
_BORROWED_AXIS = frozenset({"Allowed bird", "Known bird"})
_OWN_AXIS = _BORROWED_AXIS | {"Sound event"}


class _FakeTaxonomy(TaxonomyServices):
    def locale_label_map(self, lang: str) -> dict[str, str]:
        return {}

    def known_species_scientific(self) -> frozenset[str]:
        return _BORROWED_AXIS

    def region_species_scientific(self, lat: float, lon: float, week: int) -> frozenset[str]:
        return frozenset()

    def available_locales(self) -> tuple[str, ...]:
        return ("en_us",)

    def _label_entries(self, lang: str) -> list[str]:  # pragma: no cover
        raise AssertionError("the label lookups are stubbed")

    def _load_geo_model(self) -> None:  # pragma: no cover
        raise AssertionError("the geo lookup is stubbed")


class _SilentProgress:
    def report(self, snapshot: Any) -> None:
        pass

    def is_cancelled(self) -> bool:
        return False


class _AxisStubRunner(BaseAnalysisRunner):
    """Runs a campaign whose one file a.wav scores a fixed list of species names."""

    model_key = "Stub-1.0"
    log_prefix = "stub"
    taxonomy = _FakeTaxonomy()
    package = ModelPackage(FAKE_MODEL_INFO, lambda: ())

    def __init__(self, folder: Path, names: list[str]) -> None:
        self._rows = [{"input": str(folder / "a.wav"), "species_name": name} for name in names]

    def _known_output_species(self) -> frozenset[str]:
        return _OWN_AXIS

    def _load_model(self) -> Any:
        return FakeModel(self._rows)

    def _parse_row(self, raw_row: Any) -> ParsedRow:
        return ParsedRow(
            start_time=0.0,
            end_time=3.0,
            label=str(raw_row["species_name"]),
            confidence=0.9,
        )


def test_the_two_drop_reasons_are_counted_apart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """'Sound event' is on the running model's axis but not on the borrowed
    one, so it is an ordinary filter drop rather than an unknown name. Only
    'Typo bird', on neither axis, is the not-on-axis case. Both are asserted
    because an axis that wrongly reported everything as emittable would still
    satisfy the first count on its own.
    """
    (tmp_path / "a.wav").write_bytes(b"")
    (tmp_path / "species_list.txt").write_text("Allowed bird\n", encoding="utf-8")

    runner = _AxisStubRunner(tmp_path, ["Allowed bird", "Known bird", "Sound event", "Typo bird"])
    campaign = Campaign(name="c1", folder=tmp_path, species_filter_mode=FilterMode.LIST)

    with caplog.at_level(logging.INFO):
        runner.run(
            campaigns=[campaign],
            settings=AnalysisSettings(min_conf=0.1, overlap=0.0),
            preferred_lang="en_us",
            progress=_SilentProgress(),
        )

    assert "dropped 1 not on the model's axis, 2 out of region. 1 kept" in caplog.text


def test_a_superseded_class_survives_an_allow_list_holding_only_the_canonical_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The geo model 3.0, the v3.0 filter at the time, carried Thinornis
    dubius and not Charadrius dubius, so before canonicalisation a detection
    of the superseded class was dropped as out-of-region against an
    allow-list holding only the canonical spelling. Both sides are canonical
    now, so it survives, and this drives the real row loop rather than just
    checking canonical_set membership in isolation.
    """
    (tmp_path / "a.wav").write_bytes(b"")
    (tmp_path / "species_list.txt").write_text("Thinornis dubius\n", encoding="utf-8")

    runner = _AxisStubRunner(tmp_path, ["Charadrius dubius"])
    campaign = Campaign(name="c1", folder=tmp_path, species_filter_mode=FilterMode.LIST)

    with caplog.at_level(logging.INFO):
        result = runner.run(
            campaigns=[campaign],
            settings=AnalysisSettings(min_conf=0.1, overlap=0.0),
            preferred_lang="en_us",
            progress=_SilentProgress(),
        )

    assert result.campaigns[0].detection_count == 1
    assert "dropped" not in caplog.text
