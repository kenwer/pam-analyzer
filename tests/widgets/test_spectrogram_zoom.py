"""Zooming, panning and axis ticks of SpectrogramWidget, on a rendered recording."""

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QImage, QRegion, QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

from pam_analyzer.infrastructure import audio_io
from pam_analyzer.widgets.spectrogram import DetectionRegion, render
from pam_analyzer.widgets.spectrogram.render import RecordingInfo, Tile
from pam_analyzer.widgets.spectrogram.widget import _TIME_STEPS_S, SpectrogramWidget, _format_time, _ticks

_SR = 8000


@pytest.fixture
def widget(qtbot, tmp_path):
    """A widget showing a 60 s recording, with a detection at 30 to 33 s."""
    path = tmp_path / "noise.wav"
    audio_io.write(path, np.random.default_rng(0).standard_normal(60 * _SR) * 0.1, _SR, format="WAV", subtype="FLOAT")
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)
    widget.resize(600, 150)
    widget.show()
    widget.set_audio(str(path), DetectionRegion(30.0, 33.0))
    qtbot.waitUntil(lambda: widget._source.tiles is not None and bool(widget._source.tiles.levels))
    return widget


def _wheel(widget: SpectrogramWidget, x: float, angle: QPoint, modifiers=Qt.KeyboardModifier.NoModifier) -> None:
    position = QPointF(x, 10)
    event = QWheelEvent(
        position, widget.mapToGlobal(position), QPoint(), angle, Qt.MouseButton.NoButton, modifiers,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(widget, event)


def test_a_rendered_recording_opens_on_the_detection_with_context(widget):
    assert (widget._view.start_s, widget._view.end_s) == (25.0, 38.0)


def test_ctrl_wheel_zooms_about_the_pointer(widget):
    plot = widget._plot_rect()
    x = plot.left() + plot.width() / 4
    anchor = widget._time_at(x)

    _wheel(widget, x, QPoint(0, 120), Qt.KeyboardModifier.ControlModifier)

    assert widget._view.span_s == pytest.approx(13.0 / 1.25)
    assert widget._time_at(x) == pytest.approx(anchor)


def test_the_wheel_pans(widget):
    _wheel(widget, 100, QPoint(0, -120))

    assert widget._view.start_s > 25.0


def test_a_double_click_leaves_the_zoom_alone(widget, qtbot):
    """Its first click has seeked already, as Qt never defers a click, so a zoom on it would do both."""
    qtbot.mouseDClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(200, 10))

    assert widget._view.span_s == 13.0


def test_the_view_pages_along_with_playback(widget):
    widget.set_position(37.9)
    assert widget._view.start_s == 25.0

    widget.set_position(38.1)

    assert widget._view.start_s == pytest.approx(38.1)


def test_the_view_stays_where_the_user_panned_it_during_playback(widget):
    widget.set_position(30.0)
    widget._view.pan_to(0.0)

    widget.set_position(30.1)

    assert widget._view.start_s == 0.0


def test_moving_the_marker_repaints_only_its_old_and_new_place(widget, monkeypatch):
    widget.set_position(30.0)
    repainted = []
    monkeypatch.setattr(widget, "update", repainted.append)

    widget.set_position(30.1)

    assert len(repainted) == 2
    assert all(rect.width() <= 6 for rect in repainted)


def _painted(widget: SpectrogramWidget, image: QImage | None = None, region: QRegion | None = None) -> QImage:
    if image is None:
        image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
    # render() puts the region's top left at the target offset, so a strip keeps its place
    region = QRegion() if region is None else region
    widget.render(image, region.boundingRect().topLeft(), region)
    return image


def _pixels(image: QImage) -> np.ndarray:
    # A copy, as the view on constBits() keeps no reference to the image, which may be a temporary
    return np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.bytesPerLine()).copy()


