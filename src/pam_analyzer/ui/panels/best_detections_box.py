"""Best detections box: caps the detections shown per species."""

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QComboBox, QGroupBox, QWidget

from ...domain import BestDetections, SpreadKey
from .ui_best_detections_box import Ui_BestDetectionsBox

# Spread choices as (label, key, tooltip). The None key ranks the whole group together.
_SpreadOption = tuple[str, SpreadKey | None, str]
_WHERE_OPTIONS: list[_SpreadOption] = [
    ("all ARUs", None, "Rank all ARUs together, e.g. to confirm the species list of the whole study."),
    ("each ARU", SpreadKey.ARU, "Rank each ARU separately, e.g. to confirm presence at every site."),
]
_WHEN_OPTIONS: list[_SpreadOption] = [
    ("all time", None, "Rank across the whole deployment."),
    (
        "each week",
        SpreadKey.WEEK,
        "Rank each week separately, by the Week column (the BirdNET week the file was analyzed for). "
        "For weekly survey periods or arrival and departure.",
    ),
    (
        "each day",
        SpreadKey.DAY,
        "Rank each day separately, by the detection's own date. "
        "For daily survey periods, or to keep one noisy day from filling the list.",
    ),
]
_MODEL_OPTIONS: list[_SpreadOption] = [
    (
        "all models",
        None,
        "Rank all models together. Their confidences are not on the same scale, so one model can fill the list.",
    ),
    ("each model", SpreadKey.MODEL, "Rank each model separately, e.g. to compare what each model found."),
]


def _fill_spread_combo(combo: QComboBox, options: list[_SpreadOption]) -> None:
    for i, (label, key, tooltip) in enumerate(options):
        combo.addItem(label, key)
        combo.setItemData(i, tooltip, Qt.ItemDataRole.ToolTipRole)

    # Item tooltips only show in the open popup, so mirror the current one on the closed combo.
    def sync_tooltip() -> None:
        combo.setToolTip(combo.currentData(Qt.ItemDataRole.ToolTipRole))

    sync_tooltip()
    combo.currentIndexChanged.connect(sync_tooltip)


def _select_key(combo: QComboBox, keys: frozenset[SpreadKey]) -> None:
    """Select the first item whose key is in *keys*, else the None item."""
    items = [combo.itemData(i) for i in range(combo.count())]
    combo.setCurrentIndex(next((i for i, key in enumerate(items) if key in keys), items.index(None)))


def _selected_keys(*combos: QComboBox) -> frozenset[SpreadKey]:
    return frozenset(key for combo in combos if (key := combo.currentData()) is not None)


class BestDetectionsBox(QGroupBox):
    """Checkable box with the cap and the keys it ranks within.

    Signals
    -------
    changed()
        Emitted when the user changes a setting. Not emitted by setValue.
    """

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ui = Ui_BestDetectionsBox()
        self.ui.setupUi(self)
        _fill_spread_combo(self.ui.spread_where_combo, _WHERE_OPTIONS)
        _fill_spread_combo(self.ui.spread_when_combo, _WHEN_OPTIONS)
        _fill_spread_combo(self.ui.spread_model_combo, _MODEL_OPTIONS)
        self._combos = (self.ui.spread_where_combo, self.ui.spread_when_combo, self.ui.spread_model_combo)
        # The model choice only appears once the loaded data holds two or more models.
        self.setModelChoiceVisible(False)
        self.setValue(BestDetections())

        self.toggled.connect(self.changed)
        self.ui.max_per_spin.valueChanged.connect(self.changed)
        for combo in self._combos:
            combo.currentIndexChanged.connect(self.changed)

    def value(self) -> BestDetections:
        """The chosen settings, including a hidden model choice."""
        return BestDetections(self.isChecked(), self.ui.max_per_spin.value(), _selected_keys(*self._combos))

    def setValue(self, value: BestDetections) -> None:
        # Only the box is blocked. The combos still emit, which keeps their tooltips in sync.
        with QSignalBlocker(self):
            self.setChecked(value.enabled)
            spin = self.ui.max_per_spin
            # setValue raises OverflowError beyond a C int rather than clamping.
            spin.setValue(min(value.count, spin.maximum()))
            for combo in self._combos:
                _select_key(combo, value.spread)

    def maxPer(self) -> int:
        """The cap to apply, 0 while the box is off."""
        return self.ui.max_per_spin.value() if self.isChecked() else 0

    def spread(self) -> frozenset[SpreadKey]:
        """The keys to rank within. The model choice counts only while visible."""
        # isHidden() is the explicit flag, valid before the box is first shown.
        return _selected_keys(*(combo for combo in self._combos if not combo.isHidden()))

    def setModelChoiceVisible(self, visible: bool) -> None:
        self.ui.spread_model_label.setVisible(visible)
        self.ui.spread_model_combo.setVisible(visible)
