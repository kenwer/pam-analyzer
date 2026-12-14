"""AppStyle corrects the native style only where the module says it does."""

from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage, QPainter, QPalette
from PySide6.QtWidgets import (
    QLabel,
    QProxyStyle,
    QStyle,
    QStyleOption,
    QStyleOptionHeader,
    QStyleOptionViewItem,
    QTableView,
)

from pam_analyzer.widgets.app_style import DARK_MODE_DIVIDER, AppStyle, disable_item_hover, grid_color
from tests.widgets.conftest import DARK, LIGHT


def _grid_hint(style: QStyle, table: QTableView) -> QColor:
    option = QStyleOptionViewItem()
    option.initFrom(table)
    hint = style.styleHint(QStyle.StyleHint.SH_Table_GridLineColor, option, table)
    return QColor.fromRgba(hint & 0xFFFFFFFF)


def test_the_table_grid_follows_a_palette_switch_on_macos(qtbot):
    """Qt's macOS style keeps the grid color of the launch appearance, so the fix derives it from the palette.

    The same table lives through the switch, as it does when the system theme changes under a running app.
    """
    style, table = AppStyle(), QTableView()
    style._macos = True
    qtbot.addWidget(table)

    table.setPalette(LIGHT)
    light = _grid_hint(style, table)
    table.setPalette(DARK)
    dark = _grid_hint(style, table)

    assert (light, dark) == (grid_color(LIGHT), grid_color(DARK))
    assert light.lightness() > dark.lightness()


def test_the_table_grid_keeps_the_native_color_elsewhere(qtbot):
    style, table = AppStyle(), QTableView()
    style._macos = False
    qtbot.addWidget(table)

    # A proxy without a base wraps the same native style AppStyle does.
    assert _grid_hint(style, table) == _grid_hint(QProxyStyle(), table)


class _RecordingStyle(QProxyStyle):
    """Base style that records the option each drawn control reaches the native style with."""

    def __init__(self) -> None:
        super().__init__()
        self.drawn: list[QStyleOption] = []

    def drawControl(self, element, option, painter, widget=None) -> None:
        self.drawn.append(type(option)(option))
        super().drawControl(element, option, painter, widget)


def _draw(element: QStyle.ControlElement, option: QStyleOption, widget=None, *, macos=False) -> QStyleOption:
    """Draw *element* through AppStyle and return the option the native style received."""
    recorder = _RecordingStyle()
    # The proxy takes ownership of its base, so the recorder lives as long as the style.
    style = AppStyle(recorder)
    # A proxy has no style name, so the macOS fixes are switched on by hand.
    style._macos = macos
    option.rect = QRect(0, 0, 80, 24)
    image = QImage(80, 24, QImage.Format.Format_ARGB32)
    painter = QPainter(image)
    style.drawControl(element, option, painter, widget)
    painter.end()
    assert len(recorder.drawn) == 1
    return recorder.drawn[0]


def _header_divider(palette: QPalette, *, macos: bool) -> QColor:
    option = QStyleOptionHeader()
    option.palette = palette
    drawn = _draw(QStyle.ControlElement.CE_HeaderSection, option, macos=macos)
    return drawn.palette.color(QPalette.ColorRole.Dark)


def test_dark_mode_header_dividers_get_a_dark_color_on_macos(qapp):
    """Qt's macOS theme reports a light grey Dark role in dark mode too, and the style draws header dividers with it."""
    assert _header_divider(DARK, macos=True) == DARK_MODE_DIVIDER
    assert _header_divider(LIGHT, macos=True) == LIGHT.color(QPalette.ColorRole.Dark)


def test_header_dividers_keep_the_native_color_elsewhere(qapp):
    assert _header_divider(DARK, macos=False) == DARK.color(QPalette.ColorRole.Dark)


def _hovered(table: QTableView) -> bool:
    option = QStyleOptionViewItem()
    option.state |= QStyle.StateFlag.State_MouseOver
    drawn = _draw(QStyle.ControlElement.CE_ItemViewItem, option, table)
    return bool(drawn.state & QStyle.StateFlag.State_MouseOver)


def test_items_of_an_opted_out_view_lose_the_hover_state(qtbot):
    table = QTableView()
    qtbot.addWidget(table)
    disable_item_hover(table)

    assert not _hovered(table)


def test_other_views_keep_the_hover_state(qtbot):
    table = QTableView()
    qtbot.addWidget(table)

    assert _hovered(table)


def _polished_placeholder(palette: QPalette, *, macos: bool) -> QColor:
    style = AppStyle()
    style._macos = macos
    polished = QPalette(palette)
    style.polish(polished)
    return polished.color(QPalette.ColorRole.PlaceholderText)


def test_dark_mode_hints_get_the_secondary_label_alpha_on_macos(qapp):
    """The macOS theme gives placeholder text the alpha of disabled text, which the panel hints are colored with."""
    hint = _polished_placeholder(DARK, macos=True)

    assert hint.rgb() == DARK.color(QPalette.ColorRole.WindowText).rgb()
    assert hint.alpha() == 140


def test_hints_keep_the_native_color_elsewhere(qapp):
    native = LIGHT.color(QPalette.ColorRole.PlaceholderText)
    assert _polished_placeholder(LIGHT, macos=True) == native
    assert _polished_placeholder(DARK, macos=False) == DARK.color(QPalette.ColorRole.PlaceholderText)


def test_a_palette_switch_moves_style_sheet_colors_to_the_new_palette(qapp, qtbot):
    """Qt polishes the new base palette with the application style on every appearance switch, as done here."""
    original = qapp.palette()
    hint = QLabel("hint")
    qtbot.addWidget(hint)
    try:
        qapp.setPalette(LIGHT)
        hint.setStyleSheet("color: palette(window-text);")
        hint.show()

        qapp.setPalette(DARK)
        # Qt keeps the color the sheet resolved at polish time, the reason for the refresh
        assert hint.palette().color(hint.foregroundRole()) == LIGHT.color(QPalette.ColorRole.WindowText)

        AppStyle().polish(QPalette(DARK))
        qtbot.waitUntil(
            lambda: hint.palette().color(hint.foregroundRole()) == DARK.color(QPalette.ColorRole.WindowText)
        )
    finally:
        qapp.setPalette(original)
