from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, QPersistentModelIndex, Qt, Slot

from ...domain import Campaign
from ...session import CampaignModel

ALL_CAMPAIGNS_LABEL = "All campaigns"


class AllCampaignsProxy(QAbstractListModel):
    """The campaigns of a CampaignModel below one "All campaigns (N)" row, for the campaign combo boxes.

    Without campaigns it has no rows at all, so a combo box shows nothing
    to pick. Row changes of the source arrive as the same fine-grained row
    signals, shifted by one, so a bound combo box keeps its selection.
    CampaignRole is None on the first row.
    """

    def __init__(self, source: CampaignModel, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._source = source
        # The count in the label, changed only together with its dataChanged
        self._shown_count = source.rowCount()
        source.modelAboutToBeReset.connect(self._on_about_to_be_reset)
        source.modelReset.connect(self._on_reset)
        source.rowsAboutToBeInserted.connect(self._on_rows_about_to_be_inserted)
        source.rowsInserted.connect(self._on_rows_inserted)
        source.rowsAboutToBeRemoved.connect(self._on_rows_about_to_be_removed)
        source.rowsRemoved.connect(self._on_rows_removed)
        source.dataChanged.connect(self._on_data_changed)

    def campaign(self, row: int) -> Campaign | None:
        """The campaign of row, None for the "All campaigns" row or a row out of range."""
        if not 1 <= row <= self._source.rowCount():
            return None
        return self._source.campaign(row - 1)

    def selected_campaigns(self, row: int) -> tuple[Campaign, ...]:
        """What picking row means: every campaign for the first row, else the one campaign."""
        if row == 0:
            return self._source.campaigns
        campaign = self.campaign(row)
        return (campaign,) if campaign is not None else ()

    def row_of(self, name: str | None) -> int:
        """The row of the campaign called name, or of "All campaigns" for None or an unknown name. -1 without rows."""
        if self.rowCount() == 0:
            return -1
        row = self._source.row_of(name) if name is not None else -1
        return row + 1 if row >= 0 else 0

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid():
            return 0
        count = self._source.rowCount()
        return count + 1 if count else 0

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid():
            return None
        if index.row() > 0:
            return self._source.data(self._source.index(index.row() - 1), role)
        if role == Qt.ItemDataRole.DisplayRole:
            return f"{ALL_CAMPAIGNS_LABEL} ({self._shown_count})"
        return None

    @Slot()
    def _on_about_to_be_reset(self) -> None:
        self.beginResetModel()

    @Slot()
    def _on_reset(self) -> None:
        self._shown_count = self._source.rowCount()
        self.endResetModel()

    @Slot(QModelIndex, int, int)
    def _on_rows_about_to_be_inserted(self, _parent: QModelIndex, first: int, last: int) -> None:
        if self._source.rowCount() == 0:
            self._shown_count = last - first + 1  # its row does not exist yet, so no view shows the change
            self.beginInsertRows(QModelIndex(), 0, last - first + 1)  # the "All campaigns" row appears too
        else:
            self.beginInsertRows(QModelIndex(), first + 1, last + 1)

    @Slot()
    def _on_rows_inserted(self) -> None:
        self.endInsertRows()
        self._count_changed()

    @Slot(QModelIndex, int, int)
    def _on_rows_about_to_be_removed(self, _parent: QModelIndex, first: int, last: int) -> None:
        if last - first + 1 == self._source.rowCount():
            self.beginRemoveRows(QModelIndex(), 0, last + 1)  # the "All campaigns" row goes too
        else:
            self.beginRemoveRows(QModelIndex(), first + 1, last + 1)

    @Slot()
    def _on_rows_removed(self) -> None:
        self.endRemoveRows()
        self._count_changed()

    @Slot(QModelIndex, QModelIndex)
    def _on_data_changed(self, top_left: QModelIndex, bottom_right: QModelIndex) -> None:
        self.dataChanged.emit(self.index(top_left.row() + 1), self.index(bottom_right.row() + 1))

    def _count_changed(self) -> None:
        self._shown_count = self._source.rowCount()
        if self.rowCount():
            first = self.index(0)
            self.dataChanged.emit(first, first, [Qt.ItemDataRole.DisplayRole])
