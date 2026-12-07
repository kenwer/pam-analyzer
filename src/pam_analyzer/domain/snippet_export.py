"""The values a snippet export takes and returns."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class SnippetJob:
    """One snippet to write: the start..end seconds of source, saved as target."""

    source: Path
    start: float
    end: float
    target: Path
    label: str  # how errors name it, the detection's file relative to the project


@dataclass(frozen=True, slots=True)
class SnippetExportResult:
    """How a snippet export ended. Cancelled exports keep the snippets they wrote."""

    folder: Path
    total: int
    exported: int = 0
    errors: tuple[str, ...] = ()
    cancelled: bool = False
