"""The run() loop returns completed campaigns no matter how the run ends.

These exercise only the campaign-sequencing loop in BaseAnalysisRunner, so
they stub _run_campaign and the model hooks rather than loading a real model.
The point under test is that a cancel or a mid-batch failure returns the
campaigns that already finished (their CSVs are on disk) tagged with the
outcome, instead of discarding them.
"""

from __future__ import annotations

import hashlib
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

import pytest

from pam_analyzer.domain import (
    AnalysisProgressSnapshot,
    AnalysisSettings,
    Campaign,
    FilterMode,
    ModelInfo,
    RunStatus,
)
from pam_analyzer.domain.analysis_run_result import CampaignRunResult
from pam_analyzer.infrastructure.base_analysis_runner import BaseAnalysisRunner
from pam_analyzer.infrastructure.http_download import DownloadError
from pam_analyzer.infrastructure.model_store import Artifact, ModelPackage
from pam_analyzer.infrastructure.taxonomy_services import TaxonomyServices
from tests.infrastructure.conftest import Route
from tests.infrastructure.fake_birdnet import FakeModel

_STUB_INFO = ModelInfo("Stub 1.0", "https://example.org", "CC0")


class _CountingProgress:
    """AnalysisProgress whose is_cancelled() flips True after N queries.

    _run_campaign is stubbed here, so the only is_cancelled() caller is the
    top-of-loop check, one per campaign. cancel_after=2 therefore lets two
    campaigns run, then cancels the third.
    """

    def __init__(self, cancel_after: int | None = None) -> None:
        self._cancel_after = cancel_after
        self._queries = 0

    def report(self, snapshot: AnalysisProgressSnapshot) -> None:
        pass

    def is_cancelled(self) -> bool:
        self._queries += 1
        return self._cancel_after is not None and self._queries > self._cancel_after


class _StubRunner(BaseAnalysisRunner):
    """Concrete runner that records which campaigns ran and can fail on cue.

    Implements the model hooks with stubs so the loop under test runs
    without ONNX or any model download.
    """

    model_key = "Stub-1.0"
    log_prefix = "stub"
    package = ModelPackage(_STUB_INFO, lambda: (), lambda: None)

    def __init__(self, fail_on: str | None = None) -> None:
        self.ran: list[str] = []
        self.events: list[str] = []
        self._fail_on = fail_on
        self.loaded = False

    def _load_model(self) -> Any:
        self.loaded = True
        self.events.append("load")
        return object()

    def _run_campaign(self, campaign: Campaign, *_a: Any, **_k: Any) -> CampaignRunResult:
        if campaign.name == self._fail_on:
            raise RuntimeError(f"boom in {campaign.name}")
        self.ran.append(campaign.name)
        return CampaignRunResult(
            campaign_name=campaign.name,
            detections_csv=campaign.folder / "detections-Stub-1.0.csv",
            detection_count=0,
            wav_count=0,
            aru_count=0,
            elapsed=0.0,
        )


def _campaigns(tmp_path: Path, names: list[str]) -> list[Campaign]:
    out = []
    for name in names:
        folder = tmp_path / name
        folder.mkdir()
        out.append(Campaign(name=name, folder=folder, species_filter_mode=FilterMode.LIST))
    return out


def _run(runner: BaseAnalysisRunner, campaigns: list[Campaign], progress: _CountingProgress):
    return runner.run(
        campaigns=campaigns,
        settings=AnalysisSettings(),
        preferred_lang="en_us",
        progress=progress,
    )


def test_full_run_reports_completed(tmp_path: Path) -> None:
    runner = _StubRunner()
    result = _run(runner, _campaigns(tmp_path, ["a", "b", "c"]), _CountingProgress())

    assert result.status is RunStatus.COMPLETED
    assert [c.campaign_name for c in result.campaigns] == ["a", "b", "c"]
    assert result.error is None


def test_cancel_keeps_completed_campaigns(tmp_path: Path) -> None:
    runner = _StubRunner()
    result = _run(
        runner, _campaigns(tmp_path, ["a", "b", "c"]), _CountingProgress(cancel_after=2)
    )

    assert result.status is RunStatus.CANCELLED
    # a and b finished before the cancel, c was never started.
    assert [c.campaign_name for c in result.campaigns] == ["a", "b"]
    assert runner.ran == ["a", "b"]


def test_failure_keeps_earlier_campaigns_and_carries_message(tmp_path: Path) -> None:
    runner = _StubRunner(fail_on="b")
    result = _run(runner, _campaigns(tmp_path, ["a", "b", "c"]), _CountingProgress())

    assert result.status is RunStatus.FAILED
    # a completed before b blew up, c after the failure never ran.
    assert [c.campaign_name for c in result.campaigns] == ["a"]
    assert result.error is not None
    assert "boom in b" in result.error


