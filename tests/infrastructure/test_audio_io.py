"""audio_io is the only soundfile caller, and its lock keeps libsndfile single-threaded (invariant 1)."""

import ast
import logging
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

import pam_analyzer
from pam_analyzer.infrastructure import audio_io

SR = 8_000
_SRC = Path(pam_analyzer.__file__).parent


def _imports_soundfile(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "soundfile" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "soundfile":
            return True
    return False


def test_invariant_1_only_audio_io_imports_soundfile() -> None:
    offenders = [
        str(path.relative_to(_SRC))
        for path in sorted(_SRC.rglob("*.py"))
        if path.name != "audio_io.py" and _imports_soundfile(ast.parse(path.read_bytes(), filename=str(path)))
    ]
    assert offenders == []
    assert _imports_soundfile(ast.parse((_SRC / "infrastructure" / "audio_io.py").read_bytes()))


def test_invariant_1_lock_serializes_concurrent_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "a.flac"
    sf.write(path, np.zeros(SR // 10, dtype=np.int16), SR, subtype="PCM_16", format="FLAC")
    real_read = sf.read
    inside = 0
    most_inside = 0
    count_lock = threading.Lock()

    def slow_read(*args, **kwargs):
        nonlocal inside, most_inside
        with count_lock:
            inside += 1
            most_inside = max(most_inside, inside)
        time.sleep(0.02)
        try:
            return real_read(*args, **kwargs)
        finally:
            with count_lock:
                inside -= 1

    monkeypatch.setattr(sf, "read", slow_read)
    threads = [threading.Thread(target=audio_io.read, args=(path,), kwargs={"dtype": "int16"}) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not any(t.is_alive() for t in threads)
    assert most_inside == 1


def test_invariant_1_hold_lock_blocks_other_threads_and_warns_after_a_slow_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(audio_io, "_SLOW_WAIT_S", 0.05)
    other = threading.Thread(target=audio_io.check_format, args=("FLAC", "PCM_16"))

    with caplog.at_level(logging.WARNING, logger=audio_io.__name__), audio_io.hold_lock("test run"):
        other.start()
        other.join(timeout=0.3)
        assert other.is_alive()
    other.join(timeout=5)

    assert not other.is_alive()
    assert any("held by test run" in r.getMessage() for r in caplog.records)


def test_wrappers_can_be_called_on_the_thread_that_holds_the_lock() -> None:
    with audio_io.hold_lock("test run"):
        assert audio_io.check_format("FLAC", "PCM_16")


def test_info_read_and_write_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "a.flac"
    audio = np.arange(SR // 10, dtype=np.int16)
    audio_io.write(path, audio, SR, format="FLAC", subtype="PCM_16")

    info = audio_io.info(path)
    decoded, sr = audio_io.read(path, dtype="int16", start=10, stop=20)

    assert (info.samplerate, info.frames, info.format, info.subtype) == (SR, len(audio), "FLAC", "PCM_16")
    assert sr == SR
    np.testing.assert_array_equal(decoded, audio[10:20])
