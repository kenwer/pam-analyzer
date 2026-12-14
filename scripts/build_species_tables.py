"""Regenerate the species tables in src/pam_analyzer/infrastructure/data from BirdNET+ Taxonomy.

Each table has a hand-written input in scripts/ that holds only what the
taxonomy gets wrong or leaves out, and a generated output that ships with the
app:

    =======  ==============================  ===================  ===============
    Table    Input                           Output               Read by
    =======  ==============================  ===================  ===============
    aliases  species_aliases_supplement.csv  species_aliases.csv  species_names
    taxa     species_taxa_supplement.csv     species_taxa.csv     species_taxa
    =======  ==============================  ===================  ===============

The aliases map labels onto canonical names for every model axis, the geo
and retired ones included. The taxa give the ranks of the canonical names
that the acoustic models emit.

The app's species namespace is the accepted scientific names of one pinned
BirdNET+ Taxonomy release, the one the newest BirdNET acoustic model was built
against. Every label of every shipped model axis that the taxonomy lists as an
alias of an accepted name becomes one superseded-to-canonical pair. That
includes lumps, where two classes of one model become one species.

Perch's FSD50K sound events are AudioSet class names spelled with
underscores, and a label whose AudioSet name is the last step of a sound
class's audioset_path becomes a pair onto that class.

Labels the taxonomy does not know stay under the model's own spelling, unless
scripts/species_aliases_supplement.csv bridges them. The script prints the rest,
so a new bridge can be added when a model or taxonomy update leaves one out.
The supplement also overrides a wrong taxonomy alias, or vetoes it by mapping
a label onto itself. These pairs go to species_aliases.csv.

species_taxa.csv lists the canonical name of every class a model emits,
with the record type, group, family and genus the taxonomy records for it
and the models that emit it. scripts/species_taxa_supplement.csv gives the
same for every class the taxonomy does not list. The species list editor
shows them as a tree from it, without shipping the whole taxonomy or loading
every model's labels.

Reads the model label files from the per-user model folder (or
BIRDNET_APP_DATA), so run `uv run poe prewarm` first. Then:

    uv run python scripts/build_species_tables.py
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sys
import textwrap
import urllib.request
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pam_analyzer.domain.species_catalog import Taxon
from pam_analyzer.infrastructure import birdnet_geo_4_0
from pam_analyzer.infrastructure.birdnet_3_0_taxonomy import labels as v3_0_labels
from pam_analyzer.infrastructure.species_csv import format_row, read_rows
from pam_analyzer.infrastructure.species_taxa import RANK_COLUMNS
from pam_analyzer.infrastructure.taxonomy_services import split_sci_common

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA = REPO_ROOT / "src" / "pam_analyzer" / "infrastructure" / "data"
OUTPUT = DATA / "species_aliases.csv"
TAXA_OUTPUT = DATA / "species_taxa.csv"
SUPPLEMENT = Path(__file__).with_name("species_aliases_supplement.csv")
TAXA_SUPPLEMENT = Path(__file__).with_name("species_taxa_supplement.csv")

TAXONOMY_VERSION = "v0.6-Dec2026"
TAXONOMY_URL = (
    "https://github.com/birdnet-team/birdnet-taxonomy/releases/download/"
    f"{TAXONOMY_VERSION}/BirdNET+_Taxonomy_{TAXONOMY_VERSION}.zip"
)
TAXONOMY_SHA256 = "2c4c10d7d97c455824b3f1ee0994338b3922301c541adc42a643f00f91c76d7c"

# The v3.0 developer preview no longer ships, but species lists written for it
# may still name its spellings.
PREVIEW_LABELS_URL = "https://zenodo.org/records/20703646/files/BirdNET+_V3.0-preview3.1_Global_11K_Labels.csv"
PREVIEW_LABELS_SHA256 = "8124b0ea2d187104c5e2cd95a0f937165647e20349c8fd34d4d5ef991821f8f0"

# The geo model 3.0 filtered BirdNET v3.0 and Perch runs until geo 4.0 replaced
# it, so species lists written then may still name its spellings.
GEO_3_0_LABELS_URL = (
    "https://github.com/birdnet-team/geomodel/releases/download/v3.0.4/BirdNET+_Geomodel_V3.0.4_Global_14K_Labels.txt"
)
GEO_3_0_LABELS_SHA256 = "8250b457e45d43fc3e77b5cbd06a1d311baf585ab9c51ed8d42e011d98534835"


# The axes of the models whose classes the species list editor offers. Each is
# named as its runner's model, as species_taxa.csv names the models that way.
ACOUSTIC_AXES = ("BirdNET v3.0", "BirdNET v2.4", "Perch 2.0")

RECORD_TYPES = ("species", "sound_class")
TAXA_COLUMNS = ("scientific_name", "record_type", "taxon_group", "family", "genus")
SUPPLEMENT_COLUMNS = ("superseded_name", "canonical_name", "ebird_code")

Ranks = tuple[str, str, str, str]  # record_type, taxon_group, family, genus


@dataclass(frozen=True)
class Taxonomy:
    accepted: frozenset[str]
    alias_of: dict[str, str]  # alias -> accepted name
    ebird_code: dict[str, str]  # accepted name -> eBird code, where it has one
    ranks: dict[str, Ranks]  # accepted name -> its ranks
    audioset_class: dict[str, str]  # audioset_key() of a class's AudioSet name -> accepted sound class


@dataclass(frozen=True)
class Bridge:
    canonical: str
    ebird_code: str | None = None  # the code the bridge was matched on, re-checked against the taxonomy


def _download(url: str, sha256: str) -> bytes:
    print(f"Downloading {url}", file=sys.stderr)
    with urllib.request.urlopen(url) as response:
        data = response.read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise SystemExit(f"{url} has sha256 {actual}, expected {sha256}")
    return data


def audioset_key(name: str) -> str:
    """An AudioSet class name as FSD50K and the taxonomy both spell it, ignoring punctuation and 'and'.

    FSD50K writes 'Dishes, pots, and pans' as 'Dishes_and_pots_and_pans'.
    """
    return " ".join(word for word in re.split(r"[^a-z0-9]+", name.casefold()) if word and word != "and")


def parse_taxonomy(csv_text: str) -> Taxonomy:
    """Accepted names and the alias index of one taxonomy CSV.

    Sound classes keep their accepted name but contribute no aliases: the
    taxonomy documents those as search terms, not names. They are indexed by
    their AudioSet name instead.
    """
    accepted: set[str] = set()
    ebird_code: dict[str, str] = {}
    ranks: dict[str, Ranks] = {}
    targets: dict[str, set[str]] = defaultdict(set)
    audioset: dict[str, set[str]] = defaultdict(set)
    for row in csv.DictReader(io.StringIO(csv_text)):
        name = row["scientific_name"].strip()
        accepted.add(name)
        if row["ebird_code"]:
            ebird_code[name] = row["ebird_code"].strip()
        record_type = (row["record_type"] or "").strip()
        ranks[name] = (record_type, row["taxon_group"].strip(), (row["family"] or "").strip(), (row["genus"] or "").strip())
        if record_type == "sound_class":
            if path := (row["audioset_path"] or "").strip():
                audioset[audioset_key(path.split(" > ")[-1])].add(name)
            continue
        for alias in (row["scientific_name_aliases"] or "").split("|"):
            alias = alias.strip()
            if alias and alias != name:
                targets[alias].add(name)
    ambiguous = {a: sorted(t) for a, t in targets.items() if len(t) > 1}
    if ambiguous:
        raise SystemExit(f"Aliases naming more than one species: {ambiguous}")
    alias_of = {a: next(iter(t)) for a, t in targets.items() if a not in accepted}
    shared = {a: sorted(t) for a, t in audioset.items() if len(t) > 1}
    if shared:
        raise SystemExit(f"AudioSet names of more than one sound class: {shared}")
    audioset_class = {a: next(iter(t)) for a, t in audioset.items()}
    return Taxonomy(frozenset(accepted), alias_of, ebird_code, ranks, audioset_class)


def parse_supplement(text: str) -> dict[str, Bridge]:
    """The rows after the column header. The eBird code may be left out."""
    rows = read_rows(text)
    number, header = next(rows, (0, ()))
    if header != SUPPLEMENT_COLUMNS:
        raise SystemExit(f"{SUPPLEMENT.name} line {number}: expected the header {SUPPLEMENT_COLUMNS}")
    bridges: dict[str, Bridge] = {}
    for number, fields in rows:
        if len(fields) not in (2, 3):
            raise SystemExit(
                f"{SUPPLEMENT.name} line {number}: expected superseded,canonical[,ebird_code], got {fields}"
            )
        bridges[fields[0]] = Bridge(*fields[1:])
    return bridges


def derive_pairs(
    taxonomy: Taxonomy, axes: Mapping[str, Iterable[str]], supplement: dict[str, Bridge]
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Pairs for every axis label that is not an accepted name, plus the unresolved labels per axis.

    A supplement entry wins over the taxonomy, so a reviewer can correct it.
    One that maps a label onto itself keeps the model's spelling.
    """
    stale = {
        name: (b.ebird_code, taxonomy.ebird_code.get(b.canonical))
        for name, b in supplement.items()
        if b.ebird_code and taxonomy.ebird_code.get(b.canonical) != b.ebird_code
    }
    if stale:
        raise SystemExit(f"Supplement bridges whose eBird code no longer matches (expected, found): {stale}")
    unaccepted = sorted(
        name for name, b in supplement.items() if b.canonical != name and b.canonical not in taxonomy.accepted
    )
    if unaccepted:
        raise SystemExit(f"Supplement bridges onto a name the taxonomy does not accept: {unaccepted}")

    pairs: dict[str, str] = {}
    unresolved: dict[str, list[str]] = {}
    for axis, names in axes.items():
        missing = []
        for name in names:
            if name in supplement:
                if supplement[name].canonical != name:
                    pairs[name] = supplement[name].canonical
            elif name in taxonomy.accepted:
                continue
            elif name in taxonomy.alias_of:
                pairs[name] = taxonomy.alias_of[name]
            elif (sound := taxonomy.audioset_class.get(audioset_key(name))) is not None:
                pairs[name] = sound
            else:
                missing.append(name)
        unresolved[axis] = sorted(set(missing))
    chained = sorted(set(pairs) & set(pairs.values()))
    if chained:
        raise SystemExit(f"Names that are both superseded and canonical: {chained}")
    return dict(sorted(pairs.items())), unresolved


