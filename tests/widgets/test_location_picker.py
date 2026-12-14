"""LocationPicker keeps its map and coordinate fields on one location. The map itself is stubbed."""

import pytest

from pam_analyzer.domain import LatLon
from pam_analyzer.widgets.location_picker import LocationPicker

TUEBINGEN = LatLon(48.52, 9.06)


@pytest.fixture
def picker(qtbot) -> LocationPicker:
    widget = LocationPicker()
    qtbot.addWidget(widget)
    return widget


def _shown(picker: LocationPicker) -> tuple[float, float]:
    return picker.lat_spin.value(), picker.lon_spin.value()


def test_a_location_set_by_code_is_shown_without_a_signal(qtbot, picker: LocationPicker):
    with qtbot.assertNotEmitted(picker.locationChanged):
        picker.set_location(TUEBINGEN)

    assert picker.location() == TUEBINGEN
    assert _shown(picker) == (48.52, 9.06)
    assert picker._map._marker == (48.52, 9.06)


def test_clearing_leaves_no_location_behind(qtbot, picker: LocationPicker):
    picker.set_location(TUEBINGEN)

    with qtbot.assertNotEmitted(picker.locationChanged):
        picker.set_location(None)

    assert picker.location() is None
    assert _shown(picker) == (0.0, 0.0)
    assert picker._map._marker is None


def test_a_map_click_fills_the_fields_and_signals_once(qtbot, picker: LocationPicker):
    emitted: list[LatLon | None] = []
    picker.locationChanged.connect(lambda: emitted.append(picker.location()))

    picker._map.locationPicked.emit(48.5200001234, 9.06)

    assert emitted == [TUEBINGEN]
    assert _shown(picker) == (48.52, 9.06)


def test_an_edited_coordinate_moves_the_marker_and_signals(qtbot, picker: LocationPicker):
    with qtbot.waitSignal(picker.locationChanged):
        picker.lat_spin.setValue(48.52)

    assert picker.location() == LatLon(48.52, 0.0)
    assert picker._map._marker == (48.52, 0.0)
