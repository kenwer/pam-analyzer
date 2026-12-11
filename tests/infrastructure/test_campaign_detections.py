"""CampaignDetections filters, ranks and orders one campaign's rows, a file at a time."""

from __future__ import annotations

import math
import threading
from collections import Counter
from pathlib import Path

from pam_analyzer.domain import Campaign, FilterMode, ResolvedSpeciesFilter
from pam_analyzer.infrastructure import audio_io
from pam_analyzer.infrastructure.campaign_detections import CampaignDetections, ParsedRow, common_name


def _detections(tmp_path: Path, allowed: frozenset[str] | None = None) -> CampaignDetections:
    return CampaignDetections(
        Campaign(name="c1", folder=tmp_path, species_filter_mode=FilterMode.LIST),
        ResolvedSpeciesFilter(location=None, fixed_allowed=allowed, per_week_allowed={}, must_haves=frozenset()),
        known_species=frozenset({"Parus major", "Turdus merula", "Erithacus rubecula"}),
        preferred_lang_map={},
        min_conf=0.1,
        model_key="Stub-1.0",
    )


def _file(tmp_path: Path, rel: str) -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def _row(start: float, label: str, confidence: float = 0.5) -> ParsedRow:
    return ParsedRow(start_time=start, end_time=start + 3.0, label=label, confidence=confidence)


def test_ranks_count_up_within_a_segment_and_restart_on_the_next(tmp_path: Path) -> None:
    detections = _detections(tmp_path)

    detections.add_file(
        _file(tmp_path, "aru1/a.wav"),
        [_row(0.0, "Turdus merula", 0.9), _row(0.0, "Parus major", 0.5), _row(3.0, "Turdus merula", 0.4)],
    )

    assert [(d.start_time, d.scientific_name, d.rank) for d in detections.in_order()] == [
        (0.0, "Turdus merula", 1),
        (0.0, "Parus major", 2),
        (3.0, "Turdus merula", 1),
    ]


def test_a_second_class_of_one_species_is_merged_and_ranks_close_up(tmp_path: Path) -> None:
    """v3.0 carries Charadrius dubius and Thinornis dubius as separate classes
    for one bird. Both canonicalise to Thinornis dubius, so the weaker one must
    not produce a row or consume a rank.
    """
    detections = _detections(tmp_path)

    detections.add_file(
        _file(tmp_path, "aru1/a.wav"),
        [_row(0.0, "Thinornis dubius", 0.9), _row(0.0, "Charadrius dubius", 0.8), _row(0.0, "Parus major", 0.7)],
    )

    assert [(d.scientific_name, d.rank) for d in detections.in_order()] == [("Thinornis dubius", 1), ("Parus major", 2)]
    assert detections.dropped == Counter({"merged duplicate": 1})


def test_each_drop_reason_is_counted_apart(tmp_path: Path) -> None:
    """A name the model cannot emit must not hide behind ordinary geography,
    and a dropped row must not consume a rank.
    """
    detections = _detections(tmp_path, allowed=frozenset({"Parus major"}))

    detections.add_file(
        _file(tmp_path, "aru1/a.wav"),
        [
            _row(0.0, "Turdus merula", 0.9),
            _row(0.0, "Typo bird", 0.8),
            _row(0.0, "Erithacus rubecula", math.nan),
            _row(0.0, "Parus major", 0.5),
        ],
    )

    assert [(d.scientific_name, d.rank) for d in detections.in_order()] == [("Parus major", 1)]
    assert detections.dropped == Counter({"out of region": 1, "not on the model's axis": 1, "non-finite": 1})


def test_files_come_out_in_path_order_whatever_order_they_finish(tmp_path: Path) -> None:
    detections = _detections(tmp_path)
    later = _file(tmp_path, "aru2/a.wav")
    earlier = _file(tmp_path, "aru1/b.wav")
    silent = _file(tmp_path, "aru3/c.wav")

    detections.add_file(later, [_row(0.0, "Parus major")])
    detections.add_file(silent, [])
    detections.add_file(earlier, [_row(0.0, "Turdus merula")])

    assert [(d.aru, d.file) for d in detections.in_order()] == [
        ("aru1", f"{tmp_path.name}/aru1/b.wav"),
        ("aru2", f"{tmp_path.name}/aru2/a.wav"),
    ]
    assert (len(detections), detections.aru_count) == (2, 2)


def test_adding_a_file_reads_no_audio_through_audio_io(tmp_path: Path) -> None:
    """add_file runs on the lib's callback thread while the analysis run holds
    audio_io's lock, and session.run() waits for that callback. An audio_io
    call there would wait for the run in turn, and the run would hang.
    """
    detections = _detections(tmp_path)
    path = _file(tmp_path, "aru1/20260301_060000.wav")
    worker = threading.Thread(target=detections.add_file, args=(path, [_row(0.0, "Parus major")]), daemon=True)

    with audio_io.hold_lock("test"):
        worker.start()
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    assert len(detections) == 1


def test_blank_locale_name_falls_back_like_a_missing_one() -> None:
    """An entry present but empty must not blank out the Species column.

    Label files are vendor data. locale_label_map keeps every entry with a
    non-empty scientific name, so a line carrying no common name ('Sci_')
    lands in the map as an empty string rather than being absent.
    """
    assert common_name("Parus major", "Great Tit", {}) == "Great Tit"
    assert common_name("Parus major", "Great Tit", {"Parus major": ""}) == "Great Tit"


def test_scientific_name_is_the_last_resort() -> None:
    assert common_name("Parus major", "", {"Parus major": ""}) == "Parus major"


def test_the_label_map_wins_over_the_emitted_name() -> None:
    """The map carries the reference taxonomy's name. The name a model prints
    with a lumped class names the species as that model drew it.
    """
    assert common_name("Acanthis flammea", "Hoary Redpoll", {"Acanthis flammea": "Redpoll"}) == "Redpoll"
