import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from pam_analyzer.app.services import Services
from pam_analyzer.domain import DetectionStore
from pam_analyzer.runtime import Notifier, TaskScope
from pam_analyzer.session import ReviewSession

pytestmark = pytest.mark.usefixtures("short_save_delays")


def _campaign(project_folder: Path, name: str) -> Path:
    folder = project_folder / name
    folder.mkdir(parents=True)
    (folder / "campaign.toml").write_text("", encoding="utf-8")
    (folder / "detections-test.csv").write_bytes(b"Species\r\nRobin\r\nWren\r\n")
    return folder


@pytest.fixture
def alpha(tmp_path: Path) -> Path:
    return _campaign(tmp_path, "alpha")


@pytest.fixture
def notifier() -> Notifier:
    return Notifier()


def _read(qtbot, review: ReviewSession, project_folder: Path) -> None:
    with qtbot.waitSignal(review.storeChanged):
        review.read(project_folder)


@pytest.fixture
def review(qtbot, services: Services, tmp_path: Path, alpha: Path, notifier: Notifier) -> ReviewSession:
    review = ReviewSession(notifier, services.tasks, services)
    _read(qtbot, review, tmp_path)
    return review


@pytest.fixture
def held_reads(monkeypatch) -> Iterator[tuple[threading.Event, threading.Event, list[Path]]]:
    """Hold each read of a project until release is set. reading is set as one starts, and folders lists them."""
    reading, release, folders = threading.Event(), threading.Event(), []
    real_load = DetectionStore.load_combined

    def held_load(folder: Path) -> DetectionStore:
        folders.append(folder)
        reading.set()
        assert release.wait(10)
        return real_load(folder)

    monkeypatch.setattr(DetectionStore, "load_combined", held_load)
    yield reading, release, folders
    release.set()


@pytest.fixture
def errors(notifier: Notifier) -> list[str]:
    reported: list[str] = []

    def record(title: str, text: str) -> None:
        reported.append(f"{title}: {text}")

    notifier.error.connect(record)
    return reported


def _edit(review: ReviewSession) -> None:
    review.set_annotations([0], "Verified", "true")


def _saved(campaign: Path) -> bool:
    return "true" in (campaign / "detections-test.csv").read_text(encoding="utf-8")


def test_an_edit_is_saved_once_edits_pause(qtbot, review: ReviewSession, notifier: Notifier, alpha: Path) -> None:
    messages: list[str] = []
    notifier.message.connect(messages.append)
    _edit(review)
    assert not _saved(alpha)
    qtbot.waitUntil(lambda: _saved(alpha))
    assert messages == ["Saved 1 edited detection(s)."]


def test_a_rejected_annotation_changes_nothing_and_schedules_no_save(qtbot, review: ReviewSession, alpha: Path) -> None:
    before = (alpha / "detections-test.csv").read_bytes()
    with pytest.raises(ValueError):
        review.set_annotations([0], "Verified", "maybe")
    with pytest.raises(ValueError):
        review.set_annotations([0], "Species", "Crow")
    assert review.flush(wait=True)
    assert (alpha / "detections-test.csv").read_bytes() == before


def test_reading_another_project_saves_the_edits_first(
    qtbot, tmp_path: Path, review: ReviewSession, alpha: Path
) -> None:
    changes: list[None] = []
    review.storeChanged.connect(lambda: changes.append(None))
    _edit(review)
    other = tmp_path / "other"
    _campaign(other, "beta")
    _read(qtbot, review, other)
    assert _saved(alpha)
    assert changes == [None]


def test_a_locked_file_is_saved_by_a_retry(
    qtbot, monkeypatch, review: ReviewSession, alpha: Path, errors: list[str]
) -> None:
    save_dirty = DetectionStore.save_dirty
    failures = 2

    def flaky(store: DetectionStore) -> int:
        nonlocal failures
        if failures:
            failures -= 1
            raise PermissionError("locked by the sync client")
        return save_dirty(store)

    monkeypatch.setattr(DetectionStore, "save_dirty", flaky)
    _edit(review)
    qtbot.waitUntil(lambda: _saved(alpha))
    assert errors == []


