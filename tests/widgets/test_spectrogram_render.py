import numpy as np
import pytest
from PySide6.QtTest import QSignalSpy
from scipy.signal import ShortTimeFFT
from scipy.signal.windows import hann

from pam_analyzer.infrastructure import audio_io
from pam_analyzer.widgets.spectrogram import render
from pam_analyzer.widgets.spectrogram.render import (
    _INFERNO_RGBA,
    HOP,
    DetailRequest,
    OpenRequest,
    SpectrogramRenderer,
    halve,
    spectrum_db,
)

_SR = 8000
# A plot width that puts one STFT hop in each device pixel of a one second view
_HOP_PER_PIXEL = _SR / HOP


@pytest.fixture
def recording(tmp_path):
    """A 10 s noise recording, in stereo to cover the downmix."""
    path = tmp_path / "noise.wav"
    rng = np.random.default_rng(0)
    audio_io.write(path, rng.standard_normal((10 * _SR, 2)) * 0.1, _SR, format="WAV", subtype="FLOAT")
    return path


@pytest.mark.parametrize("factor", [1, 3])
def test_a_chunked_spectrum_equals_the_whole_file_stft(recording, monkeypatch, factor):
    monkeypatch.setattr(render, "_CHUNK_COLUMNS", 7)
    sft = ShortTimeFFT(hann(2 * HOP), hop=HOP, fs=_SR)
    data, _ = audio_io.read(recording)
    whole = 10 * np.log10(sft.spectrogram(data.mean(axis=1)) + 1e-10)
    columns = whole.shape[1] // factor * factor
    expected = whole[:, :columns].reshape(len(whole), -1, factor).max(axis=2)

    assert np.allclose(spectrum_db(recording, sft, 0, columns, factor), expected, atol=1e-3)


def test_halving_repeats_the_last_of_an_odd_column_count():
    indices = np.array([[1, 5, 2, 0, 7]], dtype=np.uint8)

    assert halve(indices).tolist() == [[5, 2, 7]]


def test_an_opened_recording_halves_its_levels_down_to_the_narrowest(recording, monkeypatch):
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    monkeypatch.setattr(render, "_MIN_LEVEL_COLUMNS", 16)
    renderer = SpectrogramRenderer()
    opened = QSignalSpy(renderer.opened)
    ready = QSignalSpy(renderer.levels_ready)

    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL))

    info = opened.at(0)[0]
    levels = ready.at(0)[0]
    # 10 s at this hop is 158 columns, pooled by 3 to fit in 64
    assert [level.image.width() for level in levels] == [53, 27, 14]
    assert all(level.covers(0.0, info.total_s) for level in levels)
    assert info.hop_s == HOP / _SR
    assert info.max_hz == _SR / 2


def test_a_detail_tile_covers_its_window_at_no_coarser_than_asked(recording, monkeypatch):
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    renderer = SpectrogramRenderer()
    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL))
    ready = QSignalSpy(renderer.detail_ready)

    renderer.request_detail(DetailRequest(1, 2.0, 3.0, 3.5 * HOP / _SR))

    tile = ready.at(0)[0]
    assert tile.covers(2.0, 3.0)
    assert tile.column_s == pytest.approx(3 * HOP / _SR)


def test_a_long_recording_sends_a_preview_of_its_detection_before_the_levels(recording, monkeypatch):
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    renderer = SpectrogramRenderer()
    sent = []
    renderer.opened.connect(lambda info, _seq: sent.append(("opened", info)))
    renderer.detail_ready.connect(lambda tile, _seq: sent.append(("detail", tile)))
    renderer.levels_ready.connect(lambda levels, _seq: sent.append(("levels", levels)))

    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL / 3.5))

    assert [kind for kind, _ in sent] == ["opened", "detail", "levels"]
    preview = sent[1][1]
    # Pooled as a detail tile of that view would be, so the view needs no other
    assert preview.covers(2.0, 3.0) and preview.column_s == pytest.approx(3 * HOP / _SR)


