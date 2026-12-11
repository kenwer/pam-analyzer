"""A stand-in for a loaded birdnet model, for runner tests that load no model.

predict_session keeps its options. The session hands each file's canned rows
to on_file_complete, last file first, because the lib calls back in the order
files finish. A raising callback surfaces as the lib documents it, as a
RuntimeError chained from the callback's own exception, whose message ends in
the session log line when the model has a session_log.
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
    def __init__(self, unreadable: set[Path]) -> None:
        self._unreadable = unreadable

    def get_unprocessed_files(self) -> set[Path]:
        return self._unreadable


class FakeSession:
    def __init__(
        self, rows: list[dict[str, Any]], options: dict[str, Any], session_log: Path | None, unreadable: set[Path]
    ) -> None:
        self._rows = rows
        self.options = options
        self._session_log = session_log
        self._unreadable = unreadable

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
                message = f"{type(exc).__name__}: {exc}"
                if self._session_log is not None:
                    message += f"\n\nAnalysis was cancelled. Please check the logs: {self._session_log}"
                raise RuntimeError(message) from exc
        return _RunResult(self._unreadable)

    def cancel(self) -> None:  # pragma: no cover
        pass


class FakeModel:
    def __init__(
        self, rows: list[dict[str, Any]], *, session_log: Path | None = None, unreadable: set[Path] | None = None
    ) -> None:
        self._rows = rows
        self._session_log = session_log
        self._unreadable = unreadable or set()
        self.sessions: list[FakeSession] = []

    def predict_session(self, **options: Any) -> FakeSession:
        session = FakeSession(self._rows, options, self._session_log, self._unreadable)
        self.sessions.append(session)
        return session
