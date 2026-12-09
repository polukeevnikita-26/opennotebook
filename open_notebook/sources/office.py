from contextlib import ExitStack
from datetime import date, datetime, time, timedelta
from math import isfinite

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from open_notebook.models.research import SegmentLocation
from open_notebook.sources.base import BaseSourceExtractor, ExtractedSource, SourceError, SourceInput, validate_zip_document


def _style_properties(paragraph: Paragraph):
    seen = set()
    style = paragraph.style
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        if style.element.pPr is not None:
            yield style.element.pPr
        style = style.base_style


def _heading_level(paragraph: Paragraph) -> int | None:
    direct = [paragraph._p.pPr] if paragraph._p.pPr is not None else []
    for properties in (*direct, *_style_properties(paragraph)):
        outline = properties.find(qn("w:outlineLvl"))
        if outline is not None:
            value = int(outline.get(qn("w:val")))
            return value + 1 if 0 <= value < 9 else None
    return None


def _list_metadata(paragraph: Paragraph, numbering: dict[str, dict[int, str]]) -> dict:
    properties = paragraph._p.pPr
    direct = properties.numPr if properties is not None else None
    inherited = next((properties.numPr for properties in _style_properties(paragraph) if properties.numPr is not None), None)
    values = direct if direct is not None else inherited
    if values is None:
        return {}
    num_id = values.numId.val if values.numId is not None else None
    if num_id is None and inherited is not None and inherited.numId is not None:
        num_id = inherited.numId.val
    if not num_id:
        return {}
    level = values.ilvl.val if values.ilvl is not None else 0
    return {
        "list_id": num_id, "list_level": level,
        "list_format": numbering.get(str(num_id), {}).get(level),
    }


def _numbering(document) -> dict[str, dict[int, str]]:
    try:
        root = document.part.numbering_part.element
    except (NotImplementedError, KeyError):
        return {}
    abstract = {}
    for item in root.findall(qn("w:abstractNum")):
        levels = {}
        for level in item.findall(qn("w:lvl")):
            fmt = level.find(qn("w:numFmt"))
            if fmt is not None:
                levels[int(level.get(qn("w:ilvl")))] = fmt.get(qn("w:val"))
        abstract[item.get(qn("w:abstractNumId"))] = levels

    result = {}
    for item in root.findall(qn("w:num")):
        base = item.find(qn("w:abstractNumId"))
        if base is not None:
            result[item.get(qn("w:numId"))] = abstract.get(base.get(qn("w:val")), {})
    return result


class DocxExtractor(BaseSourceExtractor):
    source_type = "docx"
    extensions = (".docx",)

    def validate(self, source: SourceInput) -> None:
        validate_zip_document(source.file(), "word/document.xml")

    def extract(self, source: SourceInput) -> ExtractedSource:
        with source.file().open("rb") as stream:
            doc = Document(stream)
        props = doc.core_properties
        metadata = {
            "subject": props.subject, "keywords": props.keywords, "category": props.category,
            "created": props.created.isoformat() if props.created else None,
            "modified": props.modified.isoformat() if props.modified else None,
            "revision": props.revision,
        }
        numbering = _numbering(doc)
        blocks = []
        segments = []
        tables = []
        section = None
        for index, block in enumerate(doc.iter_inner_content()):
            if index >= 25_000:
                raise SourceError("document_too_large", "Too many blocks in the DOCX document.")
            if isinstance(block, Paragraph):
                text = block.text
                level = _heading_level(block)
                info = {"block_index": index, "style": block.style.name, "heading_level": level}
                info.update(_list_metadata(block, numbering))
                if level and text.strip():
                    section = text.strip()
                kind = "heading" if level else "list_item" if "list_id" in info else "paragraph"
                blocks.append({"kind": kind, "text": text, **info})
                if text.strip():
                    segments.append(SegmentLocation(text=text, section_title=section, metadata={"kind": kind, **info}))
            elif isinstance(block, Table):
                rows = [[cell.text for cell in row.cells] for row in block.rows]
                table = {"block_index": index, "rows": rows, "section_title": section}
                tables.append(table)
                blocks.append({"kind": "table", "table_index": len(tables) - 1, **table})
                for row_index, row in enumerate(rows):
                    segments.append(SegmentLocation(
                        text=" | ".join(row), section_title=section,
                        metadata={"kind": "table_row", "block_index": index, "row": row_index + 1},
                    ))
        return ExtractedSource(
            "python-docx", {"blocks": blocks}, segments, title=props.title or None,
            author=props.author or None, language=props.language or None, metadata=metadata, tables=tables,
        )


