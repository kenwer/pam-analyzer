"""Project settings panel: shows the project folder and edits the
SD-card regex and preferred species language."""

import re

from PySide6.QtCore import QSignalBlocker, Slot
from PySide6.QtWidgets import QWidget

from ...domain import DEFAULT_MIN_CONF, DEFAULT_SPECIES_LANG, MAX_OVERLAP_S, MIN_CONF_FLOOR, ProjectSettings, paths
from ...infrastructure.taxonomy_services import normalize_lang_code
from ...session import Project
from ..links import link
from ..toasts import open_in_file_manager
from .ui_project_panel import Ui_ProjectPanel

_VALID_STYLE = "color: #2e7d32;"
_INVALID_STYLE = "color: #c62828;"


class ProjectPanel(QWidget):
    def __init__(
        self,
        project: Project,
        available_locales: tuple[str, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ui = Ui_ProjectPanel()
        self.ui.setupUi(self)

        self._project = project
        self._available_locales = available_locales

        # Single source of truth for both limits: size the sliders from them.
        self.ui.overlap_slider.setMaximum(int(round(MAX_OVERLAP_S * 10)))
        self.ui.min_conf_slider.setMinimum(int(round(MIN_CONF_FLOOR * 100)))
        self._populate_locale_combo()
        self._wire_signals()
        self._render(project.settings)

    # wiring

    def _wire_signals(self) -> None:
        self._project.settingsChanged.connect(self._render)
        self._project.opened.connect(self._correct_species_lang)

        # Validate live so the indicator reacts as the user types, but only
        # commit the pattern when editing finishes, so a half-typed pattern
        # is never saved.
        self.ui.sdcard_pattern_edit.textChanged.connect(self._refresh_regex_indicator)
        self.ui.sdcard_pattern_edit.editingFinished.connect(self._on_sdcard_pattern_changed)
        self.ui.species_lang_combo.activated.connect(self._on_species_lang_activated)
        self.ui.folder_label.linkActivated.connect(self._open_folder)
        self.ui.min_conf_slider.valueChanged.connect(self._on_min_conf_changed)
        self.ui.overlap_slider.valueChanged.connect(self._on_overlap_changed)

    def _populate_locale_combo(self) -> None:
        # Only the locale codes every model ships (see domain.shared_locales).
        self.ui.species_lang_combo.addItems(sorted(self._available_locales))

    # rendering

    @Slot(object)
    def _render(self, settings: ProjectSettings | None) -> None:
        """Show settings, touching only the widgets whose value differs, so a slider being dragged is left alone."""
        enabled = settings is not None
        for w in (
            self.ui.sdcard_pattern_edit,
            self.ui.species_lang_combo,
            self.ui.min_conf_slider,
            self.ui.overlap_slider,
        ):
            w.setEnabled(enabled)

        if settings is None:
            self.ui.folder_label.clear()
            self._set_pattern("")
            with QSignalBlocker(self.ui.species_lang_combo):
                self.ui.species_lang_combo.setCurrentIndex(-1)
            self._set_slider_values(min_conf=DEFAULT_MIN_CONF, overlap=0.0)
            return

        folder_text = link("open", paths.contract_user_path(str(settings.folder)))
        if self.ui.folder_label.text() != folder_text:
            self.ui.folder_label.setText(folder_text)
        self._set_pattern(settings.sdcard_name_pattern)
        self._set_combo_value(settings.preferred_species_lang)
        self._set_slider_values(min_conf=settings.min_conf, overlap=settings.overlap)

    def _set_pattern(self, pattern: str) -> None:
        edit = self.ui.sdcard_pattern_edit
        if edit.text() != pattern:
            with QSignalBlocker(edit):
                edit.setText(pattern)
        self._refresh_regex_indicator(pattern)

    def _set_slider_values(self, *, min_conf: float, overlap: float) -> None:
        for slider, value in (
            (self.ui.min_conf_slider, int(round(min_conf * 100))),
            (self.ui.overlap_slider, int(round(overlap * 10))),
        ):
            if slider.value() != value:
                with QSignalBlocker(slider):
                    slider.setValue(value)
        self._refresh_slider_labels()

    def _refresh_slider_labels(self) -> None:
        self.ui.min_conf_value.setText(f"{self.ui.min_conf_slider.value() / 100:.2f}")
        self.ui.overlap_value.setText(f"{self.ui.overlap_slider.value() / 10:.1f}")

    def _set_combo_value(self, lang: str) -> None:
        """Select the project's language, or the default for one this build cannot offer.

        A legacy short code ("en") is normalized to its canonical form
        ("en_us") first, the same mapping the runner applies at analysis time.
        Anything still absent from the list is a language only some models
        ship. _correct_species_lang saves the fallback once the project is open.
        """
        combo = self.ui.species_lang_combo
        idx = combo.findText(normalize_lang_code(lang))
        if idx < 0:
            idx = max(combo.findText(DEFAULT_SPECIES_LANG), 0)
        if combo.currentIndex() != idx:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(idx)

    @Slot()
    def _correct_species_lang(self) -> None:
        """Save the fallback for a language this build cannot offer.

        Saved rather than only shown, so the panel does not display en_us
        while the next run still writes names in a language it no longer
        offers. On opened, as Project refuses edits while it enters a project.
        """
        settings = self._project.settings
        if settings is not None and self.ui.species_lang_combo.findText(
            normalize_lang_code(settings.preferred_species_lang)
        ) < 0:
            self._project.edit(preferred_species_lang=DEFAULT_SPECIES_LANG)

    def _on_sdcard_pattern_changed(self) -> None:
        self._project.edit(sdcard_name_pattern=self.ui.sdcard_pattern_edit.text())

    @Slot(int)
    def _on_species_lang_activated(self, index: int) -> None:
        if value := self.ui.species_lang_combo.itemText(index):
            self._project.edit(preferred_species_lang=value)

    def _on_min_conf_changed(self, value: int) -> None:
        self._refresh_slider_labels()
        self._project.edit(min_conf=value / 100.0)

    def _on_overlap_changed(self, value: int) -> None:
        self._refresh_slider_labels()
        self._project.edit(overlap=value / 10.0)

    def _open_folder(self, _link: str) -> None:
        if (folder := self._project.folder) is not None:
            open_in_file_manager(folder)

    def _refresh_regex_indicator(self, value: str) -> None:
        if not value:
            self.ui.regex_indicator_label.setText("✕ empty")
            self.ui.regex_indicator_label.setStyleSheet(_INVALID_STYLE)
            return
        try:
            re.compile(value)
        except re.error:
            self.ui.regex_indicator_label.setText("✕ invalid")
            self.ui.regex_indicator_label.setStyleSheet(_INVALID_STYLE)
        else:
            self.ui.regex_indicator_label.setText("● valid")
            self.ui.regex_indicator_label.setStyleSheet(_VALID_STYLE)
