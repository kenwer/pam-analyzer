"""How SpectrogramWidget shows detections: paint order by species, strength by confidence, and the lane."""

import numpy as np
import pytest
from PySide6.QtGui import QColor, QPalette

from pam_analyzer.infrastructure import audio_io
from pam_analyzer.widgets.spectrogram import DetectionRegion, SpectrogramWidget
from pam_analyzer.widgets.spectrogram.mark import Mark
from pam_analyzer.widgets.spectrogram.widget import (
    _CONTEXT_COLOR,
    _CURRENT_COLOR,
    _MIN_MARK_STRENGTH,
)

_SR = 8000
_SELECTED = DetectionRegion(30.0, 33.0, "robin", "Turdus migratorius", 0.8)
_CONTEXT = [
    DetectionRegion(10.0, 13.0, "robin strong", "Turdus migratorius", 0.9),
    DetectionRegion(40.0, 43.0, "wren", "Troglodytes aedon", 0.5),
    DetectionRegion(50.0, 53.0, "robin weak", "Turdus migratorius", 0.0),
]


@pytest.fixture
def widget(qtbot, tmp_path):
    """A 60 s recording with a robin detection at 30 to 33 s and the _CONTEXT detections."""
    path = tmp_path / "noise.wav"
    audio_io.write(path, np.random.default_rng(0).standard_normal(60 * _SR) * 0.1, _SR, format="WAV", subtype="FLOAT")
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)
    widget.resize(600, 150)
    widget.show()
    widget.set_audio(str(path), _SELECTED, context_detections=_CONTEXT)
    qtbot.waitUntil(lambda: widget._source.tiles is not None and bool(widget._source.tiles.levels))
    return widget


def test_marks_put_this_species_over_others_and_the_selection_last(widget):
    marks = widget._marks()

    assert [(mark.start_s, mark.color) for mark in marks] == [
        (40.0, _CONTEXT_COLOR),
        (50.0, _CONTEXT_COLOR),
        (10.0, _CONTEXT_COLOR),
        (30.0, _CURRENT_COLOR),
    ]


def test_mark_strength_rises_with_confidence(widget):
    strengths = {mark.start_s: mark.strength for mark in widget._marks()}

    assert strengths[50.0] == pytest.approx(_MIN_MARK_STRENGTH)
    assert strengths[40.0] < strengths[10.0] < strengths[30.0] == 1.0


def test_without_a_species_context_detections_paint_by_confidence_alone(widget):
    widget.set_detection(DetectionRegion(30.0, 33.0), context_detections=_CONTEXT)

    assert [mark.start_s for mark in widget._marks()] == [50.0, 40.0, 10.0, 30.0]


def test_blended_mark_ends_at_the_background_and_the_color():
    background, color = QColor(100, 100, 100), QColor(200, 0, 50)

    assert Mark(0, 1, color, 0.0, 0).blended(background) == background
    assert Mark(0, 1, color, 1.0, 0).blended(background) == color


def _close(a: QColor, b: QColor) -> bool:
    """Equal up to the rounding of a float color to 8 bits."""
    pairs = ((a.red(), b.red()), (a.green(), b.green()), (a.blue(), b.blue()))
    return all(abs(x - y) <= 1 for x, y in pairs)


def test_the_lane_shows_detections_under_the_plot(widget):
    widget._view.reset(widget._view.total_s)
    widget._view_changed()
    image = widget.grab().toImage()
    dpr = image.devicePixelRatio()
    plot = widget._plot_rect()
    lane = widget._lane_rect(plot)
    background = widget.palette().color(QPalette.ColorRole.Window)

    def lane_color(seconds: float) -> QColor:
        return image.pixelColor(int(widget._x_of(seconds, plot) * dpr), int(lane.center().y() * dpr))

    assert _close(lane_color(31.5), _CURRENT_COLOR)
    assert _close(lane_color(41.5), Mark(0, 1, _CONTEXT_COLOR, _MIN_MARK_STRENGTH + (1 - _MIN_MARK_STRENGTH) * 0.5, 0).blended(background))
    assert _close(lane_color(20.0), background)
    assert lane.bottom() < widget._scrollbar.geometry().top()

