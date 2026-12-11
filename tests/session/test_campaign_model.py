"""CampaignModel on a real Project: changes to the campaign folders, the row signals they make, and the invariants they keep."""

import dataclasses
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QModelIndex
from PySide6.QtTest import QAbstractItemModelTester

from pam_analyzer.app.services import Services
from pam_analyzer.domain import Campaign, DetectionsView, FilterMode, LatLon, ProjectSettings, SpeciesFilter
from pam_analyzer.session import (
    CampaignModel,
    CampaignPartlyCreated,
    CampaignPartlyUpdated,
    CampaignRole,
    TrashUnavailable,
)

HERE = LatLon(48.0, 11.0)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    project = ProjectSettings.create(tmp_path / "proj")
    for name in ("alpha", "beta"):
        Campaign(name, project.folder / name, FilterMode.LOCATION, HERE).create()
    return project.folder


@pytest.fixture
def model(qtbot, services: Services, folder: Path) -> Iterator[CampaignModel]:
    with qtbot.waitSignal(services.project.opened, timeout=5000):
        assert services.project.open(folder)
    # Checks every row signal the model emits against its contents
    tester = QAbstractItemModelTester(services.project.campaigns, QAbstractItemModelTester.FailureReportingMode.Fatal)
    yield services.project.campaigns
    del tester


def _names(model: CampaignModel) -> list[str]:
    return [c.name for c in model.campaigns]


@pytest.fixture
def events(model: CampaignModel) -> list[str]:
    """The model's signals in the order it emitted them."""
    seen: list[str] = []
    model.campaignRenamed.connect(lambda old, new: seen.append(f"renamed {old} {new}"))
    model.campaignRemoved.connect(lambda name: seen.append(f"removed {name}"))
    model.rowsInserted.connect(lambda _parent, first, last: seen.append(f"rowsInserted {first} {last}"))
    model.rowsRemoved.connect(lambda _parent, first, last: seen.append(f"rowsRemoved {first} {last}"))
    model.dataChanged.connect(lambda top, bottom, _roles=(): seen.append(f"dataChanged {top.row()} {bottom.row()}"))
    model.modelReset.connect(lambda: seen.append("modelReset"))
    return seen


def test_a_load_fills_the_model_with_one_reset(qtbot, services: Services, folder: Path) -> None:
    resets: list[None] = []
    services.project.campaigns.modelReset.connect(lambda: resets.append(None))
    with qtbot.waitSignal(services.project.opened, timeout=5000):
        assert services.project.open(folder)

    assert resets == [None]
    assert sorted(_names(services.project.campaigns)) == ["alpha", "beta"]
    assert services.project.campaigns.folder == folder


def test_rows_show_the_name_and_hold_the_campaign(model: CampaignModel) -> None:
    index = model.index(model.row_of("alpha"))
    assert index.data() == "alpha"
    assert index.data(CampaignRole) == model.campaign(index.row())


def test_creating_inserts_the_campaign_at_the_top_and_writes_its_files(
    model: CampaignModel, events: list[str], folder: Path
) -> None:
    before = _names(model)

    row = model.create("gamma", FilterMode.LIST, None, "Turdus merula", "")

    assert row == 0
    assert _names(model) == ["gamma", *before]
    assert events == ["rowsInserted 0 0"]
    campaign = model.campaign(0)
    assert campaign.folder == folder / "gamma"
    assert Campaign.load("gamma", campaign.folder).species_filter_mode is FilterMode.LIST
    assert SpeciesFilter.load(campaign.folder, FilterMode.LIST, None).list_text.strip() == "Turdus merula"


def test_creating_an_existing_folder_changes_nothing(model: CampaignModel, events: list[str], folder: Path) -> None:
    (folder / "gamma").mkdir()
    before = model.campaigns

    with pytest.raises(FileExistsError):
        model.create("gamma", FilterMode.LOCATION, HERE, "", "")

    assert model.campaigns == before
    assert events == []


def test_a_species_filter_that_cannot_be_written_still_creates_the_campaign(
    model: CampaignModel, events: list[str], monkeypatch
) -> None:
    def fail(_filter: SpeciesFilter, _folder: Path) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(SpeciesFilter, "save", fail)

    with pytest.raises(CampaignPartlyCreated) as raised:
        model.create("gamma", FilterMode.LOCATION, HERE, "", "")

    assert (raised.value.row, raised.value.name, raised.value.reason) == (0, "gamma", "locked")
    assert model.campaign(0).name == "gamma"
    assert events == ["rowsInserted 0 0"]


def test_creating_finds_the_row_of_a_folder_name_the_filesystem_spelled_in_nfd(
    model: CampaignModel, monkeypatch
) -> None:
    real_discover = Campaign.discover

    def nfd_discover(_cls: type[Campaign], project_folder: Path) -> list[Campaign]:
        return [
            dataclasses.replace(c, name=unicodedata.normalize("NFD", c.name)) for c in real_discover(project_folder)
        ]

    monkeypatch.setattr(Campaign, "discover", classmethod(nfd_discover))

    row = model.create("Süd", FilterMode.LOCATION, HERE, "", "")

    assert unicodedata.normalize("NFC", model.campaign(row).name) == "Süd"


