"""Spectrogram images of a recording, rendered off the GUI thread.

A recording gets overview levels once: its whole length at up to
OVERVIEW_COLUMNS STFT columns, then halved level by level for zoomed-out
views. A zoom past the levels' resolution asks for a detail tile of just
the visible time. A recording long enough to need pooling first gets a
preview, the detection's area as a detail tile, so the widget shows it
within milliseconds while the levels take seconds. Both read the audio in
chunks, so an hour-long recording never sits in memory whole, and both
max-pool STFT columns, so a call much shorter than a pixel still shows.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtGui import QImage

from ...infrastructure import audio_io
from .time_view import TimeView

if TYPE_CHECKING:
    from scipy.signal import ShortTimeFFT

log = logging.getLogger(__name__)

# STFT hop in frames. The Hann window spans two hops, so column j covers frames (j - 1) * HOP to (j + 1) * HOP.
HOP = 512
# The widest overview level. A longer recording is max-pooled down to it.
OVERVIEW_COLUMNS = 8192
# The narrowest overview level
_MIN_LEVEL_COLUMNS = 256
# STFT columns computed per audio read, which bounds the memory a long recording takes
_CHUNK_COLUMNS = 8192
# The colormap spans these levels relative to a full-scale sine, which suit field recorders' noise floors and calls.
# A fixed scale colors a preview the same as the overview read after it, and every recording alike.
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


@dataclasses.dataclass(frozen=True)
class Tile:
    """A spectrogram image of start_s to end_s, with low frequencies at the bottom."""

    image: QImage
    start_s: float
    end_s: float

    @property
    def column_s(self) -> float:
        return (self.end_s - self.start_s) / self.image.width()

    def covers(self, start_s: float, end_s: float) -> bool:
        return self.start_s <= start_s and end_s <= self.end_s


@dataclasses.dataclass(frozen=True)
class RecordingInfo:
    """What the widget knows of a recording before any tile of it."""

    total_s: float
    # One STFT hop, the finest column a detail tile can have
    hop_s: float
    max_hz: float


@dataclasses.dataclass(frozen=True)
class OpenRequest:
    """A recording to open, which the widget will show at start_s to end_s on a plot width_px device pixels wide."""

    path: str
    seq: int  # monotonic counter, stale results are dropped by the SpectrogramSource
    start_s: float
    end_s: float
    width_px: float


@dataclasses.dataclass(frozen=True)
class DetailRequest:
    """start_s to end_s of the recording opened with seq, at about column_s per column."""

    seq: int
    start_s: float
    end_s: float
    column_s: float


class _Superseded(Exception):
    """A newer recording was asked for while this one was read."""


def spectrum_db(
    path: Path, sft: ShortTimeFFT, j0: int, j1: int, factor: int, between_chunks: Callable[[], None] = lambda: None
) -> np.ndarray:
    """Power in dB of STFT columns j0 to j1, max-pooled over each factor columns.

    j1 - j0 must be a multiple of factor. The result equals a slice of the
    whole file's STFT, as each chunk reads the hop either side its windows need.
    Calls between_chunks before each chunk, which may raise to stop the read.
    """
    step = factor * max(1, _CHUNK_COLUMNS // factor)
    pooled = []
    for c0 in range(j0, j1, step):
        between_chunks()
        c1 = min(c0 + step, j1)
        first = max(0, c0 - 1)
        data, _ = audio_io.read(path, dtype="float32", start=first * HOP, stop=(c1 + 1) * HOP)
        if data.ndim > 1:
            data = data.mean(axis=1)
        # Past the end of the file the STFT of the whole file sees zeros too
        data = np.pad(data, (0, (c1 + 1 - first) * HOP - len(data)))
        power = sft.spectrogram(data, p0=c0 - first, p1=c1 - first)
        pooled.append(power.reshape(len(power), -1, factor).max(axis=2))
    return 10.0 * np.log10(np.concatenate(pooled, axis=1) + 1e-10)


def halve(indices: np.ndarray) -> np.ndarray:
    """Max-pools pairs of columns, repeating the last column of an odd count."""
    if indices.shape[1] % 2:
        indices = np.concatenate([indices, indices[:, -1:]], axis=1)
    return indices.reshape(len(indices), -1, 2).max(axis=2)


@dataclasses.dataclass(frozen=True)
class _Recording:
    """A recording's STFT, rendered into tiles. Plain Python, the renderer only runs it on its thread."""

    path: Path
    sft: ShortTimeFFT
    columns: int
    # The level the colormap's top color stands for
    top_db: float
    info: RecordingInfo

    @classmethod
    def open(cls, path: Path) -> _Recording:
        info = audio_io.info(path)
        # Imported on the first render, as scipy.signal is most of the
        # app's import time and its many extension files slow a cold start
        from scipy.signal import ShortTimeFFT
        from scipy.signal.windows import hann

        sft = ShortTimeFFT(hann(2 * HOP), hop=HOP, fs=info.samplerate)
        # A sine of amplitude 1 puts half the window's sum into the magnitude of its bin
        top_db = 10.0 * math.log10((sft.win.sum() / 2) ** 2) + _TOP_DBFS
        recording_info = RecordingInfo(info.duration, HOP / info.samplerate, info.samplerate / 2)
        return cls(path, sft, sft.p_max(info.frames), top_db, recording_info)

    @property
    def needs_preview(self) -> bool:
        """Whether the overview pools columns, as a recording that long takes seconds to read."""
        return self.columns > OVERVIEW_COLUMNS

    def levels(self, between_chunks: Callable[[], None]) -> tuple[Tile, ...]:
        """The whole recording at up to OVERVIEW_COLUMNS columns, then halved down to _MIN_LEVEL_COLUMNS."""
        factor = math.ceil(self.columns / OVERVIEW_COLUMNS)
        j1 = math.ceil(self.columns / factor) * factor
        indices = self._indices(spectrum_db(self.path, self.sft, 0, j1, factor, between_chunks))
        levels = [self._tile(indices, 0, factor)]
        while indices.shape[1] > _MIN_LEVEL_COLUMNS:
            indices = halve(indices)
            factor *= 2
            levels.append(self._tile(indices, 0, factor))
        return tuple(levels)

    def preview(self, start_s: float, end_s: float, width_px: float) -> Tile:
        """The detail tile of the view the widget opens at, which it would ask for itself."""
        view = TimeView()
        view.reset(self.info.total_s)
        view.show(start_s, end_s)
        return self.detail(view.start_s, view.end_s, view.span_s / width_px)

    def detail(self, start_s: float, end_s: float, column_s: float) -> Tile:
        """start_s to end_s, at about column_s per column but never coarser."""
        hop_s = self.info.hop_s
        factor = max(1, int(column_s / hop_s))
        j0 = max(0, math.floor(start_s / hop_s))
        # One more column, as column j is centered on j * hop_s and so reaches half a column past it
        j1 = min(math.ceil(end_s / hop_s) + 1, self.columns)
        j1 = j0 + math.ceil((j1 - j0) / factor) * factor
        return self._tile(self._indices(spectrum_db(self.path, self.sft, j0, j1, factor)), j0, factor)

    def _indices(self, db: np.ndarray) -> np.ndarray:
        """Colormap indices of db, with top_db at the top."""
        normalized = (db - self.top_db) / _DYNAMIC_RANGE_DB + 1.0
        return (np.clip(normalized, 0.0, 1.0) * 255).astype(np.uint8)

    def _tile(self, indices: np.ndarray, j0: int, factor: int) -> Tile:
        # Frequency rows flip so low frequencies sit at the bottom, as QImage row 0 is at the top.
        # Fancy indexing returns a fresh contiguous array, which QImage needs.
        rgba = _INFERNO_RGBA[indices[::-1]]
        height, width = indices.shape
        image = QImage(rgba.data, width, height, 4 * width, QImage.Format.Format_RGBA8888).copy()
        # Column j is centered on j * hop_s
        hop_s = self.info.hop_s
        return Tile(image, (j0 - 0.5) * hop_s, (j0 + width * factor - 0.5) * hop_s)


