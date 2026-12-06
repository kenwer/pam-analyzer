import unicodedata
import weakref
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, QPersistentModelIndex, Qt, Signal

from ..domain import Campaign, FilterMode, LatLon, campaign_name_error, paths
from . import trash

# The Campaign value of a row
CampaignRole = Qt.ItemDataRole.UserRole


class CampaignPartlyCreated(Exception):
    """The campaign folder was created, but writing its species filter failed.

    The campaign exists and has its row, so the caller warns and still
    selects it. Carries the reason as text, not the original exception,
    whose traceback would keep the model alive.
    """

    def __init__(self, row: int, name: str, reason: str) -> None:
        super().__init__(f"Campaign {name!r} created, but writing its species filter failed: {reason}")
        self.row = row
        self.name = name
        self.reason = reason


class CampaignPartlyUpdated(Exception):
    """The campaign folder was renamed, but saving its settings or species filter failed.

    The campaign has its new name and its row, so the caller warns and
    selects it, since a form still holding the old name could not save again.
    """

    def __init__(self, row: int, name: str, reason: str) -> None:
        super().__init__(f"Campaign renamed to {name!r}, but saving its settings failed: {reason}")
        self.row = row
        self.name = name
        self.reason = reason


def _key(name: str) -> str:
    # Some filesystems (HFS+, certain network mounts) hand back names in NFD form
    return unicodedata.normalize("NFC", name)