_WEIGHTS = bytes(range(256)) * 8_000


def _served_artifact(server, tmp_path: Path, path: str = "/w.onnx") -> Artifact:
    server.routes[path] = Route(_WEIGHTS)
    return Artifact(
        id="stub-weights",
        url=server.url(path),
        size=len(_WEIGHTS),
        sha256=hashlib.sha256(_WEIGHTS).hexdigest(),
        dest=tmp_path / "models" / "w.onnx",
    )


def _serving(*artifacts: Artifact) -> _StubRunner:
    """A stub runner whose package downloads *artifacts* and records its prepare step."""

    class _ServingRunner(_StubRunner):
        package = ModelPackage(_STUB_INFO, lambda: artifacts, lambda: runner.events.append("prepare"))

    runner = _ServingRunner()
    return runner


def test_install_model_downloads_and_prepares_without_loading(tmp_path: Path, local_http_server) -> None:
    artifact = _served_artifact(local_http_server, tmp_path)
    runner = _serving(artifact)
    assert runner.missing_download_bytes() == len(_WEIGHTS)
    calls: list[tuple[int, int]] = []
    runner.install_model(lambda done, total: calls.append((done, total)), lambda: False)
    assert runner.missing_download_bytes() == 0
    assert calls[-1] == (len(_WEIGHTS), len(_WEIGHTS))
    assert runner.events == ["prepare"]


def test_failed_install_names_the_engine(tmp_path: Path, local_http_server) -> None:
    artifact = _served_artifact(local_http_server, tmp_path)
    local_http_server.routes["/w.onnx"] = Route(b"", status=503)
    with pytest.raises(DownloadError, match=r"^Downloading Stub 1\.0 failed: .*503.*\. Check the internet"):
        _serving(artifact).install_model(lambda *_: None, lambda: False)


def test_run_does_not_download(tmp_path: Path, local_http_server) -> None:
    """The analysis task installs the model first, so run() goes straight to loading it."""
    runner = _serving(_served_artifact(local_http_server, tmp_path))
    result = _run(runner, _campaigns(tmp_path, ["a"]), _CountingProgress())
    assert result.status is RunStatus.COMPLETED
    assert runner.events == ["load"]
    assert local_http_server.requests == []


def test_the_default_parse_splits_birdnets_label_format() -> None:
    row = {"species_name": "Parus major_Great Tit", "input": "x.WAV", "start_time": 0.0, "end_time": 3.0, "confidence": 0.9}

    parsed = _StubRunner()._parse_row(row)

    assert (parsed.label, parsed.emitted_en) == ("Parus major", "Great Tit")


class _FakeTaxonomy(TaxonomyServices):
    """The three taxonomy lookups a campaign makes, without any label download."""

    def available_locales(self) -> tuple[str, ...]:
        return ("en_us",)

    def _label_entries(self, lang: str) -> list[str]:  # pragma: no cover
        raise AssertionError("the label lookups are stubbed")

    def _load_geo_model(self) -> None:  # pragma: no cover
        raise AssertionError("the geo lookup is stubbed")

    def known_species_scientific(self) -> frozenset[str]:
        return frozenset({"Parus major", "Turdus merula"})

    def region_species_scientific(self, lat: float, lon: float, week: int) -> frozenset[str]:  # pragma: no cover
        raise AssertionError("LIST mode does not consult the geo model")

    def locale_label_map(self, lang: str) -> dict[str, str]:
        return {}


class _RowLoopRunner(BaseAnalysisRunner):
    """Runs a real campaign over canned result rows."""

    model_key = "Stub-1.0"
    log_prefix = "stub"
    taxonomy = _FakeTaxonomy()
    package = ModelPackage(_STUB_INFO, lambda: (), lambda: None)

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.model = FakeModel(rows)
        self.known_species_builds = 0

    def _load_model(self) -> Any:
        return self.model

    def _model_classes(self) -> AbstractSet[str]:
        self.known_species_builds += 1
        return super()._model_classes()


def _known_species_builds(tmp_path: Path, dropped_rows: int, list_lines: int = 1) -> int:
    tmp_path.mkdir()
    campaign = _campaigns(tmp_path, ["c1"])[0]
    audio = campaign.folder / "aru1" / "20260301_060000.wav"
    audio.parent.mkdir()
    audio.write_bytes(b"")
    campaign.write_species_filter("Parus major\n" + "".join(f"Genus{i} species\n" for i in range(1, list_lines)), "")
    row = {"input": str(audio), "end_time": 3.0, "confidence": 0.5, "species_name": "Turdus merula_Eurasian Blackbird"}
    runner = _RowLoopRunner([{**row, "start_time": float(i)} for i in range(dropped_rows)])

    result = _run(runner, [campaign], _CountingProgress())

    assert result.status is RunStatus.COMPLETED
    assert result.campaigns[0].detection_count == 0
    return runner.known_species_builds


