"""The rows of the species list editor: every species any model emits, checked when listed.

SpeciesListModel holds the catalog as a tree of group, family, genus
and species, and which species are listed. SpeciesListProxy filters and
sorts it for the editor's tree.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import (
    QAbstractItemModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtWidgets import QApplication, QStyle

from ...domain.species_catalog import CatalogSpecies, ListReading
from ...domain.species_filter import format_species_list

SCIENTIFIC_COLUMN, COMMON_COLUMN, MODELS_COLUMN = range(3)
_HEADERS = ("Scientific name", "Common name", "Supported models")

# The casefolded text a search matches: the common and scientific name and the family, "" above a species
SEARCH_ROLE = Qt.ItemDataRole.UserRole
# What a column sorts by. A group, family or genus sorts by its name in either column.
SORT_ROLE = Qt.ItemDataRole.UserRole + 1

# BirdNET+ Taxonomy's taxon_group values, as the tree's top level shows them
GROUP_LABELS: Mapping[str, str] = {
    "Aves": "Birds",
    "Amphibia": "Amphibians",
    "Insecta": "Insects",
    "Mammalia": "Mammals",
    "Actinopterygii": "Fish",
    "Chondrichthyes": "Sharks and rays",
    "Reptilia": "Reptiles",
    "Arachnida": "Arachnids",
    "Malacostraca": "Crustaceans",
    "Gastropoda": "Snails and slugs",
    "Bivalvia": "Bivalves",
    "Cephalopoda": "Cephalopods",
    "Hydrozoa": "Hydrozoans",
    "Trematoda": "Flukes",
    "Anthropogenic": "Human-made sounds",
    "Geophony": "Natural sounds",
    "Human": "Human sounds",
    "Music": "Music",
    "Soundscape": "Soundscape",
}
UNKNOWN_GROUP = "Not recognised"


@dataclass(eq=False, slots=True)
class _Node:
    """A group, family or genus when it has children, else one species.

    total and listed count the species at or below the node, itself for a
    species, so a check state and a count need no walk over the tree.
    """

    id: int
    parent: _Node | None
    row: int
    label: str = ""  # for a species its canonical name, for an unknown line the line as typed
    common: str = ""
    models: str = ""
    unknown: bool = False
    sort_key: str = ""  # sorts every column, "" for a species, which sorts by the column's text
    search: str = ""  # casefolded, "" above a species
    children: list[_Node] = field(default_factory=list)
    total: int = 0
    listed: int = 0

    def parents(self) -> Iterator[_Node]:
        """Every node above this one, the invisible root last."""
        node = self.parent
        while node is not None:
            yield node
            node = node.parent


class SpeciesListModel(QAbstractItemModel):
    """The catalog as group > family > genus > species, each species checkable and checked when listed.

    A sound class sits right under its group, as do classes the taxonomy does
    not list. Checking a group, family or genus lists every species below it.
    A list line no model knows gets a row of its own under "Not
    recognised", so a typo stays visible and is written back as typed until
    the user removes it. Before set_catalog the model is empty.
    """

    # Once per change to the listed species, however many rows it touched
    listedChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._root = _Node(-1, None, 0)
        self._nodes: list[_Node] = []
        self._leaves: dict[str, _Node] = {}
        self._listed: set[str] = set()
        self._unknown: frozenset[str] = frozenset()

    def set_catalog(self, catalog: Iterable[CatalogSpecies], reading: ListReading) -> None:
        """Show catalog with the species reading names listed."""
        self.beginResetModel()
        self._root = _Node(-1, None, 0)
        self._nodes = []
        self._leaves = {}
        branches: dict[tuple[str, ...], _Node] = {}
        for entry in catalog:
            taxon = entry.taxon
            group = GROUP_LABELS.get(taxon.group, taxon.group)
            path = (group, *(rank for rank in (taxon.family, taxon.genus) if rank))
            self._leaves[entry.name] = self._new_node(
                self._branch(path, branches),
                label=entry.name,
                common=entry.common,
                models=", ".join(taxon.models),
                search=f"{entry.common} {entry.name} {taxon.family}".casefold(),
            )
        for line in reading.unknown:
            parent = self._branch((UNKNOWN_GROUP,), branches)
            self._leaves[line] = self._new_node(parent, label=line, unknown=True, search=line.casefold())
        self._unknown = frozenset(reading.unknown)
        self._listed = (set(reading.names) | self._unknown) & self._leaves.keys()
        self._recount()
        self.endResetModel()

    def _new_node(self, parent: _Node, **fields: Any) -> _Node:
        node = _Node(len(self._nodes), parent, len(parent.children), **fields)
        self._nodes.append(node)
        parent.children.append(node)
        return node

    def _branch(self, path: tuple[str, ...], branches: dict[tuple[str, ...], _Node]) -> _Node:
        if not path:
            return self._root
        if (node := branches.get(path)) is None:
            label = path[-1]
            # Prefixed so the catch-all group sorts after the others when sorted ascending
            sort_key = f"{int(label == UNKNOWN_GROUP)}{label}" if len(path) == 1 else label
            node = self._new_node(self._branch(path[:-1], branches), label=label, sort_key=sort_key.casefold())
            branches[path] = node
        return node

    def _recount(self) -> None:
        """Count from scratch, a few milliseconds over every model's species."""
        for node in [self._root, *self._nodes]:
            node.total = node.listed = 0
        for key, leaf in self._leaves.items():
            listed = int(key in self._listed)
            leaf.total, leaf.listed = 1, listed
            for node in leaf.parents():
                node.total += 1
                node.listed += listed

    def listed_names(self) -> frozenset[str]:
        return frozenset(self._listed)

    def set_listed_names(self, names: AbstractSet[str]) -> None:
        """List exactly the species whose name is in names."""
        self._replace_listed(set(names & self._leaves.keys()))

    def listed_count(self) -> int:
        return len(self._listed)

    def catalog_count(self) -> int:
        """The species the models know, listed or not."""
        return len(self._leaves) - len(self._unknown)

    def unknown_count(self) -> int:
        return len(self._listed & self._unknown)

    def is_listed(self, key: str) -> bool:
        return key in self._listed

    def species_keys(self, index: QModelIndex | QPersistentModelIndex) -> list[str]:
        """The species at or below index."""
        stack = [self._node(index)]
        keys = []
        while stack:
            node = stack.pop()
            if not node.children:
                keys.append(node.label)
            stack.extend(node.children)
        return keys

    def set_listed(self, keys: Iterable[str], listed: bool) -> None:
        """List or unlist the given species."""
        keys = set(keys) & self._leaves.keys()
        self._replace_listed(self._listed | keys if listed else self._listed - keys)

    def _replace_listed(self, listed: set[str]) -> None:
        """Signal dataChanged for the groups only, so a view repaints its other rows on listedChanged.

        The proxy walks the whole tree for each dataChanged, which froze the
        window for half a minute when a few hundred species changed at once.
        """
        if listed == self._listed:
            return
        self._listed = listed
        self._recount()
        self.dataChanged.emit(
            self.index(0, SCIENTIFIC_COLUMN),
            self.index(len(self._root.children) - 1, SCIENTIFIC_COLUMN),
            [Qt.ItemDataRole.CheckStateRole, Qt.ItemDataRole.DisplayRole],
        )
        self.listedChanged.emit()

    def text(self) -> str:
        """The listed species as a species list file."""
        names = self._listed - self._unknown
        common = {name: self._leaves[name].common for name in names}
        return format_species_list(names, common, self._listed & self._unknown)

    def _node(self, index: QModelIndex | QPersistentModelIndex) -> _Node:
        return self._nodes[index.internalId()] if index.isValid() else self._root

    def index(
        self,
        row: int,
        column: int,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),  # noqa: B008
    ) -> QModelIndex:
        children = self._node(parent).children
        if not (0 <= row < len(children) and 0 <= column < len(_HEADERS)):
            return QModelIndex()
        return self.createIndex(row, column, children[row].id)

    # Bare ignore, as the stubs type parent() as QObject.parent() too, which no override can match
    def parent(self, index: QModelIndex | QPersistentModelIndex) -> QModelIndex:  # type: ignore
        if not index.isValid():
            return QModelIndex()
        parent = self._node(index).parent
        if parent is None or parent is self._root:
            return QModelIndex()
        return self.createIndex(parent.row, 0, parent.id)

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid() and parent.column() != 0:
            return 0
        return len(self._node(parent).children)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return len(_HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return _HEADERS[section]
        return None

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        flags = super().flags(index)
        if index.column() == SCIENTIFIC_COLUMN:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        node = self._node(index)
        column = index.column()
        text = (node.label, node.common, node.models)[column]
        if role == Qt.ItemDataRole.DisplayRole:
            if node.children and column == SCIENTIFIC_COLUMN:
                return f"{text} ({node.listed:,}/{node.total:,})"
            return text
        if role == SORT_ROLE:
            return node.sort_key or text.casefold()
        if role == Qt.ItemDataRole.CheckStateRole and column == SCIENTIFIC_COLUMN:
            if node.listed == 0:
                return Qt.CheckState.Unchecked
            return Qt.CheckState.Checked if node.listed == node.total else Qt.CheckState.PartiallyChecked
        if role == Qt.ItemDataRole.DecorationRole and column == SCIENTIFIC_COLUMN and node.unknown:
            return QApplication.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
        if role == Qt.ItemDataRole.ToolTipRole and node.unknown:
            return "Not a species any model knows. Runs ignore this line."
        if role == SEARCH_ROLE:
            return node.search
        return None

    def setData(self, index: QModelIndex | QPersistentModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if role != Qt.ItemDataRole.CheckStateRole or index.column() != SCIENTIFIC_COLUMN:
            return False
        # The delegate hands over an int, which compares unequal to the enum member
        self.set_listed(self.species_keys(index), Qt.CheckState(value) == Qt.CheckState.Checked)
        return True


class SpeciesListProxy(QSortFilterProxyModel):
    """The species the editor shows: those matching the search, only the listed ones on request.

    A group, family or genus shows while any species below it does. It
    filters again only when a setting changes, not when a species is
    checked, so one unchecked under Show checked only stays put under the
    mouse until the next search.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._search = ""
        self._checked_only = False
        self.setRecursiveFilteringEnabled(True)
        self.setDynamicSortFilter(False)
        self.setSortRole(SORT_ROLE)
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setSortLocaleAware(True)

    def _species(self) -> SpeciesListModel:
        model = self.sourceModel()
        assert isinstance(model, SpeciesListModel)
        return model

    def set_filter(self, search: str, checked_only: bool) -> None:
        self.beginFilterChange()
        self._search = search.strip().casefold()
        self._checked_only = checked_only
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        # A static sort leaves the rows a filter brings back unsorted
        self.sort(self.sortColumn(), self.sortOrder())

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex | QPersistentModelIndex) -> bool:
        model = self._species()
        index = model.index(source_row, SCIENTIFIC_COLUMN, source_parent)
        # Rejected, so recursive filtering shows a branch exactly when a species below it is accepted
        if model.hasChildren(index):
            return False
        if self._checked_only and index.data(Qt.ItemDataRole.CheckStateRole) != Qt.CheckState.Checked:
            return False
        return self._search in index.data(SEARCH_ROLE)
