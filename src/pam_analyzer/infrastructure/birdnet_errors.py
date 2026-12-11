"""Reading the RuntimeError of a failed birdnet run.

birdnet documents its message as what happened, a blank line, and a last line
that names the session log: 'Analysis was cancelled. Please check the logs:
<path>'. A failure ends with that line too, so it is no text for a user, and
it is the only public way to the session log.
"""

from __future__ import annotations

import re
from pathlib import Path

_LOG_LINE = re.compile(r"Analysis was cancelled\. Please check the logs: .+")
# A message that names no cause can still end in the log path, as the one for
# results that never arrived does.
_LOG_PATH = re.compile(r"Please check the logs: (.+)\Z")

NO_CAUSE_MESSAGE = "The analysis stopped without naming a cause. birdnet's session log is in the log folder."


def session_log_path(exc: BaseException) -> Path | None:
    """The session log the message of a failed run names, or None."""
    match = _LOG_PATH.search(str(exc).strip())
    return Path(match.group(1).strip()) if match else None


def failure_message(exc: BaseException) -> str:
    """What happened, without birdnet's log line. Any other message comes back unchanged."""
    text = str(exc).strip()
    head, _, last = text.rpartition("\n\n")
    if _LOG_LINE.fullmatch(last):
        return head.strip() or NO_CAUSE_MESSAGE
    return text or type(exc).__name__
