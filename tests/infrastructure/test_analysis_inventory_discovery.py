"""discover_analysis_inventory: the on-disk view of earlier runs the Analyze panel lists."""

from pathlib import Path

import polars as pl
import pytest

from pam_analyzer.domain import detection_schema as schema
from pam_analyzer.domain import paths
from pam_analyzer.infrastructure.analysis_inventory_discovery import discover_analysis_inventory
from tests.conftest import ALT_MODEL_KEY, DEFAULT_MODEL_KEY


def _campaign(project: Path, name: str) -> Path:
    folder = project / name
    folder.mkdir()
    paths.campaign_toml(folder).write_text("", encoding="utf-8")
    return folder


def test_one_entry_per_model_csv_with_its_species_list(tmp_path: Path) -> None:
    east = _campaign(tmp_path, "east")
    schema.campaign_csv_for_model(east, DEFAULT_MODEL_KEY).write_text("Species\nRobin\nCrow\n", encoding="utf-8")
    schema.campaign_csv_for_model(east, ALT_MODEL_KEY).write_text("Species\nRobin\n", encoding="utf-8")
    paths.applied_species_list_file(east).write_text("Robin\n", encoding="utf-8")
    _campaign(tmp_path, "west")  # never analysed

    inventory = discover_analysis_inventory(tmp_path)

    assert inventory is not None
    by_model = {e.model_key: e for e in inventory.campaigns}
    assert set(by_model) == {DEFAULT_MODEL_KEY, ALT_MODEL_KEY}
    assert by_model[DEFAULT_MODEL_KEY].detection_count == 2
    assert by_model[ALT_MODEL_KEY].detection_count == 1
    assert all(e.campaign_name == "east" for e in inventory.campaigns)
    assert all(e.species_list_txt == paths.applied_species_list_file(east) for e in inventory.campaigns)


def test_a_project_without_detection_csvs_has_no_inventory(tmp_path: Path) -> None:
    _campaign(tmp_path, "east")
    assert discover_analysis_inventory(tmp_path) is None


def test_a_comment_spanning_lines_counts_as_one_detection(tmp_path: Path) -> None:
    """The Detections grid saves multi-line comments as quoted CSV fields."""
    east = _campaign(tmp_path, "east")
    schema.campaign_csv_for_model(east, DEFAULT_MODEL_KEY).write_text(
        'Species,Comment\r\nRobin,"first line\nsecond line"\r\nCrow,\r\n', encoding="utf-8", newline=""
    )

    inventory = discover_analysis_inventory(tmp_path)
    assert inventory is not None
    (entry,) = inventory.campaigns

    assert entry.detection_count == 2


def test_an_unchanged_csv_is_counted_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    csv_path = schema.campaign_csv_for_model(_campaign(tmp_path, "east"), DEFAULT_MODEL_KEY)
    csv_path.write_text("Species\nRobin\nCrow\n", encoding="utf-8")
    scans: list[Path] = []
    real_scan = pl.scan_csv
    monkeypatch.setattr(pl, "scan_csv", lambda source, **kwargs: scans.append(source) or real_scan(source, **kwargs))

    counts = [_count(tmp_path), _count(tmp_path)]
    with csv_path.open("a", encoding="utf-8") as f:
        f.write("Wren\n")
    counts.append(_count(tmp_path))

    assert counts == [2, 2, 3]
    assert scans == [csv_path, csv_path]  # the second refresh only stats it


def _count(project: Path) -> int:
    inventory = discover_analysis_inventory(project)
    assert inventory is not None
    [entry] = inventory.campaigns
    return entry.detection_count


def test_a_known_count_is_taken_instead_of_reading_the_csv(tmp_path: Path) -> None:
    east = _campaign(tmp_path, "east")
    csv = schema.campaign_csv_for_model(east, DEFAULT_MODEL_KEY)
    csv.write_text("Species\nRobin\nCrow\n", encoding="utf-8")

    inventory = discover_analysis_inventory(tmp_path, {csv: 7})

    assert inventory is not None
    assert [e.detection_count for e in inventory.campaigns] == [7]
