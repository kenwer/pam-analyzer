import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from pam_analyzer.domain import paths


@pytest.mark.parametrize(
    ("platform", "home", "contracted", "kept"),
    [
        ("darwin", PurePosixPath("/Users/ken"), {"/Users/ken": "~", "/Users/ken/PAM": "~/PAM"}, "/Users/kenneth/PAM"),
        (
            "win32",
            PureWindowsPath(r"C:\Users\ken"),
            {r"C:\Users\ken": "~", r"C:\Users\ken\PAM": r"~\PAM", r"c:\users\KEN\PAM": r"~\PAM", "C:/Users/ken/PAM": "~/PAM"},
            r"C:\Users\kenneth\PAM",
        ),
    ],
)
def test_contract_user_path_shortens_only_paths_inside_home(
    monkeypatch: pytest.MonkeyPatch, platform: str, home: PurePosixPath | PureWindowsPath, contracted: dict[str, str], kept: str
) -> None:
    # A pure path keeps its separators on every OS, so each case runs the same on every CI runner
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    assert {p: paths.contract_user_path(p) for p in contracted} == contracted
    # A folder next to home whose name starts with the home folder's name
    assert paths.contract_user_path(kept) == kept
