"""What the species list editor learns: the catalog, how it reads a list, a runner's expected species.

The slow cases reach the BirdNET label files or geo model.
"""

from __future__ import annotations

import pytest

from pam_analyzer.domain import LatLon
from pam_analyzer.domain.species_filter import format_species_list, species_list_lines
from pam_analyzer.infrastructure import model_store
from pam_analyzer.infrastructure.birdnet_2_4_runner import Birdnet24Runner
from pam_analyzer.infrastructure.birdnet_3_0_runner import Birdnet30Runner
from pam_analyzer.infrastructure.perch_runner import PerchRunner
from pam_analyzer.infrastructure.species_catalog import V2_4_LABELS, V3_0_LABELS, LocalSpeciesCatalog
from pam_analyzer.infrastructure.species_taxa import taxa

TUEBINGEN = LatLon(48.52, 9.06)


def test_reading_a_list_keeps_unknown_lines_verbatim() -> None:
    reading = LocalSpeciesCatalog().read_list_lines(["Turdus merula_Blackbird", "Turdus merla_Blackbird", "Car_passing_by"])

    assert reading.names == {"Turdus merula", "Car_passing_by"}
    assert reading.unknown == ("Turdus merla_Blackbird",)


def test_reading_a_list_canonicalises_an_old_spelling() -> None:
    assert LocalSpeciesCatalog().read_list_lines(["Accipiter gentilis"]).names == {"Astur gentilis"}


def test_a_line_naming_any_models_class_is_read_as_that_class() -> None:
    """A list is read against every model, so switching the project's model never drops an entry."""
    reading = LocalSpeciesCatalog().read_list_lines(["Car_passing_by", "Abeillia abeillei"])

    assert reading.names == {"Car_passing_by", "Abeillia abeillei"}
    assert reading.unknown == ()


def test_perch_reads_back_every_class_it_wrote() -> None:
    """Over the whole axis, so no class name is spelt in a way the underscore rule misreads, comments and all."""
    names = PerchRunner().known_output_species

    text = format_species_list(names, {name: f"Common {name}" for name in names})
    reading = LocalSpeciesCatalog().read_list_lines(species_list_lines(text))

    assert reading.names == names
    assert reading.unknown == ()


@pytest.mark.slow
def test_the_whole_catalog_reads_back() -> None:
    catalog = LocalSpeciesCatalog()
    species = catalog.species("en_us")

    text = format_species_list((s.name for s in species), {s.name: s.common for s in species})
    reading = catalog.read_list_lines(species_list_lines(text))

    assert reading.names == {s.name for s in species}
    assert reading.unknown == ()


@pytest.mark.slow
def test_the_catalog_names_and_groups_every_models_classes() -> None:
    by_name = {s.name: s for s in LocalSpeciesCatalog().species("de")}

    assert by_name.keys() == taxa().keys()
    assert by_name["Turdus merula"].common == "Amsel"
    assert by_name["Turdus merula"].taxon == taxa()["Turdus merula"]
    assert by_name["Turdus merula"].taxon.family == "Turdidae"
    assert by_name["Car_passing_by"].taxon.models == ("Perch 2.0",)
    assert by_name["Power tool"].taxon.models == ("BirdNET v3.0", "BirdNET v2.4", "Perch 2.0")


@pytest.mark.slow
def test_v2_4_labels_fill_in_the_names_v3_0_leaves_empty() -> None:
    catalog = LocalSpeciesCatalog()

    by_name = {s.name: s for s in catalog.species("de")}

    assert catalog.name_sources() == (V3_0_LABELS, V2_4_LABELS)
    assert by_name["Circus melanoleucos"].common == "Elsterweihe"  # only v2.4's German labels name it


def test_without_labels_on_disk_the_catalog_has_no_common_names(monkeypatch) -> None:
    """Reading a missing label file would download it, and the editor must never wait for a download."""
    monkeypatch.setattr(model_store, "missing_bytes", lambda artifacts: 1)
    catalog = LocalSpeciesCatalog()

    assert catalog.name_sources() == ()
    assert {s.common for s in catalog.species("de")} == {""}


@pytest.mark.slow
def test_expected_species_are_local_and_emitted() -> None:
    runner = Birdnet30Runner()

    expected = runner.expected_species(TUEBINGEN)

    assert "Turdus merula" in expected
    assert "Abeillia abeillei" not in expected  # a Central American hummingbird
    assert expected <= runner.known_output_species
    assert not expected & runner._sound_classes()


@pytest.mark.slow
def test_v2_4_expected_species_leave_out_its_sound_classes() -> None:
    """A list preselected from a location names animals, and v2.4's Dog counts as a sound class."""
    expected = Birdnet24Runner().expected_species(TUEBINGEN)

    assert "Turdus merula" in expected
    assert not expected & {"Dog", "Engine", "Human vocal", "Noise", "Siren"}


@pytest.mark.slow
def test_a_species_without_a_common_name_has_none_in_the_catalog() -> None:
    """The label files repeat the scientific name, which the list file would write as its own comment."""
    by_name = {s.name: s for s in LocalSpeciesCatalog().species("de")}

    assert by_name["Acanthoventris drewseni"].common == ""
