"""The species list editor's tree: every model's species as group > family > genus > species, checked when listed."""

from PySide6.QtCore import QEvent, QModelIndex, QPoint, Qt
from PySide6.QtGui import QGuiApplication, QKeyEvent
from PySide6.QtWidgets import QHeaderView, QMenu, QTreeView, QWidget

from .models.species_list_model import (
    COMMON_COLUMN,
    MODELS_COLUMN,
    SCIENTIFIC_COLUMN,
    SpeciesListModel,
    SpeciesListProxy,
)

# Delete is the convention on Windows and Linux, Backspace on macOS, whose keyboards lack a Delete key
_UNLIST_KEYS = (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)


class SpeciesTree(QTreeView):
    """Shows its species_model filtered by set_filter, and edits it through the checkboxes and keys.

    Space toggles every selected row, where Qt toggles only the current one.
    Delete or Backspace unlists them. Both are taken from window shortcuts
    while the tree has focus, as QLineEdit takes Backspace, so a panel's
    shortcut on the same keys does not fire instead.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.species_model = SpeciesListModel(self)
        self._proxy = SpeciesListProxy(self)
        self._proxy.setSourceModel(self.species_model)
        self.setModel(self._proxy)
        self.species_model.listedChanged.connect(self.viewport().update)
        self.setSelectionBehavior(QTreeView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QTreeView.SelectionMode.ExtendedSelection)
        self.setUniformRowHeights(True)
        self.setSortingEnabled(True)
        self.sortByColumn(SCIENTIFIC_COLUMN, Qt.SortOrder.AscendingOrder)
        header = self.header()
        header.setSectionResizeMode(SCIENTIFIC_COLUMN, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COMMON_COLUMN, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(MODELS_COLUMN, QHeaderView.ResizeMode.Stretch)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)

    def set_filter(self, search: str, checked_only: bool) -> None:
        """Show the species matching search, only the listed ones when checked_only.

        Opens every branch while searching, else the groups. With
        checked_only, every branch opens except one whose species are all
        listed and right below it, as a whole genus would only repeat itself.
        """
        # First, as Qt tracks every expanded row through a filter change, which takes seconds after a broad search
        self.collapseAll()
        self._proxy.set_filter(search, checked_only)
        if search.strip():
            self.expandAll()
        elif checked_only:
            self._expand_partly_listed()
        else:
            self.expandToDepth(0)

    def _expand_partly_listed(self) -> None:
        # With a layout pending, setExpanded skips its own, which would measure the columns again per branch
        self.scheduleDelayedItemsLayout()
        proxy = self._proxy
        stack = [proxy.index(row, SCIENTIFIC_COLUMN) for row in range(proxy.rowCount())]
        while stack:
            index = stack.pop()
            children = [proxy.index(row, SCIENTIFIC_COLUMN, index) for row in range(proxy.rowCount(index))]
            whole = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
            if not children or (whole and not proxy.hasChildren(children[0])):
                continue
            self.setExpanded(index, True)
            stack.extend(children)

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.ShortcutOverride and isinstance(e, QKeyEvent) and e.key() in _UNLIST_KEYS:
            e.accept()
            return True
        return super().event(e)

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if e.key() in _UNLIST_KEYS:
            self.species_model.set_listed(self._selected_species(), False)
        elif e.key() == Qt.Key.Key_Space and self.selectionModel().hasSelection():
            self._toggle_selected()
        else:
            super().keyPressEvent(e)

    def _selected_species(self) -> set[str]:
        """The selected species and every species below a selected group, family or genus."""
        rows = self.selectionModel().selectedRows()
        return {key for index in rows for key in self.species_model.species_keys(self._proxy.mapToSource(index))}

    def _toggle_selected(self) -> None:
        """Lists every selected species if any is unlisted, as Finder toggles a mixed selection on."""
        keys = self._selected_species()
        self.species_model.set_listed(keys, not all(self.species_model.is_listed(key) for key in keys))

    def _show_menu(self, pos: QPoint) -> None:
        menu = self._build_menu(self.indexAt(pos))
        menu.exec(self.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _build_menu(self, index: QModelIndex) -> QMenu:
        """Build the context menu for a right click on index, invalid below the last row."""
        menu = QMenu(self)
        if labels := self._selected_labels():
            text = "Copy Species Name" if len(labels) == 1 else f"Copy {len(labels):,} Species Names"
            menu.addAction(text, lambda: QGuiApplication.clipboard().setText("\n".join(labels)))
            menu.addSeparator()
        branch = index.siblingAtColumn(SCIENTIFIC_COLUMN)
        if branch.isValid() and self._proxy.hasChildren(branch):
            menu.addAction("Expand Branch", lambda: self.expandRecursively(branch))
            menu.addAction("Collapse Branch", lambda: self.collapse(branch))
            menu.addSeparator()
        menu.addAction("Expand All", self.expandAll)
        menu.addAction("Collapse All", self.collapseAll)
        return menu

    def _selected_labels(self) -> list[str]:
        """The selected species as BirdNET labels, 'Scientific_Common', which a species list reads too."""
        labels = []
        for index in self.selectionModel().selectedRows(SCIENTIFIC_COLUMN):
            if not self._proxy.hasChildren(index):
                common = index.siblingAtColumn(COMMON_COLUMN).data()
                labels.append(f"{index.data()}_{common}" if common else index.data())
        return sorted(labels, key=str.casefold)
