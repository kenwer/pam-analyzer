from enum import Enum

from PySide6.QtCore import QModelIndex, QObject, QPersistentModelIndex, QSortFilterProxyModel, Qt

from ...domain import Campaign
from ...session import CampaignModel, CampaignRole


class CampaignSortOrder(Enum):
    DATE_MODIFIED_DESC = "date_modified_desc"
    DATE_MODIFIED_ASC = "date_modified_asc"
    NAME_ASC = "name_asc"
    NAME_DESC = "name_desc"


SORT_ORDER_LABELS = {
    CampaignSortOrder.DATE_MODIFIED_DESC: "Date Modified (Newest First)",
    CampaignSortOrder.DATE_MODIFIED_ASC: "Date Modified (Oldest First)",
    CampaignSortOrder.NAME_ASC: "Name (A to Z)",
    CampaignSortOrder.NAME_DESC: "Name (Z to A)",
}


class CampaignSortProxy(QSortFilterProxyModel):
    """The campaign list in the order the user picked, with a tooltip per campaign.

    The source keeps the newest folder first, so the date orders follow its
    rows and need no stat calls.
    """

    def __init__(self, source: CampaignModel, order: CampaignSortOrder, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._order = order
        self.setSourceModel(source)
        self._apply_order()

    @property
    def order(self) -> CampaignSortOrder:
        return self._order

    def set_order(self, order: CampaignSortOrder) -> None:
        self._order = order
        self._apply_order()

    def campaign(self, index: QModelIndex | QPersistentModelIndex) -> Campaign | None:
        campaign = self.data(index, CampaignRole) if index.isValid() else None
        return campaign if isinstance(campaign, Campaign) else None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if role != Qt.ItemDataRole.ToolTipRole:
            return super().data(index, role)
        campaign = super().data(index, CampaignRole)
        if not isinstance(campaign, Campaign):
            return None
        if campaign.location:
            return f"📍 {campaign.location.latitude:.4f}, {campaign.location.longitude:.4f}"
        return "📋 Species list"

    def lessThan(self, left: QModelIndex | QPersistentModelIndex, right: QModelIndex | QPersistentModelIndex) -> bool:
        if self._order in (CampaignSortOrder.NAME_ASC, CampaignSortOrder.NAME_DESC):
            return str(left.data()).lower() < str(right.data()).lower()
        return left.row() < right.row()

    def _apply_order(self) -> None:
        descending = self._order in (CampaignSortOrder.NAME_DESC, CampaignSortOrder.DATE_MODIFIED_ASC)
        self.invalidate()
        self.sort(0, Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder)
