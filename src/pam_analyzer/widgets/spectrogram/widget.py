from __future__ import annotations

import dataclasses
import functools
import logging
import math
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from PySide6.QtCore import QObject, QRect, Qt, QThread, Signal, Slot
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QToolTip, QWidget

from ...infrastructure import audio_io

if TYPE_CHECKING:
    from scipy.signal import ShortTimeFFT

log = logging.getLogger(__name__)

# Yellow overlay drawn over the primary detection window.
_CURRENT_REGION_COLOR = QColor(200, 200, 0, 50)
# Magenta overlay drawn over other detections from the same file.
_CONTEXT_REGION_COLOR = QColor(150, 0, 150, 50)
# White vertical line marking the current playback position.
_CURSOR_COLOR = QColor(255, 255, 255, 220)
# Greyed-out text shown when audio loading fails.
_ERROR_TEXT_COLOR = QColor("#888")

# The colormap spans these levels relative to a full-scale sine, which suit field recorders' noise floors and calls.
# A fixed scale colors every recording alike.
_TOP_DBFS = -20.0
_DYNAMIC_RANGE_DB = 70.0

# Inferno colormap as a 256-entry RGBA lookup table.
# Generated via `matplotlib.cm.inferno(np.linspace(0, 1, 256))` so we don't pull a ~30MB matplotlib dependency for one constant.
_INFERNO_RGBA = np.frombuffer(
    bytes.fromhex(
        "000003ff000004ff000006ff010007ff010109ff01010bff02010eff020210ff030212ff040314ff040316ff050418ff06041bff07051dff08061fff090621ff0a0723ff0b0726ff0d0828ff0e082aff0f092dff10092fff120a32ff130a34ff140b36ff160b39ff170b3bff190b3eff1a0b40ff1c0c43ff1d0c45ff1f0c47ff200c4aff220b4cff240b4eff260b50ff270b52ff290b54ff2b0a56ff2d0a58ff2e0a5aff300a5cff32095dff34095fff350960ff370961ff390962ff3b0964ff3c0965ff3e0966ff400966ff410967ff430a68ff450a69ff460a69ff480b6aff4a0b6aff4b0c6bff4d0c6bff4f0d6cff500d6cff520e6cff530e6dff550f6dff570f6dff58106dff5a116dff5b116eff5d126eff5f126eff60136eff62146eff63146eff65156eff66156eff68166eff6a176eff6b176eff6d186eff6e186eff70196eff72196dff731a6dff751b6dff761b6dff781c6dff7a1c6dff7b1d6cff7d1d6cff7e1e6cff801f6bff811f6bff83206bff85206aff86216aff88216aff892269ff8b2269ff8d2369ff8e2468ff902468ff912567ff932567ff952666ff962666ff982765ff992864ff9b2864ff9c2963ff9e2963ffa02a62ffa12b61ffa32b61ffa42c60ffa62c5fffa72d5fffa92e5effab2e5dffac2f5cffae305bffaf315bffb1315affb23259ffb43358ffb53357ffb73456ffb83556ffba3655ffbb3754ffbd3753ffbe3852ffbf3951ffc13a50ffc23b4fffc43c4effc53d4dffc73e4cffc83e4bffc93f4affcb4049ffcc4148ffcd4247ffcf4446ffd04544ffd14643ffd24742ffd44841ffd54940ffd64a3fffd74b3effd94d3dffda4e3bffdb4f3affdc5039ffdd5238ffde5337ffdf5436ffe05634ffe25733ffe35832ffe45a31ffe55b30ffe65c2effe65e2dffe75f2cffe8612bffe9622affea6428ffeb6527ffec6726ffed6825ffed6a23ffee6c22ffef6d21fff06f1ffff0701efff1721dfff2741cfff2751afff37719fff37918fff47a16fff57c15fff57e14fff68012fff68111fff78310fff7850efff8870dfff8880cfff88a0bfff98c09fff98e08fff99008fffa9107fffa9306fffa9506fffa9706fffb9906fffb9b06fffb9d06fffb9e07fffba007fffba208fffba40afffba60bfffba80dfffbaa0efffbac10fffbae12fffbb014fffbb116fffbb318fffbb51afffbb71cfffbb91efffabb21fffabd23fffabf25fffac128fff9c32afff9c52cfff9c72ffff8c931fff8cb34fff8cd37fff7cf3afff7d13cfff6d33ffff6d542fff5d745fff5d948fff4db4bfff4dc4ffff3de52fff3e056fff3e259fff2e45dfff2e660fff1e864fff1e968fff1eb6cfff1ed70fff1ee74fff1f079fff1f27dfff2f381fff2f485fff3f689fff4f78dfff5f891fff6fa95fff7fb99fff9fc9dfffafda0fffcfea4ff"
    ),
    dtype=np.uint8,
).reshape(256, 4)


