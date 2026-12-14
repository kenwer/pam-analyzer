"""The visible time range of a recording, zoomed and panned on its time axis only."""

# The shortest span a zoom shows. Closer in, the STFT has fewer columns than a narrow widget has pixels.
MIN_SPAN_S = 0.5


class TimeView:
    """A window of span_s seconds from start_s, kept within 0 to total_s.

    Plain Python, so the zoom arithmetic is tested without Qt. A zoom keeps
    the time under its anchor in place, like detectorist's ViewTransform does
    on both axes.
    """

    def __init__(self) -> None:
        self.total_s = 0.0
        self.start_s = 0.0
        self.span_s = 0.0

    @property
    def end_s(self) -> float:
        return self.start_s + self.span_s

    @property
    def zoomed(self) -> bool:
        return self.span_s < self.total_s

    def reset(self, total_s: float) -> None:
        """Takes a recording of total_s seconds, shown whole."""
        self.total_s = total_s
        self.show(0.0, total_s)

    def show(self, start_s: float, end_s: float) -> None:
        """Shows start_s to end_s, widened to MIN_SPAN_S about its center and clamped to the recording."""
        self.span_s = min(max(end_s - start_s, MIN_SPAN_S), self.total_s)
        self.pan_to((start_s + end_s - self.span_s) / 2)

    def zoom(self, factor: float, anchor_s: float) -> None:
        """Shows factor times less time, keeping anchor_s where it is."""
        if not self.span_s:
            return
        span_s = min(max(self.span_s / factor, MIN_SPAN_S), self.total_s)
        start_s = anchor_s - (anchor_s - self.start_s) * span_s / self.span_s
        self.span_s = span_s
        self.pan_to(start_s)

    def pan_to(self, start_s: float) -> None:
        self.start_s = min(max(start_s, 0.0), self.total_s - self.span_s)
