"""FilterTableView: the view state, and how it survives a change of columns."""

from collections.abc import Iterable

import pytest
from PySide6.QtCore import QAbstractTableModel, Qt

from pam_analyzer.domain import ColumnFilter, SortColumn, TableViewState
from pam_analyzer.domain.filter_ops import ColumnKind, FilterOp
from pam_analyzer.widgets.filter_table_view import FilterTableView

_ASC, _DESC = Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder


class _Model(QAbstractTableModel):
    """Rowless model with swappable columns. The first has no header, like the play column."""

    def __init__(self, *names: str) -> None:
        super().__init__()
        self.names = ["", *names]
        self.filters: list[ColumnFilter] = []

    def set_columns(self, *names: str) -> None:
        self.beginResetModel()
        self.names = ["", *names]
        self.endResetModel()

    def rowCount(self, parent=None) -> int:
        return 0

    def columnCount(self, parent=None) -> int:
        return len(self.names)

    def headerData(self, section, orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.names[section]
        return None

    def data(self, index, role: int = Qt.ItemDataRole.DisplayRole):
        return None

    def column_kinds(self) -> dict[int, ColumnKind]:
        return dict.fromkeys(range(len(self.names)), ColumnKind.TEXT)

    def distinct_values(self, col: int) -> list[str]:
        return []

    def set_column_filters(self, filters: Iterable[ColumnFilter]) -> None:
        self.filters = list(filters)

    def sort_by_priority(self, priority) -> None:
        pass


@pytest.fixture
def model(qtbot) -> _Model:
    return _Model("A", "B", "C")


@pytest.fixture
def view(qtbot, model: _Model) -> FilterTableView:
    view = FilterTableView()
    qtbot.addWidget(view)
    view.setSourceModel(model)
    return view


def _slot(view: FilterTableView, name: str):
    return view._filter_row._slots[[n for n, _ in view._columns].index(name)]


_STATE = TableViewState(
    sort=(SortColumn("B", descending=True), SortColumn("A")),
    filters=(ColumnFilter("B", FilterOp.CONTAINS, "x"),),
    hidden_columns=frozenset({"C"}),
)


def test_set_view_state_shows_it_without_a_signal(qtbot, view: FilterTableView, model: _Model) -> None:
    with qtbot.assertNotEmitted(view.viewStateChanged):
        view.setViewState(_STATE)
    assert view.viewState() == _STATE
    assert view.sortPriority() == [(2, _DESC), (1, _ASC)]
    assert model.filters == list(_STATE.filters)
    assert (_slot(view, "B").edit.text(), _slot(view, "B").active) == ("x", True)
    assert view.hiddenColumnNames() == ["C"]


def test_state_survives_columns_leaving_and_returning(qtbot, view: FilterTableView, model: _Model) -> None:
    view.setViewState(_STATE)
    with qtbot.assertNotEmitted(view.viewStateChanged):
        model.set_columns("A")
        assert view.sortPriority() == [(1, _ASC)]
        assert view.hiddenColumnNames() == []
        model.set_columns("New", "A", "B", "C")
    assert view.viewState() == _STATE
    assert view.sortPriority() == [(3, _DESC), (2, _ASC)]
    assert _slot(view, "B").edit.text() == "x"
    assert [view.isColumnHidden(col) for col in range(5)] == [False, False, False, False, True]


def test_user_changes_are_announced_with_the_new_state(view: FilterTableView, model: _Model) -> None:
    states: list[TableViewState] = []
    view.viewStateChanged.connect(lambda: states.append(view.viewState()))
    view.setColumnFilter(1, "x", FilterOp.CONTAINS)
    view.setSortPriority([(2, _DESC)])
    view.setColumnVisible(1, False)
    a = ColumnFilter("A", FilterOp.CONTAINS, "x")
    sort = (SortColumn("B", descending=True),)
    assert states == [
        TableViewState(filters=(a,)),
        TableViewState(sort, (a,)),
        TableViewState(sort, (), frozenset({"A"})),
    ]
    assert model.filters == []
    assert not _slot(view, "A").active


def test_user_changes_keep_the_entries_of_absent_columns(view: FilterTableView) -> None:
    absent = ColumnFilter("Gone", FilterOp.CONTAINS, "x")
    view.setViewState(TableViewState(filters=(absent,), hidden_columns=frozenset({"Gone"})))
    view.setColumnFilter(1, "y", FilterOp.CONTAINS)
    view.setColumnFilter(1, "", FilterOp.CONTAINS)
    view.setColumnVisible(2, False)
    assert view.viewState() == TableViewState((), (absent,), frozenset({"Gone", "B"}))
    view.clearFilters()
    assert view.viewState().filters == ()


def test_defaults_apply_until_the_state_names_its_own(view: FilterTableView) -> None:
    view.setDefaultViewState(TableViewState((SortColumn("C"),), hidden_columns=frozenset({"A"})))
    assert view.viewState() == TableViewState()
    assert view.sortPriority() == [(3, _ASC)]
    assert view.hiddenColumnNames() == ["A"]
    # Not one of the sorted columns is there.
    view.setViewState(TableViewState(sort=(SortColumn("Gone"),), hidden_columns=frozenset()))
    assert view.sortPriority() == [(3, _ASC)]
    assert view.hiddenColumnNames() == []


def test_filters_on_hidden_columns_are_not_applied(view: FilterTableView, model: _Model) -> None:
    state = TableViewState(filters=(ColumnFilter("A", FilterOp.BLANK),), hidden_columns=frozenset({"A"}))
    view.setViewState(state)
    assert model.filters == []


def test_text_being_typed_survives_a_reset_with_the_same_columns(qtbot, view: FilterTableView, model: _Model) -> None:
    edit = _slot(view, "A").edit
    qtbot.keyClicks(edit, "xy")
    model.set_columns("A", "B", "C")
    assert _slot(view, "A").edit is edit
    assert edit.text() == "xy"


def test_an_open_columns_menu_toggles_its_column_after_a_column_is_inserted(
    view: FilterTableView, model: _Model
) -> None:
    menu = view.makeColumnsMenu(view)
    menu.aboutToShow.emit()
    model.set_columns("X", "A", "B", "C")
    next(a for a in menu.actions() if a.text() == "B").setChecked(False)
    assert view.hiddenColumnNames() == ["B"]
    assert view.isColumnHidden(model.names.index("B"))


def test_columns_cannot_be_dragged_into_another_order(view: FilterTableView) -> None:
    assert not view.horizontalHeader().sectionsMovable()


def test_unnamed_columns_have_no_menu_entry_and_no_filter(view: FilterTableView) -> None:
    menu = view.makeColumnsMenu(view)
    menu.aboutToShow.emit()
    assert [action.text() for action in menu.actions()] == ["A", "B", "C"]
    assert 0 in view._filter_row._suppressed