class SpectrogramRenderer(QObject):
    """Renders the tiles of one widget's recording on the widget's QThread.

    Emits Tiles holding QImages, which unlike QPixmaps may be made off the
    GUI thread. Opening a recording emits, in this order:

      - opened, at once for a short recording, else with the preview ready
      - detail_ready with the preview, for a long recording only
      - levels_ready

    A detail asked for while the levels are read is rendered between their
    chunks, so a view the preview does not cover waits for one chunk, not
    for the whole recording.

    Detail requests must name the recording opened last. The GUI thread
    sets latest_seq before it asks for a recording, so an open or detail of
    an older one stops early. A plain int attribute is safe to share, as the
    GIL makes its reads and writes atomic.
    """

    opened = Signal(object, int)  # (RecordingInfo, seq)
    levels_ready = Signal(object, int)  # (tuple[Tile, ...], seq)
    detail_ready = Signal(object, int)  # (Tile, seq)
    failed = Signal(str, int)  # (error_msg, seq)
    # Queued to the renderer's thread when emitted from another, so it runs once that thread is free
    _detail_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._recording: _Recording | None = None
        self.latest_seq = 0
        # Written by the GUI thread and taken by this one, which may be inside the levels' read
        self._detail_lock = threading.Lock()
        self._detail_request: DetailRequest | None = None
        self._detail_requested.connect(self._render_detail)

    def request_detail(self, req: DetailRequest) -> None:
        """Asks for a detail tile from any thread. It answers with detail_ready or failed."""
        with self._detail_lock:
            self._detail_request = req
        self._detail_requested.emit()

    @Slot(object)
    def open_recording(self, req: OpenRequest) -> None:
        def between_chunks() -> None:
            if req.seq < self.latest_seq:
                raise _Superseded
            self._render_detail()

        if req.seq < self.latest_seq:
            return
        try:
            t0 = time.perf_counter()
            recording = _Recording.open(Path(req.path))
            self._recording = recording
            preview = recording.preview(req.start_s, req.end_s, req.width_px) if recording.needs_preview else None
            self.opened.emit(recording.info, req.seq)
            if preview is not None:
                self.detail_ready.emit(preview, req.seq)
            levels = recording.levels(between_chunks)
            log.debug("spectrogram overview of %s: %.0f ms", recording.path.name, (time.perf_counter() - t0) * 1e3)
            self.levels_ready.emit(levels, req.seq)
        except _Superseded:
            pass
        except Exception as e:
            log.exception("Failed to render spectrogram for %s", req.path)
            self.failed.emit(str(e), req.seq)

    @Slot()
    def _render_detail(self) -> None:
        with self._detail_lock:
            req, self._detail_request = self._detail_request, None
        # None once a read of the levels has rendered it
        if req is None or req.seq < self.latest_seq:
            return
        recording = self._recording
        # The source asks for a detail only once req.seq has opened, and a newer open raises latest_seq past it
        assert recording is not None, "opened comes first"
        try:
            self.detail_ready.emit(recording.detail(req.start_s, req.end_s, req.column_s), req.seq)
        except Exception as e:
            log.exception("Failed to render spectrogram detail for %s", recording.path)
            self.failed.emit(str(e), req.seq)
