"""Round-trip tests for Campaign's self-persistence methods."""

import errno
from dataclasses import replace
from pathlib import Path

import pytest
import tomli_w

from pam_analyzer.domain import Campaign, FilterMode, LatLon
from tests.conftest import DEFAULT_MODEL_KEY


@pytest.fixture
def audio_root(tmp_path: Path) -> Path:
    root = tmp_path / "audio"
    root.mkdir()
    return root


def _new_campaign(audio_root: Path, name: str, location: LatLon | None = None) -> Campaign:
    return Campaign(
        name=name,
        folder=audio_root / name,
        species_filter_mode=FilterMode.LOCATION,
        location=location or LatLon(0.0, 0.0),
    )


def test_create_raises_on_duplicate(audio_root):
    c = _new_campaign(audio_root, "dup")
    c.create()
    with pytest.raises(FileExistsError):
        _new_campaign(audio_root, "dup").create()


def test_rename_preserves_mode_and_location(audio_root):
    c = _new_campaign(audio_root, "with-loc", LatLon(48.1, 11.5))
    c.create()
    renamed = c.rename("renamed-loc")
    assert renamed.folder == audio_root / "renamed-loc"
    assert renamed.folder.exists()
    assert not c.folder.exists()
    assert renamed.location == LatLon(48.1, 11.5)
    assert renamed.species_filter_mode == FilterMode.LOCATION


def test_rename_keeps_detection_csvs_valid(audio_root):
    """CSV names and File paths carry no campaign name, so a folder rename
    leaves the campaign's detections fully usable."""
    from pam_analyzer.domain import DetectionStore
    from pam_analyzer.domain import detection_schema as schema

    c = _new_campaign(audio_root, "before")
    c.create()
    csv_path = schema.campaign_csv_for_model(c.folder, DEFAULT_MODEL_KEY)
    csv_path.write_text(
        "Campaign,Species,Confidence,File\nbefore,Robin,0.9,MSD-1/week_08/r.flac\n",
        encoding="utf-8",
    )

    renamed = c.rename("after")

    # Same filename, new folder: the CSV name never carried the campaign name.
    assert schema.campaign_csvs(renamed.folder) == [renamed.folder / csv_path.name]
    detection = DetectionStore.from_paths(schema.campaign_csvs(renamed.folder)).detection(0)
    assert detection.file == "after/MSD-1/week_08/r.flac"
    assert (audio_root / detection.file).parent == renamed.folder / "MSD-1" / "week_08"


def test_load_after_save(audio_root):
    c = _new_campaign(audio_root, "roundtrip", LatLon(51.5, -0.1))
    c.create()
    loaded = Campaign.load(c.name, c.folder)
    assert loaded.location is not None
    assert abs(loaded.location.latitude - 51.5) < 1e-6
    assert abs(loaded.location.longitude - (-0.1)) < 1e-6


def test_a_save_that_fails_partway_keeps_the_previous_settings(audio_root, monkeypatch):
    c = _new_campaign(audio_root, "site", LatLon(48.5, 9.05))
    c.create()

    def disk_full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tomli_w, "dump", disk_full)
    monkeypatch.setattr(tomli_w, "dumps", disk_full)
    with pytest.raises(OSError):
        replace(c, location=LatLon(48.6, 9.1)).save()

    assert Campaign.load("site", c.folder).location == LatLon(48.5, 9.05)


def test_a_species_list_write_that_fails_partway_keeps_the_previous_list(audio_root, monkeypatch):
    # An emptied list would make the next run keep every species
    c = replace(_new_campaign(audio_root, "listed"), species_filter_mode=FilterMode.LIST, location=None)
    c.create()
    c.write_species_filter("Parus major\n", "")

    def disk_full(self, *_args, **_kwargs):
        # Opening for writing truncates, the write itself then fails
        self.open("w").close()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "write_text", disk_full)
    with pytest.raises(OSError):
        c.write_species_filter("Turdus merula\n", "")
    monkeypatch.undo()

    assert c.load_species_filter().list_text == "Parus major\n"
