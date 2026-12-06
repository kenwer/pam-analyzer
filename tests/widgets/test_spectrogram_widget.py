"""SpectrogramWidget must stop its render thread when the widget goes away.

Deleting a QThread that still runs calls abort() and kills the process. The
thread is a child of the widget, so it is deleted with it, and the widget's
destroyed signal has to stop it first. A deleted thread wrapper therefore
proves nothing on its own, so the tests also watch its finished signal.
"""

import gc

import shiboken6
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QVBoxLayout, QWidget

from pam_analyzer.widgets.spectrogram_widget import SpectrogramWidget


def test_dropping_the_widget_stops_its_render_thread(qtbot):
    widget = SpectrogramWidget()
    thread = widget._thread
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
    thread = widget._thread
    assert thread.isRunning()
    finished = QSignalSpy(thread.finished)

    del widget
    del layout
    del parent
    gc.collect()

    assert finished.count() == 1
    assert not shiboken6.isValid(thread)


def test_the_render_thread_is_owned_by_its_widget(qtbot):
    """PySide's atexit hook deletes every QObject still owned by Python, in
    no fixed order. A Python-owned thread could go before the widget whose
    destroyed signal stops it, which aborts the process at exit.
    """
    widget = SpectrogramWidget()
    qtbot.addWidget(widget)

    assert widget._thread.parent() is widget
    assert not shiboken6.ownedByPython(widget._thread)
