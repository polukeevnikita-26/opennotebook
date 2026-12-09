import codecs
import csv
import io
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from charset_normalizer import from_bytes
from openpyxl.utils import get_column_letter

from open_notebook.models.research import NormalizedContent, SegmentLocation
from open_notebook.sources.base import BaseSourceExtractor, ExtractedSource, SourceError, SourceInput

_HEAD = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def decode_text(path: Path) -> tuple[str, str]:
    data = path.read_bytes()
    try:
        for bom, encoding in (
            (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
            (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
            (codecs.BOM_UTF8, "utf-8-sig"),
        ):
            if data.startswith(bom):
                text = data.decode(encoding)
                break
        else:
            if b"\0" in data or (data and _CONTROL.search(data[:4096].decode("latin-1"))):
                raise SourceError("invalid_file", "The file contains binary data.")
            try:
                text, encoding = data.decode("utf-8"), "utf-8"
            except UnicodeDecodeError:
                match = from_bytes(data).best()
                if not match:
                    raise SourceError("invalid_encoding", "Could not identify the text encoding.")
                encoding = match.encoding
                text = data.decode(encoding)
    except UnicodeError as exc:
        raise SourceError("invalid_encoding", "Could not decode the text file.") from exc
    if _CONTROL.search(text):
        raise SourceError("invalid_file", "The file contains unsupported control characters.")
    return text, encoding


def _text_locations(text: str, markdown: bool) -> list[SegmentLocation]:
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    starts: list[tuple[int, str | None, int | None]] = [(0, None, None)]
    fence = None
    for index, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if not markdown:
            if index and line.strip() and not lines[index - 1].strip():
                starts.append((index, None, None))
            continue
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        heading = _HEAD.match(line)
        if heading:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[2])
            starts.append((index, title, len(heading[1])))
        elif index and (underline := _SETEXT.fullmatch(line)):
            # An isolated delimiter is a thematic break. Setext follows paragraph text.
            previous = lines[index - 1].strip()
            if previous and not _HEAD.match(previous) and not _FENCE.match(previous) and not _SETEXT.match(previous):
                starts.append((index - 1, previous, 1 if underline[1][0] == "=" else 2))

    indexed = {line: (title, level) for line, title, level in starts}
    starts = sorted(indexed)
    segments = []
    for line, end in zip(starts, starts[1:] + [len(lines)]):
        if line == end or not text[offsets[line]:offsets[end]].strip():
            continue
        title, level = indexed[line]
        segments.append(SegmentLocation(
            text=text[offsets[line]:offsets[end]], section_title=title,
            metadata={
                "line_start": line + 1, "line_end": end,
                "char_start": offsets[line], "char_end": offsets[end], "heading_level": level,
            },
        ))
    return segments


class TextExtractor(BaseSourceExtractor):
    def __init__(self, source_type: str, extensions: tuple[str, ...]):
        self.source_type = source_type
        self.extensions = extensions

    def validate(self, source: SourceInput) -> None:
        path = source.file()
        if path.stat().st_size == 0:
            raise SourceError("invalid_file", "The text file is empty.")

    def extract(self, source: SourceInput) -> ExtractedSource:
        text, encoding = decode_text(source.file())
        segments = _text_locations(text, self.source_type == "markdown")
        title = next((segment.section_title for segment in segments if segment.section_title), None)
        return ExtractedSource("direct", text, segments, title=title, metadata={"encoding": encoding})

    def normalize(self, extracted: ExtractedSource) -> NormalizedContent:
        assert isinstance(extracted.raw_content, str)
        return NormalizedContent(text=extracted.raw_content)


_INTEGER = re.compile(r"[+-]?(?:0|[1-9][0-9]{0,17})")
_DECIMAL = re.compile(r"[+-]?(?:0|[1-9][0-9]*)(?:[.,][0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ].+)?")
_LOCAL_DATE = re.compile(r"(\d{1,2})([./])(\d{1,2})\2(\d{4})")


def csv_cell(text: str, delimiter: str) -> dict:
    value = text.strip()
    if not value:
        return {"raw": text, "value": None, "type": "empty"}
    if _INTEGER.fullmatch(value):
        return {"raw": text, "value": int(value), "type": "integer"}
    if len(value) <= 64 and _DECIMAL.fullmatch(value) and ("," not in value or delimiter != ","):
        try:
            numeric = str(Decimal(value.replace(",", ".")))
            return {"raw": text, "value": numeric, "type": "decimal"}
        except ArithmeticError:
            pass
    if _ISO_DATE.fullmatch(value):
        try:
            if len(value) == 10:
                return {"raw": text, "value": date.fromisoformat(value).isoformat(), "type": "date"}
            return {"raw": text, "value": datetime.fromisoformat(value).isoformat(), "type": "datetime"}
        except ValueError:
            pass
    if local := _LOCAL_DATE.fullmatch(value):
        first, separator, second, year = local.groups()
        day, month = int(first), int(second)
        if separator == "/" and month > 12:
            day, month = month, day
        if separator == "." or day > 12:
            try:
                return {"raw": text, "value": date(int(year), month, day).isoformat(), "type": "date"}
            except ValueError:
                pass
    return {"raw": text, "value": text, "type": "string"}


_CSV_DELIMITERS = ",;\t|"
_CSV_SAMPLE_CHARS = 64 * 1024
_CSV_SAMPLE_RECORDS = 32


class _CsvSampleLimit(Exception):
    pass


def _csv_sample_lines(text: str):
    """Bound lookahead without handing a truncated physical line to csv.reader."""
    remaining = _CSV_SAMPLE_CHARS
    with io.StringIO(text[:_CSV_SAMPLE_CHARS + 1], newline="") as stream:
        while line := stream.readline(remaining + 1):
            if len(line) > remaining:
                raise _CsvSampleLimit
            remaining -= len(line)
            yield line


def _csv_dialect(text: str) -> dict:
    # Sniffer supplies quoting/space hints, never an unchecked delimiter decision.
    formats = [{"delimiter": delimiter, "skipinitialspace": spaces}
               for delimiter in _CSV_DELIMITERS for spaces in (True, False)]
    try:
        hint = csv.Sniffer().sniff(text[:_CSV_SAMPLE_CHARS], delimiters=_CSV_DELIMITERS)
        formats.append({"delimiter": hint.delimiter, "quotechar": hint.quotechar,
                        "skipinitialspace": hint.skipinitialspace})
    except csv.Error:
        pass

    samples = []
    errors = []
    limited = False
    for dialect in formats:
        reader = csv.reader(_csv_sample_lines(text), **dialect, strict=True)
        widths = []
        try:
            while len(widths) < _CSV_SAMPLE_RECORDS:
                row = next(reader)
                if row:
                    widths.append(len(row))
        except StopIteration:
            pass
        except _CsvSampleLimit:
            # Only completed logical records contribute to the decision.
            limited = True
        except csv.Error:
            errors.append(reader.line_num)
            continue
        if widths:
            samples.append((dialect, widths))

    multiple = [(dialect, widths) for dialect, widths in samples if widths[0] > 1]
    consistent = [(dialect, widths) for dialect, widths in multiple if len(set(widths)) == 1]
    for candidates in (consistent, multiple):
        choices = {dialect["delimiter"]: dialect for dialect, _ in candidates}
        if len(choices) == 1:
            return next(iter(choices.values()))
        if choices:
            raise SourceError("csv_dialect_undetermined", "Multiple CSV delimiters fit the records; the delimiter is ambiguous.")
    if errors:
        raise SourceError("invalid_csv", f"Invalid CSV near line {errors[0]}.")
    if samples and all(width == 1 for _, widths in samples for width in widths):
        choices = {dialect["delimiter"]: dialect for dialect, _ in samples}
        return choices.get(",", samples[-1][0])
    if not samples and not limited:
        raise SourceError("invalid_csv", "The CSV contains no header row.")
    raise SourceError("csv_dialect_undetermined", "Could not determine the CSV delimiter from complete records within the sample limit.")


class CsvExtractor(BaseSourceExtractor):
    source_type = "csv"
    extensions = (".csv",)

    def validate(self, source: SourceInput) -> None:
        if source.file().stat().st_size == 0:
            raise SourceError("invalid_file", "The CSV file is empty.")

    def extract(self, source: SourceInput) -> ExtractedSource:
        text, encoding = decode_text(source.file())
        dialect = _csv_dialect(text)
        delimiter = dialect["delimiter"]

        reader = csv.reader(io.StringIO(text, newline=""), **dialect, strict=True)
        headers = []
        rows = []
        segments = []
        cells = 0
        record = 0
        while True:
            first_line = reader.line_num + 1
            try:
                row = next(reader)
            except StopIteration:
                break
            except csv.Error as exc:
                raise SourceError("invalid_csv", f"Invalid CSV near line {first_line}.") from exc
            if not row:
                continue
            record += 1
            cells += len(row)
            if len(row) > 1000 or cells > 75_000 or record > 25_000:
                raise SourceError("document_too_large", "The CSV exceeds the supported row or cell count.")
            cell_range = f"A{record}:{get_column_letter(len(row))}{record}"
            location = {"record": record, "line_start": first_line, "line_end": reader.line_num}
            if record == 1:
                headers = row
            else:
                rows.append({**location, "cell_range": cell_range, "cells": [csv_cell(cell, delimiter) for cell in row]})
            segments.append(SegmentLocation(text=" | ".join(row), cell_range=cell_range, metadata=location))
        if not headers:
            raise SourceError("invalid_csv", "The CSV contains no header row.")
        table = {"headers": headers, "rows": rows}
        return ExtractedSource(
            "csv", {"text": text}, segments,
            metadata={"encoding": encoding, "delimiter": delimiter},
            tables=[table],
        )
