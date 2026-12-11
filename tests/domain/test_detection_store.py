import csv
from pathlib import Path

import polars as pl
import pytest

from pam_analyzer.domain import Detection, DetectionStore, VerifiedState
from pam_analyzer.domain import detection_schema as schema
from pam_analyzer.domain import detection_store as detection_store_module
from pam_analyzer.domain.detection_schema import campaign_csv_for_model
from pam_analyzer.domain.detection_store import (
    annotated_row_count,
    empty_detections_frame,
    export_detections,
    read_detections_csv,
    write_detections_csv,
    write_detections_frame,
)
from pam_analyzer.domain.paths import campaign_toml
from tests.conftest import DEFAULT_MODEL_KEY, RETIRED_MODEL_KEYS

_HEADER = (
    "Campaign,ARU,Start_Time,End_Time,Scientific_Name,Species,Species_de,Confidence,"
    "Rank,File,Recording_Time,Week,Model,Verified,Comment"
)
_ROWS = [
    "east,MSD-1,0.0,3.0,Erithacus rubecula,Robin,Rotkehlchen,0.85,1,MSD-1/f.wav,2026-04-25T08:00:00,24,BirdNET-2.4,,",
    'east,MSD-1, 3.0 ,6.0,Parus major,"Tit, Great",,0.5,,MSD-1/g.wav,2026-04-25 08:00,-1,BirdNET-2.4,true,"a, b"',
    'east,MSD-2,6.0,9.0,Corvus corone,Crow,Krähe,abc,x,/abs/x.wav,,,Perch-2.0,uncertain,"two\nlines"',
    "east,MSD-2,9.0,12.0,Corvus corone,Crow,Krähe,0.3,2,,,24,Perch-2.0,false,",
]


def _write_raw(folder: Path, rows: list[str], header: str = _HEADER) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "detections-BirdNET-2.4.csv"
    path.write_text(header + "\r\n" + "\r\n".join(rows) + "\r\n", encoding="utf-8", newline="")
    return path


def test_read_types_numeric_columns(tmp_path: Path) -> None:
    frame, _ = read_detections_csv(_write_raw(tmp_path / "east", _ROWS))
    assert frame.schema["Confidence"] == pl.Float64
    assert frame["Confidence"].to_list() == [0.85, 0.5, 0.0, 0.3]
    assert frame["Rank"].to_list() == [1.0, None, None, 2.0]
    # Schema columns the file lacks are present, so every store has the same core columns.
    assert frame["Lat"].to_list() == [None] * 4
    assert frame["Corrected_Species"].to_list() == [""] * 4


def test_read_short_row_and_bom_header(tmp_path: Path) -> None:
    # The csv-module reader turned the missing cells into the text "None".
    path = _write_raw(tmp_path / "east", ["east,MSD-1,0.0"], header="﻿Campaign,ARU,Start_Time,Species")
    frame, fieldnames = read_detections_csv(path)
    d = schema.detection_from_record(frame.row(0, named=True))
    assert fieldnames[0] == "Campaign"
    assert (d.campaign, d.species, d.confidence, d.rank) == ("east", "", 0.0, None)


def test_read_rejects_unknown_verified_value(tmp_path: Path) -> None:
    path = _write_raw(tmp_path / "east", ["east,MSD-1,0,3,S,s,,0.5,1,f.wav,,24,M,maybe,"])
    with pytest.raises(ValueError, match="maybe"):
        read_detections_csv(path)


def test_read_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "east" / "detections-BirdNET-2.4.csv"
    path.parent.mkdir()
    path.write_text("", encoding="utf-8")
    frame, fieldnames = read_detections_csv(path)
    assert fieldnames == []
    assert frame.height == 0
    assert frame.schema == empty_detections_frame().schema


def test_annotated_row_count_counts_rows_with_any_annotation(tmp_path: Path) -> None:
    # The header lacks Corrected_Species, and a comment alone counts as review work
    path = _write_raw(tmp_path / "east", [*_ROWS, _ROWS[0].removesuffix(",") + ",only a comment"])
    assert annotated_row_count(path) == 4


