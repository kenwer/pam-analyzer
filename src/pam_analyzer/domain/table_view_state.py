"""How a table is shown: sort order, column filters and hidden columns."""

from dataclasses import dataclass

from .filter_ops import ColumnFilter


@dataclass(frozen=True, slots=True)
class SortColumn:
    column: str
    descending: bool = False


@dataclass(frozen=True, slots=True)
class TableViewState:
    """The view the user asked for. It may name columns the current data lacks.

    An empty sort and hidden_columns None stand for the defaults of the view.
    """

    sort: tuple[SortColumn, ...] = ()
    filters: tuple[ColumnFilter, ...] = ()
    hidden_columns: frozenset[str] | None = None