def parse_taxa_supplement(text: str) -> dict[str, Ranks]:
    """The rows after the column header. A sound class has a group and nothing else."""
    rows = read_rows(text)
    number, header = next(rows, (0, ()))
    if header != TAXA_COLUMNS:
        raise SystemExit(f"{TAXA_SUPPLEMENT.name} line {number}: expected the header {TAXA_COLUMNS}")
    ranks: dict[str, Ranks] = {}
    for number, fields in rows:
        if len(fields) != len(TAXA_COLUMNS):
            raise SystemExit(f"{TAXA_SUPPLEMENT.name} line {number}: expected {len(TAXA_COLUMNS)} columns, got {fields}")
        name, record_type, group, family, genus = fields
        if record_type not in RECORD_TYPES or not group or (record_type == "sound_class" and (family or genus)):
            raise SystemExit(f"{TAXA_SUPPLEMENT.name} line {number}: not a species or a sound class with a group: {fields}")
        if name in ranks:
            raise SystemExit(f"{TAXA_SUPPLEMENT.name} line {number}: {name} is listed twice")
        ranks[name] = (record_type, group, family, genus)
    return ranks


def derive_taxa(
    taxonomy: Taxonomy, axes: Mapping[str, Iterable[str]], pairs: Mapping[str, str], supplement: Mapping[str, Ranks]
) -> dict[str, Taxon]:
    """The ranks and axes of the canonical name of every label on the given axes.

    Every name needs ranks from the taxonomy or the supplement, and the
    supplement may hold only names the models emit and the taxonomy lacks.
    """
    emitted = {axis: {pairs.get(name, name) for name in labels} for axis, labels in axes.items()}
    names = set().union(*emitted.values())
    if listed := sorted(supplement.keys() & taxonomy.accepted):
        raise SystemExit(f"{TAXA_SUPPLEMENT.name} rows the taxonomy now lists: {listed}")
    if unused := sorted(supplement.keys() - names):
        raise SystemExit(f"{TAXA_SUPPLEMENT.name} rows no model emits: {unused}")
    if missing := sorted(names - taxonomy.ranks.keys() - supplement.keys()):
        raise SystemExit(f"Classes in neither the taxonomy nor {TAXA_SUPPLEMENT.name}: {missing}")
    ranks = {**taxonomy.ranks, **supplement}
    taxa = {}
    for name in sorted(names):
        record_type, group, family, genus = ranks[name]
        models = tuple(axis for axis, emitted_names in emitted.items() if name in emitted_names)
        taxa[name] = Taxon(group, family, genus, models, sound=record_type == "sound_class")
    return taxa