def test_annotated_row_count_ignores_blank_whitespace_cells(tmp_path: Path) -> None:
    path = _write_raw(tmp_path / "east", [_ROWS[0].removesuffix(",,") + ",, "])
    assert annotated_row_count(path) == 0


def test_annotated_row_count_of_missing_empty_and_unannotated_files(tmp_path: Path) -> None:
    assert annotated_row_count(tmp_path / "absent.csv") == 0
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert annotated_row_count(empty) == 0
    no_annotation_columns = tmp_path / "plain.csv"
    no_annotation_columns.write_bytes(b"Campaign,Species\r\neast,Robin\r\n")
    assert annotated_row_count(no_annotation_columns) == 0


_HEADERS = [
    "Campaign", "ARU", "Week", "Species", "Scientific_Name", "Confidence", "Start_Time",
    "End_Time", "Rank", "File", "Recording_Time", "Verified", "Corrected_Species", "Comment",
]


def _campaign_dir(project_folder: Path, campaign: str) -> Path:
    folder = project_folder / campaign
    folder.mkdir(parents=True, exist_ok=True)
    campaign_toml(folder).write_text("", encoding="utf-8")
    return folder


def _write_csv(folder: Path, model_key: str, rows: list[list[str]], headers: list[str] | None = None) -> Path:
    path = campaign_csv_for_model(folder, model_key)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(headers or _HEADERS)
        w.writerows(rows)
    return path


def _seed_csv(project_folder: Path, campaign: str, rows: list[list[str]], model_key: str) -> Path:
    folder = _campaign_dir(project_folder, campaign)
    _write_csv(folder, model_key, rows)
    return folder


def _sample(campaign: str, **overrides: str) -> list[str]:
    row = dict(zip(_HEADERS, [
        campaign, "MSD-1", "24", "Robin", "Erithacus rubecula", "0.85", "0.0", "3.0",
        "1", "f.wav", "2026-04-25T08:00:00", "", "", "",
    ], strict=True))
    row.update(overrides)
    return [row[h] for h in _HEADERS]


def _rows(store: DetectionStore):
    return [store.detection(i) for i in range(store.row_count)]


def _load(campaign_folder: Path) -> DetectionStore:
    return DetectionStore.from_paths(schema.campaign_csvs(campaign_folder))


def test_load_parses_numeric_and_annotation_columns(tmp_path: Path) -> None:
    folder = _seed_csv(tmp_path, "east", [
        _sample("east", Verified="true"),
        _sample("east", Species="Crow", Confidence="0.5", Corrected_Species="Magpie", Comment="uncertain id"),
    ], DEFAULT_MODEL_KEY)
    rows = _rows(_load(folder))
    assert len(rows) == 2
    assert rows[0].confidence == 0.85
    assert rows[0].verified is VerifiedState.TRUE
    assert rows[1].corrected_species == "Magpie"
    assert rows[1].comment == "uncertain id"


def test_load_prefixes_file_with_campaign_folder_name(tmp_path: Path) -> None:
    folder = _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    assert _load(folder).detection(0).file == "east/f.wav"


def test_load_combined_concatenates_campaign_csvs(tmp_path: Path) -> None:
    _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    _seed_csv(tmp_path, "west", [_sample("west")], DEFAULT_MODEL_KEY)
    store = DetectionStore.load_combined(tmp_path)
    assert {d.campaign for d in _rows(store)} == {"east", "west"}


def test_rows_in_folder_marks_the_rows_of_its_csvs(tmp_path: Path) -> None:
    east = _seed_csv(tmp_path, "east", [_sample("east"), _sample("east")], DEFAULT_MODEL_KEY)
    # The Campaign cell of a row says nothing about the folder it was read from
    west = _seed_csv(tmp_path, "west", [_sample("east")], DEFAULT_MODEL_KEY)
    store = DetectionStore.load_combined(tmp_path)

    assert store.rows_in_folder(east).to_list() == [True, True, False]
    assert store.rows_in_folder(west).to_list() == [False, False, True]
    assert not store.rows_in_folder(tmp_path / "gone").any()


