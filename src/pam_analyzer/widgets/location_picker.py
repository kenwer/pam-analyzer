"""A map and two coordinate fields that pick one location together."""

from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import QDoubleSpinBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ..domain import LatLon
from .map_picker import MapPickerWidget

_SPACING = 6


class LocationPicker(QWidget):
    """Picks a location by a click on the map or by its coordinates, each following the other.

    Without a location the fields show 0, which is a valid coordinate too, so
    only location() tells the two apart.
    """

    # The user picked another location. set_location() does not emit it.
    locationChanged = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._location: LatLon | None = None
        self._map = MapPickerWidget()
        self.lat_spin = _coordinate_spin(90, "Latitude (-90 to 90)")
        self.lon_spin = _coordinate_spin(180, "Longitude (-180 to 180)")

        coordinates = QHBoxLayout()
        for text, spin in (("Lat", self.lat_spin), ("Lon", self.lon_spin)):
            coordinates.addWidget(QLabel(text))
            coordinates.addWidget(spin)
        coordinates.addStretch()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(_SPACING)
        layout.addWidget(self._map, 1)
        layout.addLayout(coordinates)

        self._map.locationPicked.connect(self._on_map_picked)
        self.lat_spin.valueChanged.connect(self._on_coordinate_edited)
        self.lon_spin.valueChanged.connect(self._on_coordinate_edited)

    def location(self) -> LatLon | None:
        return self._location

    def set_location(self, location: LatLon | None) -> None:
        self._location = location
        self._show_coordinates(location or LatLon(0.0, 0.0))
        if location is None:
            self._map.clear()
        else:
            self._map.set_location(location.latitude, location.longitude)

    def _show_coordinates(self, location: LatLon) -> None:
        with QSignalBlocker(self.lat_spin), QSignalBlocker(self.lon_spin):
            self.lat_spin.setValue(location.latitude)
            self.lon_spin.setValue(location.longitude)

    def _on_map_picked(self, lat: float, lon: float) -> None:
        self._show_coordinates(LatLon(lat, lon))
        self._take_coordinates()

    def _on_coordinate_edited(self, _value: float) -> None:
        self._map.set_location(self.lat_spin.value(), self.lon_spin.value())
        self._take_coordinates()

    def _take_coordinates(self) -> None:
        """Read from the fields after a map click too, so the location is the one they show, rounded."""
        self._location = LatLon(self.lat_spin.value(), self.lon_spin.value())
        self.locationChanged.emit()


def _coordinate_spin(limit: float, tool_tip: str) -> QDoubleSpinBox:
    spin = QDoubleSpinBox()
    spin.setRange(-limit, limit)
    spin.setDecimals(6)
    spin.setSingleStep(0.1)
    spin.setToolTip(tool_tip)
    return spin