def _split(entries: Iterable[str]) -> list[str]:
    return [split_sci_common(e)[0].strip() for e in entries]


def _preview_labels() -> list[str]:
    text = _download(PREVIEW_LABELS_URL, PREVIEW_LABELS_SHA256).decode("utf-8-sig")
    return [row["sci_name"].strip() for row in csv.DictReader(io.StringIO(text), delimiter=";") if row["sci_name"]]


def _geo_3_0_labels() -> list[str]:
    text = _download(GEO_3_0_LABELS_URL, GEO_3_0_LABELS_SHA256).decode("utf-8")
    return [line.split("\t")[1].strip() for line in text.splitlines() if line]


def model_axes() -> dict[str, Callable[[], list[str]]]:
    # Lazy, because both import birdnet at module load, which tests of this script do not need
    from pam_analyzer.infrastructure import birdnet_2_4_onnx, perch_onnx

    return {
        "BirdNET v3.0": lambda: _split(v3_0_labels("en_us")),
        "BirdNET geo 4.0": lambda: _split(birdnet_geo_4_0.labels()),
        "BirdNET v2.4": lambda: _split(birdnet_2_4_onnx.labels("acoustic", "en_us")),
        "BirdNET geo 2.4": lambda: _split(birdnet_2_4_onnx.labels("geo", "en_us")),
        "Perch 2.0": lambda: list(perch_onnx.labels()),
        "BirdNET v3.0 preview (retired)": _preview_labels,
        "BirdNET geo 3.0 (retired)": _geo_3_0_labels,
    }