def test_renaming_changes_the_row_in_place(model: CampaignModel, events: list[str], folder: Path) -> None:
    before = _names(model)
    row = model.row_of("alpha")

    model.rename(model.campaign(row), "gamma")

    assert _names(model) == [("gamma" if n == "alpha" else n) for n in before]
    assert events == ["renamed alpha gamma", f"dataChanged {row} {row}"]
    assert model.campaign(row).folder == folder / "gamma"
    assert not (folder / "alpha").exists()


def test_a_failed_rename_changes_nothing(model: CampaignModel, events: list[str]) -> None:
    alpha = model.campaign(model.row_of("alpha"))

    with pytest.raises(OSError):
        model.rename(dataclasses.replace(alpha, folder=alpha.folder.parent / "missing"), "gamma")

    assert sorted(_names(model)) == ["alpha", "beta"]
    assert events == []


def test_moving_to_the_trash_announces_the_campaign_before_removing_its_row(
    model: CampaignModel, events: list[str], folder: Path, trashed: list[Path]
) -> None:
    row = model.row_of("beta")

    model.move_to_trash(model.campaign(row))

    assert trashed == [folder / "beta"]
    assert _names(model) == ["alpha"]
    assert events == ["removed beta", f"rowsRemoved {row} {row}"]


def test_a_folder_the_trash_refuses_raises_and_keeps_the_campaign(
    model: CampaignModel, events: list[str], folder: Path, no_trash: None
) -> None:
    with pytest.raises(TrashUnavailable) as raised:
        model.move_to_trash(model.campaign(model.row_of("beta")))

    assert raised.value.path == folder / "beta"
    assert (folder / "beta" / "campaign.toml").exists()
    assert sorted(_names(model)) == ["alpha", "beta"]
    assert events == []


def test_deleting_bypasses_the_trash(
    model: CampaignModel, events: list[str], folder: Path, trashed: list[Path]
) -> None:
    row = model.row_of("beta")

    model.delete(model.campaign(row))

    assert trashed == []
    assert not (folder / "beta").exists()
    assert events == ["removed beta", f"rowsRemoved {row} {row}"]


def _failing_delete(remove_toml: bool):
    """A Campaign.delete that stops partway, as rmtree does on a file another program holds open."""

    def delete(self: Campaign) -> None:
        if remove_toml:
            (self.folder / "campaign.toml").unlink()
        raise PermissionError(f"in use: {self.folder}")

    return delete


def test_a_delete_that_fails_before_the_settings_file_keeps_the_campaign(
    model: CampaignModel, events: list[str], monkeypatch
) -> None:
    monkeypatch.setattr(Campaign, "delete", _failing_delete(remove_toml=False))

    with pytest.raises(PermissionError):
        model.delete(model.campaign(model.row_of("beta")))

    assert sorted(_names(model)) == ["alpha", "beta"]
    assert events == []


def test_a_delete_that_fails_after_the_settings_file_still_removes_the_row(
    model: CampaignModel, events: list[str], monkeypatch
) -> None:
    row = model.row_of("beta")
    monkeypatch.setattr(Campaign, "delete", _failing_delete(remove_toml=True))

    with pytest.raises(PermissionError):
        model.delete(model.campaign(row))

    assert _names(model) == ["alpha"]
    assert events == ["removed beta", f"rowsRemoved {row} {row}"]


def _locked_save(self: Campaign) -> None:
    raise PermissionError("locked by a sync client")


def test_a_save_that_fails_after_the_rename_reports_the_renamed_campaign(
    model: CampaignModel, events: list[str], folder: Path, monkeypatch
) -> None:
    row = model.row_of("alpha")
    monkeypatch.setattr(Campaign, "save", _locked_save)

    with pytest.raises(CampaignPartlyUpdated) as raised:
        model.update(model.campaign(row), "gamma", FilterMode.LIST, None, "", "")

    assert (raised.value.row, raised.value.name) == (row, "gamma")
    assert "locked by a sync client" in raised.value.reason
    assert model.campaign(row).name == "gamma"
    assert events == ["renamed alpha gamma", f"dataChanged {row} {row}"]
    assert (folder / "gamma").is_dir()


def test_a_save_that_fails_without_a_rename_raises_the_os_error(
    model: CampaignModel, events: list[str], monkeypatch
) -> None:
    monkeypatch.setattr(Campaign, "save", _locked_save)

    with pytest.raises(PermissionError):
        model.update(model.campaign(model.row_of("alpha")), "alpha", FilterMode.LIST, None, "", "")

    assert events == []


def test_updating_renames_and_saves_the_settings_in_one_row_change(
    model: CampaignModel, events: list[str], folder: Path
) -> None:
    row = model.row_of("alpha")

    model.update(model.campaign(row), "gamma", FilterMode.LIST, None, "Erithacus rubecula", "")

    assert events == ["renamed alpha gamma", f"dataChanged {row} {row}"]
    assert model.campaign(row) == Campaign("gamma", folder / "gamma", FilterMode.LIST, None)


