"""How a run reads one line of a user's species list into a name.

The two engines spell a list entry differently, and an underscore is the only
place they collide. BirdNET lists spell an entry 'Scientific_Common', while
Perch spells one sound-event class 'Car_passing_by'. Nothing in a line's
shape separates the two, because BirdNET's axes carry genus-only and
family-only classes whose scientific half is a single word.

The shipped table of every model's classes settles it, whichever model runs: a
line that already names a class is that class, and anything else loses its
common-name half.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pam_analyzer.domain import FilterMode, SpeciesFilter
from pam_analyzer.infrastructure.species_taxa import read_list_entry, read_list_names


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Turdus merula_Eurasian Blackbird", "Turdus merula"),
        ("Acrididae_Short-horned Grasshoppers", "Acrididae"),
        ("Hyla_rainettes", "Hyla"),
        ("Dog_Dog", "Dog"),
        ("Parus major", "Parus major"),
    ],
)
def test_a_birdnet_entry_always_drops_the_common_name_half(line: str, expected: str) -> None:
    """Every shape a BirdNET label file produces, including the genus-only and
    family-only entries whose scientific half is one word and so looks exactly
    like a Perch sound event. No BirdNET class is spelled with an underscore,
    so none of these lines is a class as it stands."""
    assert read_list_entry(line) == expected


def test_a_perch_sound_event_label_stays_whole() -> None:
    """Splitting these would truncate 'Car_passing_by' to 'Car', which is
    another class."""
    assert read_list_entry("Car_passing_by") == "Car_passing_by"


def test_a_perch_label_the_taxonomy_spells_otherwise_reads_as_the_taxonomy_name() -> None:
    """Lists saved before the alias table bridged these still name them with underscores."""
    assert read_list_entry("Acoustic_guitar") == "Acoustic guitar"
    assert read_list_entry("Power_tool") == "Power tool"


def test_the_whole_label_wins_over_a_prefix_that_is_also_a_label() -> None:
    """Some of Perch's underscored labels have a prefix that is itself a label.
    Reading 'Water_tap_and_faucet' as 'Water' would quietly swap in a class
    the user did not ask for. The taxonomy names the class Faucet."""
    assert read_list_entry("Water_tap_and_faucet") == "Faucet"


def test_perch_still_reads_a_birdnet_list_entry() -> None:
    """A hand-written list outlives the engine it was written for, so a
    BirdNET-format list dropped on a Perch campaign has to keep working. No
    Perch class is spelled this way, so the line came from a BirdNET list."""
    assert read_list_entry("Turdus merula_Eurasian Blackbird") == "Turdus merula"


def test_birdnet_does_not_read_a_perch_sound_as_one_of_its_own() -> None:
    """BirdNET emits 'Engine', which a list naming only Perch's 'Engine_starting' does not ask for."""
    assert read_list_names(["Engine_starting"]) == {"Engine_starting"}


def test_a_plain_name_is_left_alone() -> None:
    assert read_list_entry("Turdus merula") == "Turdus merula"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # Split, then canonicalised: the v2.4 spelling a user typed still
        # matches the v3.0 name the running model emits, because both sides
        # of the comparison are canonical.
        ("Accipiter gentilis_Northern Goshawk", {"Astur gentilis"}),
        ("Car_passing_by", {"Car_passing_by"}),
        ("Accipiter gentilis", {"Astur gentilis"}),
    ],
    ids=["birdnet-entry", "perch-sound-event", "legacy-name"],
)
def test_resolve_reads_lines_then_canonicalises(line: str, expected: set[str]) -> None:
    """The ResolveNames port, exercised through SpeciesFilter.resolve rather
    than called directly, so the seam a run hands over is the one under test."""
    sf = SpeciesFilter(mode=FilterMode.LIST, list_text=f"{line}\n")

    resolved = sf.resolve([Path("a.wav")], _no_region, read_list_names)

    assert resolved.fixed_allowed == frozenset(expected)


def _no_region(lat: float, lon: float, week: int) -> frozenset[str]:
    return frozenset()