def _excel_value(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def _excel_formula(value):
    if isinstance(value, str):
        return value
    formula = dict(value)
    if getattr(value, "text", None):
        formula["text"] = value.text
    return formula


def _display_cell(cell: dict) -> str:
    if cell["value"] is not None:
        return str(cell["value"])
    if isinstance(cell.get("formula"), str):
        return cell["formula"]
    if isinstance(cell.get("formula"), dict):
        return str(cell["formula"].get("text") or "")
    return ""


class XlsxExtractor(BaseSourceExtractor):
    source_type = "xlsx"
    extensions = (".xlsx",)

    def validate(self, source: SourceInput) -> None:
        validate_zip_document(source.file(), "xl/workbook.xml")

    def extract(self, source: SourceInput) -> ExtractedSource:
        segments = []
        sheets = []
        cell_count = 0
        with ExitStack() as stack:
            formulas = load_workbook(stack.enter_context(source.file().open("rb")), read_only=True, keep_links=False)
            stack.callback(formulas.close)
            cached = load_workbook(
                stack.enter_context(source.file().open("rb")), read_only=True, data_only=True, keep_links=False,
            )
            stack.callback(cached.close)
            for sheet in formulas.worksheets:
                cached_sheet = cached[sheet.title]
                sheet.reset_dimensions()
                cached_sheet.reset_dimensions()
                rows = []
                first_col = None
                last_col = 0
                first_row = None
                last_row = 0
                for index, (formula_row, value_row) in enumerate(zip(sheet.rows, cached_sheet.rows, strict=True), 1):
                    if index > 50_000:
                        raise SourceError("document_too_large", "The workbook exceeds the supported row range.")
                    cells = []
                    for original, value_cell in zip(formula_row, value_row, strict=True):
                        if original.value is None and value_cell.value is None:
                            continue
                        value = _excel_value(value_cell.value)
                        cell = {
                            "coordinate": original.coordinate, "value": value,
                            "value_type": value_cell.data_type, "number_format": original.number_format,
                        }
                        if isinstance(value_cell.value, (datetime, date, time, timedelta)):
                            cell["temporal_type"] = type(value_cell.value).__name__
                        if original.data_type == "f":
                            cell["formula"] = _excel_formula(original.value)
                        cells.append(cell)
                    if not cells:
                        continue
                    cell_count += len(cells)
                    if cell_count > 75_000:
                        raise SourceError("document_too_large", "The workbook exceeds the supported cell count.")
                    first = formula_row[next(i for i, cell in enumerate(formula_row) if cell.value is not None)]
                    last = next(cell for cell in reversed(formula_row) if cell.value is not None)
                    first_col = min(first_col, first.column) if first_col is not None else first.column
                    last_col = max(last_col, last.column)
                    first_row = index if first_row is None else first_row
                    last_row = index
                    cell_range = f"{first.coordinate}:{last.coordinate}"
                    rows.append({"row": index, "cell_range": cell_range, "cells": cells})
                    segments.append(SegmentLocation(
                        text=" | ".join(_display_cell(cell) for cell in cells),
                        sheet_name=sheet.title, cell_range=cell_range, metadata={"row": index},
                    ))
                sheet_range = (
                    f"{get_column_letter(first_col)}{first_row}:{get_column_letter(last_col)}{last_row}"
                    if first_row is not None else None
                )
                sheets.append({"sheet_name": sheet.title, "cell_range": sheet_range, "rows": rows})
            props = formulas.properties
            title, author = props.title, props.creator
            metadata = {
                "sheet_names": formulas.sheetnames, "subject": props.subject,
                "created": props.created.isoformat() if props.created else None,
                "modified": props.modified.isoformat() if props.modified else None,
            }
        return ExtractedSource(
            "openpyxl", {"sheets": sheets}, segments, title=title or None, author=author or None,
            metadata=metadata, tables=sheets,
        )
