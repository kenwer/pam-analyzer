"""Shared helpers for the widget tests."""

from PySide6.QtGui import QColor, QPalette


def _palette(background: QColor, text: QColor) -> QPalette:
    """Every role set, so no role falls back to a light default."""
    palette = QPalette()
    for role in QPalette.ColorRole:
        if role != QPalette.ColorRole.NColorRoles:
            palette.setColor(role, background)
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
        QPalette.ColorRole.BrightText,
    ):
        palette.setColor(role, text)
    return palette


LIGHT = _palette(QColor(245, 245, 245), QColor(20, 20, 20))
DARK = _palette(QColor(30, 30, 30), QColor(230, 230, 230))
