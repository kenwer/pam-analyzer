"""SpectrogramWidget must stop its render thread when the widget goes away.

Deleting a QThread that still runs calls abort() and kills the process. The
thread is a child of the widget's SpectrogramSource, so it is deleted with
it, and the source's destroyed signal has to stop it first. A deleted thread wrapper therefore
proves nothing on its own, so the tests also watch its finished signal.
"""

import gc
import threading
import time

import numpy as np
import shiboken6
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QVBoxLayout, QWidget

from pam_analyzer.infrastructure import audio_io
from pam_analyzer.widgets.spectrogram import DetectionRegion, SpectrogramWidget, render


def test_dropping_the_widget_stops_its_render_thread(qtbot):
    widget = SpectrogramWidget()
    thread = widget._source._thread
    assert thread.isRunning()
    finished = QSignalSpy(thread.finished)

    del widget
    gc.collect()

    assert finished.count() == 1
    assert not shiboken6.isValid(thread)


def test_destroying_the_parent_stops_the_render_thread(qtbot):
    """The path a per-test MainWindow fixture takes.

    A child widget torn down with its parent never gets a close event, so
    closeEvent would not be enough here.
    """
    parent = QWidget()
    layout = QVBoxLayout(parent)
    widget = SpectrogramWidget()
    layout.addWidget(widget)
    thread = widget._source._thread
    assert thread.isRunning()
    finished = QSignalSpy(thread.finished)

    del widget
    del layout
    del parent
    gc.collect()

    assert finished.count() == 1
    assert not shiboken6.isValid(thread)


def test_the_render_thread_is_owned_by_its_source(qtbot):
    """PySide's atexit hook deletes every QObject still owned by Python, in
    no fixed order. A Python-owned thread could go before the source whose
    destroyed signal stops it, which aborts the process at exit.
    """
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)

    assert widget._source._thread.parent() is widget._source
    assert not shiboken6.ownedByPython(widget._source._thread)


def test_dropping_the_widget_mid_read_stops_the_levels_at_the_next_chunk(qtbot, tmp_path, monkeypatch):
    """Closing must not wait for the levels of a long recording, which take seconds."""
    path = tmp_path / "noise.wav"
    audio_io.write(path, np.zeros(10 * 8000, dtype=np.float32), 8000, format="WAV", subtype="FLOAT")
    monkeypatch.setattr(render, "_CHUNK_COLUMNS", 4)
    read = render.audio_io.read
    reads = []
    reading = threading.Event()

    def slow_read(*args, **kwargs):
        reads.append(args)
        reading.set()
        time.sleep(0.01)
        return read(*args, **kwargs)

    monkeypatch.setattr(render.audio_io, "read", slow_read)
    widget = SpectrogramWidget()
    widget.set_audio(str(path), DetectionRegion(2.0, 3.0))
    assert reading.wait(5)

    del widget
    gc.collect()

    # 10 s at 8 kHz is about 157 columns, about 40 chunks of 4
    assert len(reads) < 10