@dataclasses.dataclass
class _RenderSpectroRequest:
    path: str
    seq: int  # monotonic counter; stale results are dropped by the widget


class _RenderSpectroWorker(QObject):
    """Runs spectrogram computation on a background QThread.

    Emits ready() with the raw RGBA numpy array (not a QPixmap — Qt forbids
    creating QPixmap outside the GUI thread). The widget converts to QPixmap
    on receipt in the main thread.
    """

    ready = Signal(object, float, int)   # (rgba: np.ndarray, total_s, seq)
    failed = Signal(str, int)            # (error_msg, seq)

    def __init__(self) -> None:
        super().__init__()
        self._sft: ShortTimeFFT | None = None
        self._sft_sr: int = 0

    @Slot(object)
    def process(self, req: _RenderSpectroRequest) -> None:
        try:
            t0 = time.perf_counter()
            data, sr = audio_io.read(Path(req.path), dtype="float32")
            if data.ndim > 1:
                data = data.mean(axis=1)
            total_s = len(data) / sr
            t1 = time.perf_counter()

            if self._sft is None or self._sft_sr != sr:
                # Imported on the first render, as scipy.signal is most of the
                # app's import time and its many extension files slow a cold start
                from scipy.signal import ShortTimeFFT
                from scipy.signal.windows import hann

                self._sft = ShortTimeFFT(hann(1024), hop=512, fs=sr)
                self._sft_sr = sr
            Sx_db = 10.0 * np.log10(self._sft.spectrogram(data) + 1e-10)
            t2 = time.perf_counter()

            # A sine of amplitude 1 puts half the window's sum into the magnitude of its bin
            top_db = 10.0 * math.log10((self._sft.win.sum() / 2) ** 2) + _TOP_DBFS
            normalized = np.clip((Sx_db - top_db) / _DYNAMIC_RANGE_DB + 1.0, 0.0, 1.0)
            # Flip frequency rows in indices before LUT lookup so low
            # frequencies sit at the bottom (QImage row 0 is at the top).
            # Fancy indexing always returns a fresh contiguous array, so no
            # ascontiguousarray copy is needed.
            indices = (normalized * 255).astype(np.uint8)
            rgba = _INFERNO_RGBA[indices[::-1]]
            t3 = time.perf_counter()

            log.debug(
                "spectrogram stages ms — read: %.1f  fft: %.1f  lut: %.1f  total: %.1f",
                (t1 - t0) * 1e3,
                (t2 - t1) * 1e3,
                (t3 - t2) * 1e3,
                (t3 - t0) * 1e3,
            )
            self.ready.emit(rgba, total_s, req.seq)
        except Exception as e:
            log.exception("Failed to render spectrogram for %s", req.path)
            self.failed.emit(str(e), req.seq)


def _stop_render_thread(thread: QThread) -> None:
    """Stop a render thread without holding a reference to its widget.

    Runs from the widget's destroyed signal, so it takes the thread as an
    argument. A bound method would keep the widget alive past its own
    destruction.
    """
    thread.quit()
    thread.wait()


