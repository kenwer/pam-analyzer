from PySide6.QtGui import QImage

from pam_analyzer.widgets.spectrogram.render import RecordingInfo, Tile
from pam_analyzer.widgets.spectrogram.tile_set import TileSet
from pam_analyzer.widgets.spectrogram.time_view import TimeView

_HOP_S = 0.1


def _tile(start_s: float, end_s: float, column_s: float) -> Tile:
    return Tile(QImage(round((end_s - start_s) / column_s), 4, QImage.Format.Format_RGBA8888), start_s, end_s)


def _tiles(*level_column_s: float) -> TileSet:
    """A 100 s recording with a level per column size, the finest first."""
    tiles = TileSet(RecordingInfo(100.0, _HOP_S, 4000.0))
    tiles.levels = tuple(_tile(0.0, 100.0, column_s) for column_s in level_column_s)
    return tiles


def _view(start_s: float = 0.0, end_s: float = 100.0) -> TimeView:
    view = TimeView()
    view.reset(100.0)
    view.show(start_s, end_s)
    return view


def test_the_best_tile_is_the_coarsest_with_a_column_per_pixel():
    tiles = _tiles(0.2, 0.4, 0.8)

    assert tiles.best(_view(), pixel_s=0.5) is tiles.levels[1]
    assert not tiles.needs_detail(_view(), pixel_s=0.5)


def test_a_view_finer_than_the_levels_needs_a_detail():
    tiles = _tiles(0.2, 0.4)

    assert tiles.needs_detail(_view(10.0, 20.0), pixel_s=0.15)


def test_a_detail_covering_the_view_suits_it():
    tiles = _tiles(0.2, 0.4)
    tiles.detail = _tile(5.0, 25.0, 0.125)

    assert tiles.best(_view(10.0, 20.0), pixel_s=0.15) is tiles.detail
    assert not tiles.needs_detail(_view(10.0, 20.0), pixel_s=0.15)


def test_one_hop_per_column_suits_a_view_closer_in_than_that():
    tiles = _tiles(0.2)
    tiles.detail = _tile(5.0, 25.0, _HOP_S)

    assert not tiles.needs_detail(_view(10.0, 11.0), pixel_s=0.01)


def test_the_coarsest_level_suits_a_view_wider_than_it_needs():
    """A coarser tile would read the whole recording again, for a plot narrower than the narrowest level."""
    tiles = _tiles(0.2, 0.4)

    assert not tiles.needs_detail(_view(), pixel_s=2.0)


def test_no_detail_is_needed_before_the_levels():
    tiles = _tiles()

    assert not tiles.needs_detail(_view(10.0, 20.0), pixel_s=0.15)


def test_before_the_levels_a_short_view_the_preview_does_not_cover_needs_a_detail():
    tiles = _tiles()
    tiles.detail = _tile(5.0, 25.0, 0.15)

    assert tiles.needs_detail(_view(60.0, 70.0), pixel_s=0.15)


def test_before_the_levels_a_wide_view_waits_for_them():
    """Its detail would read much of what the levels are reading."""
    tiles = _tiles()
    tiles.detail = _tile(5.0, 25.0, 0.15)

    assert not tiles.needs_detail(_view(30.0, 90.0), pixel_s=0.15)


def test_before_the_levels_the_preview_is_drawn_even_when_the_view_has_partly_left_it():
    tiles = _tiles()
    tiles.detail = _tile(5.0, 25.0, 0.15)

    assert tiles.best(_view(20.0, 30.0), pixel_s=0.15) is tiles.detail


def test_a_preview_coarser_than_the_finest_level_is_ranked_by_its_columns():
    """A preview rendered for a narrow plot can sit between two levels."""
    tiles = _tiles(0.2, 0.4)
    tiles.detail = _tile(0.0, 100.0, 0.25)

    assert tiles.best(_view(), pixel_s=0.3) is tiles.detail
