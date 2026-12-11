"""How the Detections panel shows a project's detections, saved in the project file."""

from dataclasses import dataclass
from typing import Any, Self

from .detections import SpreadKey
from .filter_ops import ColumnFilter, FilterOp
from .table_view_state import SortColumn, TableViewState


@dataclass(frozen=True, slots=True)
class BestDetections:
    """Settings of the Best detections box. They are kept while it is off."""

    enabled: bool = False
    count: int = 3
    spread: frozenset[SpreadKey] = frozenset({SpreadKey.ARU, SpreadKey.MODEL})


@dataclass(frozen=True, slots=True)
class DetectionsView:
    """View state of the detections table and settings of the Best detections box.

    campaign names the campaign shown, None meaning all campaigns.
    """

    table: TableViewState = TableViewState()
    best: BestDetections = BestDetections()
    campaign: str | None = None

    @classmethod
    def from_table(cls, table: object) -> Self:
        """Build a view from the [examine] TOML table.

        Invalid or unknown values fall back to their defaults, because a
        display setting must not keep a project from opening.
        """
        if not isinstance(table, dict):
            return cls()
        default = cls()
        enabled = table.get("best_enabled")
        count = table.get("best_count")
        spread = table.get("best_spread")
        hidden = table.get("hidden_columns")
        campaign = table.get("campaign")
        return cls(
            table=TableViewState(
                sort=_sort_from(table.get("sort")),
                filters=_filters_from(table.get("filters")),
                hidden_columns=(
                    frozenset(name for name in hidden if isinstance(name, str)) if isinstance(hidden, list) else None
                ),
            ),
            best=BestDetections(
                enabled=enabled if isinstance(enabled, bool) else default.best.enabled,
                count=count if type(count) is int and count > 0 else default.best.count,
                spread=(
                    frozenset(key for key in SpreadKey if key.value in spread)
                    if isinstance(spread, list)
                    else default.best.spread
                ),
            ),
            campaign=campaign if isinstance(campaign, str) else None,
        )

    def to_table(self) -> dict[str, Any]:
        table: dict[str, Any] = {
            "best_enabled": self.best.enabled,
            "best_count": self.best.count,
            "best_spread": sorted(key.value for key in self.best.spread),
            "sort": [{"column": s.column, "descending": s.descending} for s in self.table.sort],
            "filters": [{"column": f.column, "op": f.op.value, "text": f.text} for f in self.table.filters],
        }
        if self.table.hidden_columns is not None:
            table["hidden_columns"] = sorted(self.table.hidden_columns)
        if self.campaign is not None:
            table["campaign"] = self.campaign
        return table


def _tables(value: object) -> list[dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _sort_from(value: object) -> tuple[SortColumn, ...]:
    return tuple(
        SortColumn(entry["column"], entry.get("descending") is True)
        for entry in _tables(value)
        if isinstance(entry.get("column"), str)
    )


def _filters_from(value: object) -> tuple[ColumnFilter, ...]:
    filters: list[ColumnFilter] = []
    for entry in _tables(value):
        column, text = entry.get("column"), entry.get("text", "")
        if not isinstance(column, str) or not isinstance(text, str):
            continue
        try:
            op = FilterOp(entry.get("op"))
        except ValueError:
            continue
        filters.append(ColumnFilter(column, op, text))
    return tuple(filters)