class SpectrogramWidget(QWidget):
    """Static spectrogram image with a draggable playback position marker.

    Renders the full audio file as a spectrogram (scipy ShortTimeFFT to inferno
    colormap to QPixmap). Overlays:
      - yellow region: the primary detection window
      - magenta regions: other detections from the same filtered dataset
      - white vertical line: current playback position (updated via set_position)

    Clicking or dragging moves the marker visually; seekTo is emitted on release
    so the caller can seek the media player.
    """

    seekTo = Signal(float)   # ratio 0..1, emitted on mouse release or click
    seeking = Signal(float)  # ratio 0..1, emitted continuously while dragging

    # Routed to _RenderSpectroWorker.process via a QueuedConnection (cross-thread).
    _request_render = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._error: str | None = None
        self._position_ratio: float = 0.0
        self._detect_start_s: float = 0.0
        self._detect_end_s: float = 0.0
        self._dragging = False
        self._detect_label: str = ""
        self._total_s: float = 0.0
        # (start_s, end_s, label) for other detections in the same file
        self._context_detections: list[tuple[float, float, str]] = []
        self._audio_path: str = ""
        self._render_seq: int = 0  # incremented per request; stale responses are discarded

        self._worker = _RenderSpectroWorker()
        # Parented, so it is never owned by Python. PySide's atexit hook deletes
        # Python-owned QObjects in no fixed order and could delete it while running.
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._request_render.connect(self._worker.process)
        self._worker.ready.connect(self._on_render_ready)
        self._worker.failed.connect(self._on_render_failed)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()
        self.destroyed.connect(functools.partial(_stop_render_thread, self._thread))

        self.setMinimumHeight(30)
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
        self._audio_path = file_path
        self._position_ratio = 0.0
        self._pixmap = None
        self._error = None
        self._total_s = 0.0
        self._detect_label = detection_label
        self._detect_start_s = detection_start_s
        self._detect_end_s = detection_end_s
        self._context_detections = list(context_detections or [])
        self.update()  # immediately repaint as blank while computing
        self._submit_render()

    def _submit_render(self) -> None:
        self._render_seq += 1
        self._request_render.emit(_RenderSpectroRequest(self._audio_path, self._render_seq))

    @Slot(object, float, int)
    def _on_render_ready(self, rgba: np.ndarray, total_s: float, seq: int) -> None:
        if seq != self._render_seq:
            return  # superseded by a newer request
        h, w = rgba.shape[:2]
        self._pixmap = QPixmap.fromImage(QImage(rgba.data, w, h, QImage.Format.Format_RGBA8888).copy())
        self._total_s = total_s
        self.update()

    @Slot(str, int)
    def _on_render_failed(self, error_msg: str, seq: int) -> None:
        if seq != self._render_seq:
            return
        self._error = error_msg
        self.update()

    def set_position(self, pos_ms: int, total_ms: int) -> None:
        if total_ms > 0 and not self._dragging:
            self._position_ratio = max(0.0, min(1.0, pos_ms / total_ms))
            self.update()

    def set_detection(
        self,
        detection_start_s: float,
        detection_end_s: float,
        *,
        detection_label: str = "",
        context_detections: list[tuple[float, float, str]] | None = None,
    ) -> None:
        """Update detection window and context overlays without reloading the spectrogram image."""
        self._detect_start_s = detection_start_s
        self._detect_end_s = detection_end_s
        self._detect_label = detection_label
        self._context_detections = list(context_detections or [])
        self._position_ratio = 0.0
        self.update()

    def update_context_detections(self, context_detections: list[tuple[float, float, str]]) -> None:
        self._context_detections = list(context_detections)
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._move_marker(event.position().x())

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self._move_marker(event.position().x())
            return
        if self._pixmap is not None and self.width() > 0 and self._total_s > 0:
            seconds = (event.position().x() / self.width()) * self._total_s
            for start_s, end_s, label in self._regions_at_cursor_priority():
                if label and start_s <= seconds <= end_s:
                    QToolTip.showText(event.globalPosition().toPoint(), label, self)
                    return
        QToolTip.hideText()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._move_marker(event.position().x())
            self.seekTo.emit(self._position_ratio)

    def _move_marker(self, x: float) -> None:
        self._position_ratio = max(0.0, min(1.0, x / self.width()))
        self.update()
        if self._dragging:
            self.seeking.emit(self._position_ratio)

    def _regions_at_cursor_priority(self) -> Iterator[tuple[float, float, str]]:
        """Yield detection regions in front-to-back order for hit-testing.

        The primary detection is drawn on top of context detections, so it
        wins ties when a context window overlaps it.
        """
        yield self._detect_start_s, self._detect_end_s, self._detect_label
        yield from self._context_detections

    def paintEvent(self, _event) -> None:
        if self._pixmap is None:
            painter = QPainter(self)
            painter.setPen(_ERROR_TEXT_COLOR)
            if self._error:
                text = f"Cannot load audio: {self._error}"
            elif self._audio_path:
                text = "Loading spectrogram…"
            else:
                text = ""
            if text:
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, text)
            painter.end()
            return
        painter = QPainter(self)
        painter.drawPixmap(self.rect(), self._pixmap)
        w, h = self.width(), self.height()

        def x_of(seconds: float) -> int:
            return int(seconds / self._total_s * w) if self._total_s > 0 else 0

        # Other detections in this file
        for start_s, end_s, _ in self._context_detections:
            x1, x2 = x_of(start_s), x_of(end_s)
            painter.fillRect(QRect(x1, 0, max(1, x2 - x1), h), _CONTEXT_REGION_COLOR)
        # Current detection region
        x1, x2 = x_of(self._detect_start_s), x_of(self._detect_end_s)
        painter.fillRect(QRect(x1, 0, max(1, x2 - x1), h), _CURRENT_REGION_COLOR)
        # Playback marker
        x = int(self._position_ratio * w)
        painter.setPen(QPen(_CURSOR_COLOR, 2))
        painter.drawLine(x, 0, x, h)
        painter.end()