def test_edits_that_cannot_be_saved_are_reported_when_the_store_is_cleared(
    monkeypatch, review: ReviewSession, errors: list[str]
) -> None:
    def fail(_store: DetectionStore) -> int:
        raise PermissionError("read-only")

    monkeypatch.setattr(DetectionStore, "save_dirty", fail)
    _edit(review)
    review.clear()
    assert errors == ["Could not save detection edits: read-only"]
    assert review.store.row_count == 0


def test_a_project_that_cannot_be_read_loads_as_empty_with_an_error(
    qtbot, tmp_path: Path, review: ReviewSession, errors: list[str]
) -> None:
    other = tmp_path / "other"
    broken = _campaign(other, "broken")
    (broken / "detections-test.csv").write_bytes(b"Verified\r\nmaybe\r\n")
    _read(qtbot, review, other)
    assert review.store.row_count == 0
    assert len(errors) == 1
    assert errors[0].startswith("Could not load detections: ")


def test_a_failed_move_keeps_the_store_and_its_edits(qtbot, review: ReviewSession, alpha: Path) -> None:
    store = review.store
    with pytest.raises(OSError), review.moving_files():
        _edit(review)
        raise OSError("in use")
    assert review.store is store
    qtbot.waitUntil(lambda: _saved(alpha))


def test_edits_that_failed_to_save_do_not_recreate_a_moved_folder(
    monkeypatch, tmp_path: Path, review: ReviewSession, alpha: Path, errors: list[str]
) -> None:
    save_dirty = DetectionStore.save_dirty
    locked = True

    def save_unless_locked(store: DetectionStore) -> int:
        if locked:
            raise PermissionError("locked by the sync client")
        return save_dirty(store)

    monkeypatch.setattr(DetectionStore, "save_dirty", save_unless_locked)
    _edit(review)
    with review.moving_files():
        alpha.rename(tmp_path / "beta")
        locked = False
    assert not alpha.exists()
    assert review.store.row_count == 0
    assert errors == ["Could not save detection edits: locked by the sync client"]


def test_a_csv_that_cannot_be_read_is_reported_and_the_rest_load(
    qtbot, services: Services, tmp_path: Path, alpha: Path, notifier: Notifier, errors: list[str]
) -> None:
    broken = _campaign(tmp_path, "beta") / "detections-test.csv"
    broken.write_bytes("Species\r\nM\xf6nchsgrasm\xfccke\r\n".encode("cp1252"))
    review = ReviewSession(notifier, services.tasks, services)

    _read(qtbot, review, tmp_path)

    assert review.store.row_count == 2
    assert errors == [f"Could not load detections: {broken}: invalid utf-8 sequence"]


def test_holds_the_project_it_read_until_cleared(tmp_path: Path, review: ReviewSession) -> None:
    assert review.holds(tmp_path)
    assert not review.holds(tmp_path / "other")

    review.clear()

    assert not review.holds(tmp_path)


def test_a_store_read_elsewhere_is_adopted_with_its_folder(tmp_path: Path, review: ReviewSession) -> None:
    review.clear()
    store = DetectionStore.load_combined(tmp_path)

    review.adopt(store)

    assert review.store is store
    assert review.holds(tmp_path)


def test_edits_are_refused_while_a_load_is_awaited(qtbot, tmp_path: Path, review: ReviewSession, alpha: Path) -> None:
    _edit(review)
    with qtbot.waitSignal(review.readingChanged) as blocker:
        review.await_load()
    assert blocker.args == [True]
    assert _saved(alpha)  # the pending edit was written before the lock

    with pytest.raises(ValueError):
        review.set_annotations([1], "Verified", "false")
    with qtbot.waitSignal(review.readingChanged) as blocker:
        review.adopt(DetectionStore.load_combined(tmp_path))

    assert blocker.args == [False]
    assert review.store.frame["Verified"].to_list() == ["true", ""]
    review.set_annotations([1], "Verified", "false")


