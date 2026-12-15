"""Glyphs drawn as paths, and a button that shows one.

Font glyphs such as the pause sign or the hooked arrow turn into color emoji
on some platforms, and the platform's theme icons scale each symbol to its own
outline, so a speaker shrinks as waves are added. These paths share one unit
square and fill in the palette's color everywhere.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPaintEvent,
    QPalette,
    QPolygonF,
    QTransform,
)
from PySide6.QtWidgets import QToolButton, QWidget

_STROKE = 0.09
_BUTTON_SIZE = 28


def _polygon(*points: tuple[float, float]) -> QPainterPath:
    path = QPainterPath()
    path.addPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
    path.closeSubpath()
    return path


def _rect(x: float, y: float, width: float, height: float) -> QPainterPath:
    return _polygon((x, y), (x + width, y), (x + width, y + height), (x, y + height))


def _stroked(path: QPainterPath) -> QPainterPath:
    stroker = QPainterPathStroker()
    stroker.setWidth(_STROKE)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    return stroker.createStroke(path)


def _union(paths: Sequence[QPainterPath]) -> QPainterPath:
    # united() flattens curves with an absolute tolerance, which is coarse in a unit square.
    up, down = QTransform.fromScale(100, 100), QTransform.fromScale(0.01, 0.01)
    result = QPainterPath()
    for path in paths:
        result = result.united(up.map(path))
    return down.map(result)


def _speaker(waves: int) -> QPainterPath:
    lines = QPainterPath()
    for radius in (0.22, 0.42)[:waves]:
        arc = QRectF(0.5 - radius, 0.5 - radius, 2 * radius, 2 * radius)
        lines.arcMoveTo(arc, -45)
        lines.arcTo(arc, -45, 90)
    if not waves:
        lines.moveTo(0.65, 0.35)
        lines.lineTo(0.95, 0.65)
        lines.moveTo(0.65, 0.65)
        lines.lineTo(0.95, 0.35)
    body = _polygon((0, 0.35), (0.2, 0.35), (0.5, 0.1), (0.5, 0.9), (0.2, 0.65), (0, 0.65))
    return _union([body, _stroked(lines)])


def _detection_start() -> QPainterPath:
    # Video editors mark a clip's in point with a bracket, and the detection is such a span.
    thick, arm = 0.14, 0.26
    bracket = [_rect(0.1, 0.1, thick, 0.8), _rect(0.1, 0.1, arm, thick), _rect(0.1, 0.9 - thick, arm, thick)]
    return _union([*bracket, _polygon((0.9, 0.22), (0.44, 0.5), (0.9, 0.78))])


def _whole_file() -> QPainterPath:
    # The fit-to-width sign: a double arrow spanning the space between two bars
    bars = [_rect(x, 0.1, 0.12, 0.8) for x in (0.04, 0.84)]
    heads = [_polygon((0.2, 0.5), (0.44, 0.24), (0.44, 0.76)), _polygon((0.8, 0.5), (0.56, 0.24), (0.56, 0.76))]
    return _union([*bars, *heads, _rect(0.4, 0.42, 0.2, 0.16)])


def _magnifier() -> QPainterPath:
    lens = QPainterPath()
    lens.addEllipse(QPointF(0.4, 0.4), 0.27, 0.27)
    handle = QPainterPath(QPointF(0.62, 0.62))
    handle.lineTo(0.88, 0.88)
    stroker = QPainterPathStroker()
    stroker.setWidth(0.16)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    return _union([_stroked(lens), stroker.createStroke(handle)])


def _chevrons(*tips: tuple[float, float]) -> QPainterPath:
    """Chevrons given by the y of their ends and of their tip."""
    lines = QPainterPath()
    for ends, tip in tips:
        lines.moveTo(0.2, ends)
        lines.lineTo(0.5, tip)
        lines.lineTo(0.8, ends)
    return _stroked(lines)


PLAY = _polygon((0.2, 0.1), (0.9, 0.5), (0.2, 0.9))
PAUSE = _union([_rect(x, 0.1, 0.18, 0.8) for x in (0.24, 0.58)])
FILE_START = _union([_rect(0.14, 0.1, 0.16, 0.8), _polygon((0.86, 0.1), (0.32, 0.5), (0.86, 0.9))])
DETECTION_START = _detection_start()
WHOLE_FILE = _whole_file()
ZOOM_DETECTION = _magnifier()
SPEAKER_LEVELS = (_speaker(0), _speaker(1), _speaker(2))  # muted, low, high
EXPAND_ALL = _chevrons((0.36, 0.08), (0.64, 0.92))
COLLAPSE_ALL = _chevrons((0.08, 0.36), (0.92, 0.64))


class GlyphButton(QToolButton):
    """Square button showing a glyph in the palette's button text color.

    The tooltip doubles as the accessible name, since the button has no text.
    """

    def __init__(
        self,
        glyph: QPainterPath,
        tooltip: str,
        parent: QWidget | None = None,
        *,
        size: int = _BUTTON_SIZE,
        glyph_scale: float = 0.5,
    ) -> None:
        """glyph_scale is the glyph's side as a fraction of the button's."""
        super().__init__(parent)
        self._glyph = glyph
        self._glyph_scale = glyph_scale
        self.setFixedSize(size, size)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)

    @property
    def glyph(self) -> QPainterPath:
        return self._glyph

    @glyph.setter
    def glyph(self, glyph: QPainterPath) -> None:
        if glyph is not self._glyph:
            self._glyph = glyph
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        color = self.palette().color(group, QPalette.ColorRole.ButtonText)
        side = min(self.width(), self.height()) * self._glyph_scale
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate((self.width() - side) / 2, (self.height() - side) / 2)
        painter.scale(side, side)
        painter.fillPath(self._glyph, color)
        painter.end()
