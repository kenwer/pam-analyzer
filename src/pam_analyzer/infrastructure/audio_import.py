"""Copies SD card files into campaign folders by BirdNET week.

WAV recordings are transcoded to FLAC on import (lossless, 16-bit PCM) to save
disk space; FLAC sources from the card and CONFIG.TXT are copied unchanged.

GUANO metadata, which lives in a WAV 'guan' RIFF chunk, is carried across the
transcode by re-embedding it in the FLAC as a 'GUANO' Vorbis comment
(see _embed_guano). Without this the timestamp, location, and device fields
would be lost on every transcoded recording. A source without a GUANO
timestamp gets one synthesized from the resolved recording time, so every
transcoded FLAC carries its time whatever its name.
"""

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import guano
import numpy as np
from mutagen.flac import FLAC

from ..domain import paths
from ..domain.audio_import import (
    CardImportResult,
    ConflictChoice,
    ConflictReport,
    DetectedCard,
    FileConflict,
    ImportProgress,
    ImportSource,
    ResolvedTime,
    birdnet_week,
    parse_recording_time,
    resolve_recording_time,
    same_original_name,
)
from . import audio_io

_log = logging.getLogger(__name__)

# Vorbis comment key under which the GUANO block is stored in a FLAC. The GUANO
# spec only defines WAV ('guan' chunk) and Anabat containers, so this name is a
# project convention; keeping it as the de-facto 'GUANO' key keeps the files
# readable by other tools that adopt the same convention.
#
# The whole serialized block goes into this one comment rather than one comment
# per GUANO field, because GUANO's text block is itself a canonical
# serialization that the guano library round-trips losslessly. Transporting it
# whole inherits that fidelity for free. Splitting it would mean re-deriving it
# on top of Vorbis comments, whose model does not match GUANO: namespaced keys
# carry '|' and spaces, field names are case-insensitive (GUANO keys are not),
# and typed values (Timestamp, Length) would need byte-identical re-assembly. A
# new vendor namespace or field then round-trips with no code change here.
_GUANO_VORBIS_KEY = "GUANO"

# Marks a GUANO Timestamp written by this importer, not by the recorder.
_TIMESTAMP_SOURCE_KEY = "PAM|Timestamp Source"


def read_guano(path: Path) -> guano.GuanoFile | None:
    """Return parsed GUANO metadata from a WAV or FLAC file, or None if absent.

    WAV keeps GUANO in a 'guan' RIFF chunk that the guano library reads
    directly. FLAC has no such chunk, so this importer stores the block in a
    'GUANO' Vorbis comment; for FLAC we read that comment and parse it back with
    GuanoFile.from_string. Any read or parse failure is treated as 'no metadata'
    so a malformed block never aborts an import.
    """
    try:
        if path.suffix.lower() == ".flac":
            values = FLAC(str(path)).get(_GUANO_VORBIS_KEY)
            if not values:
                return None
            return guano.GuanoFile.from_string(values[0])
        gf = guano.GuanoFile(str(path))
        return gf if gf else None
    except Exception:
        return None


def _guano_timestamp(gf: guano.GuanoFile | None) -> datetime | None:
    """The block's Timestamp, or None when absent or left unparsed by the guano library."""
    ts = gf.get("Timestamp") if gf is not None else None
    return ts if isinstance(ts, datetime) else None


def recording_time_of(path: Path) -> datetime | None:
    """Recording start of an analysed file: its GUANO wall clock, else the filename stamp.

    mtime is not consulted, because a transcoded FLAC's mtime is its import time.
    """
    resolved = resolve_recording_time(_guano_timestamp(read_guano(path)), path.stem)
    return resolved.time if resolved is not None else None


def _start_from_mtime(path: Path) -> datetime | None:
    """mtime minus the audio duration, since recorders set mtime when a file closes."""
    try:
        end = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return None
    try:
        return end - timedelta(seconds=audio_io.info(path).duration)
    except Exception:
        return end


