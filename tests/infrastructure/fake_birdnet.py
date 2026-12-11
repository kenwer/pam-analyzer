"""A stand-in for a loaded birdnet model, for runner tests that load no model.

predict_session keeps its options. The session hands each file's canned rows
to on_file_complete, last file first, because the lib calls back in the order
files finish. A raising callback surfaces as the lib documents it, as a
RuntimeError chained from the callback's own exception.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class _FileResult:
    def __init__(self, path: Path, rows: list[dict[str, Any]]) -> None:
        self.inputs = [str(path)]
        self._rows = rows

    def to_structured_array(self) -> list[dict[str, Any]]:
        return self._rows


class _RunResult:
    def get_unprocessed_files(self) -> set[Path]:
        return set()


class FakeSession:
    def __init__(self, rows: list[dict[str, Any]], options: dict[str, Any]) -> None:
        self._rows = rows
        self.options = options

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def run(self, files: list[Path]) -> _RunResult:
        for path in reversed(files):
            rows = [row for row in self._rows if row["input"] == str(path)]
            try:
                self.options["on_file_complete"](_FileResult(path, rows))
            except Exception as exc:
                raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc
        return _RunResult()

    def cancel(self) -> None:  # pragma: no cover
        pass


class FakeModel:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.sessions: list[FakeSession] = []

    def predict_session(self, **options: Any) -> FakeSession:
        session = FakeSession(self._rows, options)
        self.sessions.append(session)
        return session
