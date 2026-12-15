from __future__ import annotations

from PySide6.QtCore import QTimer, QUrl, Signal
from PySide6.QtGui import QFont
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from .audio_output_menu import AudioOutputMenu, SpeakerButton
from .glyphs import DETECTION_START, FILE_START, PAUSE, PLAY, GlyphButton
from .playback_clock import PlaybackClock
from .spectrogram import DetectionRegion, SpectrogramWidget

# Only statuses where seeking is guaranteed to be safe.
_LOADED_STATUSES = (
    QMediaPlayer.MediaStatus.LoadedMedia,
    QMediaPlayer.MediaStatus.EndOfMedia,
)


class AudioPlayerPanel(QWidget):
    """Persistent bottom panel for audio playback.

    prepare()        — load a detection and seek to its start without playing.
    play_detection() — play the detection window, auto-stop at its end + pad_after.
    play_file()      — start free playback from the current position, no auto-stop.
    toggle()         — pause if playing, otherwise call play_file().

    Seeking keeps playing or paused as it was, and ends a detection's auto-stop.

    Signals:
        playbackStarted(file_path)  - emitted when playback begins
        playbackStopped()           - emitted when playback stops (timer or user)
    """

    playbackStarted = Signal(str)
    playbackStopped = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._player = QMediaPlayer(self)
        self._audio_out = QAudioOutput(self)
        self._player.setAudioOutput(self._audio_out)

        self._current_file: str | None = None
        self._start_time: float = 0.0
        self._end_time: float = 0.0
        self._pad_before_s: float = 0.0
        self._pad_after_s: float = 0.0

        self._stop_timer = QTimer(self)
        self._stop_timer.setSingleShot(True)
        self._stop_timer.timeout.connect(self._pause_clip)

        self._clock = PlaybackClock(self)

        # Pending-load queue: set by prepare()/play_detection() before entering the
        # load chain.  setSource(QUrl()) triggers NoMedia -> _on_media_status_changed
        # calls _begin_pending_load() which issues the real setSource().
        # This NoMedia round-trip is required because Qt's AVFoundation backend
        # coalesces rapid setSource() calls and skips the load signal.
        self._pending_load_file: str | None = None
        self._pending_auto_play: bool = False
        self._load_in_progress = False  # True between load request and LoadedMedia
        self._bounded = False  # True when stop timer should fire at detection end
        self._needs_seek_before_play = False  # Guards AVFoundation async-seek race after prepare()

        self._build_ui()

        self._player.positionChanged.connect(self._on_position_changed)
        self._player.durationChanged.connect(self._on_duration_changed)
        self._player.playbackStateChanged.connect(self._on_state_changed)
        self._player.mediaStatusChanged.connect(self._on_media_status_changed)

        self.setVisible(False)

    def prepare(
        self,
        file_path: str,
        detection: DetectionRegion,
        *,
        context_detections: list[DetectionRegion] | None = None,
    ) -> None:
        """Load a detection without playing.

        Shows the panel, seeks to the detection start - pad_before, and stops any current
        playback. Call toggle() or play_file() to start free playback afterward.
        """
        was_playing = self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        self._load_detection(
            file_path,
            detection,
            auto_play=False,
            context_detections=context_detections,
        )
        if was_playing:
            self.playbackStopped.emit()

    def play_detection(
        self,
        file_path: str,
        detection: DetectionRegion,
        *,
        context_detections: list[DetectionRegion] | None = None,
    ) -> None:
        """Play the detection window, auto-stopping at its end + pad_after."""
        self._load_detection(
            file_path,
            detection,
            auto_play=True,
            context_detections=context_detections,
        )

    def play_file(self) -> None:
        """Start free playback from the current position with no auto-stop boundary."""
        self._end_auto_stop()
        if self._load_in_progress:
            # File not yet ready; arm auto-play so seek+play happen together once
            # LoadedMedia fires.
            self._pending_auto_play = True
        elif self._needs_seek_before_play:
            # First play after prepare(): re-seek and play atomically so AVFoundation
            # applies the position before starting playback.
            self._needs_seek_before_play = False
            self._seek_to_start()
            self._player.play()
            if self._current_file:
                self.playbackStarted.emit(self._current_file)
        else:
            self._player.play()

    def toggle(self) -> None:
        """Pause if playing; start free playback otherwise."""
        if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._pending_auto_play = False
            self._player.pause()
        else:
            self.play_file()

    def update_context_detections(
        self,
        context_detections: list[DetectionRegion],
    ) -> None:
        """Refresh the spectrogram's context-detection markers without reloading audio."""
        self._spectrogram.update_context_detections(context_detections)

    def stop(self) -> None:
        """Stop playback and hide the panel."""
        self._end_auto_stop()
        self._pending_load_file = None
        self._pending_auto_play = False
        self._needs_seek_before_play = False
        self._load_in_progress = False
        self._player.stop()
        self.setVisible(False)
        self.playbackStopped.emit()

    def setPadding(self, before: float, after: float) -> None:
        """Update the playback padding window.

        If a bounded clip is currently playing, re-arms the stop timer so the
        user immediately hears the new post-roll. If paused on a loaded clip,
        re-seeks to detection start so the new pre-roll takes effect.
        """
        self._pad_before_s = max(0.0, float(before))
        self._pad_after_s = max(0.0, float(after))
        if self._bounded and self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._arm_stop_timer()
        elif self._player.mediaStatus() in _LOADED_STATUSES and not self._load_in_progress:
            self._seek_to_start()

    def _load_detection(
        self,
        file_path: str,
        detection: DetectionRegion,
        *,
        auto_play: bool,
        context_detections: list[DetectionRegion] | None = None,
    ) -> None:
        """Shared loader funneled by both prepare() and play_detection()."""
        same_file_loaded = (
            file_path == self._current_file and self._current_file is not None and not self._load_in_progress
        )
        same_file_loading = file_path == self._current_file and self._load_in_progress

        self._current_file = file_path
        self._start_time = detection.start_s
        self._end_time = detection.end_s
        self.setVisible(True)
        self._stop_timer.stop()
        self._bounded = auto_play

        if same_file_loaded:
            # File already decoded: update overlays without re-rendering the spectrogram.
            self._spectrogram.set_detection(
                detection,
                context_detections=context_detections,
            )
            self._needs_seek_before_play = not auto_play
            start_ms = self._seek_to_start()
            if auto_play:
                self._player.play()
                self._arm_stop_timer(from_ms=start_ms)
                self.playbackStarted.emit(file_path)
            elif self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._player.stop()
            return

        if same_file_loading:
            # Same file is still loading: update intent so _on_media_status_changed
            # plays (or not) when LoadedMedia fires — no second setSource needed.
            self._pending_auto_play = auto_play
            self._needs_seek_before_play = not auto_play
            self._spectrogram.set_detection(
                detection,
                context_detections=context_detections,
            )
            if auto_play:
                self.playbackStarted.emit(file_path)
            return

        # Different file or not yet loaded: full reload.
        self._spectrogram.set_audio(
            file_path,
            detection,
            context_detections=context_detections,
        )

        self._pending_load_file = file_path
        self._pending_auto_play = auto_play
        self._load_in_progress = True
        self._needs_seek_before_play = not auto_play

        if self._player.mediaStatus() == QMediaPlayer.MediaStatus.NoMedia:
            self._begin_pending_load()
        else:
            # Trigger NoMedia; _on_media_status_changed issues the actual load.
            self._player.setSource(QUrl())

        if auto_play:
            self.playbackStarted.emit(file_path)

    def _begin_pending_load(self) -> None:
        file_path = self._pending_load_file
        if file_path is None:
            return
        self._pending_load_file = None
        self._player.setSource(QUrl.fromLocalFile(file_path))

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        # NoMedia -> queue the actual load
        if self._pending_load_file is not None and status == QMediaPlayer.MediaStatus.NoMedia:
            self._begin_pending_load()
            return

        # Loaded/EndOfMedia -> seek to detection start and optionally play
        # (only when we initiated the load ourselves)
        if self._load_in_progress and self._pending_load_file is None and status in _LOADED_STATUSES:
            self._load_in_progress = False
            start_ms = self._seek_to_start()

            if self._pending_auto_play:
                self._pending_auto_play = False
                self._needs_seek_before_play = False
                self._player.play()
                if self._bounded:
                    self._arm_stop_timer(from_ms=start_ms)
            elif self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                # prepare(): stop any still-playing clip so the player is seeked but idle
                self._player.stop()

    @property
    def spectrogram(self) -> SpectrogramWidget:
        return self._spectrogram

    def seek_to_file_start(self) -> None:
        """Seek to the very beginning of the audio file (position 0)."""
        if self._load_in_progress or self._current_file is None:
            return
        self._end_auto_stop()
        self._spectrogram.reveal(0.0)
        self._set_position(0)

    def jump_to_detection(self) -> None:
        """Seek to the detection start, minus the padding before it."""
        if self._load_in_progress or self._current_file is None:
            return
        self._end_auto_stop()
        # Before the seek, so its position update finds the marker in view and does not page the view
        self._spectrogram.reveal(self._clip_start_ms() / 1000)
        self._seek_to_start()

    def _end_auto_stop(self) -> None:
        self._stop_timer.stop()
        self._bounded = False

    def _pause_clip(self) -> None:
        self._stop_timer.stop()
        self._pending_auto_play = False
        self._player.pause()
        self.playbackStopped.emit()

    def _on_output_disconnected(self) -> None:
        # Like unplugging headphones on a phone: switching to the speakers mid-clip would surprise.
        if self._pending_auto_play or self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._pause_clip()

    def _on_position_changed(self, pos_ms: int) -> None:
        duration = self._player.duration()
        self._time_label.setText(f"{_ms_to_str(pos_ms)} / {_ms_to_str(duration)}")
        self._clock.report(pos_ms / 1000)

    def _on_duration_changed(self, duration: int) -> None:
        self._time_label.setText(f"0:00 / {_ms_to_str(duration)}")

    def _on_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._play_btn.glyph = PAUSE if playing else PLAY
        if playing:
            self._clock.start()
        else:
            self._clock.stop(self._player.position() / 1000)

    def _on_seeking(self, seconds: float) -> None:
        self._time_label.setText(f"{_ms_to_str(int(seconds * 1000))} / {_ms_to_str(self._player.duration())}")

    def _on_seek_to(self, seconds: float) -> None:
        self._end_auto_stop()
        self._set_position(int(seconds * 1000))

    def _clip_start_ms(self) -> int:
        return max(0, int((self._start_time - self._pad_before_s) * 1000))

    def _seek_to_start(self) -> int:
        start_ms = self._clip_start_ms()
        self._set_position(start_ms)
        return start_ms

    def _set_position(self, ms: int) -> None:
        self._player.setPosition(ms)
        self._clock.seek(ms / 1000)

    def _arm_stop_timer(self, *, from_ms: int | None = None) -> None:
        # Pass from_ms right after a seek -- _player.position() may not yet
        # reflect the just-issued setPosition() on AVFoundation.
        end_ms = int((self._end_time + self._pad_after_s) * 1000)
        cursor_ms = self._player.position() if from_ms is None else from_ms
        remaining = max(0, end_ms - cursor_ms)
        if remaining > 0:
            self._stop_timer.start(remaining)

    def _build_ui(self) -> None:
        self._spectrogram = SpectrogramWidget()
        self._spectrogram.seekTo.connect(self._on_seek_to)
        self._spectrogram.seeking.connect(self._on_seeking)
        self._clock.moved.connect(self._spectrogram.set_position)

        self._play_btn = GlyphButton(PLAY, "Play / Pause")
        self._play_btn.clicked.connect(self.toggle)

        # The keys are bound by DetectionTable, the only place that shows the player.
        self._file_start_btn = GlyphButton(FILE_START, "Jump to file start (B)")
        self._file_start_btn.clicked.connect(self.seek_to_file_start)
        self._detection_start_btn = GlyphButton(DETECTION_START, "Jump to detection start (J)")
        self._detection_start_btn.clicked.connect(self.jump_to_detection)

        self._output_btn = SpeakerButton("Volume and audio output")
        self.output_menu = AudioOutputMenu(self._audio_out, self)
        self.output_menu.attach_button(self._output_btn)
        self.output_menu.outputDisconnected.connect(self._on_output_disconnected)

        self._time_label = QLabel("0:00 / 0:00")
        # Tabular digits keep the label from jittering while the position counts up.
        time_font = QFont(self._time_label.font())
        time_font.setPixelSize(10)
        time_font.setFeature(QFont.Tag("tnum"), 1)
        self._time_label.setFont(time_font)

        # Each layout joins its parent before anything is added to it. A
        # parentless layout keeps its contents as Python-owned references,
        # and freeing those at teardown races a collection on another thread.
        # Main layout: narrow controls column left, spectrogram right
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(4)

        controls = QVBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)
        main_layout.addLayout(controls)
        main_layout.addWidget(self._spectrogram, 1)

        # Two rows keep the column narrow, and the spectrogram gets the width.
        buttons = QGridLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(4)
        controls.addLayout(buttons)
        buttons.addWidget(self._play_btn, 0, 0)
        buttons.addWidget(self._output_btn, 0, 1)
        buttons.addWidget(self._file_start_btn, 1, 0)
        buttons.addWidget(self._detection_start_btn, 1, 1)
        controls.addWidget(self._time_label)
        controls.addStretch()


def _ms_to_str(ms: int) -> str:
    s = ms // 1000
    return f"{s // 60}:{s % 60:02d}"
