"""The comma-separated format of the species tables, the shipped ones and their supplements in scripts/.

A line starting with '#' is a comment and a blank line is ignored, so a
table can explain itself above and between its rows. The first other line is
the column header. Fields are trimmed, and a field holding a comma is quoted.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator


def read_rows(text: str) -> Iterator[tuple[int, tuple[str, ...]]]:
    """The fields of each line that is neither blank nor a comment, with its line number, counted from 1.

    Each line is parsed alone, so line numbers stay exact and a field cannot
    span lines.
    """
    for number, line in enumerate(text.splitlines(), start=1):
        if line.strip() and not line.lstrip().startswith("#"):
            fields = next(csv.reader([line], skipinitialspace=True))
            yield number, tuple(field.strip() for field in fields)


def format_row(fields: Iterable[str]) -> str:
    """One line of a table, quoting only the fields that need it."""
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerow(fields)
    return out.getvalue()