@pytest.mark.parametrize(("dbfs", "expected_index"), [(0.0, 255), (-20.0, 255), (-55.0, 127), (-90.0, 0)])
def test_colors_scale_to_fixed_levels_not_to_the_recording(tmp_path, dbfs, expected_index):
    """The colormap spans -90 to -20 dB relative to a full-scale sine, whatever else the recording holds."""
    path = tmp_path / "sine.wav"
    # 1 kHz is bin 128 of this window at this rate, so the sine falls in one row
    t = np.arange(10 * _SR) / _SR
    audio_io.write(path, 10 ** (dbfs / 20) * np.sin(2 * np.pi * 1000.0 * t), _SR, format="WAV", subtype="FLOAT")
    renderer = SpectrogramRenderer()
    ready = QSignalSpy(renderer.levels_ready)

    renderer.open_recording(OpenRequest(str(path), 1, 2.0, 3.0, _HOP_PER_PIXEL))

    image = ready.at(0)[0][0].image
    color = image.pixelColor(image.width() // 2, image.height() - 1 - 128)
    rgba = np.array([color.red(), color.green(), color.blue(), color.alpha()])
    index = int(np.abs(_INFERNO_RGBA.astype(int) - rgba).sum(axis=1).argmin())
    assert abs(index - expected_index) <= 1


def test_a_short_recording_sends_no_preview(recording):
    renderer = SpectrogramRenderer()
    sent = []
    renderer.opened.connect(lambda _info, _seq: sent.append("opened"))
    renderer.detail_ready.connect(lambda _tile, _seq: sent.append("detail"))
    renderer.levels_ready.connect(lambda _levels, _seq: sent.append("levels"))

    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL))

    assert sent == ["opened", "levels"]


def test_a_preview_near_the_file_start_fills_the_view_the_widget_opens_at(recording, monkeypatch):
    """A window starting before the file opens at 0 s, with the same span."""
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    renderer = SpectrogramRenderer()
    ready = QSignalSpy(renderer.detail_ready)

    renderer.open_recording(OpenRequest(str(recording), 1, -2.0, 4.0, _HOP_PER_PIXEL))

    assert ready.at(0)[0].covers(0.0, 6.0)


def test_an_open_superseded_before_it_starts_sends_nothing(recording):
    renderer = SpectrogramRenderer()
    renderer.latest_seq = 2
    sent = []
    for signal in (renderer.opened, renderer.detail_ready, renderer.levels_ready, renderer.failed):
        signal.connect(lambda *args: sent.append(args))

    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL))

    assert sent == []


def test_an_open_superseded_while_it_reads_stops_at_the_next_chunk(recording, monkeypatch):
    monkeypatch.setattr(render, "_CHUNK_COLUMNS", 7)
    renderer = SpectrogramRenderer()
    read = render.audio_io.read
    reads = []

    def read_then_supersede(*args, **kwargs):
        reads.append(args)
        renderer.latest_seq = 2  # as the GUI thread does when it asks for a newer recording
        return read(*args, **kwargs)

    monkeypatch.setattr(render.audio_io, "read", read_then_supersede)
    levels = QSignalSpy(renderer.levels_ready)
    failed = QSignalSpy(renderer.failed)

    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL))

    assert len(reads) == 1
    assert levels.count() == 0 and failed.count() == 0


def test_a_detail_asked_for_while_the_levels_are_read_is_sent_before_them(recording, monkeypatch):
    """A detection away from the preview shows after one chunk, not after the whole recording."""
    monkeypatch.setattr(render, "OVERVIEW_COLUMNS", 64)
    monkeypatch.setattr(render, "_CHUNK_COLUMNS", 7)
    renderer = SpectrogramRenderer()
    sent = []
    renderer.detail_ready.connect(lambda tile, _seq: sent.append(("detail", tile)))
    renderer.levels_ready.connect(lambda _levels, _seq: sent.append(("levels", None)))

    def ask_for_a_detail(_info, seq):
        # The renderer's own signal, so this runs before the levels, as the GUI thread's request would
        with renderer._detail_lock:
            renderer._detail_request = DetailRequest(seq, 7.0, 8.0, HOP / _SR)

    renderer.opened.connect(ask_for_a_detail)

    renderer.open_recording(OpenRequest(str(recording), 1, 2.0, 3.0, _HOP_PER_PIXEL))

    assert [kind for kind, _ in sent] == ["detail", "detail", "levels"]
    assert sent[1][1].covers(7.0, 8.0)
