"""Load sequencing of AudioPlayerPanel against Qt's FFmpeg backend.

The backend is replaced by a stand-in that replays the status sequence traced
on a real QMediaPlayer with QT_MEDIA_BACKEND=ffmpeg, the backend Windows uses.
A real player cannot hold a load open for the length of a mouse click, and
that window is where the panel went wrong.
"""

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QFont
from PySide6.QtMultimedia import QMediaPlayer

from pam_analyzer.widgets.audio_player import AudioPlayerPanel
from pam_analyzer.widgets.spectrogram import DetectionRegion

_Status = QMediaPlayer.MediaStatus
_State = QMediaPlayer.PlaybackState


class _FfmpegLikePlayer:
    def __init__(self, panel: AudioPlayerPanel) -> None:
        self._panel = panel
        self._status = _Status.NoMedia
        self._state = _State.StoppedState
        self._play_requested = False
        self.position_ms = 0

    def mediaStatus(self) -> QMediaPlayer.MediaStatus:
        return self._status

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self._state

    def position(self) -> int:
        return self.position_ms

    def duration(self) -> int:
        return 120_000

    def setSource(self, url: QUrl) -> None:
        # setSource() stops the old media first, and that stop reports LoadedMedia.
        if self._status not in (_Status.NoMedia, _Status.LoadingMedia):
            self._set_state(_State.StoppedState)
            self._set_status(_Status.LoadedMedia)
        self._set_status(_Status.NoMedia if url.isEmpty() else _Status.LoadingMedia)

    def setPosition(self, ms: int) -> None:
        # Seeks issued while loading are dropped.
        if self._status != _Status.LoadingMedia:
            self.position_ms = ms

    def play(self) -> None:
        if self._status == _Status.LoadingMedia:
            self._play_requested = True
            return
        self._set_state(_State.PlayingState)
        self._set_status(_Status.BufferedMedia)

    def pause(self) -> None:
        self._set_state(_State.PausedState)

    def stop(self) -> None:
        self.position_ms = 0
        self._set_state(_State.StoppedState)

    def finish_loading(self) -> None:
        self.position_ms = 0
        self._set_status(_Status.LoadedMedia)
        if self._play_requested:
            self._play_requested = False
            self.play()

    def _set_state(self, state: QMediaPlayer.PlaybackState) -> None:
        if state != self._state:
            self._state = state
            self._panel._on_state_changed(state)

    def _set_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status != self._status:
            self._status = status
            self._panel._on_media_status_changed(status)


def _panel_with_player(qtbot, monkeypatch) -> tuple[AudioPlayerPanel, _FfmpegLikePlayer]:
    panel = AudioPlayerPanel()
    qtbot.addWidget(panel)
    monkeypatch.setattr(panel._spectrogram, "set_audio", lambda *args, **kwargs: None)
    player = _FfmpegLikePlayer(panel)
    monkeypatch.setattr(panel, "_player", player)
    return panel, player