def test_a_read_that_lands_during_a_load_keeps_edits_refused(qtbot, tmp_path: Path, review: ReviewSession) -> None:
    review.await_load()

    _read(qtbot, review, tmp_path)

    assert review.reading
    with pytest.raises(ValueError):
        _edit(review)
    review.adopt(DetectionStore.load_combined(tmp_path))
    assert not review.reading
    _edit(review)


def test_a_read_that_fails_during_a_load_keeps_edits_refused(
    qtbot, tmp_path: Path, review: ReviewSession, monkeypatch
) -> None:
    def fail(_folder: Path) -> DetectionStore:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(DetectionStore, "load_combined", fail)
    review.await_load()

    _read(qtbot, review, tmp_path)

    assert review.reading


def test_clearing_during_a_load_keeps_edits_refused(review: ReviewSession) -> None:
    review.await_load()

    review.clear()

    assert review.reading


def test_a_failed_load_accepts_edits_again(review: ReviewSession) -> None:
    review.await_load()

    review.restart_dropped()

    assert not review.reading
    _edit(review)


def test_an_edit_during_a_read_is_refused_and_the_read_is_adopted(
    qtbot, tmp_path: Path, review: ReviewSession, alpha: Path, held_reads
) -> None:
    reading, release, folders = held_reads
    before = review.store
    review.read(tmp_path)
    assert reading.wait(5)

    assert review.reading
    with pytest.raises(ValueError):
        _edit(review)
    release.set()
    qtbot.waitUntil(lambda: review.store is not before)

    assert folders == [tmp_path]
    assert not review.reading
    assert not _saved(alpha)
    _edit(review)


def test_a_store_replaced_during_a_read_stays(
    qtbot, services: Services, tmp_path: Path, review: ReviewSession, held_reads
) -> None:
    reading, release, _ = held_reads
    review.read(tmp_path)
    assert reading.wait(5)

    review.clear()
    release.set()
    qtbot.waitUntil(lambda: services.tasks.running_count() == 0)
    QCoreApplication.processEvents()

    assert review.store.row_count == 0
    assert not review.holds(tmp_path)
    assert not review.reading


def test_a_read_that_fails_is_reported_and_clears_the_store(
    qtbot, tmp_path: Path, review: ReviewSession, errors: list[str], monkeypatch
) -> None:
    def fail(_folder: Path) -> DetectionStore:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(DetectionStore, "load_combined", fail)

    _read(qtbot, review, tmp_path)

    assert errors == ["Could not load detections: unreadable"]
    assert not review.holds(tmp_path)
    assert not review.reading


def test_a_read_dropped_by_leaving_the_project_starts_again(
    qtbot, services: Services, tmp_path: Path, review: ReviewSession, held_reads
) -> None:
    reading, release, folders = held_reads
    review.read(tmp_path)
    assert reading.wait(5)
    services.tasks.drain(TaskScope.PROJECT)
    services.tasks.resume(TaskScope.PROJECT)
    release.set()

    with qtbot.waitSignal(review.storeChanged):
        review.restart_dropped()

    assert folders == [tmp_path, tmp_path]
    assert review.holds(tmp_path)


def test_a_second_read_supersedes_the_first(qtbot, tmp_path: Path, review: ReviewSession, held_reads) -> None:
    reading, release, folders = held_reads
    changes: list[None] = []
    review.storeChanged.connect(lambda: changes.append(None))
    review.read(tmp_path)
    assert reading.wait(5)
    review.read(tmp_path)

    release.set()
    qtbot.waitUntil(lambda: len(folders) == 2 and changes == [None])

    with qtbot.assertNotEmitted(review.storeChanged, wait=100):
        pass