def test_load_reads_several_models_in_one_campaign(tmp_path: Path) -> None:
    folder = _campaign_dir(tmp_path, "east")
    _write_csv(folder, DEFAULT_MODEL_KEY, [_sample("east")])
    for retired in RETIRED_MODEL_KEYS:
        _write_csv(folder, retired, [_sample("east")])
    assert _load(folder).row_count == 1 + len(RETIRED_MODEL_KEYS)


def test_load_combined_skips_non_campaign_dirs(tmp_path: Path) -> None:
    _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    stray = tmp_path / "not-a-campaign"
    stray.mkdir()
    _write_csv(stray, DEFAULT_MODEL_KEY, [_sample("stray")])
    assert {d.campaign for d in _rows(DetectionStore.load_combined(tmp_path))} == {"east"}


def test_unknown_columns_go_to_extra(tmp_path: Path) -> None:
    folder = _campaign_dir(tmp_path, "east")
    _write_csv(folder, DEFAULT_MODEL_KEY, [_sample("east") + ["mytag"]], headers=_HEADERS + ["CustomTag"])
    assert _load(folder).detection(0).extra == {"CustomTag": "mytag"}


def test_extra_column_of_one_file_is_absent_from_another_files_rows(tmp_path: Path) -> None:
    east = _campaign_dir(tmp_path, "east")
    _write_csv(east, DEFAULT_MODEL_KEY, [_sample("east") + ["mytag"]], headers=_HEADERS + ["CustomTag"])
    _seed_csv(tmp_path, "west", [_sample("west")], DEFAULT_MODEL_KEY)
    store = DetectionStore.load_combined(tmp_path)
    west_row = next(d for d in _rows(store) if d.campaign == "west")
    assert west_row.extra == {}


def test_set_annotation_round_trip(tmp_path: Path) -> None:
    folder = _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    store = _load(folder)
    store.set_annotation(0, "Verified", "true")
    store.set_annotation(0, "Comment", "edited")
    assert len(store._dirty) == 1
    assert store.save_dirty() == 1
    assert len(store._dirty) == 0
    reloaded = _load(folder).detection(0)
    assert reloaded.verified is VerifiedState.TRUE
    assert reloaded.comment == "edited"


def test_set_annotation_rejects_read_only_column_and_bad_value(tmp_path: Path) -> None:
    store = _load(_seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY))
    with pytest.raises(ValueError):
        store.set_annotation(0, "Species", "Crow")
    with pytest.raises(ValueError):
        store.set_annotation(0, "Verified", "maybe")
    assert len(store._dirty) == 0


def test_set_annotations_edits_many_rows_at_once(tmp_path: Path) -> None:
    folder = _seed_csv(tmp_path, "east", [_sample("east"), _sample("east"), _sample("east")], DEFAULT_MODEL_KEY)
    store = _load(folder)
    store.set_annotations([0, 2], "Verified", "true")
    assert store.frame["Verified"].to_list() == ["true", "", "true"]
    assert len(store._dirty) == 2
    assert store.save_dirty() == 2
    assert [d.verified for d in _rows(_load(folder))] == [
        VerifiedState.TRUE,
        VerifiedState.UNSET,
        VerifiedState.TRUE,
    ]


def test_set_annotations_rejects_bad_input_without_editing(tmp_path: Path) -> None:
    store = _load(_seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY))
    with pytest.raises(ValueError):
        store.set_annotations([0], "Species", "Crow")
    with pytest.raises(ValueError):
        store.set_annotations([0], "Verified", "maybe")
    assert len(store._dirty) == 0


def test_edit_does_not_change_an_earlier_frame(tmp_path: Path) -> None:
    store = _load(_seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY))
    before = store.frame
    store.set_annotation(0, "Comment", "edited")
    assert before["Comment"][0] == ""
    assert store.frame["Comment"][0] == "edited"


