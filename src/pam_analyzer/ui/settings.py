"""User-level persistent settings (QSettings wrapper).

Tracks recent projects and window geometry across sessions. Project content
itself is stored in the project folder's pam-analyzer.toml TOML file. This
module only holds UI/host state. Recent entries are project folder paths.
Pre-upgrade entries pointing at legacy .pamproj files are kept so the main
window can offer migration when they are opened.
"""

import logging
from pathlib import PurePath
from typing import TypeVar, cast

from PySide6.QtCore import QByteArray, QDir, QSettings

from .models.detections_table_model import DEFAULT_HIDDEN_COLUMNS

T = TypeVar("T")


class AppSettings:
    ORGANIZATION = "PAM Analyzer"
    APPLICATION = "PAM Analyzer"

    GROUP_UI = "ui"
    GROUP_RECENT = "recent"
    GROUP_EXAMINE = "examine"
    GROUP_CAMPAIGNS = "campaigns"

    KEY_WINDOW_GEOMETRY = "geometry"
    KEY_RECENT_PROJECTS = "projects"
    KEY_HIDDEN_COLUMNS = "hidden_columns"
    KEY_CSV_EXPORT_DIRECTORY = "csv_export_directory"
    KEY_SNIPPET_EXPORT_DIRECTORY = "snippet_export_directory"
    KEY_CAMPAIGN_SORT_ORDER = "sort_order"
    KEY_LOG_LEVEL = "log_level"
    KEY_CHECK_UPDATES_AT_STARTUP = "check_updates_at_startup"
    KEY_AUDIO_OUTPUT_ID = "audio_output_id"
    KEY_AUDIO_OUTPUT_NAME = "audio_output_name"
    KEY_PLAYBACK_VOLUME = "playback_volume"
    KEY_PLAYBACK_MUTED = "playback_muted"
    MAX_RECENT_PROJECTS = 8
    DEFAULT_CAMPAIGN_SORT_ORDER = "name_asc"
    DEFAULT_LOG_LEVEL = "WARNING"

    def __init__(self) -> None:
        self._settings = QSettings(self.ORGANIZATION, self.APPLICATION)

    # recent projects

    @property
    def recent_projects(self) -> list[str]:
        self._settings.beginGroup(self.GROUP_RECENT)
        value = self._settings.value(self.KEY_RECENT_PROJECTS, [], type=list)
        self._settings.endGroup()
        return cast(list[str], value)

    def add_recent_project(self, path: str) -> None:
        recent = self.recent_projects
        if path in recent:
            recent.remove(path)
        recent.insert(0, path)
        recent = recent[: self.MAX_RECENT_PROJECTS]
        self._settings.beginGroup(self.GROUP_RECENT)
        self._settings.setValue(self.KEY_RECENT_PROJECTS, recent)
        self._settings.endGroup()

    def remove_recent_project(self, path: str) -> None:
        recent = self.recent_projects
        if path not in recent:
            return
        recent.remove(path)
        self._settings.beginGroup(self.GROUP_RECENT)
        self._settings.setValue(self.KEY_RECENT_PROJECTS, recent)
        self._settings.endGroup()

    def replace_recent_project(self, old: str, new: str) -> None:
        """Swap *old* for *new* at old's position, dropping any other entry for *new*."""
        recent = [p for p in self.recent_projects if p != new]
        if old not in recent:
            return
        recent[recent.index(old)] = new
        self._settings.beginGroup(self.GROUP_RECENT)
        self._settings.setValue(self.KEY_RECENT_PROJECTS, recent)
        self._settings.endGroup()

    def clear_recent_projects(self) -> None:
        self._settings.beginGroup(self.GROUP_RECENT)
        self._settings.remove(self.KEY_RECENT_PROJECTS)
        self._settings.endGroup()

    @property
    def last_directory(self) -> str:
        """Folder containing the most recent project folder, as a dialog start dir."""
        recent = self.recent_projects
        return str(PurePath(recent[0]).parent) if recent else QDir.homePath()

    # window geometry

    @property
    def window_geometry(self) -> QByteArray | None:
        self._settings.beginGroup(self.GROUP_UI)
        value = (
            cast(QByteArray, self._settings.value(self.KEY_WINDOW_GEOMETRY, type=QByteArray))
            if self._settings.contains(self.KEY_WINDOW_GEOMETRY)
            else None
        )
        self._settings.endGroup()
        return value

    @window_geometry.setter
    def window_geometry(self, value: QByteArray) -> None:
        self._settings.beginGroup(self.GROUP_UI)
        self._settings.setValue(self.KEY_WINDOW_GEOMETRY, value)
        self._settings.endGroup()

    def sync(self) -> None:
        """Write pending changes now."""
        self._settings.sync()

    # diagnostics

    @property
    def log_level(self) -> str:
        """Name of the level the user picked in the Help > Debug menu, such as WARNING."""
        self._settings.beginGroup(self.GROUP_UI)
        value = self._settings.value(self.KEY_LOG_LEVEL, self.DEFAULT_LOG_LEVEL, type=str)
        self._settings.endGroup()
        name = cast(str, value).upper()
        return name if name in logging.getLevelNamesMapping() else self.DEFAULT_LOG_LEVEL

    @log_level.setter
    def log_level(self, value: str) -> None:
        self._settings.beginGroup(self.GROUP_UI)
        self._settings.setValue(self.KEY_LOG_LEVEL, value.upper())
        self._settings.endGroup()

    # updates

    @property
    def check_updates_at_startup(self) -> bool:
        """Whether the app checks GitHub for a newer release when it starts."""
        self._settings.beginGroup(self.GROUP_UI)
        value = self._settings.value(self.KEY_CHECK_UPDATES_AT_STARTUP, True, type=bool)
        self._settings.endGroup()
        return cast(bool, value)

    @check_updates_at_startup.setter
    def check_updates_at_startup(self, value: bool) -> None:
        self._settings.beginGroup(self.GROUP_UI)
        self._settings.setValue(self.KEY_CHECK_UPDATES_AT_STARTUP, value)
        self._settings.endGroup()

    # playback

    @property
    def audio_output(self) -> tuple[bytes, str]:
        """Id and name of the output the user picked for playback, an empty id for the system default."""
        self._settings.beginGroup(self.GROUP_UI)
        device_id = cast(QByteArray, self._settings.value(self.KEY_AUDIO_OUTPUT_ID, QByteArray(), type=QByteArray))
        name = cast(str, self._settings.value(self.KEY_AUDIO_OUTPUT_NAME, "", type=str))
        self._settings.endGroup()
        return bytes(device_id.data()), name

    @audio_output.setter
    def audio_output(self, value: tuple[bytes, str]) -> None:
        device_id, name = value
        self._settings.beginGroup(self.GROUP_UI)
        self._settings.setValue(self.KEY_AUDIO_OUTPUT_ID, QByteArray(device_id))
        self._settings.setValue(self.KEY_AUDIO_OUTPUT_NAME, name)
        self._settings.endGroup()

    @property
    def playback_volume(self) -> tuple[float, bool]:
        """Volume from 0 to 1 as the player's slider shows it, and whether playback is muted."""
        self._settings.beginGroup(self.GROUP_UI)
        level = cast(float, self._settings.value(self.KEY_PLAYBACK_VOLUME, 1.0, type=float))
        muted = cast(bool, self._settings.value(self.KEY_PLAYBACK_MUTED, False, type=bool))
        self._settings.endGroup()
        return level, muted

    @playback_volume.setter
    def playback_volume(self, value: tuple[float, bool]) -> None:
        level, muted = value
        self._settings.beginGroup(self.GROUP_UI)
        self._settings.setValue(self.KEY_PLAYBACK_VOLUME, level)
        self._settings.setValue(self.KEY_PLAYBACK_MUTED, muted)
        self._settings.endGroup()

    # examine panel state

    @property
    def examine_hidden_columns(self) -> list[str]:
        """Hidden columns for projects without their own, as older versions saved them."""
        self._settings.beginGroup(self.GROUP_EXAMINE)
        value = self._settings.value(self.KEY_HIDDEN_COLUMNS, sorted(DEFAULT_HIDDEN_COLUMNS), type=list)
        self._settings.endGroup()
        return cast(list[str], value)

    @property
    def csv_export_directory(self) -> str:
        """Folder of the last CSV export, as a dialog start dir."""
        return self._export_directory(self.KEY_CSV_EXPORT_DIRECTORY)

    @csv_export_directory.setter
    def csv_export_directory(self, value: str) -> None:
        self._set_export_directory(self.KEY_CSV_EXPORT_DIRECTORY, value)

    @property
    def snippet_export_directory(self) -> str:
        """Folder of the last audio snippet export, as a dialog start dir."""
        return self._export_directory(self.KEY_SNIPPET_EXPORT_DIRECTORY)

    @snippet_export_directory.setter
    def snippet_export_directory(self, value: str) -> None:
        self._set_export_directory(self.KEY_SNIPPET_EXPORT_DIRECTORY, value)

    def _export_directory(self, key: str) -> str:
        self._settings.beginGroup(self.GROUP_EXAMINE)
        value = cast(str, self._settings.value(key, "", type=str))
        self._settings.endGroup()
        return value if value and QDir(value).exists() else QDir.homePath()

    def _set_export_directory(self, key: str, value: str) -> None:
        self._settings.beginGroup(self.GROUP_EXAMINE)
        self._settings.setValue(key, value)
        self._settings.endGroup()

    # campaigns panel state

    @property
    def campaign_sort_order(self) -> str:
        """Value of the CampaignSortOrder the user last picked from the list's context menu."""
        self._settings.beginGroup(self.GROUP_CAMPAIGNS)
        value = self._settings.value(
            self.KEY_CAMPAIGN_SORT_ORDER, self.DEFAULT_CAMPAIGN_SORT_ORDER, type=str
        )
        self._settings.endGroup()
        return cast(str, value)

    @campaign_sort_order.setter
    def campaign_sort_order(self, value: str) -> None:
        self._settings.beginGroup(self.GROUP_CAMPAIGNS)
        self._settings.setValue(self.KEY_CAMPAIGN_SORT_ORDER, value)
        self._settings.endGroup()