def _embed_guano(src: Path, flac_path: Path, resolved: ResolvedTime | None) -> None:
    """Best-effort copy of GUANO metadata from *src* into *flac_path*.

    A recorder's block is stored verbatim (UTF-8 text) under the 'GUANO' Vorbis
    comment key. When it lacks a usable Timestamp, or *src* has no block at
    all, the resolved time is added together with a marker naming its source.
    Without either a block or a resolved time this is a no-op.

    Runs after the FLAC is already in place, so a write failure (e.g. a transient
    Windows file lock) is logged and swallowed rather than raised: the verified
    audio is already saved, and failing here would report the import as an error
    and keep the card. The warning keeps a systematic failure observable.
    """
    gf = read_guano(src)
    if _guano_timestamp(gf) is None and resolved is not None:
        if gf is None:
            gf = guano.GuanoFile()
            gf["GUANO|Version"] = 1.0
            gf["Original Filename"] = src.name
        gf["Timestamp"] = resolved.time
        gf[_TIMESTAMP_SOURCE_KEY] = resolved.source.value
    if gf is None:
        return
    try:
        tags = FLAC(str(flac_path))
        tags[_GUANO_VORBIS_KEY] = gf.to_string()
        tags.save()
    except Exception:
        _log.warning("Could not embed GUANO metadata into %s", flac_path.name, exc_info=True)


class NotLosslessError(Exception):
    """Raised when a source cannot be transcoded to FLAC without loss.

    FLAC via libsndfile stores integer PCM only, so a 32-bit float (or any
    non-PCM_16) source has no lossless FLAC representation. The importer
    catches this and byte-copies the original instead of degrading it.
    """

    def __init__(self, subtype: str) -> None:
        super().__init__(f"non-lossless source subtype {subtype!r}")
        self.subtype = subtype


class EmptyRecordingError(Exception):
    """Raised for a WAV with a header but no audio samples.

    AudioMoth leaves these when an SD card write fails, often at low battery.
    libsndfile cannot write a readable zero-frame FLAC, and there is nothing
    to analyse, so the importer leaves them out instead of failing the card.
    """


class VerifyError(Exception):
    """Raised when a freshly written FLAC does not decode back to its source.

    Guards the 'clear card after import' path: a source is only deleted from
    the card once its FLAC has been proven bit-identical, so a corrupt encode
    can never cost the only copy of a recording.
    """


def _flac_target_name(src: Path) -> str:
    """Destination filename for *src* once imported (WAV becomes .flac)."""
    return src.stem + ".flac"