def test_note_click_on_new_file_plays_from_detection_start(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()
    assert player.position_ms == 10_000

    # Mouse press selects the row, release clicks the Note column, both before the load ends.
    panel.prepare("b.flac", DetectionRegion(60.0, 63.0))
    panel.play_detection("b.flac", DetectionRegion(60.0, 63.0))
    player.finish_loading()

    assert player.playbackState() == _State.PlayingState
    assert player.position_ms == 60_000


def test_prepare_on_new_file_seeks_to_detection_start(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()

    panel.prepare("b.flac", DetectionRegion(60.0, 63.0))
    player.finish_loading()

    assert player.playbackState() == _State.StoppedState
    assert player.position_ms == 60_000


def test_losing_the_playing_output_pauses(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()

    with qtbot.waitSignal(panel.playbackStopped):
        panel.output_menu.outputDisconnected.emit()

    assert player.playbackState() == _State.PausedState


def test_losing_the_output_while_a_clip_loads_cancels_its_auto_play(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))

    panel.output_menu.outputDisconnected.emit()
    player.finish_loading()

    assert player.playbackState() != _State.PlayingState


def test_losing_the_output_while_paused_reports_nothing(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.prepare("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()

    with qtbot.assertNotEmitted(panel.playbackStopped):
        panel.output_menu.outputDisconnected.emit()


def _auditioning(qtbot, monkeypatch) -> tuple[AudioPlayerPanel, _FfmpegLikePlayer]:
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()
    assert panel._stop_timer.isActive()
    return panel, player


def test_the_buttons_jump_to_file_and_detection_start(qtbot, monkeypatch):
    panel, player = _auditioning(qtbot, monkeypatch)

    qtbot.mouseClick(panel._file_start_btn, Qt.MouseButton.LeftButton)
    assert player.position_ms == 0
    qtbot.mouseClick(panel._detection_start_btn, Qt.MouseButton.LeftButton)
    assert player.position_ms == 10_000
    assert player.playbackState() == _State.PlayingState


def test_jumping_to_the_detection_start_plays_on_past_its_end(qtbot, monkeypatch):
    panel, _player = _auditioning(qtbot, monkeypatch)

    panel.jump_to_detection()

    assert not panel._stop_timer.isActive()


def test_jumping_to_the_detection_start_reveals_it_in_the_spectrogram(qtbot, monkeypatch):
    panel, _player = _auditioning(qtbot, monkeypatch)
    panel.setPadding(1.0, 0.0)
    revealed = []
    monkeypatch.setattr(panel._spectrogram, "reveal", revealed.append)

    panel.jump_to_detection()

    assert revealed == [9.0]


def test_jumping_to_the_file_start_reveals_it_in_the_spectrogram(qtbot, monkeypatch):
    panel, _player = _auditioning(qtbot, monkeypatch)
    revealed = []
    monkeypatch.setattr(panel._spectrogram, "reveal", revealed.append)

    panel.seek_to_file_start()

    assert revealed == [0.0]


def test_a_spectrogram_seek_after_the_file_start_jump_plays_on(qtbot, monkeypatch):
    panel, player = _auditioning(qtbot, monkeypatch)

    panel.seek_to_file_start()
    panel._spectrogram.seekTo.emit(6.0)

    assert player.position_ms == 6_000
    assert not panel._stop_timer.isActive()


def test_changing_the_padding_after_a_seek_plays_on(qtbot, monkeypatch):
    panel, _player = _auditioning(qtbot, monkeypatch)

    panel._spectrogram.seekTo.emit(6.0)
    panel.setPadding(1.0, 1.0)

    assert not panel._stop_timer.isActive()


def test_a_seek_while_playing_moves_the_marker_there(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()

    panel._spectrogram.seekTo.emit(60.0)

    # The stand-in reports no positions, so only the clock moves the marker
    qtbot.waitUntil(lambda: panel._spectrogram._position_s >= 60.0)
    assert panel._spectrogram._position_s < 61.0


def test_playing_after_a_seek_starts_the_marker_at_the_seek(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()
    panel.toggle()

    panel._spectrogram.seekTo.emit(60.0)
    # AVFoundation still reports the old position right after setPosition()
    monkeypatch.setattr(player, "position", lambda: 10_000)
    panel.toggle()

    qtbot.waitUntil(lambda: panel._spectrogram._position_s > 60.0)
    assert panel._spectrogram._position_s < 61.0


def test_pausing_puts_the_marker_on_the_player_position(qtbot, monkeypatch):
    panel, player = _panel_with_player(qtbot, monkeypatch)
    panel.play_detection("a.flac", DetectionRegion(10.0, 13.0))
    player.finish_loading()
    qtbot.wait(50)

    panel.toggle()

    assert panel._spectrogram._position_s == 10.0


def test_the_time_label_uses_tabular_digits(qtbot):
    panel = AudioPlayerPanel()
    qtbot.addWidget(panel)
    font = panel._time_label.font()
    assert font.featureValue(QFont.Tag("tnum")) == 1
    assert font.pixelSize() == 10