def test_updating_without_a_rename_changes_only_the_settings(model: CampaignModel, events: list[str]) -> None:
    row = model.row_of("beta")

    model.update(model.campaign(row), "beta", FilterMode.LOCATION, LatLon(1.0, 2.0), "", "")

    assert events == [f"dataChanged {row} {row}"]
    assert model.campaign(row).location == LatLon(1.0, 2.0)


def test_a_change_picks_up_folders_made_behind_the_models_back(
    model: CampaignModel, events: list[str], folder: Path
) -> None:
    Campaign("outside", folder / "outside", FilterMode.LOCATION, HERE).create()

    model.create("gamma", FilterMode.LOCATION, HERE, "", "")

    assert sorted(_names(model)[:2]) == ["gamma", "outside"]
    assert events == ["rowsInserted 0 1"]


def test_name_error_rejects_taken_names_except_the_one_being_renamed(model: CampaignModel) -> None:
    alpha = model.campaign(model.row_of("alpha"))
    assert model.name_error("alpha") is not None
    assert model.name_error(unicodedata.normalize("NFD", "alpha")) is not None
    assert model.name_error("alpha", renaming=alpha) is None
    assert model.name_error("beta", renaming=alpha) is not None
    assert model.name_error("gamma") is None
    assert model.name_error("CON") is not None


def test_closing_empties_the_model(services: Services, model: CampaignModel, events: list[str]) -> None:
    assert services.project.close()
    assert model.campaigns == ()
    assert model.folder is None
    assert events == ["modelReset"]


def test_row_changes_rebuild_the_audio_inventory(
    qtbot, services: Services, model: CampaignModel
) -> None:
    qtbot.waitUntil(lambda: services.project.inventory.audio.for_campaign("alpha") is not None, timeout=5000)

    model.rename(model.campaign(model.row_of("alpha")), "gamma")

    qtbot.waitUntil(lambda: services.project.inventory.audio.for_campaign("gamma") is not None, timeout=5000)
    assert services.project.inventory.audio.for_campaign("alpha") is None


def test_invariant_4_pending_settings_are_written_before_a_campaign_folder_is_renamed(
    model: CampaignModel, services: Services, folder: Path, monkeypatch
) -> None:
    services.project.edit(min_conf=0.42)
    on_disk: list[float] = []
    real_rename = Campaign.rename

    def rename(campaign: Campaign, new_name: str) -> Campaign:
        on_disk.append(ProjectSettings.load(folder).min_conf)
        return real_rename(campaign, new_name)

    monkeypatch.setattr(Campaign, "rename", rename)

    model.rename(model.campaign(model.row_of("alpha")), "gamma")

    assert on_disk == [0.42]


def test_invariant_10_a_rename_updates_the_settings_before_any_view_sees_the_row_change(
    model: CampaignModel, services: Services
) -> None:
    assert services.project.settings is not None
    services.project.edit(detections_view=DetectionsView(campaign="alpha"))
    seen: list[str | None] = []

    def record(*_args: object) -> None:
        assert services.project.settings is not None
        seen.append(services.project.settings.detections_view.campaign)

    model.dataChanged.connect(record)

    model.rename(model.campaign(model.row_of("alpha")), "gamma")

    assert seen == ["gamma"]


def test_invariant_10_a_delete_updates_the_settings_before_any_view_sees_the_row_change(
    model: CampaignModel, services: Services
) -> None:
    services.project.edit(detections_view=DetectionsView(campaign="alpha"))
    seen: list[str | None] = []

    def record(_parent: QModelIndex, _first: int, _last: int) -> None:
        assert services.project.settings is not None
        seen.append(services.project.settings.detections_view.campaign)

    model.rowsAboutToBeRemoved.connect(record)

    model.delete(model.campaign(model.row_of("alpha")))

    assert seen == [None]


@pytest.fixture
def refreshes(monkeypatch, services: Services, model: CampaignModel) -> list[str]:
    """Each inventory refresh the campaign changes start, by inventory."""
    seen: list[str] = []
    inventory = services.project.inventory
    monkeypatch.setattr(inventory, "refresh_audio", lambda: seen.append("audio"))
    monkeypatch.setattr(inventory, "refresh_analysis", lambda: seen.append("analysis"))
    return seen


def test_a_settings_only_save_refreshes_no_inventory(model: CampaignModel, refreshes: list[str]) -> None:
    model.update(model.campaign(model.row_of("beta")), "beta", FilterMode.LOCATION, LatLon(1.0, 2.0), "", "")
    assert refreshes == []


def test_creating_renaming_and_deleting_refresh_both_inventories(model: CampaignModel, refreshes: list[str]) -> None:
    model.create("gamma", FilterMode.LOCATION, HERE, "", "")
    model.rename(model.campaign(model.row_of("gamma")), "delta")
    model.update(model.campaign(model.row_of("delta")), "epsilon", FilterMode.LOCATION, HERE, "", "")
    model.delete(model.campaign(model.row_of("epsilon")))
    assert refreshes == ["audio", "analysis"] * 4
