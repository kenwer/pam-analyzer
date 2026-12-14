"""scripts/build_species_tables.py derives the alias and taxa tables from a taxonomy CSV."""

import pytest

from pam_analyzer.domain.species_catalog import Taxon
from pam_analyzer.infrastructure.species_taxa import _parse_taxa
from scripts.build_species_tables import (
    Bridge,
    derive_pairs,
    derive_taxa,
    parse_supplement,
    parse_taxa_supplement,
    parse_taxonomy,
    render_taxa,
)

_HEADER = "scientific_name,taxon_group,scientific_name_aliases,ebird_code,family,genus,record_type,audioset_path\n"
_SUPPLEMENT_HEADER = "scientific_name,record_type,taxon_group,family,genus\n"


def _taxonomy(*rows: str):
    return parse_taxonomy(_HEADER + "".join(f"{r}\n" for r in rows))


def test_an_alias_maps_onto_its_accepted_name():
    taxonomy = _taxonomy("Astur gentilis,Aves,Accipiter gentilis,")

    pairs, unresolved = derive_pairs(taxonomy, {"v2.4": ["Accipiter gentilis", "Astur gentilis"]}, {})

    assert pairs == {"Accipiter gentilis": "Astur gentilis"}
    assert unresolved == {"v2.4": []}


def test_a_lump_maps_both_old_species_onto_one():
    taxonomy = _taxonomy("Acanthis flammea,Aves,Acanthis hornemanni|Acanthis cabaret,")

    pairs, _ = derive_pairs(taxonomy, {"v2.4": ["Acanthis flammea", "Acanthis hornemanni", "Acanthis cabaret"]}, {})

    assert pairs == {"Acanthis cabaret": "Acanthis flammea", "Acanthis hornemanni": "Acanthis flammea"}


def test_sound_class_aliases_are_search_terms_not_names():
    taxonomy = _taxonomy("Speech,Human,Human vocal,,,,sound_class")

    pairs, unresolved = derive_pairs(taxonomy, {"v2.4": ["Human vocal"]}, {})

    assert pairs == {}
    assert unresolved == {"v2.4": ["Human vocal"]}


def test_the_supplement_bridges_and_overrides():
    taxonomy = _taxonomy("Grus virgo,Aves,,demcra1", "Iole finschii,Aves,Alophoixus finschii,")
    supplement = parse_supplement(
        "# comment\nsuperseded_name,canonical_name,ebird_code\n"
        "Anthropoides virgo,Grus virgo,demcra1\nAlophoixus finschii,Iole finschii\n"
    )

    pairs, unresolved = derive_pairs(taxonomy, {"v2.4": ["Anthropoides virgo", "Alophoixus finschii"]}, supplement)

    assert pairs == {"Alophoixus finschii": "Iole finschii", "Anthropoides virgo": "Grus virgo"}
    assert unresolved == {"v2.4": []}


def test_an_alias_naming_two_species_fails():
    with pytest.raises(SystemExit, match="more than one species"):
        _taxonomy("Aa bb,Aves,Old name,", "Cc dd,Aves,Old name,")


def test_a_bridge_onto_a_name_the_taxonomy_lacks_fails():
    """A sound bridge has no eBird code to catch a typo or a renamed target."""
    taxonomy = _taxonomy("Power tool,Anthropogenic,Power tools,")

    with pytest.raises(SystemExit, match="does not accept"):
        derive_pairs(taxonomy, {"Perch": ["Power_tool"]}, {"Power_tool": Bridge("Power tools")})


def test_a_chain_fails():
    taxonomy = _taxonomy("Bb bb,Aves,,", "Cc cc,Aves,,")

    with pytest.raises(SystemExit, match="both superseded and canonical"):
        derive_pairs(taxonomy, {"x": ["Aa aa", "Bb bb"]}, {"Aa aa": Bridge("Bb bb"), "Bb bb": Bridge("Cc cc")})


def test_a_label_mapped_onto_itself_vetoes_the_taxonomy_alias():
    taxonomy = _taxonomy("Stenella frontalis,Mammalia,Bos frontalis,")

    pairs, unresolved = derive_pairs(taxonomy, {"perch": ["Bos frontalis"]}, {"Bos frontalis": Bridge("Bos frontalis")})

    assert pairs == {}
    assert unresolved == {"perch": []}


def test_a_bridge_whose_ebird_code_moved_fails():
    taxonomy = _taxonomy("Grus virgo,Aves,,othcra1")

    with pytest.raises(SystemExit, match="Anthropoides virgo"):
        derive_pairs(taxonomy, {"v2.4": []}, {"Anthropoides virgo": Bridge("Grus virgo", "demcra1")})


