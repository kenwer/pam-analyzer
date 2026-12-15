from __future__ import annotations

import math
from collections.abc import Callable
from typing import NamedTuple

import numpy as np
from PySide6.QtCore import QEvent, QPointF, QRectF, QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import QColor, QNativeGestureEvent, QPainter, QPainterPath, QPaintEvent, QPalette, QPen
from PySide6.QtWidgets import QHBoxLayout, QScrollBar, QToolTip, QWidget

from ..glyphs import WHOLE_FILE, ZOOM_DETECTION, GlyphButton
from .mark import Mark
from .render import RecordingInfo, Tile
from .source import SpectrogramSource
from .time_view import TimeView

# The selected detection and every other detection.
# Colors the inferno colormap never uses, so they stay apart from the plot under them.
_CURRENT_COLOR = QColor(40, 210, 90)
_CONTEXT_COLOR = QColor(170, 170, 180)
# Faint, so the plot under a detection stays readable. The lane shows them at full strength.
_CURRENT_FILL_ALPHA = 22
_CONTEXT_FILL_ALPHA = 16
# The lane shows a detection of confidence 0 at this strength, one of confidence 1 at full strength
_MIN_MARK_STRENGTH = 0.3
_LANE_HEIGHT = 8
_LANE_GAP = 2
# White vertical line marking the current playback position.
_CURSOR_COLOR = QColor(255, 255, 255, 200)
_CURSOR_WIDTH = 2
# Greyed-out text shown when audio loading fails.
_ERROR_TEXT_COLOR = QColor("#888")

# Seconds shown either side of a detection when it is selected
_DETECTION_CONTEXT_S = 5.0
# How much one wheel notch (120 eighths of a degree) zooms in, as in detectorist
_WHEEL_ZOOM_STEP = 1.25
# How much a zoom key zooms in, coarser than a wheel notch, as a key is pressed a few times and not rolled
_KEY_ZOOM_STEP = 2.0
# The zoom buttons right of the scrollbar, in pixels
_ZOOM_BUTTON_SIZE = 20
_ZOOM_BUTTON_GAP = 4
# Flat, unlike the player's buttons, so they read as the view's. macOS draws no checked bezel outside a toolbar.
_ZOOM_BUTTON_STYLE = (
    "QToolButton { border: none; border-radius: 3px; background: transparent; }"
    " QToolButton:hover { background: rgba(128, 128, 128, 50); }"
    " QToolButton:checked { background: rgba(128, 128, 128, 100); }"
)
# How far one wheel notch pans, in pixels, for a mouse wheel that reports no pixel delta
_WHEEL_PAN_STEP = 40.0
# Tick spacings, so labels fall on round times and frequencies
_TIME_STEPS_S = (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800)
_FREQ_STEPS_KHZ = (0.5, 1, 2, 5, 10, 20, 50)
_TICK_LENGTH = 3


def _view_button(glyph: QPainterPath, tooltip: str, slot: Callable[[], None]) -> GlyphButton:
    button = GlyphButton(glyph, tooltip, size=_ZOOM_BUTTON_SIZE, glyph_scale=0.7)
    button.setStyleSheet(_ZOOM_BUTTON_STYLE)
    button.setCheckable(True)
    # A click leaves the keyboard focus where it was, on the detections table, so its keys keep working
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    button.clicked.connect(slot)
    return button


class DetectionRegion(NamedTuple):
    """A detection as the widget draws it: its time, its tooltip, and what orders and shades its mark."""

    start_s: float
    end_s: float
    label: str = ""
    # Compared with the selected detection's, to draw the detections of its species over the rest
    species: str = ""
    confidence: float = 1.0


def _ticks(lo: float, hi: float, max_count: int, steps: tuple[float, ...]) -> tuple[np.ndarray, float]:
    """The multiples of the smallest step that puts at most max_count of them in lo to hi, and that step."""
    step = next((s for s in steps if s * max(1, max_count) >= hi - lo), steps[-1])
    return np.arange(math.ceil(lo / step), math.floor(hi / step) + 1) * step, step


