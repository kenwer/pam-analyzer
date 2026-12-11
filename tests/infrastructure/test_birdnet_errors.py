"""Reading birdnet's failed-run message, in the shapes its errors page documents."""

from pathlib import Path

from pam_analyzer.infrastructure.birdnet_errors import NO_CAUSE_MESSAGE, failure_message, session_log_path

_LOG = "/var/folders/T/birdnet_session_2b5417c3b4d5ff8c.log"
_LAST_LINE = f"Analysis was cancelled. Please check the logs: {_LOG}"


def test_a_process_failure_shows_what_happened_without_the_log_line() -> None:
    exc = RuntimeError(
        "Pipeline process '2b541-Producer-0' failed: ValueError: 2-D audio data must have more than one channel, got 1."
        f"\n\n{_LAST_LINE}"
    )

    assert failure_message(exc) == (
        "Pipeline process '2b541-Producer-0' failed: ValueError: 2-D audio data must have more than one channel, got 1."
    )
    assert session_log_path(exc) == Path(_LOG)


def test_a_failure_without_a_cause_does_not_read_as_cancelled() -> None:
    exc = RuntimeError(_LAST_LINE)

    assert failure_message(exc) == NO_CAUSE_MESSAGE
    assert session_log_path(exc) == Path(_LOG)


def test_results_that_never_arrived_name_the_log_in_their_own_words() -> None:
    exc = RuntimeError(f"Only 3 of 5 results arrived within 30 s of the senders finishing. Please check the logs: {_LOG}")

    assert failure_message(exc) == str(exc)
    assert session_log_path(exc) == Path(_LOG)


def test_any_other_error_comes_back_unchanged() -> None:
    exc = OSError("No space left on device")

    assert failure_message(exc) == "No space left on device"
    assert session_log_path(exc) is None


def test_an_error_without_a_message_is_named_by_its_type() -> None:
    assert failure_message(MemoryError()) == "MemoryError"
