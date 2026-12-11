import tomllib
from pathlib import Path

import pytest

from pam_analyzer.domain import (
    DEFAULT_ANALYSIS_MODEL,
    DEFAULT_MIN_CONF,
    BestDetections,
    ColumnFilter,
    DetectionsView,
    ProjectSettings,
    SortColumn,
    SpreadKey,
    TableViewState,
    paths,
)
from pam_analyzer.domain.filter_ops import FilterOp


def test_round_trip_preserves_all_fields(tmp_path: Path) -> None:
    project = ProjectSettings(
        folder=tmp_path / "demo",
        sdcard_name_pattern="^FIELD-",
        min_conf=0.42,
        overlap=0.5,
        preferred_species_lang="de",
        snippet_padding_before=1.5,
        snippet_padding_after=2.5,
        detections_view=DetectionsView(
            table=TableViewState(
                sort=(SortColumn("Confidence", descending=True), SortColumn("ARU")),
                filters=(ColumnFilter("Verified", FilterOp.BLANK), ColumnFilter("ARU", FilterOp.IS_ANY_OF, "a; b")),
                hidden_columns=frozenset(),
            ),
            best=BestDetections(enabled=True, count=7, spread=frozenset({SpreadKey.DAY})),
            campaign="spring",
        ),
    )
    project.save()
    loaded = ProjectSettings.load(project.folder)
    assert loaded == project
    assert loaded.name == "demo"


def test_load_falls_back_to_defaults_for_missing_keys(tmp_path: Path) -> None:
    paths.project_toml(tmp_path).write_text('[project]\nsdcard_name_pattern = "^X-"\n')
    project = ProjectSettings.load(tmp_path)
    assert project.sdcard_name_pattern == "^X-"
    assert project.min_conf == DEFAULT_MIN_CONF
    assert project.analysis_model == DEFAULT_ANALYSIS_MODEL


def test_save_writes_birdnet_prefixed_keys(tmp_path: Path) -> None:
    """Lock the on-disk format: the file uses birdnet_ keys, not the plain
    domain field names, so existing project files stay readable."""
    project = ProjectSettings(folder=tmp_path / "p", min_conf=0.3, overlap=0.7)
    project.save()
    with open(paths.project_toml(project.folder), "rb") as f:
        table = tomllib.load(f)["project"]
    assert table["birdnet_min_conf"] == 0.3
    assert table["birdnet_overlap"] == 0.7
    assert "min_conf" not in table


def test_a_project_file_with_extra_languages_still_loads_and_drops_them_on_save(tmp_path: Path) -> None:
    paths.project_toml(tmp_path).write_text('[project]\nbirdnet_locales = ["de"]\npreferred_species_lang = "fr"\n')
    project = ProjectSettings.load(tmp_path)
    assert project.preferred_species_lang == "fr"
    project.save()
    with open(paths.project_toml(tmp_path), "rb") as f:
        assert "birdnet_locales" not in tomllib.load(f)["project"]


def test_load_drops_keys_older_builds_wrote(tmp_path: Path) -> None:
    paths.project_toml(tmp_path).write_text(
        '[project]\nanalysis_taxonomy = "BirdNET-2.4"\nanalysis_model = "BirdNET-2.4"\naudio_recordings_path = "/x"\n'
    )
    assert ProjectSettings.load(tmp_path) == ProjectSettings(folder=tmp_path, analysis_model="BirdNET-2.4")


def test_a_project_saved_on_the_v3_preview_opens_on_the_final_v3(tmp_path: Path) -> None:
    paths.project_toml(tmp_path).write_text('[project]\nanalysis_model = "BirdNET-3.0-preview3.1"\n')
    assert ProjectSettings.load(tmp_path).analysis_model == "BirdNET-3.0"


def test_a_project_without_an_detections_table_gets_the_default_view(tmp_path: Path) -> None:
    project = ProjectSettings.create(tmp_path / "p")
    assert "examine" not in paths.project_toml(project.folder).read_text()
    assert ProjectSettings.load(project.folder).detections_view == DetectionsView()


def test_invalid_examine_values_do_not_keep_a_project_from_opening(tmp_path: Path) -> None:
    paths.project_toml(tmp_path).write_text(
        "[project]\n[examine]\n"
        'campaign = 3\nbest_enabled = "yes"\nbest_count = -1\nbest_spread = ["ARU", "Moon"]\nhidden_columns = [1, "Rank"]\n'
        "sort = 3\n"
        'filters = [{ column = "ARU", op = "no_such_op" }, { op = "blank" }, 4, { column = "ARU", op = "blank" }]\n'
    )
    assert ProjectSettings.load(tmp_path).detections_view == DetectionsView(
        table=TableViewState(
            filters=(ColumnFilter("ARU", FilterOp.BLANK),),
            hidden_columns=frozenset({"Rank"}),
        ),
        best=BestDetections(spread=frozenset({SpreadKey.ARU})),
    )


def test_a_failed_save_keeps_the_previous_file(tmp_path: Path, monkeypatch) -> None:
    project = ProjectSettings.create(tmp_path / "p")
    before = paths.project_toml(project.folder).read_bytes()

    def fail(path: Path, _data: bytes) -> int:
        with open(path, "wb") as f:
            f.write(b"[proj")
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(OSError, match="disk full"):
        project.save()
    assert [p.read_bytes() for p in project.folder.iterdir()] == [before]