def render(pairs: dict[str, str], axes: dict[str, list[str]]) -> str:
    lumps = sum(1 for count in Counter(pairs.values()).values() if count > 1)
    axes_note = textwrap.fill(
        f"{len(pairs)} pairs over the labels of {', '.join(axes)}.", width=78, initial_indent="# ", subsequent_indent="# "
    )
    header = f"""\
# Scientific-name supersessions: a spelling that is no longer current, and the
# spelling this app writes instead. One direction only, superseded to canonical.
#
# Generated by scripts/build_species_tables.py from BirdNET+ Taxonomy
# {TAXONOMY_VERSION} (https://github.com/birdnet-team/birdnet-taxonomy), whose
# accepted names are this app's namespace, and from
# scripts/species_aliases_supplement.csv, which bridges genus moves the
# taxonomy lists no alias for and vetoes wrong aliases. Perch's sound events
# map onto the sound class with their AudioSet name. Do not edit by hand.
#
{axes_note}
# {lumps} canonical names have more than one superseded spelling.
#
# Derived from BirdNET+ Taxonomy, licensed CC BY-SA 4.0
# (https://creativecommons.org/licenses/by-sa/4.0/). This file is shared under
# the same licence.
"""
    columns = format_row(("superseded_name", "canonical_name"))
    return header + columns + "".join(format_row(pair) for pair in pairs.items())


def render_taxa(taxa: dict[str, Taxon], axes: Sequence[str]) -> str:
    axes_note = textwrap.fill(
        f"{len(taxa)} names over the labels of {', '.join(axes)}.", width=78, initial_indent="# ", subsequent_indent="# "
    )
    header = f"""\
# Every class a model emits, under its canonical name, with its record type
# (species or sound_class), taxon group, family and genus, and a 1 under each
# model that emits it. A sound class has a group but no family or genus.
#
# Generated by scripts/build_species_tables.py from BirdNET+ Taxonomy
# {TAXONOMY_VERSION} (https://github.com/birdnet-team/birdnet-taxonomy), and
# from scripts/species_taxa_supplement.csv for the classes it does not list.
# Do not edit by hand.
#
{axes_note}
#
# Derived from BirdNET+ Taxonomy, licensed CC BY-SA 4.0
# (https://creativecommons.org/licenses/by-sa/4.0/). This file is shared under
# the same licence.
"""
    columns = format_row((*RANK_COLUMNS, *axes))
    rows = []
    for name, taxon in taxa.items():
        record_type = "sound_class" if taxon.sound else "species"
        flags = ("1" if axis in taxon.models else "" for axis in axes)
        rows.append(format_row((name, record_type, taxon.group, taxon.family, taxon.genus, *flags)))
    return header + columns + "".join(rows)


def main() -> int:
    archive = zipfile.ZipFile(io.BytesIO(_download(TAXONOMY_URL, TAXONOMY_SHA256)))
    csv_text = archive.read(f"BirdNET+_Taxonomy_{TAXONOMY_VERSION}.csv").decode("utf-8-sig")
    taxonomy = parse_taxonomy(csv_text)
    axes = {name: read() for name, read in model_axes().items()}
    supplement = parse_supplement(SUPPLEMENT.read_text(encoding="utf-8"))

    pairs, unresolved = derive_pairs(taxonomy, axes, supplement)
    OUTPUT.write_text(render(pairs, axes), encoding="utf-8")

    acoustic = {name: axes[name] for name in ACOUSTIC_AXES}
    taxa = derive_taxa(taxonomy, acoustic, pairs, parse_taxa_supplement(TAXA_SUPPLEMENT.read_text(encoding="utf-8")))
    TAXA_OUTPUT.write_text(render_taxa(taxa, ACOUSTIC_AXES), encoding="utf-8")

    print(f"Wrote {len(pairs)} pairs to {OUTPUT.relative_to(REPO_ROOT)}", file=sys.stderr)
    print(f"Wrote {len(taxa)} names to {TAXA_OUTPUT.relative_to(REPO_ROOT)}", file=sys.stderr)
    for axis, names in unresolved.items():
        print(f"\n{axis}: {len(names)} labels not in the taxonomy, kept as the model spells them", file=sys.stderr)
        for name in names:
            print(f"  {name}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
