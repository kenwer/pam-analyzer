"""Audio snippet extraction."""

from pathlib import Path

from . import audio_io


def extract_snippet(src: Path, start: float, end: float, dst: Path) -> None:
    """Write the *start*..*end* seconds of *src* to *dst* as FLAC.

    Only the snippet's frames are decoded, and a stop past the end of the
    file is clamped by libsndfile. FLAC has no float subtype, so float
    sources are written as 24-bit PCM.
    """
    info = audio_io.info(src)
    sr = info.samplerate
    snippet, _ = audio_io.read(src, start=int(start * sr), stop=int(end * sr), dtype="float32")
    subtype = info.subtype if audio_io.check_format("FLAC", info.subtype) else "PCM_24"
    dst.parent.mkdir(parents=True, exist_ok=True)
    audio_io.write(dst, snippet, sr, format="FLAC", subtype=subtype)
