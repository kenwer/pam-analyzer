from pathlib import Path

import pytest

from pam_analyzer.domain import paths


def test_contract_user_path_leaves_a_sibling_of_home_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    # Another account, or a folder next to home whose name starts with the home folder's name
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/Users/ken")))

    assert paths.contract_user_path("/Users/ken") == "~"
    assert paths.contract_user_path("/Users/ken/PAM") == "~/PAM"
    assert paths.contract_user_path("/Users/kenneth/PAM") == "/Users/kenneth/PAM"
