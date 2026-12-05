"""AllCampaignsProxy over a real CampaignModel: the extra first row and the row signals it passes on."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtTest import QAbstractItemModelTester
from PySide6.QtWidgets import QComboBox

from pam_analyzer.app.services import Services
from pam_analyzer.domain import Campaign, FilterMode, LatLon, ProjectSettings
from pam_analyzer.session import CampaignModel
from pam_analyzer.ui.app_state import AppState
from pam_analyzer.ui.models.all_campaigns_proxy import AllCampaignsProxy

HERE = LatLon(48.0, 11.0)


@pytest.fixture
def model(services: Services, tmp_path: Path) -> CampaignModel:
    # Bound for the folder rename hook a rename or delete runs in
    services.project.bind(AppState(services.project.inventory, services.project.campaigns))
    folder = ProjectSettings.create(tmp_path / "proj").folder
    model = services.project.campaigns
    model.reset((), folder)
    return model


@pytest.fixture
def proxy(model: CampaignModel) -> Iterator[AllCampaignsProxy]:
    proxy = AllCampaignsProxy(model)
    tester = QAbstractItemModelTester(proxy, QAbstractItemModelTester.FailureReportingMode.Fatal)
    yield proxy
    del tester


def _texts(proxy: AllCampaignsProxy) -> list[str]:
    return [proxy.index(row).data() for row in range(proxy.rowCount())]


def test_without_campaigns_there_is_nothing_to_pick(proxy: AllCampaignsProxy) -> None:
    assert proxy.rowCount() == 0
    assert proxy.row_of(None) == -1
    assert proxy.selected_campaigns(-1) == ()


def test_the_first_campaign_brings_the_all_campaigns_row(model: CampaignModel, proxy: AllCampaignsProxy) -> None:
    model.create("alpha", FilterMode.LOCATION, HERE, "", "")

    assert _texts(proxy) == ["All campaigns (1)", "alpha"]
    assert proxy.campaign(0) is None
    assert proxy.campaign(1) == model.campaign(0)


def test_the_count_follows_the_campaigns(model: CampaignModel, proxy: AllCampaignsProxy) -> None:
    model.create("alpha", FilterMode.LOCATION, HERE, "", "")
    model.create("beta", FilterMode.LOCATION, HERE, "", "")
    assert _texts(proxy) == ["All campaigns (2)", "beta", "alpha"]
    assert [c.name for c in proxy.selected_campaigns(0)] == ["beta", "alpha"]

    model.delete(model.campaign(0))
    assert _texts(proxy) == ["All campaigns (1)", "alpha"]

    model.delete(model.campaign(0))
    assert proxy.rowCount() == 0


def test_row_of_falls_back_to_all_campaigns(model: CampaignModel, proxy: AllCampaignsProxy) -> None:
    model.create("alpha", FilterMode.LOCATION, HERE, "", "")
    assert proxy.row_of("alpha") == 1
    assert proxy.row_of("gone") == 0
    assert proxy.row_of(None) == 0


def test_a_bound_combo_keeps_its_campaign_across_row_changes(
    qtbot, model: CampaignModel, proxy: AllCampaignsProxy
) -> None:
    model.create("alpha", FilterMode.LOCATION, HERE, "", "")
    model.create("beta", FilterMode.LOCATION, HERE, "", "")
    combo = QComboBox()
    qtbot.addWidget(combo)
    combo.setModel(proxy)
    combo.setCurrentIndex(proxy.row_of("alpha"))

    model.create("gamma", FilterMode.LOCATION, HERE, "", "")
    assert combo.currentText() == "alpha"

    model.rename(model.campaign(model.row_of("alpha")), "delta")
    assert combo.currentText() == "delta"


def test_campaigns_made_behind_the_models_back_show_on_the_next_reset(
    model: CampaignModel, proxy: AllCampaignsProxy
) -> None:
    folder = model.folder
    assert folder is not None
    Campaign("alpha", folder / "alpha", FilterMode.LOCATION, HERE).create()

    model.reset(Campaign.discover(folder), folder)

    assert _texts(proxy) == ["All campaigns (1)", "alpha"]
