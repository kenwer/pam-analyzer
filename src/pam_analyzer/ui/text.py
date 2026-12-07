"""Plain-text formatting shared by the panels."""

import math


def plural(n: int, noun: str) -> str:
    """Format a count with its noun, adding a trailing 's' unless n is 1."""
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"

# Placeholder shown wherever a byte total is not yet known, until the size pass fills it in
SIZE_PENDING = "computing..."


def format_bytes(n: int) -> str:
    """Render bytes as KB / MB / GB. Decimal thousands, since users think in MB."""
    if n < 1000:
        return f"{n} B"
    if n < 1_000_000:
        return f"{n / 1_000:.1f} KB"
    if n < 1_000_000_000:
        return f"{n / 1_000_000:.1f} MB"
    return f"{n / 1_000_000_000:.2f} GB"


def format_size(n: int | None) -> str:
    """Human-readable bytes, or a placeholder while the size pass is pending."""
    return SIZE_PENDING if n is None else format_bytes(n)


def to_mb(n_bytes: int) -> int:
    """Whole decimal megabytes, rounded up so a partial one still shows."""
    return math.ceil(n_bytes / 1_000_000)
