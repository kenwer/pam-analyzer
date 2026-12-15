import pytest

from pam_analyzer.widgets.spectrogram.time_view import MIN_SPAN_S, TimeView


def _view(total_s: float = 100.0) -> TimeView:
    view = TimeView()
    view.reset(total_s)
    return view


def test_a_new_recording_is_shown_whole():
    view = _view()

    assert (view.start_s, view.end_s, view.zoomed) == (0.0, 100.0, False)


def test_showing_a_short_window_widens_it_about_its_center():
    view = _view()

    view.show(50.0, 50.1)

    assert view.span_s == MIN_SPAN_S
    assert view.start_s + view.span_s / 2 == pytest.approx(50.05)


def test_showing_a_window_past_the_end_keeps_its_span_inside_the_recording():
    view = _view()

    view.show(95.0, 105.0)

    assert (view.start_s, view.end_s) == (90.0, 100.0)


def test_a_zoom_keeps_the_anchor_in_place():
    view = _view()
    view.show(20.0, 60.0)

    view.zoom(4.0, 30.0)

    assert view.span_s == 10.0
    # 30 s was a quarter into the view and still is
    assert view.start_s == pytest.approx(27.5)


def test_a_zoom_stops_at_the_whole_recording_and_at_the_shortest_span():
    view = _view()

    view.zoom(0.001, 50.0)
    assert (view.start_s, view.span_s) == (0.0, 100.0)

    view.zoom(1e6, 50.0)
    assert view.span_s == MIN_SPAN_S


def test_a_pan_stops_at_either_end():
    view = _view()
    view.show(40.0, 60.0)

    view.pan_to(-5.0)
    assert view.start_s == 0.0

    view.pan_to(500.0)
    assert view.end_s == 100.0


def test_shows_tells_whether_a_window_is_the_view_after_its_clamping():
    view = _view()
    view.show(95.0, 105.0)

    assert view.shows(95.0, 105.0)
    assert view.shows(90.0, 100.0)
    assert not view.shows(0.0, 100.0)