class CampaignModel(QAbstractListModel):
    """The open project's campaigns as a list model, and every change to them.

    Holds a tuple of Campaign values, newest folder first. After each
    create, update, rename or delete it re-reads the campaign folders on the
    UI thread, so disk stays the source of truth, and applies the difference
    as row signals in place: existing rows keep their positions, so views
    keep their selection, and new campaigns are inserted at the top.

    A rename or delete announces itself through campaignRenamed or
    campaignRemoved before the row signals, so settings that name the
    campaign follow it before any view sees the row change (invariant 10).
    """

    campaignRenamed = Signal(str, str)  # old name, new name
    campaignRemoved = Signal(str)  # name

    def __init__(
        self, moving_files: Callable[[], AbstractContextManager[None]], parent: QObject | None = None
    ) -> None:
        """moving_files is the hook a folder rename or delete runs in, a bound method of the owner."""
        super().__init__(parent)
        # Weak, as the owner holds this model and a strong bound method would make a cycle only the GC frees
        self._moving_files = weakref.WeakMethod(moving_files)
        self._campaigns: tuple[Campaign, ...] = ()
        self._folder: Path | None = None

    @property
    def campaigns(self) -> tuple[Campaign, ...]:
        return self._campaigns

    @property
    def folder(self) -> Path | None:
        """The project folder the campaigns live in, None while no project is open."""
        return self._folder

    def campaign(self, row: int) -> Campaign:
        return self._campaigns[row]

    def row_of(self, name: str) -> int:
        """The row of the campaign called name, compared NFC-normalized. -1 if there is none."""
        key = _key(name)
        return next((row for row, c in enumerate(self._campaigns) if _key(c.name) == key), -1)

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._campaigns)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid() or not 0 <= index.row() < len(self._campaigns):
            return None
        campaign = self._campaigns[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return campaign.name
        if role == CampaignRole:
            return campaign
        return None

    def name_error(self, name: str, renaming: Campaign | None = None) -> str | None:
        """Why name, already stripped, cannot name a new campaign or renaming, or None if it can."""
        excluded = _key(renaming.name) if renaming is not None else None
        return campaign_name_error(name, (c.name for c in self._campaigns if _key(c.name) != excluded))

    def reset(self, campaigns: Sequence[Campaign], folder: Path | None) -> None:
        """Replace every row at once, as a project opens or closes. Emits one modelReset."""
        self.beginResetModel()
        self._campaigns = tuple(campaigns)
        self._folder = folder
        self.endResetModel()

    def create(
        self, name: str, mode: FilterMode, location: LatLon | None, species_text: str, must_have_text: str
    ) -> int:
        """Create the campaign folder with its settings and species filter, and return its row.

        Raises FileExistsError, before anything changes, if the folder
        exists. Raises CampaignPartlyCreated if the folder was created but
        its species filter could not be written.
        """
        assert self._folder is not None, "no project is open"
        campaign = Campaign(name=name, folder=self._folder / name, species_filter_mode=mode, location=location)
        campaign.create()
        reason: str | None = None
        try:
            campaign.write_species_filter(species_text, must_have_text)
        except OSError as exc:
            reason = str(exc)
        self._reread()
        row = self.row_of(name)
        if reason is not None:
            raise CampaignPartlyCreated(row, name, reason)
        return row

    def update(
        self,
        campaign: Campaign,
        new_name: str,
        mode: FilterMode,
        location: LatLon | None,
        species_text: str,
        must_have_text: str,
    ) -> None:
        """Rename campaign if new_name differs, then save its settings and species filter.

        A failed rename raises OSError before anything changes. A failed save
        raises OSError, or CampaignPartlyUpdated if the rename went through.
        """
        renamed = self._move(campaign, new_name) if new_name != campaign.name else None
        reason: str | None = None
        try:
            updated = replace(renamed or campaign, species_filter_mode=mode, location=location)
            updated.save()
            updated.write_species_filter(species_text, must_have_text)
        except OSError as exc:
            if renamed is None:
                raise
            reason = str(exc)
        finally:
            self._reread((campaign.name, new_name) if renamed is not None else None)
        if reason is not None:
            raise CampaignPartlyUpdated(self.row_of(new_name), new_name, reason)

    def rename(self, campaign: Campaign, new_name: str) -> None:
        """Rename the campaign folder. The row keeps its position. A failed rename raises OSError."""
        self._move(campaign, new_name)
        self._reread((campaign.name, new_name))

    def move_to_trash(self, campaign: Campaign) -> None:
        """Move the campaign folder to the trash. Raises TrashUnavailable if it stays."""
        with self._removing(campaign):
            trash.move_to_trash(campaign.folder)

    def delete(self, campaign: Campaign) -> None:
        """Delete the campaign folder and everything in it.

        A delete that fails partway, for example on a file another program
        holds open, raises OSError once the rows match what is left on disk.
        """
        with self._removing(campaign):
            campaign.delete()

    @contextmanager
    def _removing(self, campaign: Campaign) -> Generator[None]:
        # The campaign counts as removed as soon as its campaign.toml is gone
        try:
            with self._hook():
                yield
        finally:
            if not paths.campaign_toml(campaign.folder).exists():
                self.campaignRemoved.emit(campaign.name)
            self._reread()

    def _hook(self) -> AbstractContextManager[None]:
        moving_files = self._moving_files()
        assert moving_files is not None, "the model outlived its owner"
        return moving_files()

    def _move(self, campaign: Campaign, new_name: str) -> Campaign:
        with self._hook():
            renamed = campaign.rename(new_name)
        self.campaignRenamed.emit(campaign.name, new_name)
        return renamed

    def _reread(self, renamed: tuple[str, str] | None = None) -> None:
        """Discover the campaign folders again and apply the difference to the rows in place.

        renamed, as (old, new), matches the old row to the new folder, so a
        rename is one row changing rather than a removal and an insertion.
        """
        fresh = Campaign.discover(self._folder) if self._folder is not None else []
        by_key = {_key(c.name): c for c in fresh}
        old_key, new_key = (_key(renamed[0]), _key(renamed[1])) if renamed is not None else (None, None)

        def match(campaign: Campaign) -> str:
            key = _key(campaign.name)
            return new_key if key == old_key and new_key is not None else key

        for row in reversed(range(len(self._campaigns))):
            if match(self._campaigns[row]) not in by_key:
                self.beginRemoveRows(QModelIndex(), row, row)
                self._campaigns = self._campaigns[:row] + self._campaigns[row + 1 :]
                self.endRemoveRows()

        kept: set[str] = set()
        for row, campaign in enumerate(self._campaigns):
            key = match(campaign)
            kept.add(key)
            current = by_key[key]
            if current != campaign:
                self._campaigns = self._campaigns[:row] + (current,) + self._campaigns[row + 1 :]
                index = self.index(row)
                self.dataChanged.emit(index, index)

        added = tuple(c for c in fresh if _key(c.name) not in kept)
        if added:
            self.beginInsertRows(QModelIndex(), 0, len(added) - 1)
            self._campaigns = added + self._campaigns
            self.endInsertRows()