def test_known_species_builds_do_not_grow_with_dropped_rows(tmp_path: Path) -> None:
    """Rebuilding the canonical axis per dropped row cost minutes on a large campaign."""
    assert _known_species_builds(tmp_path / "one", 1) == _known_species_builds(tmp_path / "many", 50)


def test_known_species_builds_do_not_grow_with_species_list_lines(tmp_path: Path) -> None:
    """Each build is a canonical pass over every model class, about 15k for Perch."""
    assert _known_species_builds(tmp_path / "one", 1) == _known_species_builds(tmp_path / "many", 1, list_lines=50)


class _DetailRecordingProgress(_CountingProgress):
    def __init__(self) -> None:
        super().__init__()
        self.details: list[tuple[str, str | None]] = []

    def report(self, snapshot: AnalysisProgressSnapshot) -> None:
        self.details.append((snapshot.phase, snapshot.phase_detail))


def _campaign_with_audio(tmp_path: Path) -> tuple[Campaign, Path]:
    campaign = _campaigns(tmp_path, ["c1"])[0]
    audio = campaign.folder / "aru1" / "20260301_060000.wav"
    audio.parent.mkdir()
    audio.write_bytes(b"")
    campaign.write_species_filter("Parus major\n", "")
    return campaign, audio


def _rows(audio: Path, n: int) -> list[dict[str, Any]]:
    row = {"input": str(audio), "end_time": 3.0, "confidence": 0.5, "species_name": "Parus major_Great Tit"}
    return [{**row, "start_time": float(i)} for i in range(n)]


def test_each_phase_tells_the_user_what_it_is_doing(tmp_path: Path) -> None:
    campaign, audio = _campaign_with_audio(tmp_path)
    progress = _DetailRecordingProgress()

    _run(_RowLoopRunner(_rows(audio, 5)), [campaign], progress)

    assert progress.details == [
        ("preparing", "Finding audio files"),
        ("preparing", "Reading the species list"),
        ("analyzing", "Starting workers"),
        ("analyzing", "Stopping workers"),
        ("saving", "Saving 5 detections"),
        ("done", None),
    ]


def test_the_session_streams_files_instead_of_keeping_a_combined_result(tmp_path: Path) -> None:
    """A combined result pads every file to the longest one in the campaign."""
    campaign, audio = _campaign_with_audio(tmp_path)
    runner = _RowLoopRunner(_rows(audio, 1))

    _run(runner, [campaign], _CountingProgress())

    (session,) = runner.model.sessions
    assert session.options["keep_result"] is False
    assert callable(session.options["on_file_complete"])


def test_a_failing_file_callback_fails_the_campaign_with_its_own_error(tmp_path: Path) -> None:
    """Not a cancel: the user did not press Stop, and the error names the bug."""
    campaign, audio = _campaign_with_audio(tmp_path)
    rows = [{k: v for k, v in row.items() if k != "confidence"} for row in _rows(audio, 1)]

    result = _run(_RowLoopRunner(rows), [campaign], _CountingProgress())

    assert result.status is RunStatus.FAILED
    assert result.error is not None
    assert "KeyError" in result.error


def test_a_failed_campaign_shows_birdnets_cause_and_keeps_its_session_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pam_analyzer.domain import paths

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(paths, "log_dir", lambda: log_dir)
    session_log = tmp_path / "birdnet_session_1.log"
    session_log.write_text("worker traceback\n", encoding="utf-8")
    (tmp_path / "project").mkdir()
    campaign, audio = _campaign_with_audio(tmp_path / "project")
    rows = [{k: v for k, v in row.items() if k != "confidence"} for row in _rows(audio, 1)]
    runner = _RowLoopRunner(rows)
    runner.model = FakeModel(rows, session_log=session_log)

    result = _run(runner, [campaign], _CountingProgress())

    assert result.error is not None
    assert "KeyError" in result.error
    assert "Please check the logs" not in result.error
    (copied,) = log_dir.glob("birdnet-session-*.log")
    assert copied.read_text(encoding="utf-8") == "worker traceback\n"


def test_files_birdnet_could_not_read_are_named_in_the_log_and_counted_in_the_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    campaign, audio = _campaign_with_audio(tmp_path)
    empty = audio.with_name("20260301_070000.wav")
    empty.write_bytes(b"")
    runner = _RowLoopRunner(_rows(audio, 1))
    runner.model = FakeModel(_rows(audio, 1), unreadable={empty})

    result = _run(runner, [campaign], _CountingProgress())

    (campaign_result,) = result.campaigns
    assert campaign_result.warnings == ("1 file(s) could not be read as audio. The log names them.",)
    assert str(empty) in caplog.text
