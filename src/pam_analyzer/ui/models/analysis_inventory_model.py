"""Table model for AnalysisInventory: one row per campaign, one column per model.

The rows are the project's campaigns, so a campaign without any CSV has a row
too. The columns are the shipped models plus any other model with a CSV on
disk, sorted by model key. Every cell keeps the path it stands for in
PATH_ROLE: the campaign folder in the Campaign column, the detections CSV in a
model's column. A campaign not analyzed with a model shows a dash and has no
path.
"""

from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel

from ...domain import AnalysisInventory, AnalysisInventoryEntry, Campaign

PATH_ROLE = Qt.ItemDataRole.UserRole
_SORT_ROLE = Qt.ItemDataRole.UserRole + 1
_CAMPAIGN_HEADER = "Campaign"
_NUMBER_ALIGNMENT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


class AnalysisInventoryModel(QStandardItemModel):
    def __init__(self, shipped_keys: Iterable[str], parent=None) -> None:
        super().__init__(parent)
        self._shipped_keys = frozenset(shipped_keys)
        self.setSortRole(_SORT_ROLE)
        self.set_result((), AnalysisInventory(campaigns=()))

    def set_result(self, campaigns: Iterable[Campaign], result: AnalysisInventory) -> None:
        """Show campaigns with the CSVs result holds for them.

        A CSV of a campaign not listed is left out, as the campaigns and the
        inventory are re-read separately and can briefly disagree.
        """
        self.clear()
        model_keys = sorted({*self._shipped_keys, *(e.model_key for e in result.campaigns)})
        self.setHorizontalHeaderLabels([_CAMPAIGN_HEADER, *model_keys])
        by_campaign: dict[str, dict[str, AnalysisInventoryEntry]] = {}
        for entry in result.campaigns:
            by_campaign.setdefault(entry.campaign_name, {})[entry.model_key] = entry
        for campaign in campaigns:
            name = campaign.name
            entries = by_campaign.get(name, {})
            row = [_item(name, name.casefold(), campaign.folder)]
            for key in model_keys:
                entry = entries.get(key)
                if entry is None:
                    # Below every real count, so a sort puts unanalyzed campaigns last
                    cell = _item("-", -1, None, tooltip=f"Not analyzed with {key}")
                else:
                    cell = _item(f"{entry.detection_count:,}", entry.detection_count, entry.detections_csv)
                cell.setTextAlignment(_NUMBER_ALIGNMENT)
                row.append(cell)
            self.appendRow(row)


def _item(text: str, sort_key: object, path: Path | None, tooltip: str | None = None) -> QStandardItem:
    item = QStandardItem(text)
    item.setEditable(False)  # a double-click must reach the panel, not open an editor
    item.setData(sort_key, _SORT_ROLE)
    item.setData(path, PATH_ROLE)
    item.setToolTip(tooltip if tooltip is not None else str(path))
    return item
