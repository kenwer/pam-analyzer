"""Compound widget combining a filterable table, play-button column, and
persistent audio player panel.

This is the detection-specific compound widget with a virtual play column at index 0, audio-bearing
rows with File/Start_Time/End_Time/Species/ARU/Confidence headers.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
from PySide6.QtCore import (
    QAbstractProxyModel,
    QItemSelectionModel,
    QLocale,
    QMarginsF,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QGuiApplication,
    QKeySequence,
    QPainter,
    QPalette,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QMenu,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from ..domain import VerifiedState
from ..domain.filter_ops import FilterOp
from ..widgets.app_style import disable_item_hover, is_dark
from ..widgets.audio_player import AudioPlayerPanel
from ..widgets.combo_delegate import ComboDelegate, fixed
from ..widgets.filter_table_view import FilterTableView
from ..widgets.spectrogram import DetectionRegion
from .models.detections_table_model import COLUMNS_BY_NAME, PLAY_COLUMN_INDEX
from .toasts import open_in_file_manager

# The Verified combo offers exactly the domain's verification states.
_VERIFIED_CHOICES = tuple(state.value for state in VerifiedState)

if TYPE_CHECKING:
    from ..domain import Detection, DetectionStore
    from ..widgets.audio_output_menu import PlaybackSettings
    from .models.detections_table_model import DetectionsTableModel


def _region(
    start: float, end: float, species: str, scientific_name: str, aru: str, confidence: float
) -> DetectionRegion:
    """A detection as the spectrogram draws it, told apart by scientific name where there is one."""
    label = f"{species or scientific_name or ''}  ·  {aru}  ·  conf {confidence:.2f}"
    return DetectionRegion(start, end, label, scientific_name or species, confidence)


def _cell_text(index: QModelIndex) -> str:
    """The stored value of a cell, not its display rounding."""
    value = index.data()
    return "" if value is None else str(value)


def _set_clipboard(text: str) -> None:
    QGuiApplication.clipboard().setText(text)


class _PlayDelegate(QStyledItemDelegate):
    """Paints a note in column 0. A click on it plays the row's detection, see DetectionTable._on_cell_clicked."""

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        super().initStyleOption(option, index)
        option.text = "♪"
        option.displayAlignment = Qt.AlignmentFlag.AlignCenter
        option.palette.setColor(QPalette.ColorRole.Text, option.palette.color(QPalette.ColorRole.PlaceholderText))

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex):
        hint = super().sizeHint(option, index)
        hint.setWidth(28)
        return hint


class _ConfidenceDelegate(QStyledItemDelegate):
    """Draws the confidence as a bar filling the cell in proportion to the value, with the number on top.

    The number uses tabular digits so values line up down the column. The bar takes its color from the
    palette's accent, so it follows the user's accent color, light and dark mode and the selected-row colors.
    """

    _BAR_ALPHA = 0.35
    # A translucent accent loses most of its contrast against a near-black base, so dark mode gets a denser bar.
    _BAR_ALPHA_DARK = 0.6
    _BAR_RADIUS = 2.0
    _BAR_MARGINS = QMarginsF(2, 3, 2, 3)

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        super().initStyleOption(option, index)
        # option.font hands out a copy, so the feature has to be assigned back.
        font = QFont(option.font)
        font.setFeature(QFont.Tag("tnum"), 1)
        option.font = font

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        text, opt.text = opt.text, ""
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        self._paint_bar(painter, opt, _bar_fraction(index.data()))
        # A transparent highlight lets the second pass draw only the number over the bar.
        opt.text = text
        opt.palette.setBrush(QPalette.ColorRole.Highlight, Qt.GlobalColor.transparent)
        opt.state &= ~QStyle.StateFlag.State_HasFocus
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

    def _paint_bar(self, painter: QPainter, opt: QStyleOptionViewItem, fraction: float) -> None:
        if fraction <= 0:
            return
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        fill = QColor(opt.palette.color(QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Accent))
        fill.setAlphaF(self._BAR_ALPHA_DARK if is_dark(opt.palette) and not selected else self._BAR_ALPHA)
        bar = opt.rect.toRectF().marginsRemoved(self._BAR_MARGINS)
        bar.setWidth(bar.width() * fraction)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(bar, self._BAR_RADIUS, self._BAR_RADIUS)
        painter.restore()