def _format_time(seconds: float, step: float) -> str:
    if step < 1:
        minutes, tenths = divmod(round(seconds * 10), 600)
        return f"{minutes}:{tenths / 10:04.1f}"
    minutes, secs = divmod(round(seconds), 60)
    return f"{minutes}:{secs:02d}"


class SpectrogramWidget(QWidget):
    """Spectrogram of an audio file, zoomable on its time axis, with a playback marker.

    Shows the selected detection with some context around it. Ctrl (Cmd on
    macOS) with the wheel and the trackpad pinch zoom about the pointer, the
    wheel and the scrollbar pan, and the trackpad's two finger double tap
    toggles between the whole file and the detection. Two buttons right of
    the scrollbar show either view, and stay checked while it is shown.
    zoom_in and zoom_out, which have no pointer, zoom about the playback
    marker. While playback runs out of view, the view pages along with it.

    Overlays:
      - green region: the primary detection window
      - grey regions: the other detections, those of its species drawn over the rest
      - white vertical line: current playback position (updated via set_position)

    The regions are faint on the plot. A lane under it shows them at a
    strength that rises with confidence.

    Clicking or dragging moves the marker visually, seekTo is emitted on release
    so the caller can seek the media player.
    """

    seekTo = Signal(float)  # seconds, emitted on mouse release or click
    seeking = Signal(float)  # seconds, emitted continuously while dragging

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._view = TimeView()
        self._position_s = 0.0
        self._dragging = False
        self._detection = DetectionRegion(0.0, 0.0)
        self._context_detections: list[DetectionRegion] = []
        self._marks = self._sorted_marks()

        self._source = SpectrogramSource(self)
        self._source.opened.connect(self._on_opened)
        self._source.changed.connect(self._view_changed)
        self._source.failed.connect(self.update)

        font = self.font()
        font.setPixelSize(10)
        self.setFont(font)
        self._scrollbar = QScrollBar(Qt.Orientation.Horizontal)
        self._scrollbar.valueChanged.connect(self._on_scrolled)
        self._whole_file_btn = _view_button(WHOLE_FILE, "Show the whole file (W)", self.show_whole_file)
        self._detection_btn = _view_button(ZOOM_DETECTION, "Zoom to the detection (Z)", self.show_detection)
        # The one child widget under the plot. The plot, lane and labels around it are painted.
        self._bottom_bar = QWidget(self)
        bar_layout = QHBoxLayout(self._bottom_bar)
        bar_layout.setContentsMargins(0, 0, 0, 0)
        bar_layout.setSpacing(_ZOOM_BUTTON_GAP)
        for control in (self._scrollbar, self._whole_file_btn, self._detection_btn):
            bar_layout.addWidget(control)
        self._sync_controls()

        self.setMinimumHeight(self._axis_height() + 30)
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self.setMouseTracking(True)

    def set_audio(
        self,
        file_path: str,
        detection: DetectionRegion,
        *,
        context_detections: list[DetectionRegion] | None = None,
    ) -> None:
        self._view.reset(0.0)
        self._store_detections(detection, context_detections)
        self._source.open(file_path, *self._detection_window(), self._plot_pixels())
        self._view_changed()  # immediately repaint as blank while computing

    def set_detection(
        self,
        detection: DetectionRegion,
        *,
        context_detections: list[DetectionRegion] | None = None,
    ) -> None:
        """Update detection window and context overlays without reloading the spectrogram."""
        self._store_detections(detection, context_detections)
        self.show_detection()

    def update_context_detections(self, context_detections: list[DetectionRegion]) -> None:
        self._context_detections = list(context_detections)
        self._marks = self._sorted_marks()
        self.update()

    def set_position(self, seconds: float) -> None:
        if self._dragging:
            return
        previous, self._position_s = self._position_s, seconds
        view = self._view
        # Page along with playback, unless the user panned the marker out of view
        if view.start_s <= previous <= view.end_s and not view.start_s <= seconds <= view.end_s:
            view.pan_to(seconds)
            self._view_changed()
        else:
            # Moving the marker repaints only the strips under its old and new place, 60 times a second while playing
            self._update_cursor(previous)
            self._update_cursor(seconds)

    def _update_cursor(self, seconds: float) -> None:
        if not self._view.span_s:
            return
        plot = self._plot_rect()
        x = self._x_of(seconds, plot)
        # One cursor width either side covers the antialiased edges
        self.update(QRectF(x - _CURSOR_WIDTH, plot.top(), 2 * _CURSOR_WIDTH, plot.height()).toAlignedRect())

    def reveal(self, seconds: float) -> None:
        """Pans seconds into view, a quarter of the way in, unless it is in view already. The zoom stays."""
        view = self._view
        if view.span_s and not view.start_s <= seconds <= view.end_s:
            view.pan_to(seconds - view.span_s / 4)
            self._view_changed()

    def show_whole_file(self) -> None:
        self._view.show(0.0, self._view.total_s)
        self._view_changed()

    def show_detection(self) -> None:
        """Shows the detection with some context around it."""
        self._view.show(*self._detection_window())
        self._view_changed()

    def zoom_in(self) -> None:
        self._zoom_by_key(_KEY_ZOOM_STEP)

    def zoom_out(self) -> None:
        self._zoom_by_key(1 / _KEY_ZOOM_STEP)

    def _zoom_by_key(self, factor: float) -> None:
        """Zooms about the marker if it is in view, else the detection's middle if that is, else the view's."""
        view = self._view
        if not view.span_s:
            return
        detection_mid_s = (self._detection.start_s + self._detection.end_s) / 2
        if view.start_s <= self._position_s <= view.end_s:
            anchor_s = self._position_s
        elif view.start_s <= detection_mid_s <= view.end_s:
            anchor_s = detection_mid_s
        else:
            anchor_s = view.start_s + view.span_s / 2
        view.zoom(factor, anchor_s)
        self._view_changed()

    def _store_detections(self, detection: DetectionRegion, context_detections: list[DetectionRegion] | None) -> None:
        self._detection = detection
        self._context_detections = list(context_detections or [])
        self._marks = self._sorted_marks()
        self._position_s = 0.0

    def _sorted_marks(self) -> list[Mark]:
        """Every detection in paint order: other species, then this species, each by rising confidence."""
        species = self._detection.species

        def same_species(region: DetectionRegion) -> bool:
            return bool(species) and region.species == species

        context = sorted(self._context_detections, key=lambda region: (same_species(region), region.confidence))
        marks = [
            Mark(
                region.start_s,
                region.end_s,
                _CONTEXT_COLOR,
                _MIN_MARK_STRENGTH + (1 - _MIN_MARK_STRENGTH) * min(max(region.confidence, 0.0), 1.0),
                _CONTEXT_FILL_ALPHA,
            )
            for region in context
        ]
        marks.append(Mark(self._detection.start_s, self._detection.end_s, _CURRENT_COLOR, 1.0, _CURRENT_FILL_ALPHA))
        return marks

    @Slot(object)
    def _on_opened(self, info: RecordingInfo) -> None:
        self._view.reset(info.total_s)
        self.show_detection()

    def _detection_window(self) -> tuple[float, float]:
        return self._detection.start_s - _DETECTION_CONTEXT_S, self._detection.end_s + _DETECTION_CONTEXT_S

    @Slot()
    def _view_changed(self) -> None:
        self._sync_controls()
        self._source.request_detail(self._view, self._pixel_s())
        self.update()

    def _sync_controls(self) -> None:
        view = self._view
        loaded = bool(view.span_s)
        self._bottom_bar.setEnabled(loaded)
        # Synced even when its view is shown already, as the click unchecked it
        self._whole_file_btn.setChecked(loaded and view.shows(0.0, view.total_s))
        self._detection_btn.setChecked(loaded and view.shows(*self._detection_window()))
        # Milliseconds, as a scrollbar takes ints
        with QSignalBlocker(self._scrollbar):
            self._scrollbar.setRange(0, round((view.total_s - view.span_s) * 1000))
            self._scrollbar.setPageStep(round(view.span_s * 1000))
            self._scrollbar.setSingleStep(max(1, round(view.span_s * 100)))
            self._scrollbar.setValue(round(view.start_s * 1000))
        self._scrollbar.setEnabled(view.zoomed)

    @Slot(int)
    def _on_scrolled(self, value: int) -> None:
        self._view.pan_to(value / 1000)
        self._view_changed()

    def _plot_pixels(self) -> float:
        """The plot's width in device pixels, at least one."""
        return max(1.0, self._plot_rect().width() * self.devicePixelRatioF())

    def _pixel_s(self) -> float:
        """The seconds one device pixel of the plot shows."""
        return self._view.span_s / self._plot_pixels()

    def _axis_height(self) -> int:
        """The height under the plot: the detection lane, the time labels, and the scrollbar with the zoom buttons."""
        return _LANE_GAP + _LANE_HEIGHT + self.fontMetrics().height() + self._bottom_bar.sizeHint().height()

    def _lane_rect(self, plot: QRectF) -> QRectF:
        return QRectF(plot.left(), plot.bottom() + _LANE_GAP, plot.width(), _LANE_HEIGHT)

    def _plot_rect(self) -> QRectF:
        left = self.fontMetrics().horizontalAdvance("kHz") + 2 * _TICK_LENGTH
        return QRectF(self.rect()).adjusted(left, 0, 0, -self._axis_height())

    def _x_of(self, seconds: float, plot: QRectF) -> float:
        return plot.left() + (seconds - self._view.start_s) / self._view.span_s * plot.width()

    def _time_at(self, x: float) -> float:
        plot = self._plot_rect()
        seconds = self._view.start_s + (x - plot.left()) / max(1.0, plot.width()) * self._view.span_s
        return min(max(seconds, 0.0), self._view.total_s)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        plot = self._plot_rect()
        height = self._bottom_bar.sizeHint().height()
        self._bottom_bar.setGeometry(int(plot.left()), self.height() - height, int(plot.width()), height)
        self._source.request_detail(self._view, self._pixel_s())

    def event(self, event: QEvent) -> bool:
        if isinstance(event, QNativeGestureEvent) and self._view.span_s:
            # The trackpad's pinch, and its two finger double tap macOS calls smart zoom
            if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                self._view.zoom(1 + event.value(), self._time_at(event.position().x()))
                self._view_changed()
                return True
            if event.gestureType() == Qt.NativeGestureType.SmartZoomNativeGesture:
                self._toggle_zoom()
                return True
        return super().event(event)

    def wheelEvent(self, event) -> None:
        event.accept()
        if not self._view.span_s:
            return
        # Ctrl is Cmd on macOS
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            notches = event.angleDelta().y() / 120
            self._view.zoom(_WHEEL_ZOOM_STEP**notches, self._time_at(event.position().x()))
        else:
            pixels = event.pixelDelta()
            delta = QPointF(pixels) if not pixels.isNull() else QPointF(event.angleDelta()) / 120 * _WHEEL_PAN_STEP
            # A plain wheel scrolls vertically, which pans too, as the view has no other axis
            dx = delta.x() if abs(delta.x()) > abs(delta.y()) else delta.y()
            self._view.pan_to(self._view.start_s - dx * self._view.span_s / max(1.0, self._plot_rect().width()))
        self._view_changed()

    def _toggle_zoom(self) -> None:
        if self._view.zoomed:
            self.show_whole_file()
        else:
            self.show_detection()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._view.span_s:
            self._dragging = True
            self._move_marker(event.position().x())

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self._move_marker(event.position().x())
            return
        if self._view.span_s:
            seconds = self._time_at(event.position().x())
            # The primary detection is drawn on top, so it wins where a context detection overlaps it
            for region in (self._detection, *self._context_detections):
                if region.label and region.start_s <= seconds <= region.end_s:
                    QToolTip.showText(event.globalPosition().toPoint(), region.label, self)
                    return
        QToolTip.hideText()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._move_marker(event.position().x())
            self.seekTo.emit(self._position_s)

    def _move_marker(self, x: float) -> None:
        self._position_s = self._time_at(x)
        self.update()
        if self._dragging:
            self.seeking.emit(self._position_s)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        source = self._source
        tiles = source.tiles
        if tiles is None or not self._view.span_s:
            painter.setPen(_ERROR_TEXT_COLOR)
            if source.error:
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, f"Cannot load audio: {source.error}")
            elif source.loading:
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Loading spectrogram…")
            painter.end()
            return
        plot = self._plot_rect()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        tile = tiles.best(self._view, self._pixel_s())
        if tile is not None:
            self._draw_tile(painter, plot, tile)

        # Only what reaches into the repainted area, so a moving marker repaints its strip without the rest
        dirty = QRectF(event.rect())
        # A pixel either side catches the marks too short to show, which are drawn a pixel wide
        start_s, end_s = self._time_at(dirty.left() - 1), self._time_at(dirty.right() + 1)
        marks = [mark for mark in self._marks if mark.end_s >= start_s and mark.start_s <= end_s]
        painter.setClipRect(plot)
        for mark in marks:
            self._fill_span(painter, plot, mark, mark.faint())
        x = self._x_of(self._position_s, plot)
        painter.setPen(QPen(_CURSOR_COLOR, _CURSOR_WIDTH))
        painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.setClipping(False)

        if not plot.contains(dirty):
            self._draw_lane(painter, plot, marks)
            self._draw_axes(painter, plot, tiles.info.max_hz / 1000)
        painter.end()

    def _draw_tile(self, painter: QPainter, plot: QRectF, tile: Tile) -> None:
        """Draws the part of the tile in view, so QPainter never scales the whole image."""
        start_s, end_s = max(self._view.start_s, tile.start_s), min(self._view.end_s, tile.end_s)
        if end_s <= start_s:
            return
        columns_per_s = tile.image.width() / (tile.end_s - tile.start_s)
        source = QRectF((start_s - tile.start_s) * columns_per_s, 0, (end_s - start_s) * columns_per_s, tile.image.height())
        target = QRectF(QPointF(self._x_of(start_s, plot), plot.top()), QPointF(self._x_of(end_s, plot), plot.bottom()))
        painter.drawImage(target, tile.image, source)

    def _fill_span(self, painter: QPainter, rect: QRectF, mark: Mark, color: QColor) -> None:
        """Fills the time of mark across the height of rect, at least one pixel wide."""
        x1, x2 = self._x_of(mark.start_s, rect), self._x_of(mark.end_s, rect)
        painter.fillRect(QRectF(x1, rect.top(), max(1.0, x2 - x1), rect.height()), color)

    def _draw_lane(self, painter: QPainter, plot: QRectF, marks: list[Mark]) -> None:
        """Draws each detection as a bar under the plot, later marks over earlier ones."""
        lane = self._lane_rect(plot)
        # No background of its own, so only the detections stand out
        background = self.palette().color(QPalette.ColorRole.Window)
        painter.setClipRect(lane)
        for mark in marks:
            self._fill_span(painter, lane, mark, mark.blended(background))
        painter.setClipping(False)

    def _draw_axes(self, painter: QPainter, plot: QRectF, max_khz: float) -> None:
        metrics = self.fontMetrics()
        text_h = metrics.height()
        painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        center = Qt.AlignmentFlag.AlignCenter

        khz_ticks, _ = _ticks(0, max_khz, int(plot.height() // (2 * text_h)), _FREQ_STEPS_KHZ)
        for khz in khz_ticks:
            y = plot.bottom() - khz / max_khz * plot.height()
            painter.drawLine(QPointF(plot.left() - _TICK_LENGTH, y), QPointF(plot.left(), y))
            # Kept inside the plot's height, so the top label is not cut off
            label_y = min(max(y - text_h / 2, plot.top()), plot.bottom() - text_h)
            label = QRectF(0, label_y, plot.left() - _TICK_LENGTH - 1, text_h)
            painter.drawText(label, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{khz:g}")
        axis_y = self._lane_rect(plot).bottom()
        painter.drawText(QRectF(0, axis_y, plot.left(), text_h), center, "kHz")

        label_w = metrics.horizontalAdvance("00:00.0") + 2 * text_h
        view = self._view
        time_ticks, step = _ticks(view.start_s, view.end_s, int(plot.width() // label_w), _TIME_STEPS_S)
        for seconds in time_ticks:
            x = self._x_of(seconds, plot)
            painter.drawLine(QPointF(x, axis_y), QPointF(x, axis_y + text_h))
            # Right of its tick, so the tick never runs through it and the first label stays inside
            label = QRectF(x + _TICK_LENGTH, axis_y, label_w, text_h)
            painter.drawText(label, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, _format_time(seconds, step))
