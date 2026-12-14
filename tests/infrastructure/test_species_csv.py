"""The comma-separated format the species tables share."""

from pam_analyzer.infrastructure.species_csv import format_row, read_rows


def test_comments_and_blank_lines_are_skipped_and_line_numbers_kept():
    text = "# a comment, with a comma\n\nname,group\n  # indented comment\nDog,Soundscape\n"

    assert list(read_rows(text)) == [(3, ("name", "group")), (5, ("Dog", "Soundscape"))]


def test_fields_are_trimmed_and_a_quoted_comma_stays_in_its_field():
    assert list(read_rows('Aa bb , "Dishes, pots, and pans" ,,1\n')) == [
        (1, ("Aa bb", "Dishes, pots, and pans", "", "1"))
    ]


def test_a_written_row_reads_back_as_written():
    fields = ("Dishes, pots, and pans", 'say "hi"', "", "1")

    assert format_row(fields) == '"Dishes, pots, and pans","say ""hi""",,1\n'
    assert list(read_rows(format_row(fields))) == [(1, fields)]
