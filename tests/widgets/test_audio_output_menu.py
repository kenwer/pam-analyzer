"""Volume and output selection of AudioOutputMenu.

Output devices are stand-ins, since no test machine can plug in a headset.
"""

from dataclasses import dataclass
from typing import cast

import pytest
import shiboken6
from PySide6.QtCore import QByteArray, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtMultimedia import QAudioOutput
from PySide6.QtWidgets import QApplication, QWidget

from pam_analyzer.widgets import audio_output_menu
from pam_analyzer.widgets.audio_output_menu import AudioOutputMenu, SpeakerButton
from pam_analyzer.widgets.glyphs import SPEAKER_LEVELS


class _Device:
    """Stand-in for QAudioDevice, which cannot be built with a given id."""

    def __init__(self, device_id: bytes, name: str) -> None:
        self._id = device_id
        self._name = name

    def id(self) -> QByteArray:
        return QByteArray(self._id)

    def description(self) -> str:
        return self._name

    def isNull(self) -> bool:
        return not self._id


class _Devices:
    def __init__(self, *outputs: _Device) -> None:
        self.outputs = list(outputs)
        self.default = outputs[0] if outputs else _Device(b"", "")

    def audioOutputs(self) -> list[_Device]:
        return self.outputs

    def defaultAudioOutput(self) -> _Device:
        return self.default


class _AudioOutput:
    def __init__(self, device: _Device) -> None:
        self.current = device

    def device(self) -> _Device:
        return self.current

    def setDevice(self, device: _Device) -> None:
        self.current = device

    def setVolume(self, volume: float) -> None:
        pass

    def setMuted(self, muted: bool) -> None:
        pass


@dataclass
class _Settings:
    audio_output: tuple[bytes, str] = (b"", "")
    playback_volume: tuple[float, bool] = (1.0, False)


_SPEAKERS = _Device(b"BuiltInSpeakerDevice", "MacBook Pro Speakers")
_HEADSET = _Device(b"A0-B1-C2:output", "Lab Headset")


@pytest.fixture
def parent(qtbot) -> QWidget:
    # qtbot.addWidget keeps only a weak reference, the fixture keeps the menu's parent alive.
    widget = QWidget()
    qtbot.addWidget(widget)
    return widget


def _menu_with_devices(
    parent: QWidget, monkeypatch, *outputs: _Device, current: _Device | None = None
) -> tuple[AudioOutputMenu, _Devices, _AudioOutput]:
    devices = _Devices(*outputs)
    audio_out = _AudioOutput(current or devices.default)
    menu = AudioOutputMenu(cast(QAudioOutput, audio_out), parent)
    # Patched after construction, so the menu keeps its real QMediaDevices signal.
    monkeypatch.setattr(audio_output_menu, "QMediaDevices", devices)
    return menu, devices, audio_out


def _plug(menu: AudioOutputMenu, devices: _Devices, outputs: list[_Device], default: _Device) -> None:
    devices.outputs = outputs
    devices.default = default
    menu._media_devices.audioOutputsChanged.emit()


def _menu_labels(menu: AudioOutputMenu) -> list[tuple[str, bool, bool]]:
    menu.aboutToShow.emit()
    return [(a.text(), a.isChecked(), a.isEnabled()) for a in menu.actions() if a.isCheckable()]


def test_menu_lists_the_system_default_and_every_output(qtbot, parent, monkeypatch):
    menu, _, _ = _menu_with_devices(parent, monkeypatch, _SPEAKERS, _HEADSET)
    assert _menu_labels(menu) == [
        ("System default (MacBook Pro Speakers)", True, True),
        ("MacBook Pro Speakers", False, True),
        ("Lab Headset", False, True),
    ]


def test_picking_an_output_switches_playback_and_saves_the_choice(qtbot, parent, monkeypatch):
    menu, _, audio_out = _menu_with_devices(parent, monkeypatch, _SPEAKERS, _HEADSET)
    menu.aboutToShow.emit()
    headset_action = menu.actions()[-1]

    settings = _Settings()
    menu.bind_settings(settings)
    headset_action.trigger()

    assert settings.audio_output == (b"A0-B1-C2:output", "Lab Headset")
    assert audio_out.current is _HEADSET
    assert [checked for _, checked, _ in _menu_labels(menu)] == [False, False, True]


def test_preferred_output_comes_back_after_a_reconnect(qtbot, parent, monkeypatch):
    menu, devices, audio_out = _menu_with_devices(parent, monkeypatch, _SPEAKERS, _HEADSET)
    menu.bind_settings(_Settings(audio_output=(b"A0-B1-C2:output", "Lab Headset")))

    _plug(menu, devices, [_SPEAKERS], _SPEAKERS)
    assert audio_out.current is _SPEAKERS
    assert _menu_labels(menu)[-1] == ("Lab Headset (disconnected)", True, False)

    _plug(menu, devices, [_SPEAKERS, _HEADSET], _SPEAKERS)
    assert audio_out.current is _HEADSET


