from pathlib import Path

import pytest

from pam_analyzer.domain import DetectionStore
from pam_analyzer.runtime import Notifier
from pam_analyzer.session import ReviewSession

pytestmark = pytest.mark.usefixtures("short_save_delays")


def _campaign(project_folder: Path, name: str) -> Path:
    folder = project_folder / name
    folder.mkdir(parents=True)
    (folder / "detections-test.csv").write_text("Species\r\nRobin\r\nWren\r\n", encoding="utf-8")
    return folder


@pytest.fixture
def alpha(tmp_path: Path) -> Path:
    return _campaign(tmp_path, "alpha")


@pytest.fixture
def notifier() -> Notifier:
    return Notifier()


@pytest.fixture
def review(alpha: Path, notifier: Notifier) -> ReviewSession:
    review = ReviewSession(notifier)
    review.load_campaign(alpha)
    return review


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


def test_loading_another_campaign_saves_the_edits_first(tmp_path: Path, review: ReviewSession, alpha: Path) -> None:
    changes: list[None] = []
    review.storeChanged.connect(lambda: changes.append(None))
    _edit(review)
    review.load_campaign(_campaign(tmp_path, "beta"))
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


def test_a_campaign_that_cannot_be_read_loads_as_empty_with_an_error(
    tmp_path: Path, review: ReviewSession, errors: list[str]
) -> None:
    broken = _campaign(tmp_path, "broken")
    (broken / "detections-test.csv").write_text("Verified\r\nmaybe\r\n", encoding="utf-8")
    review.load_campaign(broken)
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
    tmp_path: Path, alpha: Path, notifier: Notifier, errors: list[str]
) -> None:
    broken = _campaign(tmp_path, "beta") / "detections-test.csv"
    broken.write_bytes("Species\r\nM\xf6nchsgrasm\xfccke\r\n".encode("cp1252"))
    for campaign in (alpha, broken.parent):
        (campaign / "campaign.toml").write_text("", encoding="utf-8")
    review = ReviewSession(notifier)

    review.load_all_campaigns(tmp_path)

    assert review.store.row_count == 2
    assert errors == [f"Could not load detections: {broken}: invalid utf-8 sequence"]