def transcode_to_flac(src: Path, dst: Path, resolved: ResolvedTime | None = None) -> int:
    """Losslessly transcode a 16-bit PCM WAV at *src* to FLAC at *dst*.

    Encodes to a local temp file, decodes it back, asserts the samples match
    the source, and re-embeds any GUANO metadata, all before the result touches
    *dst*'s filesystem. Only the finished, verified FLAC is copied to *dst*,
    once. Keeping the encode/verify/metadata work local matters when *dst* is on
    a network share: the verify re-read and mutagen's whole-file metadata
    rewrite (libsndfile leaves no PADDING block for it to slot into) would
    otherwise each cross the wire per file.

    The final hop copies the local FLAC to a same-directory '.part' on *dst*,
    then atomically renames it into place. The '.part' name (not '.flac') means
    a hard crash cannot leave a stray file that inventory discovery or analysis
    would mistake for a recording, and the rename stays within *dst*'s
    filesystem so the swap is atomic.

    GUANO embedding is best-effort: a metadata write failure is logged, not
    raised, since the audio is already saved. *resolved* is the time written
    into the FLAC when the source carries no GUANO Timestamp.

    Returns the number of frames written. Raises EmptyRecordingError if the
    source has no samples, NotLosslessError if it is not PCM_16, or
    VerifyError if the round-trip is not bit-exact. In all three cases *dst*
    is left absent.
    """
    info = audio_io.info(src)
    if info.frames == 0:
        raise EmptyRecordingError(src.name)
    if info.subtype != "PCM_16":
        raise NotLosslessError(info.subtype)

    audio, _ = audio_io.read(src, dtype="int16")
    dst.parent.mkdir(parents=True, exist_ok=True)

    dst_part = dst.with_name(dst.name + ".part")
    with tempfile.TemporaryDirectory(prefix="pam_flac_") as scratch:
        local_tmp = Path(scratch) / dst.name
        try:
            audio_io.write(local_tmp, audio, info.samplerate, subtype="PCM_16", format="FLAC")
            # libsndfile sniffs the format from the header on read, so passing
            # format= would be rejected for an existing file.
            decoded, _ = audio_io.read(local_tmp, dtype="int16")
            if not np.array_equal(decoded, audio):
                raise VerifyError(f"FLAC verify mismatch for {dst.name}")
            _embed_guano(src, local_tmp, resolved)
            shutil.copyfile(local_tmp, dst_part)
            os.replace(dst_part, dst)
        finally:
            # The scratch dir (and local_tmp in it) is removed on block exit.
            # Only dst_part needs manual rollback, and just for the narrow window
            # between the copy and the rename (os.replace consumes it on success).
            dst_part.unlink(missing_ok=True)
    return len(audio)


def _byte_identical(src: Path, dst: Path) -> bool:
    """True if two files have the same size and near-identical mtime.

    The cheap heuristic used for byte-for-byte copies (CONFIG.TXT, FLAC from
    the card): shutil.copy2 preserves mtime, so size + mtime within 2s is a
    strong 'already copied' signal without hashing.
    """
    src_stat = src.stat()
    dst_stat = dst.stat()
    return src_stat.st_size == dst_stat.st_size and abs(src_stat.st_mtime - dst_stat.st_mtime) <= 2


def _is_decodable(path: Path) -> bool:
    """True if libsndfile can read *path*'s header.

    Used to confirm an existing FLAC target is a complete recording before we
    skip re-importing it. Atomic writes make a corrupt target nearly
    impossible, but a leftover from external tampering should be re-imported
    rather than trusted.
    """
    try:
        audio_io.info(path)
    except Exception:
        return False
    return True


@dataclass(frozen=True)
class DeviceProfile:
    """Where an ARU family keeps its recordings on the SD card.

    audio_subdir is the folder under the card root that holds recordings, or
    None when they sit at the card root. Sidecar files (CONFIG.TXT,
    *_Summary.txt) always live at the card root and are matched by _is_sidecar,
    so only the audio location differs between families.
    """

    audio_subdir: str | None


AUDIOMOTH_PROFILE = DeviceProfile(audio_subdir=None)
SONGMETER_PROFILE = DeviceProfile(audio_subdir="Data")


def detect_profile(card_root: Path) -> DeviceProfile:
    """Infer the ARU family from the card layout.

    A 'Data' subdirectory next to a '*_Summary.txt' marks a Song Meter card.
    Anything else is treated as AudioMoth (audio plus CONFIG.TXT at the root).
    The check is cheap: one is_dir() and one glob.
    """
    if (card_root / "Data").is_dir() and any(card_root.glob("*_Summary.txt")):
        return SONGMETER_PROFILE
    return AUDIOMOTH_PROFILE


def _is_sidecar(name: str) -> bool:
    """True for the per-device provenance file copied to the card-folder root.

    AudioMoth writes CONFIG.TXT; Song Meter writes <serial>_Summary.txt. Both
    are copied through unchanged and matched by name alone, so the per-file
    routing in detect_conflicts and _import_one needs no device profile.
    """
    upper = name.upper()
    # Leaves out the "._" AppleDouble file macOS writes next to the real one
    return not name.startswith(".") and (upper == "CONFIG.TXT" or upper.endswith("_SUMMARY.TXT"))