def test_system_default_follows_a_new_default_output(qtbot, parent, monkeypatch):
    menu, devices, audio_out = _menu_with_devices(parent, monkeypatch, _SPEAKERS)
    _plug(menu, devices, [_SPEAKERS, _HEADSET], _HEADSET)
    assert audio_out.current is _HEADSET


def test_a_saved_output_missing_at_startup_is_listed_as_disconnected(qtbot, parent, monkeypatch):
    menu, _, audio_out = _menu_with_devices(parent, monkeypatch, _SPEAKERS)
    menu.bind_settings(_Settings(audio_output=(b"A0-B1-C2:output", "Lab Headset")))
    assert audio_out.current is _SPEAKERS
    assert _menu_labels(menu)[-1] == ("Lab Headset (disconnected)", True, False)


def test_losing_the_output_in_use_reports_it_before_switching(qtbot, parent, monkeypatch):
    menu, devices, audio_out = _menu_with_devices(parent, monkeypatch, _SPEAKERS, _HEADSET, current=_HEADSET)
    device_when_reported = []
    menu.outputDisconnected.connect(lambda: device_when_reported.append(audio_out.current))

    _plug(menu, devices, [_SPEAKERS], _SPEAKERS)

    assert device_when_reported == [_HEADSET]
    assert audio_out.current is _SPEAKERS


def test_a_new_output_is_not_a_disconnect(qtbot, parent, monkeypatch):
    menu, devices, _ = _menu_with_devices(parent, monkeypatch, _SPEAKERS)
    with qtbot.assertNotEmitted(menu.outputDisconnected):
        _plug(menu, devices, [_SPEAKERS, _HEADSET], _SPEAKERS)


def _volume_menu(parent: QWidget, settings: _Settings | None = None) -> tuple[AudioOutputMenu, SpeakerButton]:
    menu = AudioOutputMenu(QAudioOutput(parent), parent)
    menu.bind_settings(settings or _Settings())
    button = SpeakerButton("Volume", parent)
    menu.attach_button(button)
    return menu, button


def _wheel(widget, notches: int, *, inverted: bool = False) -> None:
    event = QWheelEvent(
        QPointF(5, 5),
        QPointF(widget.mapToGlobal(QPoint(5, 5))),
        QPoint(),
        QPoint(0, 120 * notches),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        inverted,
    )
    QApplication.sendEvent(widget, event)


def test_the_slider_sets_a_perceptual_volume(qtbot, parent):
    settings = _Settings()
    menu, _ = _volume_menu(parent, settings)
    menu._volume_slider.setValue(50)

    assert settings.playback_volume == (0.5, False)
    # Half way on the slider is an eighth of the amplitude, about -18 dB.
    assert menu._audio_out.volume() == pytest.approx(0.125)


def test_mute_keeps_the_level_and_moving_the_slider_unmutes(qtbot, parent):
    menu, button = _volume_menu(parent)
    menu._volume_slider.setValue(70)

    menu._mute_btn.click()
    assert menu._audio_out.isMuted()
    assert menu._volume_slider.value() == 70
    assert button.glyph is SPEAKER_LEVELS[0]

    menu._volume_slider.setValue(60)
    assert not menu._audio_out.isMuted()
    assert not menu._mute_btn.isChecked()


def test_the_icon_shows_the_level(qtbot, parent):
    menu, button = _volume_menu(parent)
    levels = {}
    for level in (0.0, 0.3, 0.8):
        menu._set_volume(level, False)
        levels[level] = SPEAKER_LEVELS.index(button.glyph)
    assert levels == {0.0: 0, 0.3: 1, 0.8: 2}


@pytest.mark.parametrize("inverted", [False, True])
def test_the_wheel_over_the_speaker_button_changes_the_volume(qtbot, parent, inverted):
    settings = _Settings(playback_volume=(0.5, True))
    menu, button = _volume_menu(parent, settings)
    _wheel(button, 2, inverted=inverted)

    assert settings.playback_volume == (pytest.approx(0.4 if inverted else 0.6), False)
    assert menu._volume_slider.value() == (40 if inverted else 60)


def test_binding_restores_the_saved_volume(qtbot, parent):
    menu, button = _volume_menu(parent, _Settings(playback_volume=(0.25, True)))
    assert button.glyph is SPEAKER_LEVELS[0]
    assert menu._volume_slider.value() == 25
    assert menu._mute_btn.isChecked()
    assert menu._audio_out.isMuted()


def test_the_volume_row_survives_rebuilding_the_menu(qtbot, parent):
    menu, _ = _volume_menu(parent)
    for _ in range(2):
        menu.aboutToShow.emit()
    assert menu.actions()[0] is menu._volume_action
    assert shiboken6.isValid(menu._volume_slider)
    menu._volume_slider.setValue(30)
    assert menu._volume == pytest.approx(0.3)
