"""Moving files and folders to the system trash."""

from pathlib import Path

from PySide6.QtCore import QFile


class TrashUnavailable(OSError):
    """The path could not be moved to the trash and is still in place."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"Could not move {path.name} to the trash.")
        self.path = path


def move_to_trash(path: Path) -> None:
    """Move path to the system trash. A path that is already gone counts as moved.

    Qt only renames into a trash on the same volume and never copies, so a
    network share or a drive without a trash raises TrashUnavailable, and so
    may a file another program holds open.

    A module function, so a test can replace it. Shiboken ignores a patched QFile method.
    """
    if path.exists() and not QFile(str(path)).moveToTrash():
        raise TrashUnavailable(path)
