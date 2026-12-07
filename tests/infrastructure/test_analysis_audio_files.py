"""Tests for the audio files an analysis run reads from a campaign folder."""

from pathlib import Path

from pam_analyzer.infrastructure._analysis_helpers import count_audio_files, list_audio_files


def test_appledouble_files_are_not_analysed(tmp_path: Path) -> None:
    """macOS writes a '._' file next to each recording on exFAT, which holds no audio."""
    week = tmp_path / "MSD-X" / "week_25"
    week.mkdir(parents=True)
    rec = week / "20260619_073000.flac"
    rec.write_bytes(b"\x00" * 1024)
    (week / "._20260619_073000.flac").write_bytes(b"\x00" * 82)

    assert list_audio_files(tmp_path) == [rec]
    assert count_audio_files(tmp_path) == 1
