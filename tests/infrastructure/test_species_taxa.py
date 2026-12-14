"""The shipped table of each class's group, family, genus and models."""

import pytest

from pam_analyzer.domain.species_catalog import Taxon
from pam_analyzer.infrastructure.birdnet_2_4_runner import Birdnet24Runner
from pam_analyzer.infrastructure.birdnet_3_0_runner import Birdnet30Runner
from pam_analyzer.infrastructure.perch_runner import PerchRunner
from pam_analyzer.infrastructure.species_taxa import sound_classes, taxa


def test_a_species_has_its_group_family_genus_and_models():
    assert taxa()["Turdus merula"] == Taxon("Aves", "Turdidae", "Turdus", ("BirdNET v3.0", "BirdNET v2.4", "Perch 2.0"))


def test_a_sound_class_has_a_group_only():
    assert taxa()["Aircraft"] == Taxon("Anthropogenic", "", "", ("BirdNET v3.0", "Perch 2.0"), sound=True)


def test_a_class_the_taxonomy_does_not_list_has_its_ranks_from_the_supplement():
    assert taxa()["Acrida ungarica"] == Taxon("Insecta", "Acrididae", "Acrida", ("Perch 2.0",))
    assert taxa()["Car_passing_by"] == Taxon("Anthropogenic", "", "", ("Perch 2.0",), sound=True)


def test_a_superseded_spelling_is_not_listed():
    assert "Turdus merla" not in taxa()


def test_sound_classes_are_the_classes_with_a_sound_group():
    assert {"Aircraft", "Acoustic guitar", "Car_passing_by"} <= sound_classes()
    assert "Turdus merula" not in sound_classes()


def _model_names(model: str) -> frozenset[str]:
    return frozenset(name for name, entry in taxa().items() if model in entry.models)


def test_the_table_lists_exactly_the_classes_perch_emits():
    """When it fails, regenerate the table with scripts/build_species_tables.py."""
    runner = PerchRunner()

    assert _model_names(runner.model_info.name) == runner._known_output_species()


@pytest.mark.slow
@pytest.mark.parametrize("runner", [Birdnet30Runner(), Birdnet24Runner()], ids=["v3.0", "v2.4"])
def test_the_table_lists_exactly_the_classes_birdnet_emits(runner):
    """When it fails, regenerate the table with scripts/build_species_tables.py."""
    assert _model_names(runner.model_info.name) == runner._known_output_species()
