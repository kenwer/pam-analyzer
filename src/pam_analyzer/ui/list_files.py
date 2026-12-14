"""Opening a species list file the user dropped or picked, shared by every field that takes one."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QPlainTextEdit, QWidget

from ..domain.species_filter import read_species_list
from .toasts import show_error_toast


def accept_list_file(event: QDropEvent) -> Path | None:
    """Accept a drag or drop of one local .txt file and return its path, else ignore the event."""
    mime_data = event.mimeData()
    urls = mime_data.urls() if mime_data.hasUrls() else []
    if len(urls) == 1 and urls[0].isLocalFile() and urls[0].toLocalFile().lower().endswith(".txt"):
        event.acceptProposedAction()
        return Path(urls[0].toLocalFile())
    event.ignore()
    return None


def read_list_file(parent: QWidget, path: Path) -> str | None:
    """The file's text, or None after a toast on parent saying why it could not be read."""
    try:
        return read_species_list(path)
    except OSError as exc:
        show_error_toast(parent, "Could not read species list", f"{path.name}: {exc}")
        return None


class ListFileTextEdit(QPlainTextEdit):
    """A text field that takes a dropped species list file, and no other drop."""

    fileDropped = Signal(object)  # Path

    def dragEnterEvent(self, e: QDragEnterEvent) -> None:
        accept_list_file(e)

    def dropEvent(self, e: QDropEvent) -> None:
        if path := accept_list_file(e):
            self.fileDropped.emit(path)
