"""The only module that calls soundfile, serialized by one process-wide lock.

libsndfile corrupts the heap on Windows when two threads call it at once.
Every function here holds one lock for the duration of one soundfile call,
so callers on any thread are safe without coordinating with each other.

hold_lock() takes the same lock for a whole block. The analysis run holds it
for its entire duration, which can be hours, because birdnet calls
sf.info on its own thread in this process and those calls cannot be
wrapped. Any audio_io call made while a run is under way blocks until the
run ends. Today the tab lock keeps such calls from being requested during a
run. A future feature that reads audio during a run would hang. A warning is
logged when a call waits for the lock longer than a second, so such a case
shows up in the log.
"""

import logging
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import soundfile as sf

log = logging.getLogger(__name__)

_SLOW_WAIT_S = 1.0

# Reentrant so that code running under hold_lock() can still call the
# wrappers on the same thread instead of deadlocking.
_lock = threading.RLock()
_holder = ""


@dataclass(frozen=True)
class AudioInfo:
    """Header fields of an audio file."""

    samplerate: int
    frames: int
    channels: int
    duration: float
    format: str
    subtype: str


@contextmanager
def hold_lock(holder: str) -> Generator[None]:
    """Hold the libsndfile lock for the whole block.

    *holder* names the block in the slow-wait warnings of other callers.
    The analysis run holds this for hours, and every other audio_io call
    blocks until it releases the lock, so never hold it around work that
    waits for another thread's audio I/O.
    """
    global _holder
    _acquire(holder)
    previous, _holder = _holder, holder
    try:
        yield
    finally:
        _holder = previous
        _lock.release()


def _acquire(caller: str) -> None:
    if _lock.acquire(timeout=_SLOW_WAIT_S):
        return
    t0 = time.monotonic()
    log.warning("%s waits for the libsndfile lock held by %s", caller, _holder or "another call")
    _lock.acquire()
    log.info("%s got the libsndfile lock after %.1f s", caller, _SLOW_WAIT_S + time.monotonic() - t0)


@contextmanager
def _locked(caller: str) -> Generator[None]:
    _acquire(caller)
    try:
        yield
    finally:
        _lock.release()


def info(path: Path) -> AudioInfo:
    """Read *path*'s header."""
    with _locked(f"info({path.name})"):
        i = sf.info(path)
    return AudioInfo(
        samplerate=i.samplerate,
        frames=i.frames,
        channels=i.channels,
        duration=i.duration,
        format=i.format,
        subtype=i.subtype,
    )


def read(
    path: Path,
    *,
    dtype: Literal["float64", "float32", "int32", "int16"] = "float64",
    start: int = 0,
    stop: int | None = None,
) -> tuple[np.ndarray, int]:
    """Decode frames *start* to *stop* of *path*, returning (data, samplerate)."""
    with _locked(f"read({path.name})"):
        return sf.read(path, dtype=dtype, start=start, stop=stop)


def write(path: Path, data: np.ndarray, samplerate: int, *, format: str, subtype: str) -> None:
    """Encode *data* to *path*."""
    with _locked(f"write({path.name})"):
        sf.write(path, data, samplerate, format=format, subtype=subtype)


def check_format(format: str, subtype: str) -> bool:
    """True if libsndfile can write *subtype* in *format*."""
    with _locked("check_format"):
        return sf.check_format(format, subtype)