_IMPORTED_EXTENSIONS = frozenset({".wav", ".flac"})


def _audio_files_in(folder: Path) -> list[Path]:
    return [f for f in folder.iterdir() if paths.is_audio_file_name(f.name, _IMPORTED_EXTENSIONS) and f.is_file()]


def discover_folder_cards(
    root: Path, has_direct_audio: Callable[[Path], bool]
) -> list[DetectedCard]:
    """Propose one or more cards for a manually picked import folder.

    If root itself qualifies per has_direct_audio, it is treated as a single
    card named after root (its recordings may still sit in per-day subfolders
    one level down; building that file list is list_card_files' job, not this
    function's). Otherwise each immediate subdirectory that qualifies becomes
    its own card, named after that subdirectory, mirroring a folder of several
    already-offloaded SD cards.
    """
    if has_direct_audio(root):
        return [DetectedCard(name=root.name, mountpoint=root, device="", source=ImportSource.FOLDER)]
    cards: list[DetectedCard] = []
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and has_direct_audio(entry):
            cards.append(DetectedCard(name=entry.name, mountpoint=entry, device="", source=ImportSource.FOLDER))
    return cards


class AudioImporter:
    def has_direct_audio(self, card_root: Path) -> bool:
        """True if card_root holds audio or a device sidecar at its own root.

        Deliberately not recursive, unlike list_card_files: this is the
        classifier discover_folder_cards uses to tell "this is one card" apart
        from "this holds several other card folders", and list_card_files'
        extra level of date-subfolder search cannot make that distinction on
        its own, since a sibling card folder and a date subfolder both sit one
        level down and hold audio directly.
        """
        profile = detect_profile(card_root)
        audio_root = card_root / profile.audio_subdir if profile.audio_subdir else card_root
        if audio_root.is_dir() and _audio_files_in(audio_root):
            return True
        return any(_is_sidecar(f.name) for f in card_root.iterdir() if f.is_file())

    def list_card_files(self, card_root: Path) -> list[Path]:
        """Return sorted WAV/FLAC recordings plus the device sidecar from a card.

        The device profile decides where audio lives: AudioMoth keeps it at the
        card root, Song Meter under 'Data/'. Audio is searched at that location
        and, additionally, one level of subdirectories below it, to support
        devices/configurations that group recordings into per-day folders (e.g.
        card_root/20260501/*.WAV) as well as the flat layout. Sidecars
        (CONFIG.TXT, *_Summary.txt) always sit at the card root.

        The search is bounded to one extra level (not full recursion) so that
        discover_folder_cards' single-vs-batch check stays meaningful: a folder
        of several per-device card folders (each with its own date subfolders)
        must not itself look like a single card just because audio exists
        somewhere underneath it.

        Dot-prefixed directories (e.g. macOS's '.Spotlight-V100', '.fseventsd')
        are skipped: the OS creates them on every mounted volume, they never
        hold recordings, and '.Spotlight-V100' is SIP-protected, so listing it
        raises PermissionError even for the volume's owning user. Any other
        directory that raises OSError on listing (e.g. Windows' 'System Volume
        Information') is skipped the same way rather than aborting the import.

        WAV is transcoded to FLAC on import; FLAC already on the card is copied
        through unchanged.
        """
        profile = detect_profile(card_root)
        audio_root = card_root / profile.audio_subdir if profile.audio_subdir else card_root

        files: list[Path] = []
        if audio_root.is_dir():
            files.extend(_audio_files_in(audio_root))
            for entry in audio_root.iterdir():
                if entry.is_dir() and not entry.name.startswith("."):
                    try:
                        files.extend(_audio_files_in(entry))
                    except OSError:
                        _log.debug("list_card_files: skipping unreadable subdirectory %s", entry, exc_info=True)
        files.extend(f for f in card_root.iterdir() if f.is_file() and _is_sidecar(f.name))
        # Sort by filename string, not by Path: Path comparison normcases the
        # name, so bare sorted() is case-insensitive on Windows but case-
        # sensitive on POSIX. An explicit key keeps the order OS-independent.
        return sorted(files, key=lambda f: f.name)

    def detect_conflicts(self, files: list[Path], dest_dir: Path) -> ConflictReport:
        """Walk dest_dir once and classify each source as already-imported or a conflict.

        WAV sources are matched against their transcoded '.flac' target: a
        target that exists and decodes means already imported (auto-skip). A
        same-named WAV in dest (a legacy byte-copy import, or a float source
        that fell back to copy) that still byte-matches also counts as
        imported, so re-inserting a card neither re-transcodes nor leaves a
        WAV/FLAC duplicate. WAV sources never raise a user conflict because the
        import overwrites any stale target atomically.

        Passthrough sources (FLAC from the card, the device sidecar) keep their
        name and use the byte-identical check: a match is auto-skipped, a
        mismatch is a genuine conflict the user resolves.

        identical entries are keyed by source filename, matching what
        import_card and the orchestrator expect.
        """
        dest_map: dict[str, Path] = {}
        if dest_dir.exists():
            for p in dest_dir.rglob("*"):
                if p.is_file():
                    dest_map[p.name] = p

        conflicts: list[FileConflict] = []
        identical: list[str] = []
        for src in files:
            if src.name.upper().endswith(".WAV"):
                flac_dst = dest_map.get(_flac_target_name(src))
                same_name_dst = dest_map.get(src.name)
                if (flac_dst is not None and _is_decodable(flac_dst)) or (
                    same_name_dst is not None and _byte_identical(src, same_name_dst)
                ):
                    identical.append(src.name)
                # Otherwise the import proceeds and overwrites any stale target;
                # a WAV source is never surfaced as a user-facing conflict.
                continue

            # Passthrough: FLAC from the card or the device sidecar, copied under its name.
            dst = dest_map.get(src.name)
            if dst is None:
                continue
            if _byte_identical(src, dst):
                identical.append(src.name)
            else:
                src_stat = src.stat()
                dst_stat = dst.stat()
                conflicts.append(
                    FileConflict(
                        filename=src.name,
                        src_size=src_stat.st_size,
                        src_mtime=src_stat.st_mtime,
                        dst_size=dst_stat.st_size,
                        dst_mtime=dst_stat.st_mtime,
                    )
                )
        return ConflictReport(conflicts=tuple(conflicts), identical=tuple(identical))

    def import_card(
        self,
        card: DetectedCard,
        files: list[Path],
        dest_dir: Path,
        resolutions: dict[str, ConflictChoice],
        identical: tuple[str, ...],
        *,
        progress: Callable[[ImportProgress], None],
        is_cancelled: Callable[[], bool],
        clear_after: bool,
    ) -> CardImportResult:
        """Transcode/copy files from card to dest_dir, honoring conflicts and week placement.

        WAV is transcoded to FLAC, FLAC and CONFIG.TXT are copied unchanged.
        Files are processed one at a time. Skips are decided up front so the loop only ever does real work.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        identical_set = set(identical)

        def _skipped(src: Path) -> bool:
            return src.name in identical_set or resolutions.get(src.name) == ConflictChoice.SKIP

        to_process = [s for s in files if not _skipped(s)]
        files_skipped = len(files) - len(to_process)

        files_copied = 0
        files_empty = 0
        bytes_copied = 0
        copied_sources: list[Path] = []
        warnings: list[str] = []
        error = ""

        def _emit() -> None:
            progress(
                ImportProgress(
                    card=card,
                    files_done=files_copied + files_skipped + files_empty,
                    files_total=len(files),
                    elapsed=time.monotonic() - start,
                )
            )

        _emit()  # reflect auto-skips immediately, before the slow work starts

        for src in to_process:
            if is_cancelled():
                error = CardImportResult.CANCELLED
                break
            try:
                file_warnings = self._import_one(src, dest_dir)
            except EmptyRecordingError:
                _log.warning("%s: left out, the recording has no audio", src.name)
                files_empty += 1
                # Nothing to keep, so clearing the card may delete it.
                copied_sources.append(src)
            except Exception as exc:  # one bad file must not strand the rest
                error = error or f"{src.name}: {exc}"  # report the first failure, keep going
            else:
                files_copied += 1
                bytes_copied += src.stat().st_size
                copied_sources.append(src)
                for warning in file_warnings:
                    _log.warning("%s", warning)
                warnings.extend(file_warnings)
            _emit()

        elapsed = time.monotonic() - start

        # Clear the card only on a fully clean run. copied_sources holds only
        # verified imports and empty recordings, but leaving the whole card
        # intact when anything failed or was cancelled is the safer policy for
        # a field tool.
        if clear_after and not error:
            for src in copied_sources:
                try:
                    src.unlink()
                except Exception:
                    pass
            # Song Meter keeps recordings under 'Data/'; drop the directory once
            # emptied so a cleared card looks clean. rmdir only succeeds on an
            # empty dir, so a leftover (a skipped or failed file) keeps it.
            data_dir = card.mountpoint / "Data"
            if data_dir.is_dir():
                try:
                    data_dir.rmdir()
                except OSError:
                    pass

        return CardImportResult(
            card=card,
            files_copied=files_copied,
            files_skipped=files_skipped,
            bytes_copied=bytes_copied,
            elapsed=elapsed,
            error=error,
            dest_dir=dest_dir if (files_copied > 0 or files_skipped > 0) else None,
            warnings=tuple(warnings),
            files_empty=files_empty,
        )

    def _import_one(self, src: Path, dest_dir: Path) -> list[str]:
        """Copy or transcode one source into dest_dir and return its warnings.

        WAV becomes FLAC (or a byte-copy if it is not 16-bit PCM and so has no
        lossless FLAC form); FLAC from the card and the device sidecar
        (CONFIG.TXT or <serial>_Summary.txt) are copied as-is, so their bytes
        still match for the 'already imported' check. The caller catches per
        file, so a raised error fails only this file.
        """
        if _is_sidecar(src.name):
            shutil.copy2(src, dest_dir / src.name)
            return []

        resolved, warnings = _resolve_source_time(src)
        week = birdnet_week(resolved.time) if resolved is not None else 1  # undated: park in week 1
        week_dir = dest_dir / f"week_{week:02d}"

        if src.name.upper().endswith(".WAV"):
            try:
                transcode_to_flac(src, week_dir / _flac_target_name(src), resolved)
                return warnings
            except NotLosslessError:
                pass  # not 16-bit PCM: keep the original rather than degrade it
        # Created only here, so an empty recording leaves no empty week folder behind.
        week_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, week_dir / src.name)
        return warnings


def _resolve_source_time(src: Path) -> tuple[ResolvedTime | None, list[str]]:
    """Resolve a card file's recording time and check its GUANO against its name."""
    gf = read_guano(src)
    guano_time = _guano_timestamp(gf)
    # mtime costs a header read, so only when neither GUANO nor the name has a time.
    needs_mtime = guano_time is None and parse_recording_time(src.stem) is None
    resolved = resolve_recording_time(guano_time, src.stem, _start_from_mtime(src) if needs_mtime else None)

    warnings: list[str] = []
    if resolved is not None and resolved.filename_conflict:
        warnings.append(f"{src.name}: GUANO time {resolved.time} differs from the filename, used the GUANO time")
    original = gf.get("Original Filename") if gf is not None else None
    if original and not same_original_name(str(original), src.name):
        warnings.append(f"{src.name}: GUANO names the original file {original}")
    return resolved, warnings
