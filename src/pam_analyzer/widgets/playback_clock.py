"""The playback marker's position, advancing smoothly between the media player's position reports."""

import time
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal

# One move of the marker per display frame at 60 Hz.
_FRAME_MS = 16
# Past this, a report is a jump (a stall or the end of the media), not jitter, and the clock takes it at once.
# It stays below _CATCH_UP_S, so the speed is always positive and steering never runs the position backwards.
_SNAP_S = 0.5
# A report's error is made up over this long, so a single report never moves the position visibly.
_CATCH_UP_S = 1.0


class PlaybackClock(QObject):
    """Estimates the playback position at any moment from the player's coarse reports.

    QMediaPlayer reports the position every 100 ms, and with the FFmpeg
    backend in steps of one audio buffer (85 ms at 48 kHz). While running,
    the clock moves on its own and emits moved once per display frame. Each
    report then speeds it up or slows it down a little, so it follows the
    reports without jumping to each one. While stopped, it stays where the
    last seek or report put it, so start() never has to ask the player, whose
    position can lag a seek on AVFoundation.
    """

    moved = Signal(float)

    def __init__(self, parent: QObject | None = None, *, now: Callable[[], float] = time.monotonic) -> None:
        super().__init__(parent)
        self._now = now
        self._anchor_s = 0.0
        self._anchor_at_s = 0.0
        self._speed = 1.0
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(_FRAME_MS)
        self._timer.timeout.connect(self._on_frame)

    def position(self) -> float:
        if not self._timer.isActive():
            return self._anchor_s
        return self._anchor_s + (self._now() - self._anchor_at_s) * self._speed

    def start(self) -> None:
        """Runs on from the current position, as when playback starts."""
        if self._timer.isActive():
            return
        self._anchor_at_s = self._now()
        self._speed = 1.0
        self._timer.start()

    def stop(self, position_s: float) -> None:
        """Stops on position_s, as when playback pauses or ends."""
        self._timer.stop()
        self.seek(position_s)

    def seek(self, position_s: float) -> None:
        """Takes position_s as exact, running or not."""
        self._anchor_s = position_s
        self._anchor_at_s = self._now()
        self._speed = 1.0
        self.moved.emit(position_s)

    def report(self, position_s: float) -> None:
        """Steers toward position_s, the player's latest report. While stopped the report is exact."""
        estimate = self.position()
        error = position_s - estimate
        if not self._timer.isActive() or abs(error) > _SNAP_S:
            self.seek(position_s)
            return
        self._anchor_s = estimate
        self._anchor_at_s = self._now()
        self._speed = 1.0 + error / _CATCH_UP_S

    def _on_frame(self) -> None:
        self.moved.emit(self.position())