def test_moving_the_marker_by_strips_paints_what_a_full_repaint_does(widget, monkeypatch):
    widget.set_position(30.0)
    image = _painted(widget)
    strips = []
    monkeypatch.setattr(widget, "update", strips.append)

    widget.set_position(30.5)
    for strip in strips:
        _painted(widget, image, QRegion(strip))

    # Smooth scaling rounds a level apart at the edge of a clip, which no eye sees
    difference = np.abs(_pixels(image).astype(int) - _pixels(_painted(widget)).astype(int))
    assert difference.max() <= 1


def test_a_click_seeks_to_the_time_under_it(widget, qtbot):
    seeks = []
    widget.seekTo.connect(seeks.append)
    plot = widget._plot_rect()

    qtbot.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(int(plot.center().x()), 10))

    assert seeks == [pytest.approx(31.5, abs=0.1)]


def test_zooming_past_the_overview_renders_a_detail_tile_that_resolves_the_view(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    path = tmp_path / "noise.wav"
    audio_io.write(path, np.random.default_rng(0).standard_normal(60 * _SR) * 0.1, _SR, format="WAV", subtype="FLOAT")
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)
    widget.resize(600, 150)
    widget.show()

    widget.set_audio(str(path), DetectionRegion(30.0, 33.0))

    # The preview is a detail tile too, so wait for the levels and a detail asked for after them
    qtbot.waitUntil(lambda: widget._source.tiles is not None and bool(widget._source.tiles.levels) and not widget._source._detail_pending)
    tiles = widget._source.tiles
    assert tiles is not None
    tile = tiles.best(widget._view, widget._pixel_s())
    assert tile is not None and tile is tiles.detail
    assert tile.covers(widget._view.start_s, widget._view.end_s)


def test_a_preview_resolves_the_first_view_so_its_levels_ask_for_no_detail(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    sample_rate = 48000
    path = tmp_path / "noise.wav"
    audio_io.write(path, np.random.default_rng(0).standard_normal(60 * sample_rate) * 0.1, sample_rate, format="WAV", subtype="FLOAT")
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)
    # Narrow, so a pixel spans several STFT hops and the view needs pooled columns
    widget.resize(300, 150)
    widget.show()
    requests = []
    monkeypatch.setattr(widget._source._renderer, "request_detail", requests.append)

    widget.set_audio(str(path), DetectionRegion(30.0, 33.0))

    qtbot.waitUntil(lambda: widget._source.tiles is not None and bool(widget._source.tiles.levels))
    assert requests == []
    tiles = widget._source.tiles
    assert tiles is not None
    tile = tiles.best(widget._view, widget._pixel_s())
    assert tile is not None and tile is tiles.detail
    assert widget._pixel_s() / 2 <= tile.column_s <= widget._pixel_s()


@pytest.mark.parametrize(("lo", "hi", "max_count", "expected_step"), [
    (0, 60, 6, 10),
    (0, 60, 5, 15),
    (25, 38, 13, 1),
    (0, 3600, 4, 900),
])
def test_time_ticks_take_the_finest_round_step_that_fits(lo, hi, max_count, expected_step):
    ticks, step = _ticks(lo, hi, max_count, _TIME_STEPS_S)

    assert step == expected_step
    assert len(ticks) <= max_count + 1
    assert ticks[0] >= lo and ticks[-1] <= hi


def test_times_show_tenths_only_for_steps_below_a_second():
    assert _format_time(59.96, 0.1) == "1:00.0"
    assert _format_time(125.0, 5) == "2:05"


def test_a_preview_is_shown_on_the_detection_before_the_overview_levels(qtbot):
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)
    widget.resize(600, 150)
    widget.set_detection(DetectionRegion(30.0, 33.0))
    image = QImage(100, 513, QImage.Format.Format_RGBA8888)
    image.fill(Qt.GlobalColor.blue)
    blue = QColor(Qt.GlobalColor.blue)

    widget._source._on_opened(RecordingInfo(60.0, 0.064, 4000.0), widget._source._seq)
    widget._source._on_detail_ready(Tile(image, 25.0, 38.0), widget._source._seq)

    assert (widget._view.start_s, widget._view.end_s) == (25.0, 38.0)
    plot = widget._plot_rect()

    def color_at(seconds: float) -> QColor:
        return widget.grab().toImage().pixelColor(int(widget._x_of(seconds, plot)), int(plot.center().y()))

    assert color_at(27.0) == blue
    # Panned past the preview, its part in view is drawn, and no detail is asked for before the levels arrive
    widget._view.pan_to(31.0)
    widget._view_changed()
    assert not widget._source._detail_pending
    assert color_at(35.0) == blue
    assert color_at(42.0) != blue


