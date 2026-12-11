"""Conventions for where things live on disk. Centralized so paths aren't hardcoded across the codebase.

Kept free of any other domain import so entities can persist themselves
through it without forming an import cycle. The detection-CSV filename
helpers that need the Detection schema live in detection_schema instead.
"""

import os
import sys
from pathlib import Path

from platformdirs import user_data_dir, user_log_dir

# Only suffixes libsndfile reads. birdnet refuses a whole file list that names
# any other, such as .m4a or .wma.
AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    ".wav", ".flac", ".mp3", ".ogg", ".aiff", ".aif"
})


def is_audio_file_name(name: str, extensions: frozenset[str] = AUDIO_EXTENSIONS) -> bool:
    """Whether a file called name is a recording, judged by its extension.

    Hidden files never are. macOS writes a '._' AppleDouble file next to every
    file on exFAT, FAT32 and SMB volumes, named like the recording but holding
    no audio.
    """
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in extensions


def log_dir() -> Path:
    return Path(user_log_dir("PAM Analyzer", appauthor=False))


def model_dir() -> Path:
    """Where the compiled app keeps downloaded models, outside the install so updates keep them.

    Local, not roaming, on Windows: gigabytes of models do not belong in a
    synced profile. The Windows uninstaller deletes this folder by its path.
    """
    return Path(user_data_dir("PAM Analyzer", appauthor=False)) / "models"


def install_dir() -> Path:
    """The folder the app is installed in, or the package folder in a source run.

    On macOS this is the folder around the .app bundle, since opening the
    bundle itself would launch the app. An AppImage names itself in APPIMAGE,
    while sys.executable points into its temporary mount.
    """
    # Nuitka defines __compiled__ in the globals of every compiled module
    if "__compiled__" not in globals():
        return Path(__file__).resolve().parent.parent
    executable = Path(sys.executable)
    bundle = next((p for p in executable.parents if p.suffix == ".app"), None)
    if bundle is not None:
        return bundle.parent
    if appimage := os.environ.get("APPIMAGE"):
        return Path(appimage).parent
    return executable.parent


def contract_user_path(path_str: str) -> str:
    """Replace a leading home directory with ~ for display.

    Comparison is case-insensitive on Windows, since its filesystem is
    case-insensitive but path strings aren't guaranteed consistent case.
    """
    home = str(Path.home())
    head, rest = path_str[: len(home)], path_str[len(home) :]
    if sys.platform == "win32":
        # Windows accepts both separators, and Qt's dialogs return '/'
        separators = "/\\"
        same_home = head.replace("/", "\\").lower() == home.replace("/", "\\").lower()
    else:
        separators = "/"
        same_home = head == home
    # rest must start a new component, else /Users/kenneth would pass for ~ of /Users/ken
    if same_home and (not rest or rest[0] in separators):
        return "~" + rest
    return path_str


PROJECT_FILENAME = "pam-analyzer.toml"


def project_toml(project_folder: Path) -> Path:
    return project_folder / PROJECT_FILENAME


def campaign_toml(campaign_folder: Path) -> Path:
    return campaign_folder / "campaign.toml"


def campaign_folders(project_folder: Path) -> list[Path]:
    """Campaign folders under a project: subdirs containing campaign.toml, sorted by name."""
    if not project_folder.is_dir():
        return []
    return sorted(
        d for d in project_folder.iterdir() if d.is_dir() and campaign_toml(d).exists()
    )


def species_list_file(campaign_folder: Path) -> Path:
    return campaign_folder / "species_list.txt"


def must_have_species_file(campaign_folder: Path) -> Path:
    return campaign_folder / "must_have_species.txt"


def applied_species_list_file(campaign_folder: Path) -> Path:
    """Species list the last analysis run actually applied (location mode)."""
    return campaign_folder / "applied-species-list.txt"
