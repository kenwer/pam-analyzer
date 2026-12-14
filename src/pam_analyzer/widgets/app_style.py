"""Application proxy style that holds every fix to the platform styles.

Windows' QWindowsVistaStyle sets State_MouseOver on every item under the
cursor, drawing a cell highlight on top of the row-selection background. Views
passed to disable_item_hover have that flag cleared before the item is drawn,
which covers all their delegates without modifying any of them.

Three parts of Qt's macOS style do not suit the system appearance:

- The table grid color comes from AppKit's dynamic gridColor, resolved in the
  appearance the app started in. After a light/dark switch the grid keeps the
  old theme's color.
- Header section dividers are drawn with the palette's Dark role, which the
  macOS theme reports as the same light grey in light and dark mode.
- The PlaceholderText role, which the hint labels of every panel are colored
  with, is white at the alpha of disabled text in dark mode.

The first two are corrected at paint time from the palette the widget is
painted with, so the fixes follow appearance switches without listening for
them. Overriding the application palette instead would drop the theme's
item-view palette and break alternating row colors. The placeholder color is
set in polish(QPalette), which Qt applies to the base palette it rebuilds on
every appearance switch, and which leaves the item-view palettes alone. Recheck
on the next Qt upgrade, all three may be fixed upstream by then.

On every platform, a style sheet looks up palette(...) once, when it polishes
the widget, and keeps that color after an appearance switch. polish(QPalette)
runs on every switch, before the new palette is installed, so it queues a
refresh that sets those style sheets again once the palette is in place.

A view must not get a style of its own: a QProxyStyle without a base wraps a
fresh native style, not the application style, and would bypass these fixes.
"""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QProxyStyle,
    QStyle,
    QStyleOptionHeader,
    QStyleOptionViewItem,
)

_NO_ITEM_HOVER = "noItemHover"
# Share of the text color mixed into the base. Gives about #e0e0e0 on white, close to the native light grid.
_GRID_TEXT_SHARE = 0.12
# The color Qt's macOS style itself uses for toolbar separators in dark mode.
DARK_MODE_DIVIDER = QColor(88, 88, 88)
# The alpha of AppKit's secondaryLabelColor in dark mode, the color macOS gives explanatory text.
_DARK_HINT_ALPHA = 140


def grid_color(palette: QPalette) -> QColor:
    """Table grid color for *palette*: its text color blended faintly into its base."""
    base = palette.color(QPalette.ColorRole.Base)
    text = palette.color(QPalette.ColorRole.Text)
    channels = (QColor.redF, QColor.greenF, QColor.blueF)
    return QColor.fromRgbF(*(c(base) + (c(text) - c(base)) * _GRID_TEXT_SHARE for c in channels))


def is_dark(palette: QPalette) -> bool:
    """Whether *palette* is a dark-mode palette, judged by its base color."""
    return palette.color(QPalette.ColorRole.Base).lightnessF() < 0.5


def disable_item_hover(view: QAbstractItemView) -> None:
    """Stop AppStyle from drawing a hover highlight on the items of *view*."""
    view.setProperty(_NO_ITEM_HOVER, True)


def refresh_palette_style_sheets() -> None:
    """Set every style sheet that uses palette(...) again, which resolves it against the current palette."""
    for widget in QApplication.allWidgets():
        sheet = widget.styleSheet()
        if "palette(" in sheet:
            widget.setStyleSheet(sheet)


class AppStyle(QProxyStyle):
    """Forwards to the native style, except for the fixes described in the module docstring."""

    def __init__(self, base: QStyle | None = None) -> None:
        super().__init__(base)
        # The macOS bugs are in Qt's macOS style, so Fusion on macOS needs no fix.
        self._macos = self.baseStyle().name() == "macos"

    def polish(self, arg):
        if isinstance(arg, QPalette):
            QTimer.singleShot(0, refresh_palette_style_sheets)
            if self._macos and is_dark(arg):
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                    hint = arg.color(group, QPalette.ColorRole.WindowText)
                    hint.setAlpha(_DARK_HINT_ALPHA)
                    arg.setColor(group, QPalette.ColorRole.PlaceholderText, hint)
        return super().polish(arg)

    def styleHint(self, hint, option=None, widget=None, returnData=None) -> int:
        if hint == QStyle.StyleHint.SH_Table_GridLineColor and self._macos and option is not None:
            rgba = grid_color(option.palette).rgba()
            # The hint is a C int, so an opaque color (alpha 0xff) has to wrap to a negative value.
            return rgba - (1 << 32) if rgba >= 1 << 31 else rgba
        return super().styleHint(hint, option, widget, returnData)

    def drawControl(self, element, option, painter, widget=None) -> None:
        if (
            element == QStyle.ControlElement.CE_ItemViewItem
            and widget is not None
            and widget.property(_NO_ITEM_HOVER)
        ):
            item = QStyleOptionViewItem(option)
            item.state &= ~QStyle.StateFlag.State_MouseOver
            super().drawControl(element, item, painter, widget)
        elif (
            element == QStyle.ControlElement.CE_HeaderSection
            and self._macos
            and isinstance(option, QStyleOptionHeader)
            and is_dark(option.palette)
        ):
            # The copy is a version 1 option, so the QStyleOptionHeaderV2 fields
            # (elide mode, drag target) are lost. Check drag feedback here if reordering looks off.
            header = QStyleOptionHeader(option)
            header.palette.setColor(QPalette.ColorRole.Dark, DARK_MODE_DIVIDER)
            super().drawControl(element, header, painter, widget)
        else:
            super().drawControl(element, option, painter, widget)
