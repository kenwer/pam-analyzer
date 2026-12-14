"""The spectrogram tiles a widget holds of one recording, and which of them suits a view."""

import math

from .render import RecordingInfo, Tile
from .time_view import TimeView

# Before the levels, the widest view, as a fraction of the recording, that a detail tile is read for.
# A wider one would read much of what the levels are reading.
_EARLY_DETAIL_SPAN = 0.1


class TileSet:
    """The overview levels and the latest detail tile of one recording.

    Plain Python like TimeView, so the choice of tile is tested without
    painting. A tile suits a view at one to two columns per device pixel.
    Finer, QPainter's scaling would sample its columns and could drop a
    short call, where the tiles max-pool them.
    """

    def __init__(self, info: RecordingInfo) -> None:
        self.info = info
        # The finest first, each covering the whole recording. Empty until rendered.
        self.levels: tuple[Tile, ...] = ()
        # Around the view it was asked for, usually finer than the levels. A preview is one too.
        self.detail: Tile | None = None

    def best(self, view: TimeView, pixel_s: float) -> Tile | None:
        """The coarsest tile covering the view with a column per device pixel, else the finest covering it.

        Before the levels, it is the preview, which the view may have partly left.
        """
        tiles = [*self.levels, self.detail] if self.detail else self.levels
        covering = sorted((t for t in tiles if t.covers(view.start_s, view.end_s)), key=lambda t: t.column_s)
        fine_enough = [t for t in covering if t.column_s <= pixel_s]
        if fine_enough:
            return fine_enough[-1]
        return covering[0] if covering else self.detail

    def needs_detail(self, view: TimeView, pixel_s: float) -> bool:
        """Whether no tile suits the view, so a detail tile should be rendered.

        Before the levels, only for a short view and once the preview is
        there, as the levels' arrival asks again. The coarsest level suits
        even when too fine, as a coarser tile would read the whole recording
        again. A tile of one hop per column suits even when too coarse, as
        there is no finer one.
        """
        if not view.span_s:
            return False
        if not self.levels and (self.detail is None or view.span_s > _EARLY_DETAIL_SPAN * self.info.total_s):
            return False
        best = self.best(view, pixel_s)
        assert best is not None, "the levels or the preview are there"
        if not best.covers(view.start_s, view.end_s):
            return True
        too_fine = best.column_s < pixel_s / 2 and not (self.levels and best is self.levels[-1])
        too_coarse = best.column_s > pixel_s and not math.isclose(best.column_s, self.info.hop_s)
        return too_fine or too_coarse
