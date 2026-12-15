"""Glyph paths and GlyphButton."""

from PySide6.QtGui import QColor, QImage, QPalette

from pam_analyzer.widgets.glyphs import (
    COLLAPSE_ALL,
    DETECTION_START,
    EXPAND_ALL,
    FILE_START,
    PAUSE,
    PLAY,
    SPEAKER_LEVELS,
    WHOLE_FILE,
    ZOOM_DETECTION,
    GlyphButton,
)


def _glyph_pixels(button: GlyphButton, color: QColor) -> int:
    image = button.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    return sum(
        image.pixelColor(x, y) == color for y in range(image.height()) for x in range(image.width())
    )


def test_every_glyph_fits_the_unit_square() -> None:
    for glyph in (
        PLAY, PAUSE, FILE_START, DETECTION_START, WHOLE_FILE, ZOOM_DETECTION, EXPAND_ALL, COLLAPSE_ALL, *SPEAKER_LEVELS
    ):
        box = glyph.boundingRect()
        assert not box.isEmpty()
        assert 0 <= box.left() and box.right() <= 1 and 0 <= box.top() and box.bottom() <= 1


def test_the_speaker_body_keeps_its_size_at_every_level() -> None:
    heights = {round(glyph.boundingRect().height(), 3) for glyph in SPEAKER_LEVELS}
    assert heights == {0.8}


def test_the_button_names_itself_for_screen_readers(qtbot) -> None:
    button = GlyphButton(PLAY, "Play / Pause")
    qtbot.addWidget(button)
    assert button.accessibleName() == button.toolTip() == "Play / Pause"


def test_the_button_paints_its_glyph_in_the_text_color(qtbot) -> None:
    button = GlyphButton(PLAY, "Play")
    qtbot.addWidget(button)
    palette = button.palette()
    marker = QColor(255, 0, 255)
    palette.setColor(QPalette.ColorRole.ButtonText, marker)
    button.setPalette(palette)
    play_pixels = _glyph_pixels(button, marker)

    button.glyph = PAUSE
    assert button.glyph is PAUSE
    assert 0 < play_pixels != _glyph_pixels(button, marker)

