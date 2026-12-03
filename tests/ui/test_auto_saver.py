import pytest

from pam_analyzer.ui.auto_saver import AutoSaver

pytestmark = pytest.mark.usefixtures("short_save_delays")


class FlakyWrite:
    """A write function that fails its next `failures` calls like a file a sync client has locked."""

    def __init__(self) -> None:
        self.writes = 0
        self.attempts = 0
        self.failures = 0

    def __call__(self) -> None:
        self.attempts += 1
        if self.failures:
            self.failures -= 1
            raise PermissionError("locked by the sync client")
        self.writes += 1


@pytest.fixture
def write() -> FlakyWrite:
    return FlakyWrite()


@pytest.fixture
def saver(write: FlakyWrite) -> AutoSaver:
    return AutoSaver(write.__call__)


@pytest.fixture
def failures(saver: AutoSaver) -> list[str]:
    reported: list[str] = []
    saver.saveFailed.connect(reported.append)
    return reported


def test_a_burst_of_changes_is_written_once(qtbot, saver: AutoSaver, write: FlakyWrite) -> None:
    for _ in range(3):
        saver.schedule()
    assert write.writes == 0
    qtbot.waitUntil(lambda: write.writes == 1)
    qtbot.wait(50)
    assert write.writes == 1


def test_continuous_changes_are_written_by_the_maximum_wait(qtbot, saver: AutoSaver, write: FlakyWrite) -> None:
    # Each change comes before the 20 ms debounce runs out, so only the 200 ms maximum wait writes.
    changes = 0
    while not write.writes:
        changes += 1
        assert changes < 100, "never written"
        saver.schedule()
        qtbot.wait(5)
    assert changes > 1


def test_a_flush_without_changes_writes_nothing(saver: AutoSaver, write: FlakyWrite) -> None:
    assert saver.flush(wait=True)
    assert write.attempts == 0


def test_discarded_changes_are_not_written(qtbot, saver: AutoSaver, write: FlakyWrite) -> None:
    saver.schedule()
    saver.discard()
    saver.flush()
    qtbot.wait(50)
    assert write.attempts == 0


def test_a_locked_file_is_retried_without_an_error(
    qtbot, saver: AutoSaver, write: FlakyWrite, failures: list[str]
) -> None:
    write.failures = 2
    saver.schedule()
    qtbot.waitUntil(lambda: write.writes == 1)
    assert failures == []


def test_a_change_during_the_retries_is_written_by_the_next_retry(
    qtbot, saver: AutoSaver, write: FlakyWrite
) -> None:
    write.failures = 1
    saver.schedule()
    qtbot.waitUntil(lambda: write.failures == 0)
    saver.schedule()
    qtbot.waitUntil(lambda: write.writes == 1)
    qtbot.wait(50)
    assert write.attempts == 2


def test_failing_retries_are_reported_once_until_a_write_succeeds(
    qtbot, saver: AutoSaver, write: FlakyWrite, failures: list[str]
) -> None:
    write.failures = 99
    saver.schedule()
    qtbot.waitUntil(lambda: len(failures) == 1)

    saver.schedule()
    qtbot.wait(150)
    assert len(failures) == 1

    write.failures = 0
    saver.flush()
    assert write.writes == 1
    write.failures = 99
    saver.schedule()
    qtbot.waitUntil(lambda: len(failures) == 2)
    assert failures[0] == "locked by the sync client"


def test_the_first_change_after_a_reported_failure_is_debounced_again(
    qtbot, saver: AutoSaver, write: FlakyWrite, failures: list[str]
) -> None:
    write.failures = 99
    saver.schedule()
    qtbot.waitUntil(lambda: failures != [])
    attempts = write.attempts
    saver.schedule()
    assert write.attempts == attempts
    qtbot.waitUntil(lambda: write.attempts > attempts)


def test_a_waiting_flush_retries_a_locked_file(saver: AutoSaver, write: FlakyWrite) -> None:
    write.failures = 3
    saver.schedule()
    assert saver.flush(wait=True)
    assert write.writes == 1


def test_a_waiting_flush_that_keeps_failing_reports_at_once(
    saver: AutoSaver, write: FlakyWrite, failures: list[str], caplog
) -> None:
    write.failures = 999
    saver.schedule()
    assert not saver.flush(wait=True)
    assert failures == ["locked by the sync client"]
    assert "locked by the sync client" in caplog.text


def test_a_waiting_flush_gives_up_at_once_on_a_reported_failure(
    qtbot, saver: AutoSaver, write: FlakyWrite, failures: list[str]
) -> None:
    """A read-only file must not freeze each project switch for FLUSH_RETRY_S."""
    write.failures = 999
    saver.schedule()
    qtbot.waitUntil(lambda: failures != [])
    attempts = write.attempts
    saver.flush(wait=True)
    assert write.attempts == attempts + 1
    assert len(failures) == 1
