"""A detection as SpectrogramWidget paints it, faint over the plot and solid in the lane under it."""

from __future__ import annotations

from typing import NamedTuple

from PySide6.QtGui import QColor


class Mark(NamedTuple):
    """A span of the recording drawn in color, at a strength from 0 (background) to 1 (full color)."""

    start_s: float
    end_s: float
    color: QColor
    strength: float
    fill_alpha: int

    def faint(self) -> QColor:
        """The color over the plot, translucent so the plot under it stays readable."""
        color = QColor(self.color)
        color.setAlpha(self.fill_alpha)
        return color

    def blended(self, background: QColor) -> QColor:
        """The color at this strength over background, opaque so overlapping marks do not add up."""
        t = self.strength
        return QColor.fromRgbF(
            background.redF() + (self.color.redF() - background.redF()) * t,
            background.greenF() + (self.color.greenF() - background.greenF()) * t,
            background.blueF() + (self.color.blueF() - background.blueF()) * t,
        )