def test_save_dirty_rewrites_only_the_owning_file(tmp_path: Path, monkeypatch) -> None:
    """One edit on a large combined set must not rewrite every campaign CSV."""
    east = _seed_csv(tmp_path, "east", [_sample("east"), _sample("east")], DEFAULT_MODEL_KEY)
    _seed_csv(tmp_path, "west", [_sample("west")], DEFAULT_MODEL_KEY)
    store = DetectionStore.load_combined(tmp_path)
    east_ids = [i for i, d in enumerate(_rows(store)) if d.campaign == "east"]
    # Two edits in the same file must still write it once.
    for i in east_ids:
        store.set_annotation(i, "Verified", "true")

    written: list[Path] = []
    real_write = detection_store_module.write_detections_frame
    monkeypatch.setattr(
        detection_store_module,
        "write_detections_frame",
        lambda path, frame, fields: (written.append(path), real_write(path, frame, fields)),
    )
    assert store.save_dirty() == 2
    assert written == [campaign_csv_for_model(east, DEFAULT_MODEL_KEY)]


def test_failed_save_keeps_rows_dirty(tmp_path: Path, monkeypatch) -> None:
    store = _load(_seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY))
    store.set_annotation(0, "Comment", "edited")

    def _unplugged(*_args, **_kwargs):
        raise OSError("drive unplugged")

    monkeypatch.setattr(detection_store_module, "write_detections_frame", _unplugged)
    with pytest.raises(OSError):
        store.save_dirty()
    assert len(store._dirty) == 1

    monkeypatch.undo()
    assert store.save_dirty() == 1


def test_save_keeps_file_campaign_relative_on_disk(tmp_path: Path) -> None:
    folder = _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    store = _load(folder)
    store.set_annotation(0, "Comment", "edited")
    store.save_dirty()
    with open(campaign_csv_for_model(folder, DEFAULT_MODEL_KEY), encoding="utf-8") as f:
        assert next(csv.DictReader(f))["File"] == "f.wav"
    assert store.detection(0).file == "east/f.wav"


def test_save_without_edits_changes_nothing(tmp_path: Path) -> None:
    """After a first save settles the format, loading and saving again must not touch a byte."""
    folder = _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    path = campaign_csv_for_model(folder, DEFAULT_MODEL_KEY)
    _load(folder).save()
    settled = path.read_bytes()
    _load(folder).save()
    assert path.read_bytes() == settled


def test_store_and_list_writer_write_the_same_bytes(tmp_path: Path) -> None:
    """The runner writes Detection lists and the store writes frames: one format for both."""
    folder = _seed_csv(tmp_path, "east", [_sample("east"), _sample("east", Comment="a, b")], DEFAULT_MODEL_KEY)
    store = _load(folder)
    rows = [store.detection(i) for i in range(store.row_count)]
    fieldnames = store.files[0].fieldnames
    from_frame, from_list = folder / "from_frame.csv", folder / "from_list.csv"

    write_detections_frame(from_frame, store.frame, fieldnames)
    write_detections_csv(from_list, rows, fieldnames)

    assert from_frame.read_bytes() == from_list.read_bytes()


def test_lat_lon_round_trip(tmp_path: Path) -> None:
    folder = _campaign_dir(tmp_path, "east")
    path = _write_csv(folder, DEFAULT_MODEL_KEY, [_sample("east") + ["48.0", "11.0"]], headers=_HEADERS + ["Lat", "Lon"])
    store = _load(folder)
    d = store.detection(0)
    assert (d.lat, d.lon) == (48.0, 11.0)
    assert "Lat" not in d.extra
    store.save()
    with open(path, encoding="utf-8") as f:
        row = next(csv.DictReader(f))
    assert (row["Lat"], row["Lon"]) == ("48.0", "11.0")


def test_text_needing_quotes_round_trips(tmp_path: Path) -> None:
    awkward = _sample("east", Species="Tit, Blue", Comment='said "hi"\nnext line', Corrected_Species=" padded ")
    folder = _seed_csv(tmp_path, "east", [awkward], DEFAULT_MODEL_KEY)
    _load(folder).save()
    d = _load(folder).detection(0)
    assert (d.species, d.comment, d.corrected_species) == ("Tit, Blue", 'said "hi"\nnext line', " padded ")


def _detection(file: str = "east/f.wav") -> Detection:
    return Detection(
        campaign="east", aru="MSD-1", week=24.0, species="Robin",
        scientific_name="Erithacus rubecula", confidence=0.85, start_time=0.0,
        end_time=3.0, rank=1.0, file=file,
    )


