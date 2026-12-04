from __future__ import annotations

from typing import Protocol

from PySide6.QtCore import QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QWheelEvent
from PySide6.QtMultimedia import QAudioDevice, QAudioOutput, QMediaDevices, QtAudio
from PySide6.QtWidgets import QHBoxLayout, QMenu, QSlider, QWidget, QWidgetAction

from .glyphs import SPEAKER_LEVELS, GlyphButton

_VOLUME_STEPS = 100
_WHEEL_STEP = 0.05  # volume change per wheel notch


class PlaybackSettings(Protocol):
    """Where AudioOutputMenu keeps the volume and the preferred output between sessions."""

    @property
    def audio_output(self) -> tuple[bytes, str]: ...
    @audio_output.setter
    def audio_output(self, value: tuple[bytes, str]) -> None: ...
    @property
    def playback_volume(self) -> tuple[float, bool]: ...
    @playback_volume.setter
    def playback_volume(self, value: tuple[float, bool]) -> None: ...


class SpeakerButton(GlyphButton):
    """Glyph button showing a speaker with waves for the volume.

    Signals:
        wheelSteps(steps) - wheel notches over the button, positive for louder
    """

    wheelSteps = Signal(float)

    def __init__(self, tooltip: str, parent: QWidget | None = None) -> None:
        super().__init__(SPEAKER_LEVELS[-1], tooltip, parent)

    def set_level(self, level: float, muted: bool) -> None:
        self.glyph = SPEAKER_LEVELS[0 if muted or level <= 0 else 1 if level <= 0.5 else 2]

    def wheelEvent(self, event: QWheelEvent) -> None:
        steps = event.angleDelta().y() / 120
        if event.inverted():
            steps = -steps
        if steps:
            self.wheelSteps.emit(steps)
        event.accept()