def _bar_fraction(value: object) -> float:
    """Share of the cell the confidence bar fills, 0 for an empty or NaN cell."""
    if not isinstance(value, float) or math.isnan(value):
        return 0.0
    return min(max(value, 0.0), 1.0)


class DetectionTable(QWidget):
    """Compound widget: filterable detections table + play-button column
    + persistent audio player panel.

    The sort, filters and hidden columns belong to the inner table, see table().
    """

    statusChanged = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._audio_root: Path | None = None
        self._model: DetectionsTableModel | None = None
        self._current_detection: Detection | None = None
        # Store and row id of _current_detection. Row ids restart in every
        # store, so the store identity keeps a reload from matching a stranger.
        self._current_row: tuple[DetectionStore, int] | None = None
        self._suppressing_row_change = False
        self._pending_prepare: tuple[int, Detection] | None = None
        self._prepare_timer = QTimer(self)
        self._prepare_timer.setSingleShot(True)
        self._prepare_timer.setInterval(0)
        self._prepare_timer.timeout.connect(self._do_prepare)

        self._table = FilterTableView()
        # Force C locale so floats render with "." regardless of system locale,
        # matching the header filter row's float() parser.
        self._table.setLocale(QLocale.c())
        disable_item_hover(self._table)
        self._table.setWordWrap(False)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setVisible(False)
        self._table.setNonSortableColumns({PLAY_COLUMN_INDEX})
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.horizontalHeader().setStretchLastSection(True)
        # Cap the number of rows scanned for ResizeToContents / resizeColumnsToContents.
        # Keeps the auto-fit fast on very large datasets (500k+ rows).
        self._table.horizontalHeader().setResizeContentsPrecision(100)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._show_row_menu)
        self._row_menu_actions: list[QAction] = []

        # play delegate
        self._play_delegate = _PlayDelegate(self._table)
        self._table.setItemDelegateForColumn(PLAY_COLUMN_INDEX, self._play_delegate)
        self._table.setColumnWidth(PLAY_COLUMN_INDEX, 28)
        self._table.horizontalHeader().setSectionResizeMode(
            PLAY_COLUMN_INDEX,
            self._table.horizontalHeader().ResizeMode.Fixed,
        )

        self._table.setItemDelegateForColumn(COLUMNS_BY_NAME["Confidence"], _ConfidenceDelegate(self._table))

        self._species_choices: tuple[str, ...] = ("",)
        self._table.setItemDelegateForColumn(
            COLUMNS_BY_NAME["Verified"], ComboDelegate(fixed(_VERIFIED_CHOICES), self._table)
        )
        self._table.setItemDelegateForColumn(
            COLUMNS_BY_NAME["Corrected_Species"], ComboDelegate(lambda: self._species_choices, self._table)
        )

        # (status is emitted via statusChanged signal to the host panel)

        # audio player
        self._player = AudioPlayerPanel(self)

        # Intercept clicks for the play column
        self._table.clicked.connect(self._on_cell_clicked)

        self._splitter = QSplitter(Qt.Orientation.Vertical)
        self._splitter.addWidget(self._table)
        self._splitter.addWidget(self._player)
        self._splitter.setCollapsible(0, False)
        self._splitter.setCollapsible(1, True)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        self._splitter.setSizes([1, 200])  # Default height for the spectrogram/audio player panel

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._splitter)

        self._setup_shortcuts()

    # public API
    def setModel(self, model: DetectionsTableModel) -> None:
        self._model = model
        self._table.setSourceModel(model)
        self._table.selectionModel().currentRowChanged.connect(self._on_row_changed)

        # When the model resets (filter, set_store), refresh status and sync player.
        model.modelReset.connect(self._on_model_reset)
        model.rowsInserted.connect(self._refresh_status)
        model.rowsRemoved.connect(self._refresh_status)
        self._refresh_status()

    def setAudioRoot(self, path: Path | None) -> None:
        self._audio_root = path

    def setSpeciesChoices(self, choices: list[str]) -> None:
        """Set the option list backing the Corrected_Species combo editor.

        Always prepends an empty entry so the user can clear the field.
        """
        deduped = sorted({c for c in choices if c})
        self._species_choices = ("", *deduped)

    def table(self) -> FilterTableView:
        """The inner table, which owns the sort, filters and hidden columns."""
        return self._table

    def focusTable(self) -> bool:
        """Move focus to the inner table so the single-key shortcuts are armed."""
        if self._table.model().rowCount() == 0:
            return False
        focused = self.window().focusWidget() if self.window() else None
        if focused is not None and self.isAncestorOf(focused):
            return False
        self._table.setFocus(Qt.FocusReason.OtherFocusReason)
        return True

    # keyboard shortcuts
    def _setup_shortcuts(self) -> None:
        """Bind table-level shortcuts via QShortcut.

        QKeySequence does the modifier matching, so a bare "S" sequence
        won't fire on Cmd+S / Ctrl+S. WidgetShortcut context scopes them
        to the table, so an open editor delegate still receives raw keys.
        """
        bindings = (
            ("Space", self._when_player_shown(lambda player: player.toggle())),
            ("T", lambda: self._set_verified("true")),
            ("F", lambda: self._set_verified("false")),
            ("U", lambda: self._set_verified("uncertain")),
            ("R", lambda: self._set_verified("recheck")),
            ("C", lambda: self._start_editing_column("Comment")),
            ("S", lambda: self._start_editing_column("Corrected_Species")),
            ("J", self._when_player_shown(lambda player: player.jump_to_detection())),
            ("B", self._when_player_shown(lambda player: player.seek_to_file_start())),
            ("W", self._when_player_shown(lambda player: player.spectrogram.show_whole_file())),
            ("Z", self._when_player_shown(lambda player: player.spectrogram.show_detection())),
            # "=" is "+" without Shift on US layouts, "+" has a key of its own on German ones
            ("+", self._when_player_shown(lambda player: player.spectrogram.zoom_in())),
            ("=", self._when_player_shown(lambda player: player.spectrogram.zoom_in())),
            ("-", self._when_player_shown(lambda player: player.spectrogram.zoom_out())),
            (QKeySequence.StandardKey.Copy, self._copy_rows),
        )
        for sequence, handler in bindings:
            shortcut = QShortcut(QKeySequence(sequence), self._table)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.activated.connect(handler)

    def _when_player_shown(self, action: Callable[[AudioPlayerPanel], None]) -> Callable[[], None]:
        """A shortcut handler that runs action on the player, and does nothing while the player is hidden."""

        def handler() -> None:
            if self._player.isVisible():
                action(self._player)

        return handler

    def _set_verified(self, value: str) -> None:
        if self._model is None:
            return
        self._model.set_annotation(self.selectedRows(), "Verified", value)

    def _start_editing_column(self, col_name: str) -> None:
        if self._model is None:
            return
        current = self._table.currentIndex()
        if not current.isValid():
            return
        col = self._model.index_of(col_name)
        if col < 0 or self._table.isColumnHidden(col):
            return
        proxy_index = self._table.model().index(current.row(), col)
        self._table.setCurrentIndex(proxy_index)
        self._table.edit(proxy_index)

    # handlers
    def _on_row_changed(self, current: QModelIndex, _: QModelIndex) -> None:
        if self._suppressing_row_change or not current.isValid() or self._model is None:
            return
        src_row = self._table.mapToSourceRow(current.row())
        row_id = self._model.row_id_at(src_row)
        detection = self._model.detection_at(src_row)
        if row_id is None or detection is None or not detection.file:
            return
        # Defer by one event-loop tick so a ♪ click on the same row can cancel
        # this prepare before it runs (avoiding a double file-load).
        self._pending_prepare = (row_id, detection)
        self._prepare_timer.start()

    def _do_prepare(self) -> None:
        if self._pending_prepare is not None:
            row_id, detection = self._pending_prepare
            self._pending_prepare = None
            self._present(row_id, detection, autoplay=False)

    def _on_cell_clicked(self, index: QModelIndex) -> None:
        # Single click starts editing
        if index.flags() & Qt.ItemFlag.ItemIsEditable:
            self._table.edit(index)
            return
        if index.column() != PLAY_COLUMN_INDEX or self._model is None:
            return
        # Cancel any deferred prepare for this row, play_detection() subsumes it.
        self._prepare_timer.stop()
        self._pending_prepare = None
        src_row = self._table.mapToSourceRow(index.row())
        row_id = self._model.row_id_at(src_row)
        detection = self._model.detection_at(src_row)
        if row_id is None or detection is None or not detection.file:
            return
        self._present(row_id, detection, autoplay=True)

    def _present(self, row_id: int, detection: Detection, *, autoplay: bool) -> None:
        assert self._model is not None
        self._current_detection = detection
        self._current_row = (self._model.store, row_id)
        file_path = (
            str(self._audio_root / detection.file)
            if self._audio_root
            else detection.file
        )
        region = _region(
            detection.start_time,
            detection.end_time,
            detection.species,
            detection.scientific_name,
            detection.aru,
            detection.confidence,
        )
        load = self._player.play_detection if autoplay else self._player.prepare
        load(file_path, region, context_detections=self._context_detections_for(row_id, detection))

    def _context_detections_for(self, row_id: int, current: Detection) -> list[DetectionRegion]:
        """The other visible detections in the same file."""
        assert self._model is not None
        rows = self._model.rows_in_file(current.file, row_id).select(
            "Start_Time", "End_Time", "Species", "Scientific_Name", "ARU", "Confidence"
        )
        return [_region(*row) for row in rows.iter_rows()]

    def _on_model_reset(self) -> None:
        self._refresh_status()
        self._sync_player()

    def _sync_player(self) -> None:
        """Called (deferred) after every model reset to keep the player in sync."""
        proxy = self._table.model()
        if self._model is None or proxy.rowCount() == 0:
            self._player.stop()
            self._current_detection = None
            self._current_row = None
            return

        select_flags = QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows

        # If the previous selection is still visible in the same store, reselect
        # it (without re-priming the player) and refresh the context markers.
        if self._current_row is not None and self._current_detection is not None:
            store, row_id = self._current_row
            src_row = self._model.visible_row_of(row_id) if store is self._model.store else None
            if src_row is not None:
                assert isinstance(proxy, QAbstractProxyModel)
                proxy_index = proxy.mapFromSource(self._model.index(src_row, 0))
                self._suppressing_row_change = True
                try:
                    self._table.selectionModel().setCurrentIndex(proxy_index, select_flags)
                finally:
                    self._suppressing_row_change = False
                self._player.update_context_detections(
                    self._context_detections_for(row_id, self._current_detection)
                )
                return
            if store is not self._model.store:
                # Release the old store now rather than at the next selection.
                self._current_row = None

        # Selection was filtered out (or none): select the first visible row.
        # Deliberately no setFocus here: this runs on every model reset, and
        # grabbing focus mid-typing would tear the user out of a filter input
        # and arm the table shortcuts. Focus moves only on explicit gestures
        # (Enter in a filter input, clicking the table).
        index = proxy.index(0, 0)
        self._table.selectionModel().setCurrentIndex(index, select_flags)
        self._table.scrollTo(index)

    def _refresh_status(self, *_: object) -> None:
        if self._model is None:
            return
        self.statusChanged.emit(self._model.rowCount())

    def addRowMenuAction(self, action: QAction) -> None:
        """Append a host-owned action to the row context menu.

        The action is enabled while at least one row is selected. Read the
        rows it should act on from selectedRows().
        """
        self._row_menu_actions.append(action)

    def selectedRows(self) -> list[int]:
        """Model rows of the selected table rows, in display order."""
        return [self._table.mapToSourceRow(row) for row in self._selected_view_rows()]

    def _selected_view_rows(self) -> list[int]:
        """View rows of the selection, in display order.

        Reads the selection ranges, because QItemSelectionModel.selectedRows()
        checks every cell of every row.
        """
        rows: set[int] = set()
        selection = self._table.selectionModel().selection()
        for i in range(selection.count()):
            selected = selection.at(i)
            rows.update(range(selected.top(), selected.bottom() + 1))
        return sorted(rows)

    def _show_row_menu(self, pos: QPoint) -> None:
        menu = self._build_row_menu(self._table.indexAt(pos))
        menu.exec(self._table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _build_row_menu(self, index: QModelIndex) -> QMenu:
        """Build the context menu for a right click on the table cell *index*.

        Cell entries act on *index*, row entries on the whole selection.
        An invalid index (a click below the last row) leaves only the
        entries that need no row.
        """
        menu = QMenu(self)
        count = 0
        path: Path | None = None
        if index.isValid() and self._model is not None:
            count = len(self._selected_view_rows())
            rows = "Row" if count == 1 else f"{count} Rows"
            is_data_cell = index.column() != PLAY_COLUMN_INDEX
            path = self._audio_path(index)

            copy_cell = menu.addAction("Copy Cell")
            copy_cell.setEnabled(is_data_cell)
            copy_cell.triggered.connect(lambda: _set_clipboard(_cell_text(index)))
            copy_rows = menu.addAction(f"Copy {rows}")
            copy_rows.triggered.connect(lambda: self._copy_rows())
            copy_with_headers = menu.addAction(f"Copy {rows} with Headers")
            copy_with_headers.triggered.connect(lambda: self._copy_rows(headers=True))
            copy_path = menu.addAction("Copy File Path")
            copy_path.setEnabled(path is not None)
            copy_path.triggered.connect(lambda: _set_clipboard(str(path)))
            for action in (copy_rows, copy_with_headers):
                action.setEnabled(count > 0)

            menu.addSeparator()
            filter_by = menu.addAction("Filter by This Value")
            filter_by.setEnabled(is_data_cell)
            filter_by.triggered.connect(lambda: self._filter_by_cell(index))

        clear_filters = menu.addAction("Clear All Filters")
        clear_filters.setEnabled(self._model is not None and self._model.has_filters())
        clear_filters.triggered.connect(self._table.clearFilters)

        if index.isValid() and self._model is not None:
            menu.addSeparator()
            mark = menu.addMenu("Mark as")
            mark.setEnabled(count > 0)
            for state in (
                VerifiedState.TRUE,
                VerifiedState.FALSE,
                VerifiedState.UNCERTAIN,
                VerifiedState.RECHECK,
                VerifiedState.UNSET,
            ):
                action = mark.addAction(state.value.capitalize() or "Unset")
                action.triggered.connect(lambda _checked=False, value=state.value: self._set_verified(value))

            menu.addSeparator()
            open_folder = menu.addAction("Open Audio File Folder")
            open_folder.setEnabled(path is not None and path.parent.is_dir())
            if path is not None:
                open_folder.triggered.connect(lambda: open_in_file_manager(path.parent))
            for action in self._row_menu_actions:
                action.setEnabled(count > 0)
                menu.addAction(action)
        return menu

    def _audio_path(self, index: QModelIndex) -> Path | None:
        """Path of the audio file behind the row of *index*, or None when it names no file."""
        assert self._model is not None
        file = self._model.value_at(self._table.mapToSourceRow(index.row()), "File")
        if not file:
            return None
        return self._audio_root / file if self._audio_root else Path(file)

    def _copy_rows(self, *, headers: bool = False) -> None:
        """Copy the selected rows as tab-separated text, shown columns only."""
        rows = self.selectedRows()
        if self._model is None or not rows:
            return
        names = self._model.column_names(include_play=True)
        shown = [
            name
            for col, name in enumerate(names)
            if col != PLAY_COLUMN_INDEX and not self._table.isColumnHidden(col)
        ]
        frame = self._model.rows_frame(rows).select(shown)
        # A tab or line break inside a cell would shift the columns of the pasted rows.
        frame = frame.with_columns(pl.col(pl.String).str.replace_all(r"[\t\r\n]+", " "))
        text = frame.write_csv(separator="\t", include_header=headers, quote_style="never", line_terminator="\n")
        _set_clipboard(text.removesuffix("\n"))

    def _filter_by_cell(self, index: QModelIndex) -> None:
        text = _cell_text(index)
        self._table.setColumnFilter(index.column(), text, FilterOp.EQUALS if text else FilterOp.BLANK)

    def bindPlaybackSettings(self, settings: PlaybackSettings) -> None:
        """Restore the player's volume and output from *settings* and save later changes there."""
        self._player.output_menu.bind_settings(settings)

    def setPlaybackPadding(
        self, before: float, after: float
    ) -> None:
        """Forward to the embedded audio player so playback honors the new padding."""
        self._player.setPadding(before, after)
