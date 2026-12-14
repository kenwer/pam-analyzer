from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np
from PySide6.QtCore import QEvent, QPointF, QRectF, QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import QColor, QNativeGestureEvent, QPainter, QPalette, QPen
from PySide6.QtWidgets import QScrollBar, QToolTip, QWidget

from .render import RecordingInfo, Tile
from .source import SpectrogramSource
from .time_view import TimeView

# Yellow overlay drawn over the primary detection window.
_CURRENT_REGION_COLOR = QColor(200, 200, 0, 50)
# Magenta overlay drawn over other detections from the same file.
_CONTEXT_REGION_COLOR = QColor(150, 0, 150, 50)
# White vertical line marking the current playback position.
_CURSOR_COLOR = QColor(255, 255, 255, 220)
# Greyed-out text shown when audio loading fails.
_ERROR_TEXT_COLOR = QColor("#888")

# Seconds shown either side of a detection when it is selected
_DETECTION_CONTEXT_S = 5.0
# How much one wheel notch (120 eighths of a degree) zooms in, as in detectorist
_WHEEL_ZOOM_STEP = 1.25
# How far one wheel notch pans, in pixels, for a mouse wheel that reports no pixel delta
_WHEEL_PAN_STEP = 40.0
# Tick spacings, so labels fall on round times and frequencies
_TIME_STEPS_S = (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800)
_FREQ_STEPS_KHZ = (0.5, 1, 2, 5, 10, 20, 50)
_TICK_LENGTH = 3


class Region(NamedTuple):
    """The time of a detection, with the label its tooltip shows."""

    start_s: float
    end_s: float
    label: str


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
    toggles between the whole file and the detection. While playback runs
    out of view, the view pages along with it.

    Overlays:
      - yellow region: the primary detection window
      - magenta regions: other detections from the same filtered dataset
      - white vertical line: current playback position (updated via set_position)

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
        self._detection = Region(0.0, 0.0, "")
        self._context_detections: list[Region] = []

        self._source = SpectrogramSource(self)
        self._source.opened.connect(self._on_opened)
        self._source.changed.connect(self._view_changed)
        self._source.failed.connect(self.update)

        font = self.font()
        font.setPixelSize(10)
        self.setFont(font)
        self._scrollbar = QScrollBar(Qt.Orientation.Horizontal, self)
        self._scrollbar.valueChanged.connect(self._on_scrolled)
        self._sync_scrollbar()

        self.setMinimumHeight(self._axis_height() + 30)
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self.setMouseTracking(True)

    def set_audio(
        self,
        file_path: str,
        detection_start_s: float,
        detection_end_s: float,
        *,
        detection_label: str = "",
        context_detections: list[tuple[float, float, str]] | None = None,
    ) -> None:
        self._view.reset(0.0)
        self._store_detections(Region(detection_start_s, detection_end_s, detection_label), context_detections)
        self._source.open(file_path, *self._detection_window(), self._plot_pixels())
        self._view_changed()  # immediately repaint as blank while computing

    def set_detection(
        self,
        detection_start_s: float,
        detection_end_s: float,
        *,
        detection_label: str = "",
        context_detections: list[tuple[float, float, str]] | None = None,
    ) -> None:
        """Update detection window and context overlays without reloading the spectrogram."""
        self._store_detections(Region(detection_start_s, detection_end_s, detection_label), context_detections)
        self._show_detection()

    def update_context_detections(self, context_detections: list[tuple[float, float, str]]) -> None:
        self._context_detections = [Region(*region) for region in context_detections]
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
            self.update()

    def reveal(self, seconds: float) -> None:
        """Pans seconds into view, a quarter of the way in, unless it is in view already. The zoom stays."""
        view = self._view
        if view.span_s and not view.start_s <= seconds <= view.end_s:
            view.pan_to(seconds - view.span_s / 4)
            self._view_changed()

    def _store_detections(self, detection: Region, context_detections: list[tuple[float, float, str]] | None) -> None:
        self._detection = detection
        self._context_detections = [Region(*region) for region in context_detections or []]
        self._position_s = 0.0

    @Slot(object)
    def _on_opened(self, info: RecordingInfo) -> None:
        self._view.reset(info.total_s)
        self._show_detection()

    def _detection_window(self) -> tuple[float, float]:
        return self._detection.start_s - _DETECTION_CONTEXT_S, self._detection.end_s + _DETECTION_CONTEXT_S

    def _show_detection(self) -> None:
        self._view.show(*self._detection_window())
        self._view_changed()

    @Slot()
    def _view_changed(self) -> None:
        self._sync_scrollbar()
        self._source.request_detail(self._view, self._pixel_s())
        self.update()

    def _sync_scrollbar(self) -> None:
        # Milliseconds, as a scrollbar takes ints
        view = self._view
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
        return self.fontMetrics().height() + self._scrollbar.sizeHint().height()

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
        height = self._scrollbar.sizeHint().height()
        self._scrollbar.setGeometry(int(plot.left()), self.height() - height, int(plot.width()), height)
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
            self._view.reset(self._view.total_s)
            self._view_changed()
        else:
            self._show_detection()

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
            for start_s, end_s, label in (self._detection, *self._context_detections):
                if label and start_s <= seconds <= end_s:
                    QToolTip.showText(event.globalPosition().toPoint(), label, self)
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

    def paintEvent(self, _event) -> None:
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

        painter.setClipRect(plot)
        for region in self._context_detections:
            self._fill_region(painter, plot, region, _CONTEXT_REGION_COLOR)
        self._fill_region(painter, plot, self._detection, _CURRENT_REGION_COLOR)
        x = self._x_of(self._position_s, plot)
        painter.setPen(QPen(_CURSOR_COLOR, 2))
        painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.setClipping(False)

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

    def _fill_region(self, painter: QPainter, plot: QRectF, region: Region, color: QColor) -> None:
        x1, x2 = self._x_of(region.start_s, plot), self._x_of(region.end_s, plot)
        painter.fillRect(QRectF(x1, plot.top(), max(1.0, x2 - x1), plot.height()), color)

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
        painter.drawText(QRectF(0, plot.bottom(), plot.left(), text_h), center, "kHz")

        label_w = metrics.horizontalAdvance("00:00.0") + 2 * text_h
        view = self._view
        time_ticks, step = _ticks(view.start_s, view.end_s, int(plot.width() // label_w), _TIME_STEPS_S)
        for seconds in time_ticks:
            x = self._x_of(seconds, plot)
            painter.drawLine(QPointF(x, plot.bottom()), QPointF(x, plot.bottom() + text_h))
            # Right of its tick, so the tick never runs through it and the first label stays inside
            label = QRectF(x + _TICK_LENGTH, plot.bottom(), label_w, text_h)
            painter.drawText(label, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, _format_time(seconds, step))
