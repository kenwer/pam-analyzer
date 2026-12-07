"""File names of exported audio snippets."""

import re
import unicodedata
from datetime import datetime

from .detection import Detection
from .enums import VerifiedState

_SNIPPET_STATUS = {
    VerifiedState.TRUE: "confirmed",
    VerifiedState.FALSE: "incorrect",
    VerifiedState.UNCERTAIN: "uncertain",
    VerifiedState.RECHECK: "recheck",
}
_SNIPPET_COMMENT_CHARS = 20


def _safe_field(text: str) -> str:
    """Reduce *text* to letters, digits, '-', '.' and single underscores.

    The result never contains "__", which separates the fields of a snippet
    filename.
    """
    # NFC first: a decomposed umlaut's combining mark is not a letter.
    text = unicodedata.normalize("NFC", text or "")
    text = text.replace("'", "").replace("’", "")
    return re.sub(r"(?:[^\w.-]|_)+", "_", text).strip("_.-")


def snippet_filename(d: Detection, start: float, end: float) -> str:
    """Build the .flac filename of an exported snippet.

    The fields are joined by "__". The README documents the format.
    """
    try:
        stamp = datetime.fromisoformat(d.recording_time).strftime("%Y%m%d_%H%M%S")
    except (ValueError, TypeError):
        stamp = _safe_field(d.recording_time) or "unknown_time"
    corrected = _safe_field(d.corrected_species)
    if not corrected:
        status = _SNIPPET_STATUS.get(d.verified, "")
    elif d.verified in (VerifiedState.UNCERTAIN, VerifiedState.RECHECK):
        status = f"corrected_{_SNIPPET_STATUS[d.verified]}"
    else:
        # The status describes the species in the name, so not "incorrect".
        status = "corrected"
    comment = _safe_field(_safe_field(d.comment)[:_SNIPPET_COMMENT_CHARS])
    parts = [
        _safe_field(d.campaign) or "unknown",
        _safe_field(d.aru) or "unknown",
        corrected or _safe_field(d.species) or _safe_field(d.scientific_name) or "unknown",
        stamp,
        f"{start:.1f}-{end:.1f}",
        _safe_field(d.model) or "unknown",
        f"conf{d.confidence:.2f}",
        status,
        f"comment_{comment}" if comment else "",
    ]
    return "__".join(p for p in parts if p) + ".flac"


def unique_snippet_filename(name: str, used: set[str]) -> str:
    """Return *name*, or *name* with a "__2", "__3", ... counter if *used* holds it.

    The result is added to *used*. Only names within one export count, so
    exporting into the same folder again still replaces the earlier files.
    """
    stem, suffix = name.rsplit(".", 1)
    candidate, n = name, 1
    while candidate in used:
        n += 1
        candidate = f"{stem}__{n}.{suffix}"
    used.add(candidate)
    return candidate