class AudioOutputMenu(QMenu):
    """Menu with a volume row and the list of outputs, driving one QAudioOutput.

    Playback goes to the preferred output while it is connected, else to the
    system default, and returns to the preferred output when it reconnects.

    Signals:
        levelChanged(level, muted) - the volume from 0 to 1 or the mute state changed
        outputDisconnected()       - the output in use went away, emitted before
                                     playback moves to another one
    """

    levelChanged = Signal(float, bool)
    outputDisconnected = Signal()

    def __init__(self, audio_out: QAudioOutput, parent: QWidget) -> None:
        super().__init__(parent)
        self._audio_out = audio_out
        self._preferred_id = b""
        self._preferred_name = ""
        self._volume = 1.0
        self._muted = False
        self._anchor: QWidget | None = None
        self._settings: PlaybackSettings | None = None

        # The change signal only fires on an instance that stays alive.
        self._media_devices = QMediaDevices(self)
        self._media_devices.audioOutputsChanged.connect(self._on_outputs_changed)
        self._output_group = QActionGroup(self)
        self._output_group.triggered.connect(self._on_output_action)
        self.aboutToShow.connect(self._rebuild)

        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(8, 4, 12, 4)
        layout.setSpacing(6)

        self._mute_btn = SpeakerButton("Mute", row)
        self._mute_btn.setCheckable(True)
        # Only a style sheet drops the bezel on macOS. The muted glyph stands in for the checked look.
        self._mute_btn.setStyleSheet("border: none")
        self._mute_btn.setFixedHeight(24)
        self._mute_btn.clicked.connect(self._on_mute_clicked)
        self._mute_btn.wheelSteps.connect(self._on_wheel)
        self.levelChanged.connect(self._mute_btn.set_level)
        layout.addWidget(self._mute_btn)

        self._volume_slider = QSlider(Qt.Orientation.Horizontal, row)
        self._volume_slider.setRange(0, _VOLUME_STEPS)
        self._volume_slider.setValue(_VOLUME_STEPS)
        self._volume_slider.setMinimumWidth(160)
        self._volume_slider.setToolTip("Volume")
        self._volume_slider.valueChanged.connect(self._on_slider_changed)
        layout.addWidget(self._volume_slider, 1)

        # Owned by the menu's parent, so clear() keeps it for re-insertion.
        self._volume_action = QWidgetAction(parent)
        self._volume_action.setDefaultWidget(row)

    def attach_button(self, button: SpeakerButton) -> None:
        """Open the menu below *button* on a click, and let its wheel and icon follow the volume."""
        # A plain button opening the menu avoids the menu arrow that setMenu() adds on some styles.
        self._anchor = button
        button.clicked.connect(self._popup_below_anchor)
        button.wheelSteps.connect(self._on_wheel)
        button.set_level(self._volume, self._muted)
        self.levelChanged.connect(button.set_level)

    def bind_settings(self, settings: PlaybackSettings) -> None:
        """Restore the volume and output from *settings* and save every later change there."""
        self._set_preferred_output(*settings.audio_output)
        self._set_volume(*settings.playback_volume)
        self._settings = settings

    def _set_preferred_output(self, device_id: bytes, name: str) -> None:
        # An empty id follows the system default. The name labels the output while it is disconnected.
        self._preferred_id = device_id
        self._preferred_name = name if device_id else ""
        self._apply_output()

    def _set_volume(self, level: float, muted: bool) -> None:
        self._volume = min(1.0, max(0.0, level))
        self._muted = muted
        # Cubic, as PulseAudio uses, keeps the top of the slider fine-grained.
        # Qt's LogarithmicVolumeScale crowds the loudest 6 dB into the last tenth.
        self._audio_out.setVolume(
            QtAudio.convertVolume(
                self._volume, QtAudio.VolumeScale.CubicVolumeScale, QtAudio.VolumeScale.LinearVolumeScale
            )
        )
        self._audio_out.setMuted(muted)
        with QSignalBlocker(self._volume_slider):
            self._volume_slider.setValue(round(self._volume * _VOLUME_STEPS))
        self._mute_btn.setChecked(muted)
        self.levelChanged.emit(self._volume, muted)

    def _change_volume(self, level: float, muted: bool) -> None:
        self._set_volume(level, muted)
        if self._settings is not None:
            self._settings.playback_volume = (self._volume, self._muted)

    def _on_slider_changed(self, value: int) -> None:
        # Moving the slider unmutes, as the macOS and Windows volume controls do.
        self._change_volume(value / _VOLUME_STEPS, False)

    def _on_wheel(self, steps: float) -> None:
        self._change_volume(self._volume + steps * _WHEEL_STEP, False)

    def _on_mute_clicked(self, checked: bool) -> None:
        self._change_volume(self._volume, checked)

    def _apply_output(self) -> None:
        device = next(
            (d for d in QMediaDevices.audioOutputs() if _device_id(d) == self._preferred_id),
            QMediaDevices.defaultAudioOutput(),
        )
        if _device_id(device) != _device_id(self._audio_out.device()):
            self._audio_out.setDevice(device)

    def _on_outputs_changed(self) -> None:
        connected = {_device_id(d) for d in QMediaDevices.audioOutputs()}
        if _device_id(self._audio_out.device()) not in connected:
            self.outputDisconnected.emit()
        self._apply_output()

    def _rebuild(self) -> None:
        self.clear()
        self.addAction(self._volume_action)
        self.addSeparator()
        default = QMediaDevices.defaultAudioOutput()
        label = "System default" if default.isNull() else f"System default ({default.description()})"
        self._add_output(label, b"", "")
        self.addSeparator()
        outputs = QMediaDevices.audioOutputs()
        for device in outputs:
            self._add_output(device.description(), _device_id(device), device.description())
        if self._preferred_id and self._preferred_id not in {_device_id(d) for d in outputs}:
            name = self._preferred_name or "Saved output"
            self._add_output(f"{name} (disconnected)", self._preferred_id, self._preferred_name, enabled=False)

    def _add_output(self, label: str, device_id: bytes, name: str, *, enabled: bool = True) -> None:
        action = self.addAction(label)
        action.setCheckable(True)
        action.setChecked(device_id == self._preferred_id)
        action.setEnabled(enabled)
        action.setData((device_id, name))
        self._output_group.addAction(action)

    def _on_output_action(self, action: QAction) -> None:
        device_id, name = action.data()
        self._set_preferred_output(device_id, name)
        if self._settings is not None:
            self._settings.audio_output = (device_id, name)

    def _popup_below_anchor(self) -> None:
        if self._anchor is not None:
            self.popup(self._anchor.mapToGlobal(QPoint(0, self._anchor.height())))


def _device_id(device: QAudioDevice) -> bytes:
    return bytes(device.id().data())
