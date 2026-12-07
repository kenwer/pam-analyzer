"""QAbstractTableModel adapter over a DetectionStore.

Implements ``sort_by_priority(priority)`` so the MultiColumnSortTable's
fast-path bypasses the Qt proxy comparator on large datasets, plus
``set_column_filters`` so the FilterTableView can drive its filter row.

Cells are read straight from the store's polars frame, so the table, its
filters and the saved CSVs all see one copy of the data. The store holds
every campaign, and picking one is the first filter step. The model writes
no edit itself: it hands each one to the annotate callable its owner gives,
which is ReviewSession.set_annotations in the app.

Column 0 is a virtual play-button column (no payload, never sortable).
The real detection fields start at column 1.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import polars as pl
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QPersistentModelIndex, Qt

from ...domain import ColumnFilter, Detection, DetectionStore, SpreadKey
from ...domain.detection_schema import COLUMNS as _SCHEMA_COLUMNS
from ...domain.detection_schema import ColumnSpec
from ...domain.detections import detected_day_expr, group_rank_expr
from ...domain.filter_ops import (
    ColumnKind,
    datetime_helper_exprs,
    operators_for,
)

PLAY_COLUMN_INDEX = 0
"""The model column index reserved for the virtual play-button column."""

_PLAY_COLUMN = ColumnSpec("_play", lambda _d: "")

# The same for every store. Columns a file has beyond the schema, such as the
# Species_<locale> columns of older analyses, stay in the store and its saves
# but are not shown.
_COLUMNS: tuple[ColumnSpec, ...] = (_PLAY_COLUMN, *_SCHEMA_COLUMNS)

COLUMNS_BY_NAME = {c.name: i for i, c in enumerate(_COLUMNS)}

NUMERIC_COLUMNS: frozenset[int] = frozenset(i for i, c in enumerate(_COLUMNS) if c.numeric)
"""Indices of numeric columns. Consumed by the header filter row to pick the
operator menu (number ops vs text ops)."""

DEFAULT_HIDDEN_COLUMNS: frozenset[str] = frozenset(
    {"Start_Time", "End_Time", "Lat", "Lon", "Species_List", "Min_Conf"}
)
"""Column names hidden by default on first run (no saved state)."""

__all__ = ["COLUMNS_BY_NAME", "DEFAULT_HIDDEN_COLUMNS", "NUMERIC_COLUMNS", "PLAY_COLUMN_INDEX"]

Annotate = Callable[[Sequence[int], str, str], None]
"""Sets an annotation column on store row ids, raising ValueError for a column or value the store rejects."""


class DetectionsTableModel(QAbstractTableModel):
    """Table model over a DetectionStore, with a campaign, column filters, a max-per cap and sort.

    Read-only without annotate, the writer each annotation edit goes to, and
    while set_editable(False).
    """

    def __init__(self, annotate: Annotate | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._annotate = annotate
        self._editable = True
        self._store = DetectionStore.empty()
        # Parsed date/time helper columns, row-aligned with the store frame, so
        # filtering never re-parses the ISO strings. Recording_Time is read-only.
        self._helpers: pl.DataFrame = pl.DataFrame()
        # The campaign folder shown and True at its rows, None for every campaign
        self._campaign: Path | None = None
        self._campaign_mask: pl.Series | None = None
        # Rows per Model value in the campaign, counted once per campaign or store, as value_counts scans every row
        self._campaign_models: dict[str, int] = {}
        # Row ids (store frame positions) in display order, post-filter and post-sort.
        self._visible: list[int] = []
        # True at every row id in _visible, for vectorized visibility tests.
        self._visible_mask: pl.Series = pl.Series(dtype=pl.Boolean)
        # Requested filters by column name. See _applied_filters.
        self._col_filters: dict[str, ColumnFilter] = {}
        # Rows kept per Species plus spread keys, highest confidence first. 0
        # disables the cap. Ranking runs after the column filters, so it only
        # ranks the rows that survive them.
        self._max_per: int = 0
        self._spread: frozenset[SpreadKey] = frozenset({SpreadKey.ARU})
        self._filtered_count: int = 0
        # Active sort as (column name, descending), re-applied after filter changes.
        self._sort_keys: list[tuple[str, bool]] = []

    @property
    def store(self) -> DetectionStore:
        return self._store

    def set_store(self, store: DetectionStore) -> None:
        self.beginResetModel()
        self._store = store
        self._helpers = store.frame.select(
            [
                e
                for c in _SCHEMA_COLUMNS
                if c.kind is ColumnKind.DATETIME
                for e in datetime_helper_exprs(c.name)
            ]
            + [detected_day_expr()]
        )
        self._select_campaign_rows()
        self._rebuild_visible()
        self._apply_sort()
        self.endResetModel()

    def column_kinds(self) -> dict[int, ColumnKind]:
        """Kind per column index, driving each filter slot's op menu."""
        return {i: c.kind for i, c in enumerate(_COLUMNS)}

    def distinct_values(self, col: int) -> list[str]:
        """Sorted distinct non-blank values of *col*, for the "is one of" popup.

        Blank cells are served by the BLANK op instead of appearing here.
        """
        if not (0 <= col < len(_COLUMNS)) or col == PLAY_COLUMN_INDEX:
            return []
        name = _COLUMNS[col].name
        if name not in self._store.frame.columns:
            return []
        values = self._campaign_column(name).cast(pl.String).drop_nulls().unique().sort().to_list()
        return [v for v in values if v != ""]

    def index_of(self, name: str) -> int:
        """Return the column index for *name*, or -1 if absent."""
        return COLUMNS_BY_NAME.get(name, -1)

    def column_names(self, *, include_play: bool = False) -> list[str]:
        """Return the column header names, in column order.

        Skips the play column by default so callers iterating "data
        columns" don't have to special-case it. Used by the panel for
        CSV export.
        """
        if include_play:
            return [c.name for c in _COLUMNS]
        return [c.name for c in _COLUMNS if c.name != "_play"]

    def row_id_at(self, visible_row: int) -> int | None:
        """Store row id shown at *visible_row*, or None when out of range."""
        if not (0 <= visible_row < len(self._visible)):
            return None
        return self._visible[visible_row]

    def visible_row_of(self, row_id: int) -> int | None:
        """Display position of *row_id*, or None when it is filtered out."""
        try:
            return self._visible.index(row_id)
        except ValueError:
            return None

    def detection_at(self, visible_row: int) -> Detection | None:
        """Snapshot of the row at *visible_row*. Edit through setData, not the snapshot."""
        row_id = self.row_id_at(visible_row)
        return None if row_id is None else self._store.detection(row_id)

    def value_at(self, visible_row: int, name: str) -> Any:
        """One cell of the row at *visible_row*, or None when out of range."""
        row_id = self.row_id_at(visible_row)
        if row_id is None or name not in self._store.frame.columns:
            return None
        return self._store.frame.get_column(name)[row_id]

    def visible_frame(self) -> pl.DataFrame:
        """The visible rows in display order, store columns only."""
        return self._store.frame.select(pl.all().gather(self._visible))

    def rows_frame(self, visible_rows: list[int]) -> pl.DataFrame:
        """The given visible rows, in the given order, store columns only."""
        ids = pl.Series([self._visible[r] for r in visible_rows], dtype=pl.UInt32)
        return self._store.frame.select(pl.all().gather(ids))

    def visible_column(self, name: str) -> pl.Series:
        """One column of the visible rows, in display order."""
        return self._store.frame.get_column(name).gather(self._visible)

    def rows_in_file(self, file: str, exclude_row_id: int) -> pl.DataFrame:
        """Visible rows from audio *file*, other than *exclude_row_id*, in store order."""
        frame = self._store.frame.with_row_index("__row")
        return frame.filter(
            pl.lit(self._visible_mask)
            & (pl.col("File") == file)
            & (pl.col("__row") != exclude_row_id)
        )

    def set_editable(self, editable: bool) -> None:
        """Offer the annotation cells for editing, or show them read-only. Edits through set_annotation still reach annotate."""
        if editable == self._editable:
            return
        self._editable = editable
        if self.rowCount() and self.columnCount():
            self.dataChanged.emit(self.index(0, 0), self.index(self.rowCount() - 1, self.columnCount() - 1), [])

    def set_campaign(self, folder: Path | None) -> None:
        """Show only the rows read from the campaign folder, or every row for None.

        Stays across set_store. A folder the store read nothing from shows no rows.
        """
        if folder == self._campaign:
            return
        self._campaign = folder
        self._select_campaign_rows()
        self._refresh()

    def campaign_row_count(self) -> int:
        """Rows of the campaign shown, before the column filters."""
        mask = self._campaign_mask
        return int(mask.sum()) if mask is not None else self._store.row_count

    def campaign_model_counts(self) -> Mapping[str, int]:
        """Rows of the campaign shown per Model value, before the column filters."""
        return self._campaign_models

    def set_column_filters(self, filters: Iterable[ColumnFilter]) -> None:
        """Replace every column filter.

        Filters stay across set_store. Those on absent columns, or with an
        operator their column does not offer, are ignored.
        """
        by_column = {f.column: f for f in filters}
        if by_column != self._col_filters:
            self._col_filters = by_column
            self._refresh()

    def has_filters(self) -> bool:
        """Whether a filter applies to the current columns."""
        return bool(self._applied_filters())

    def _applied_filters(self) -> list[tuple[ColumnFilter, ColumnKind]]:
        return [
            (f, spec.kind)
            for spec in _COLUMNS
            if (f := self._col_filters.get(spec.name)) is not None and f.op in operators_for(spec.kind)
        ]

    def filtered_row_count(self) -> int:
        """Rows of the campaign shown that pass the column filters, before the max-per cap."""
        return self._filtered_count

    def set_spread(self, keys: set[SpreadKey] | frozenset[SpreadKey]) -> None:
        """Set the keys that the max-per cap ranks within, on top of Species."""
        spread = frozenset(keys)
        if spread == self._spread:
            return
        self._spread = spread
        if self._max_per:
            self._refresh()

    def set_max_per(self, n: int) -> None:
        """Cap the visible rows to a group rank of at most *n*.

        A value of 0 (or less) disables the cap. The cap composes with the
        per-column filters: filters run first, then the cap keeps the highest
        confidence rows among the survivors.
        """
        n = max(n, 0)
        if n == self._max_per:
            return
        self._max_per = n
        self._refresh()

    # QAbstractTableModel overrides

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._visible)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(_COLUMNS):
            header = _COLUMNS[section].name
            # The play column is rendered by a delegate; show no header text.
            return "" if header == "_play" else header
        if orientation == Qt.Orientation.Vertical:
            return section + 1
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return None
        row, col = index.row(), index.column()
        if not (0 <= row < len(self._visible) and 0 <= col < len(_COLUMNS)):
            return None
        if col == PLAY_COLUMN_INDEX:
            return ""  # play column; delegate paints the icon
        value = self._store.frame.get_column(_COLUMNS[col].name)[self._visible[row]]
        return "" if value is None else value

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        flags = super().flags(index)
        if not index.isValid():
            return flags
        if self._annotate is not None and self._editable and _COLUMNS[index.column()].editable:
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index: QModelIndex | QPersistentModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if role != Qt.ItemDataRole.EditRole or not index.isValid():
            return False
        col = _COLUMNS[index.column()]
        if not col.editable:
            return False
        return self.set_annotation([index.row()], col.name, "" if value is None else str(value))

    def set_annotation(self, visible_rows: list[int], name: str, value: str) -> bool:
        """Set annotation column *name* to *value* on the given visible rows.

        Emits a single dataChanged spanning the first to the last of those
        rows. Returns False, with nothing changed, for a read-only model, no
        rows, a row out of range, or a column or value the store rejects.
        """
        if self._annotate is None or not visible_rows:
            return False
        first, last = min(visible_rows), max(visible_rows)
        if first < 0 or last >= len(self._visible):
            return False
        try:
            self._annotate([self._visible[r] for r in visible_rows], name, value)
        except ValueError:
            return False
        col = self.index_of(name)
        self.dataChanged.emit(self.index(first, col), self.index(last, col), [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole])
        return True

    # MultiColumnSortTable fast path

    def sort_by_priority(self, priority: list[tuple[int, Qt.SortOrder]]) -> None:
        """Sort visible rows by the proxy's (column, order) key list, oldest key last."""
        keys = [
            (_COLUMNS[col].name, order == Qt.SortOrder.DescendingOrder)
            for col, order in priority
            if col != PLAY_COLUMN_INDEX
        ]
        if keys == self._sort_keys:
            return
        self._sort_keys = keys
        self.beginResetModel()
        self._apply_sort()
        self.endResetModel()

    def _refresh(self) -> None:
        """Re-filter and re-sort after a filter, cap or spread change."""
        self.beginResetModel()
        self._rebuild_visible()
        self._apply_sort()
        self.endResetModel()

    def _select_campaign_rows(self) -> None:
        """Recompute the campaign mask and its rows per model. The caller then rebuilds the visible rows."""
        self._campaign_mask = self._store.rows_in_folder(self._campaign) if self._campaign is not None else None
        self._campaign_models = dict(self._campaign_column("Model").value_counts().iter_rows())

    def _campaign_column(self, name: str) -> pl.Series:
        column = self._store.frame.get_column(name)
        return column.filter(self._campaign_mask) if self._campaign_mask is not None else column

    def _filter_frame(self) -> pl.DataFrame:
        """Store frame plus the date/time helper columns the filters read."""
        if not self._helpers.width:
            return self._store.frame
        return self._store.frame.hstack(self._helpers)

    def _rebuild_visible(self) -> None:
        """Recompute _visible from the store, the campaign, the column filters and the cap.

        The campaign and the column filters run first (their masks are ANDed
        over the frame), then the cap ranks the survivors within Species plus
        the spread keys. Called inside a model reset.
        """
        frame = self._filter_frame().with_row_index("__row")
        mask = pl.lit(self._campaign_mask) if self._campaign_mask is not None else pl.lit(True)
        for cf, kind in self._applied_filters():
            mask = mask & cf.to_polars(kind)
        frame = frame.filter(mask)
        self._filtered_count = frame.height
        if self._max_per:
            frame = frame.filter(group_rank_expr(self._spread) <= self._max_per)
        self._visible = frame["__row"].to_list()
        self._visible_mask = pl.repeat(False, self._store.row_count, eager=True).scatter(self._visible, True)

    def _apply_sort(self) -> None:
        """Reorder _visible according to _sort_keys. Called inside a model reset."""
        sort_keys = [(name, desc) for name, desc in self._sort_keys if name in self._store.frame.columns]
        if not sort_keys or not self._visible:
            return
        col_names = [name for name, _ in sort_keys]
        descending = [desc for _, desc in sort_keys]
        columns = [self._store.frame.get_column(n).gather(self._visible) for n in col_names]
        keys = pl.DataFrame(columns).with_columns(pl.Series("__idx", self._visible))
        self._visible = keys.sort(col_names, descending=descending, nulls_last=True)["__idx"].to_list()
