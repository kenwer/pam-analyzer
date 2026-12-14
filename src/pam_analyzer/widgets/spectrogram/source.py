"""The tiles of the recording a spectrogram widget shows, rendered on a thread of their own."""

from __future__ import annotations

import functools
import sys

from PySide6.QtCore import QObject, QThread, Signal, Slot

from .render import DetailRequest, OpenRequest, RecordingInfo, SpectrogramRenderer, Tile
from .tile_set import TileSet
from .time_view import TimeView


def _stop_render_thread(thread: QThread, renderer: SpectrogramRenderer) -> None:
    """Stop a render thread without holding a reference to its source.

    Runs from the source's destroyed signal, so it takes the thread and
    renderer as arguments. A bound method would keep the source alive past
    its own destruction. Superseding every recording ends a read of the
    levels at its next chunk, so closing never waits for the whole read.
    """
    renderer.latest_seq = sys.maxsize
    thread.quit()
    thread.wait()


class SpectrogramSource(QObject):
    """Owns the render thread, its SpectrogramRenderer and the TileSet of the open recording.

    open() replaces the recording, request_detail() asks for a finer tile
    when the view needs one. Results of a recording opened before the
    latest are dropped here, so the widget sees only those of the open one.
    """

    opened = Signal(object)  # RecordingInfo, with tiles set and still empty
    changed = Signal()  # a tile arrived
    # The open, or a detail, failed. Apart from changed, so an answer to it never asks for the failing detail again.
    failed = Signal()

    # Routed to the renderer via a QueuedConnection (cross-thread)
    _request_open = Signal(object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        # None until the renderer has opened the recording
        self.tiles: TileSet | None = None
        self.error: str | None = None
        self._seq = 0  # incremented per recording
        self._detail_pending = False

        self._renderer = SpectrogramRenderer()
        # Parented, so it is never owned by Python. PySide's atexit hook deletes
        # Python-owned QObjects in no fixed order and could delete it while running.
        self._thread = QThread(self)
        self._renderer.moveToThread(self._thread)
        self._request_open.connect(self._renderer.open_recording)
        self._renderer.opened.connect(self._on_opened)
        self._renderer.levels_ready.connect(self._on_levels_ready)
        self._renderer.detail_ready.connect(self._on_detail_ready)
        self._renderer.failed.connect(self._on_failed)
        self._thread.finished.connect(self._renderer.deleteLater)
        self._thread.start()
        self.destroyed.connect(functools.partial(_stop_render_thread, self._thread, self._renderer))

    @property
    def loading(self) -> bool:
        return self._seq > 0 and self.tiles is None and self.error is None

    def open(self, path: str, start_s: float, end_s: float, width_px: float) -> None:
        """Opens path, to be shown at start_s to end_s on a plot width_px device pixels wide."""
        self._seq += 1
        self._renderer.latest_seq = self._seq
        self.tiles = None
        self.error = None
        self._detail_pending = False
        self._request_open.emit(OpenRequest(path, self._seq, start_s, end_s, width_px))

    def request_detail(self, view: TimeView, pixel_s: float) -> None:
        """Asks for a detail tile when no tile suits the view, one request at a time."""
        tiles = self.tiles
        if tiles is None or self._detail_pending or not tiles.needs_detail(view, pixel_s):
            return
        self._detail_pending = True
        # A view wide on either side, so a pan rarely runs off the tile
        start_s, end_s = view.start_s - view.span_s, view.end_s + view.span_s
        self._renderer.request_detail(DetailRequest(self._seq, start_s, end_s, pixel_s))

    @Slot(object, int)
    def _on_opened(self, info: RecordingInfo, seq: int) -> None:
        if seq == self._seq:
            self.tiles = TileSet(info)
            self.opened.emit(info)

    @Slot(object, int)
    def _on_levels_ready(self, levels: tuple[Tile, ...], seq: int) -> None:
        if seq == self._seq:
            assert self.tiles is not None, "opened comes first"
            self.tiles.levels = levels
            self.changed.emit()

    @Slot(object, int)
    def _on_detail_ready(self, tile: Tile, seq: int) -> None:
        if seq == self._seq:
            assert self.tiles is not None, "opened comes first"
            self.tiles.detail = tile
            self._detail_pending = False
            self.changed.emit()

    @Slot(str, int)
    def _on_failed(self, error_msg: str, seq: int) -> None:
        if seq == self._seq:
            self._detail_pending = False
            if self.tiles is None:
                self.error = error_msg
            self.failed.emit()
