"""Sortable table view with a filter row, hideable columns and a savable state."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any, Protocol, runtime_checkable

from PySide6.QtCore import QAbstractItemModel, QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QWidget

from ..domain import ColumnFilter, SortColumn, TableViewState
from ..domain.filter_ops import ColumnKind, FilterOp, is_active, operators_for
from .header_filter_row import HeaderFilterRow
from .multi_column_sort_table import MultiColumnSortTable, SortKey


@runtime_checkable
class _FiltersByColumn(Protocol):
    """What the source model provides on top of QAbstractItemModel.

    Filters name their column, so the model keeps them when its columns change
    and ignores those it cannot apply.
    """

    def column_kinds(self) -> Mapping[int, ColumnKind]: ...
    def distinct_values(self, col: int) -> list[str]: ...
    def set_column_filters(self, filters: Iterable[ColumnFilter]) -> None: ...


class _PersistentCheckMenu(QMenu):
    """QMenu that stays open after toggling a checkable action.

    Clicking a checkable item triggers it (toggling the check state) without
    dismissing the menu, so users can toggle multiple columns in one sitting.
    Clicking outside or pressing Escape still closes it normally.
    """

    def mouseReleaseEvent(self, event) -> None:
        action = self.activeAction()
        if action and action.isCheckable():
            action.trigger()
            return  # without super(), so the menu stays open
        super().mouseReleaseEvent(event)


class FilterTableView(MultiColumnSortTable):
    """Table view that owns its sort, column filters and hidden columns.

    The view keeps the state it was asked for and shows the part the current
    columns allow, so a state survives a model without some of its columns.
    Columns with an empty header take no filter and cannot be hidden.

    Signals
    -------
    viewStateChanged()
        Emitted when the user changes the view state. Not emitted by
        setViewState or when the model's columns change.
    columnsChanged()
        Emitted after the model's columns changed.
    """

    viewStateChanged = Signal()
    columnsChanged = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._filter_model: _FiltersByColumn | None = None
        self._state = TableViewState()
        self._defaults = TableViewState()
        # Name and kind per column. A model reset that leaves them alone must
        # not rebuild the filter inputs, which would wipe text being typed.
        self._columns: list[tuple[str, ColumnKind]] = []

        self._filter_row = HeaderFilterRow(self)
        self._filter_row.filterChanged.connect(self._on_filter_changed)
        # Lazy so the "is one of" popup always sees the latest rows.
        self._filter_row.set_values_provider(self._distinct_values)
        self.sortPriorityChanged.connect(self._on_sort_changed)

        header = self.horizontalHeader()
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_column_menu)

    # public API
    def setSourceModel(self, model: QAbstractItemModel) -> None:
        assert isinstance(model, _FiltersByColumn)
        self._filter_model = model
        super().setSourceModel(model)
        # The source, not the proxy: the proxy connected first and is done
        # with its own reset when a changed column layout sorts again here.
        model.modelReset.connect(self._refresh_columns)
        self._refresh_columns()
        self._push_filters()

    def viewState(self) -> TableViewState:
        return self._state

    def setViewState(self, state: TableViewState) -> None:
        self._state = state
        self._filter_row.clear()
        self._show_columns()
        self._push_filters()
        self._apply_sort_state()

    def setDefaultViewState(self, state: TableViewState) -> None:
        """Set the sort and hidden columns of a view state that names none."""
        self._defaults = state
        self.setViewState(self._state)

    def setColumnFilter(self, col: int, text: str, op: FilterOp) -> None:
        """Set the filter of *col*, as if the user had picked *op* and typed *text*."""
        self._filter_row.set_filter(col, text, op)

    def clearFilters(self) -> None:
        """Drop every column filter, including those on absent columns."""
        self._filter_row.clear()
        self._update_state(filters=())

    def setColumnVisible(self, col: int, visible: bool) -> None:
        """Show or hide *col*. Hiding drops its filter, which nobody could see or clear."""
        self._set_column_visible(self._columns[col][0], visible)

    def hiddenColumnNames(self) -> list[str]:
        """Names of the hidden columns the model has, in column order."""
        hidden = self._hidden()
        return [name for name, _ in self._columns if name in hidden]

    def makeColumnsMenu(self, parent: QWidget | None = None) -> QMenu:
        """Create a checkable menu of this table's columns that stays current."""
        menu = _PersistentCheckMenu(parent)
        menu.aboutToShow.connect(lambda: self._populate_columns_menu(menu))
        return menu

    # state
    def _hidden(self) -> frozenset[str]:
        hidden = self._state.hidden_columns
        return (self._defaults.hidden_columns or frozenset()) if hidden is None else hidden

    def _set_column_visible(self, name: str, visible: bool) -> None:
        filters = self._state.filters
        if not visible:
            filters = tuple(f for f in filters if f.column != name)
        hidden = self._hidden() - {name} if visible else self._hidden() | {name}
        self._update_state(hidden_columns=hidden, filters=filters)
        names = [n for n, _ in self._columns]
        if name in names:
            self._show_column(names.index(name))

    def _update_state(self, **changes: Any) -> None:
        state = replace(self._state, **changes)
        if state == self._state:
            return
        self._state = state
        self._push_filters()
        self.viewStateChanged.emit()

    def _push_filters(self) -> None:
        if self._filter_model is not None:
            hidden = self._hidden()
            self._filter_model.set_column_filters(
                f for f in self._state.filters if f.column not in hidden and is_active(f.op, f.text)
            )

    def _on_filter_changed(self, col: int, text: str, op: FilterOp) -> None:
        filters = {f.column: f for f in self._state.filters}
        name = self._columns[col][0]
        if is_active(op, text):
            filters[name] = ColumnFilter(name, op, text.strip())
        else:
            filters.pop(name, None)
        self._update_state(filters=tuple(filters.values()))

    def _on_sort_changed(self, priority: list[SortKey]) -> None:
        self._update_state(
            sort=tuple(
                SortColumn(self._columns[col][0], order == Qt.SortOrder.DescendingOrder) for col, order in priority
            )
        )

    # showing the state
    def _refresh_columns(self) -> None:
        model = self.sourceModel()
        if model is None or self._filter_model is None:
            return
        kinds = self._filter_model.column_kinds()
        columns = [
            (str(model.headerData(col, Qt.Orientation.Horizontal) or ""), kinds.get(col, ColumnKind.TEXT))
            for col in range(model.columnCount())
        ]
        if columns == self._columns:
            return
        self._columns = columns
        self._filter_row.rebuild(len(columns), kinds=kinds)
        self._show_columns()
        self._apply_sort_state()
        self.columnsChanged.emit()

    def _show_columns(self) -> None:
        for col in range(len(self._columns)):
            self._show_column(col)

    def _show_column(self, col: int) -> None:
        name, kind = self._columns[col]
        visible = name not in self._hidden()
        self.setColumnHidden(col, not visible)
        self._filter_row.set_column_visible(col, visible and bool(name))
        for f in self._state.filters:
            if visible and f.column == name and f.op in operators_for(kind):
                self._filter_row.show_filter(col, f.text, f.op)

    def _apply_sort_state(self) -> None:
        index = {name: col for col, (name, _) in enumerate(self._columns)}

        def present(sort: tuple[SortColumn, ...]) -> list[SortKey]:
            return [
                (index[s.column], Qt.SortOrder.DescendingOrder if s.descending else Qt.SortOrder.AscendingOrder)
                for s in sort
                if s.column in index
            ]

        # Blocked, because only the user's own sort becomes part of the state.
        with QSignalBlocker(self):
            self.setSortPriority(present(self._state.sort) or present(self._defaults.sort))

    # filter values and columns menu
    def _distinct_values(self, col: int) -> list[str]:
        return self._filter_model.distinct_values(col) if self._filter_model is not None else []

    def _show_column_menu(self, pos: QPoint) -> None:
        menu = self.makeColumnsMenu(self)
        menu.exec(self.horizontalHeader().viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _populate_columns_menu(self, menu: QMenu) -> None:
        menu.clear()
        for col, (name, _) in enumerate(self._columns):
            if not name:
                continue
            action = QAction(name, menu)
            action.setCheckable(True)
            action.setChecked(not self.isColumnHidden(col))
            # By name, because the menu can stay open while a reload inserts columns.
            action.toggled.connect(lambda checked, n=name: self._set_column_visible(n, checked))
            menu.addAction(action)