def test_write_detections_csv_strips_only_this_campaigns_prefix(tmp_path: Path) -> None:
    path = tmp_path / "east" / "detections-X.csv"
    write_detections_csv(path, [_detection("east/a.wav"), _detection("other/x.wav")], list(schema.COLUMN_NAMES))
    with open(path, newline="", encoding="utf-8") as f:
        assert [r["File"] for r in csv.DictReader(f)] == ["a.wav", "other/x.wav"]


def test_write_detections_csv_writes_every_header_column_and_blank_cells_unquoted(tmp_path: Path) -> None:
    path = tmp_path / "east" / "detections-X.csv"
    write_detections_csv(path, [_detection()], ["Campaign", "File", "Unused"])
    assert path.read_bytes() == (
        b"Campaign,File,Unused,Verified,Corrected_Species,Comment\r\n"
        b"east,f.wav,,,,\r\n"
    )


def test_write_detections_csv_without_rows_writes_header_only(tmp_path: Path) -> None:
    path = tmp_path / "east" / "detections-X.csv"
    write_detections_csv(path, [], ["Campaign", "Unused"])
    assert path.read_bytes() == b"Campaign,Unused,Verified,Corrected_Species,Comment\r\n"


def test_write_detections_csv_merges_a_duplicated_header_column(tmp_path: Path) -> None:
    """A hand-edited header naming a column twice saves as one column, not a DuplicateError."""
    path = tmp_path / "east" / "detections-X.csv"
    write_detections_csv(path, [_detection()], ["Campaign", "Comment", "Comment"])
    assert path.read_bytes().splitlines()[0] == b"Campaign,Comment,Verified,Corrected_Species"



def test_an_export_keeps_the_given_columns_and_the_project_relative_file(tmp_path: Path) -> None:
    frame = pl.DataFrame({"Campaign": ["east"], "File": ["east/a.wav"], "Comment": [""], "Species": ["Robin"]})
    path = tmp_path / "out.csv"
    export_detections(path, frame, ["Species", "File", "Comment"])
    assert path.read_bytes() == b"Species,File,Comment\r\nRobin,east/a.wav,\r\n"

def test_load_combined_frame_is_one_chunk_per_column(tmp_path: Path) -> None:
    """Per-file saves filter the frame, which is slow over thousands of read chunks."""
    _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    _seed_csv(tmp_path, "west", [_sample("west")], DEFAULT_MODEL_KEY)
    frame = DetectionStore.load_combined(tmp_path).frame
    assert frame.n_chunks("all") == [1] * frame.width


def test_a_csv_resaved_in_windows_1252_is_left_out_named_and_never_saved(tmp_path: Path) -> None:
    # Excel's plain "CSV (Comma delimited)" format on Windows writes the ANSI code page, not UTF-8
    _seed_csv(tmp_path, "east", [_sample("east")], DEFAULT_MODEL_KEY)
    west = _campaign_dir(tmp_path, "west")
    lines = [",".join(_HEADERS), ",".join(_sample("west", Species="Mönchsgrasmücke"))]
    broken = campaign_csv_for_model(west, DEFAULT_MODEL_KEY)
    broken.write_bytes("\r\n".join(lines).encode("cp1252"))
    before = broken.read_bytes()

    store = DetectionStore.load_combined(tmp_path)
    store.save()

    assert {d.campaign for d in _rows(store)} == {"east"}
    (error,) = store.unreadable
    assert error.startswith(f"{broken}: ")
    assert broken.read_bytes() == before


def test_verified_values_a_spreadsheet_rewrote_still_load(tmp_path: Path) -> None:
    # Excel and LibreOffice read "true" and "false" as booleans and save them back as TRUE and FALSE
    folder = _seed_csv(tmp_path, "east", [_sample("east", Verified="TRUE"), _sample("east", Verified="FALSE")], DEFAULT_MODEL_KEY)

    store = _load(folder)

    assert store.unreadable == ()
    assert [d.verified for d in _rows(store)] == [VerifiedState.TRUE, VerifiedState.FALSE]
