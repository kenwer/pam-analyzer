import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import tomli_w

from . import paths
from .atomic_write import atomic_write
from .campaign import campaign_key
from .detections_view import DetectionsView
from .values import (
    DEFAULT_ANALYSIS_MODEL,
    DEFAULT_MIN_CONF,
    DEFAULT_SPECIES_LANG,
    MAX_OVERLAP_S,
    MIN_CONF_FLOOR,
    MODEL_SUCCESSORS,
    AnalysisSettings,
)

# Up to v0.5.2 these fields had a birdnet_ prefix. The file keeps those keys so older projects still open.
_FILE_KEYS = {"min_conf": "birdnet_min_conf", "overlap": "birdnet_overlap"}


@dataclass(frozen=True, slots=True)
class ProjectSettings:
    """Project settings persisted as pam-analyzer.toml inside the project folder.

    The folder is the project: it holds the settings file and one subfolder
    per campaign, so a project stores no paths and can be moved freely.
    """

    folder: Path
    sdcard_name_pattern: str = "^(MSD-|2MM)"  # AudioMoth (MSD-) and Song Meter (2MM serials)
    analysis_model: str = DEFAULT_ANALYSIS_MODEL  # which engine the Models panel runs
    min_conf: float = DEFAULT_MIN_CONF
    overlap: float = 0.0
    preferred_species_lang: str = DEFAULT_SPECIES_LANG
    snippet_padding_before: float = 0.0
    snippet_padding_after: float = 0.0
    detections_view: DetectionsView = field(default_factory=DetectionsView)

    @property
    def name(self) -> str:
        return self.folder.name

    def follow_campaign(self, old_name: str, new_name: str | None) -> ProjectSettings:
        """This project after campaign old_name was renamed to new_name, or deleted if None.

        Settings that name the campaign, compared by campaign_key, name new_name instead.
        """
        saved = self.detections_view.campaign
        if saved is None or campaign_key(saved) != campaign_key(old_name):
            return self
        return replace(self, detections_view=replace(self.detections_view, campaign=new_name))

    @property
    def analysis_settings(self) -> AnalysisSettings:
        """The project's run parameters as an AnalysisSettings.

        Overlap is clamped to MAX_OVERLAP_S so a value written by an older
        build cannot exceed what the model accepts on the next run. Min
        confidence is raised to MIN_CONF_FLOOR, which only a hand-edited file
        can go below.
        """
        return AnalysisSettings(
            min_conf=max(self.min_conf, MIN_CONF_FLOOR),
            overlap=min(self.overlap, MAX_OVERLAP_S),
        )

    @classmethod
    def load(cls, folder: Path) -> ProjectSettings:
        """Read folder's pam-analyzer.toml. Missing keys take their defaults, unknown keys are dropped."""
        with open(paths.project_toml(folder), "rb") as f:
            document = tomllib.load(f)
        table = document.get("project", {})
        values: dict[str, Any] = {
            name: table[key] for name in _PROJECT_TABLE if (key := _FILE_KEYS.get(name, name)) in table
        }
        model = values.get("analysis_model", DEFAULT_ANALYSIS_MODEL)
        values["analysis_model"] = MODEL_SUCCESSORS.get(model, model)
        return cls(folder=folder, detections_view=DetectionsView.from_table(document.get(_VIEW_TABLE)), **values)

    def to_toml(self) -> bytes:
        """The pam-analyzer.toml contents that save writes."""
        data = {"project": {_FILE_KEYS.get(name, name): getattr(self, name) for name in _PROJECT_TABLE}}
        if self.detections_view != DetectionsView():
            data[_VIEW_TABLE] = self.detections_view.to_table()
        return tomli_w.dumps(data).encode()

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        with atomic_write(paths.project_toml(self.folder)) as tmp:
            tmp.write_bytes(self.to_toml())

    @classmethod
    def create(cls, folder: Path) -> ProjectSettings:
        """Initialize folder as a project by writing a default pam-analyzer.toml."""
        project = cls(folder=folder)
        project.save()
        return project


# Named after the Examine panel, which became Detections. Existing project files keep this name.
_VIEW_TABLE = "examine"

# The fields stored in the [project] table: all but the folder the file lives in and the view in _VIEW_TABLE
_PROJECT_TABLE = tuple(f.name for f in fields(ProjectSettings) if f.name not in ("folder", "detections_view"))