def test_a_supplement_line_without_a_comma_names_its_line_number():
    with pytest.raises(SystemExit, match="line 3"):
        parse_supplement("# comment\nsuperseded_name,canonical_name,ebird_code\nAnthropoides virgo Grus virgo\n")


def test_a_supplement_without_its_header_fails():
    with pytest.raises(SystemExit, match="expected the header"):
        parse_supplement("Anthropoides virgo,Grus virgo\n")


def test_a_perch_sound_event_maps_onto_the_sound_class_with_its_audioset_name():
    """FSD50K writes AudioSet's 'Dishes, pots, and pans' as 'Dishes_and_pots_and_pans'."""
    taxonomy = _taxonomy(
        'Dishes,Anthropogenic,,,,,sound_class,"Sounds of things > Domestic sounds > Dishes, pots, and pans"',
        "Acoustic guitar,Music,,,,,sound_class,Music > Musical instrument > Guitar > Acoustic guitar",
    )
    axes = {"Perch": ["Dishes_and_pots_and_pans", "Acoustic_guitar", "Car_passing_by"]}

    pairs, unresolved = derive_pairs(taxonomy, axes, {})

    assert pairs == {"Acoustic_guitar": "Acoustic guitar", "Dishes_and_pots_and_pans": "Dishes"}
    assert unresolved == {"Perch": ["Car_passing_by"]}


def test_two_sound_classes_with_one_audioset_name_fail():
    with pytest.raises(SystemExit, match="AudioSet names of more than one"):
        _taxonomy("Aa,Music,,,,,sound_class,Music > Bell", "Bb,Music,,,,,sound_class,Sounds of things > Bell")


def _supplement(*rows: str) -> dict:
    return parse_taxa_supplement(_SUPPLEMENT_HEADER + "".join(f"{r}\n" for r in rows))


def test_taxa_are_read_under_the_canonical_name_with_their_models():
    taxonomy = _taxonomy("Astur gentilis,Aves,Accipiter gentilis,,Accipitridae,Astur,species")
    axes = {"v2.4": ["Accipiter gentilis", "Dog"], "v3.0": ["Astur gentilis"]}
    supplement = _supplement("Dog,sound_class,Soundscape,,")

    taxa = derive_taxa(taxonomy, axes, {"Accipiter gentilis": "Astur gentilis"}, supplement)

    assert taxa == {
        "Astur gentilis": Taxon("Aves", "Accipitridae", "Astur", ("v2.4", "v3.0")),
        "Dog": Taxon("Soundscape", "", "", ("v2.4",), sound=True),
    }


def test_the_app_reads_the_taxa_table_as_the_script_writes_it():
    taxa = {
        "Astur gentilis": Taxon("Aves", "Accipitridae", "Astur", ("v2.4", "v3.0")),
        "Car_passing_by": Taxon("Anthropogenic", "", "", ("Perch",), sound=True),
    }

    assert _parse_taxa(render_taxa(taxa, ["v2.4", "v3.0", "Perch"])) == taxa


@pytest.mark.parametrize(
    ("table", "match"),
    [
        ("record_type,canonical_name,taxon_group,family,genus,v3.0\n", "columns"),
        ("canonical_name,record_type,taxon_group,family,genus,v3.0\nDog,sound_class,Soundscape\n", "'Dog'"),
    ],
    ids=["reordered", "short row"],
)
def test_a_taxa_table_that_does_not_match_its_header_fails(table: str, match: str):
    with pytest.raises(ValueError, match=match):
        _parse_taxa(table)


def test_a_class_in_neither_the_taxonomy_nor_the_supplement_fails():
    with pytest.raises(SystemExit, match="neither the taxonomy nor"):
        derive_taxa(_taxonomy(), {"Perch": ["Acrida ungarica"]}, {}, {})


def test_a_supplement_row_the_taxonomy_now_lists_fails():
    supplement = _supplement("Acrida ungarica,species,Insecta,Acrididae,Acrida")

    with pytest.raises(SystemExit, match="taxonomy now lists"):
        derive_taxa(_taxonomy("Acrida ungarica,Insecta,,,Acrididae,Acrida,species"), {"Perch": ["Acrida ungarica"]}, {}, supplement)


def test_a_supplement_row_no_model_emits_fails():
    supplement = _supplement("Acrida ungarica,species,Insecta,Acrididae,Acrida")

    with pytest.raises(SystemExit, match="no model emits"):
        derive_taxa(_taxonomy(), {"Perch": []}, {}, supplement)


@pytest.mark.parametrize(
    "row",
    ["Dog,sound,Soundscape,,", "Dog,sound_class,,,", "Dog,sound_class,Soundscape,Canidae,", "Dog,sound_class"],
    ids=["record-type", "no-group", "sound-with-family", "columns"],
)
def test_a_malformed_supplement_row_fails(row: str):
    with pytest.raises(SystemExit, match="line 2"):
        _supplement(row)