def test_revealing_a_time_out_of_view_pans_to_it_at_the_same_zoom(widget):
    widget._view.pan_to(0.0)

    widget.reveal(30.0)

    assert widget._view.span_s == 13.0
    assert widget._view.start_s == pytest.approx(30.0 - 13.0 / 4)


def test_revealing_a_time_in_view_leaves_the_view_alone(widget):
    widget.reveal(36.0)

    assert widget._view.start_s == 25.0


def test_the_zoom_buttons_show_which_view_is_shown(widget):
    assert widget._detection_btn.isChecked()
    assert not widget._whole_file_btn.isChecked()

    widget._view.pan_to(0.0)
    widget._view_changed()

    assert not widget._detection_btn.isChecked()
    assert not widget._whole_file_btn.isChecked()


def test_the_whole_file_button_shows_the_whole_file_and_the_detection_button_zooms_back(widget, qtbot):
    qtbot.mouseClick(widget._whole_file_btn, Qt.MouseButton.LeftButton)

    assert (widget._view.start_s, widget._view.end_s) == (0.0, 60.0)
    assert widget._whole_file_btn.isChecked() and not widget._detection_btn.isChecked()

    qtbot.mouseClick(widget._detection_btn, Qt.MouseButton.LeftButton)

    assert (widget._view.start_s, widget._view.end_s) == (25.0, 38.0)
    assert widget._detection_btn.isChecked() and not widget._whole_file_btn.isChecked()


def test_clicking_the_button_of_the_view_shown_leaves_it_checked(widget, qtbot):
    qtbot.mouseClick(widget._detection_btn, Qt.MouseButton.LeftButton)

    assert widget._detection_btn.isChecked()


def test_the_zoom_buttons_take_no_focus(widget, qtbot):
    qtbot.mouseClick(widget._whole_file_btn, Qt.MouseButton.LeftButton)

    assert not widget._whole_file_btn.hasFocus()


def test_the_zoom_buttons_wait_for_a_recording(qtbot):
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)

    assert not widget._whole_file_btn.isEnabled() and not widget._detection_btn.isEnabled()
    assert not widget._whole_file_btn.isChecked() and not widget._detection_btn.isChecked()


def test_the_zoom_buttons_sit_right_of_the_scrollbar_under_the_plot(widget):
    def in_widget(child: QWidget) -> QRect:
        return QRect(child.mapTo(widget, QPoint()), child.size())

    plot = widget._plot_rect()
    scrollbar, whole_file, detection = map(in_widget, (widget._scrollbar, widget._whole_file_btn, widget._detection_btn))

    assert scrollbar.right() < whole_file.left() and whole_file.right() < detection.left()
    assert detection.right() <= plot.right()
    assert whole_file.top() >= widget._lane_rect(plot).bottom()
    assert detection.bottom() <= widget.height()


def test_zooming_in_keeps_the_marker_in_place(widget):
    widget.set_position(27.0)
    x = widget._x_of(27.0, widget._plot_rect())

    widget.zoom_in()

    assert widget._view.span_s == pytest.approx(6.5)
    assert widget._x_of(27.0, widget._plot_rect()) == pytest.approx(x)


def test_zooming_with_the_marker_out_of_view_keeps_the_detection_in_place(widget):
    widget.set_position(0.0)
    x = widget._x_of(31.5, widget._plot_rect())

    widget.zoom_out()

    assert widget._view.span_s == pytest.approx(26.0)
    assert widget._x_of(31.5, widget._plot_rect()) == pytest.approx(x)
