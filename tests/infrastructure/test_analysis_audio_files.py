"""Tests for the audio files an analysis run reads from a campaign folder."""

from pathlib import Path

import pytest

from pam_analyzer.domain import paths
from pam_analyzer.infrastructure._analysis_helpers import count_audio_files, list_audio_files


def test_every_audio_suffix_is_one_birdnet_reads() -> None:
    """birdnet raises for a whole file list as soon as one file has a suffix it does not read."""
    from birdnet.utils.audio_files import SF_FORMATS

    assert {s.upper() for s in paths.AUDIO_EXTENSIONS} <= SF_FORMATS


@pytest.mark.parametrize("name", ["20260619_073000.m4a", "20260619_073000.wma"])
def test_files_birdnet_cannot_read_are_not_analysed(tmp_path: Path, name: str) -> None:
    rec = tmp_path / "20260619_070000.wav"
    rec.write_bytes(b"\x00" * 1024)
    (tmp_path / name).write_bytes(b"\x00" * 1024)

    assert list_audio_files(tmp_path) == [rec]


def test_appledouble_files_are_not_analysed(tmp_path: Path) -> None:
    """macOS writes a '._' file next to each recording on exFAT, which holds no audio."""
    week = tmp_path / "MSD-X" / "week_25"
    week.mkdir(parents=True)
    rec = week / "20260619_073000.flac"
    rec.write_bytes(b"\x00" * 1024)
    (week / "._20260619_073000.flac").write_bytes(b"\x00" * 82)

    assert list_audio_files(tmp_path) == [rec]
    assert count_audio_files(tmp_path) == 1
