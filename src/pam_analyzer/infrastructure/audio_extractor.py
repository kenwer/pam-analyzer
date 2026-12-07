"""Audio snippet extraction."""

from collections.abc import Callable, Sequence
from pathlib import Path

from ..domain.snippet_export import SnippetExportResult, SnippetJob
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


def extract_snippets(
    folder: Path,
    jobs: Sequence[SnippetJob],
    report: Callable[[int], None],
    is_cancelled: Callable[[], bool],
) -> SnippetExportResult:
    """Write every job's snippet, reporting how many are done before each one.

    A missing source or a failed write is collected as an error and the
    export goes on. A cancel stops before the next job.
    """
    exported = 0
    errors: list[str] = []
    cancelled = False
    for done, job in enumerate(jobs):
        if is_cancelled():
            cancelled = True
            break
        report(done)
        if not job.source.exists():
            errors.append(f"missing: {job.label}")
            continue
        try:
            extract_snippet(job.source, job.start, job.end, job.target)
            exported += 1
        except Exception as exc:
            errors.append(f"{job.label}: {exc}")
    return SnippetExportResult(folder, len(jobs), exported, tuple(errors), cancelled)
