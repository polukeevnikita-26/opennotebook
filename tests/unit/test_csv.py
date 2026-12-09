import pytest

from open_notebook.sources.base import SourceError, SourceInput
from open_notebook.sources.text import CsvExtractor


def extract(tmp_path, text):
    path = tmp_path / "sample.csv"
    path.write_bytes(text.encode("utf-8"))
    return CsvExtractor().extract(SourceInput(path=path))


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_csv_quoted_separators_and_multiline_records(tmp_path, delimiter, newline):
    note = f'First{delimiter} part{newline}He said "hello".'
    escaped = note.replace('"', '""')
    text = f'name{delimiter}note{newline}Alice{delimiter}"{escaped}"{newline}'
    result = extract(tmp_path, text)
    assert result.metadata["delimiter"] == delimiter
    table, = result.tables
    assert table["headers"] == ["name", "note"]
    row, = table["rows"]
    assert [cell["raw"] for cell in row["cells"]] == ["Alice", note]
    assert row["cell_range"] == "A2:B2"
    assert (row["line_start"], row["line_end"]) == (2, 3)


def test_csv_detection_reads_beyond_old_sample_without_cutting_a_record(tmp_path):
    heading = "Heading " * 1200 + "\ncontinued"
    note = "Details " * 1200 + "\ncontinued"
    result = extract(tmp_path, f'"{heading}";note\nAlice;"{note}"\n')
    assert result.metadata["delimiter"] == ";"
    table, = result.tables
    assert table["headers"] == [heading, "note"]
    row, = table["rows"]
    assert row["cells"][1]["raw"] == note
    assert (row["line_start"], row["line_end"]) == (3, 4)


@pytest.mark.parametrize("text, headers, rows", [
    ("name\nAlice\nBob\n", ["name"], [["Alice"], ["Bob"]]),
    ('name\n"Alice, Bob; Carol|Dan"\n', ["name"], [["Alice, Bob; Carol|Dan"]]),
    ("name;note\nAlice;'hello; world'\n", ["name", "note"], [["Alice", "hello; world"]]),
    ('name, note\nAlice, "hello, world"\n', ["name", "note"], [["Alice", "hello, world"]]),
    ("a;b\n1;2\n3\n4;5;6\n", ["a", "b"], [["1", "2"], ["3"], ["4", "5", "6"]]),
    ("a;b\n", ["a", "b"], []),
])
def test_csv_preserves_existing_dialects_and_ragged_rows(tmp_path, text, headers, rows):
    result = extract(tmp_path, text)
    table, = result.tables
    assert table["headers"] == headers
    assert [[cell["raw"] for cell in row["cells"]] for row in table["rows"]] == rows


def test_csv_ambiguous_delimiters_are_reported_instead_of_guessed(tmp_path):
    with pytest.raises(SourceError) as raised:
        extract(tmp_path, "a;b,c\n1;2,3\n")
    assert raised.value.code == "csv_dialect_undetermined"


def test_csv_multiline_fields_with_spaces_before_quotes(tmp_path):
    result = extract(tmp_path, 'name; note\r\nAlice; "First; part\r\nSecond part"\r\n')
    assert result.metadata["delimiter"] == ";"
    table, = result.tables
    row, = table["rows"]
    assert [cell["raw"] for cell in row["cells"]] == ["Alice", "First; part\r\nSecond part"]


def test_csv_unclosed_quoted_field_is_not_reinterpreted_as_one_column(tmp_path):
    with pytest.raises(SourceError) as raised:
        extract(tmp_path, 'a;b\n1;"unfinished\n')
    assert raised.value.code == "invalid_csv"


def test_csv_detection_has_a_bounded_first_record(tmp_path):
    with pytest.raises(SourceError) as raised:
        extract(tmp_path, '"' + "x" * 70_000 + '";b\n1;2\n')
    assert raised.value.code == "csv_dialect_undetermined"
