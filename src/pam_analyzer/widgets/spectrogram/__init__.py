"""The spectrogram of a recording, zoomable in time.

widget.SpectrogramWidget is the view: it holds the time in view (a
TimeView), handles input and paints. source.SpectrogramSource owns the
render thread and the tiles of the open recording (a TileSet), which
render.SpectrogramRenderer computes on that thread. A DetectionRegion is
a detection the widget draws.
"""

from .widget import DetectionRegion, SpectrogramWidget

__all__ = ["DetectionRegion", "SpectrogramWidget"]
