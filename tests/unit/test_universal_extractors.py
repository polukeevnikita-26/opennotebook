import io
import zipfile
from datetime import datetime
from pathlib import Path

import pymupdf
import pytest
from docx import Document
from openpyxl import Workbook
from openpyxl.worksheet.formula import ArrayFormula

from open_notebook.models import ExtractionError, ExtractionResult, Method, Segment, Status
from open_notebook.sources.base import SourceError, SourceInput
from open_notebook.sources.office import DocxExtractor, XlsxExtractor
from open_notebook.sources.pdf import PdfExtractor
from open_notebook.sources.registry import YouTubeExtractor, build_registry
from open_notebook.sources.text import CsvExtractor


def _path(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return SourceInput(path=path)


def test_pdf_page_structure_bookmarks_and_table(tmp_path):
    path = tmp_path / "report.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=400)
        page.insert_text((32, 38), "Field Report", fontsize=24)
        page.insert_text((32, 70), "We observed herons and egrets near the water.", fontsize=11)
        for x in (30, 130, 230):
            page.draw_line((x, 110), (x, 166))
        for y in (110, 138, 166):
            page.draw_line((30, y), (230, y))
        for index, row in enumerate((("Species", "Count"), ("Heron", "3"))):
            for column, value in enumerate(row):
                page.insert_text((35 + column * 100, 128 + index * 28), value, fontsize=11)
        pdf.new_page().insert_text((32, 70), "Second page records the afternoon observations.")
        pdf.set_metadata({"title": "Wetlands", "author": "Alex"})
        pdf.set_toc([[1, "First survey", 1], [1, "Second survey", 2]])
        pdf.save(path)
    extractor = PdfExtractor()
    source = SourceInput(path=path)
    extractor.validate(source)
    result = extractor.extract(source)
    assert (result.title, result.author) == ("Wetlands", "Alex")
    assert result.raw_content["outline"][1] == [1, "Second survey", 2]
    assert result.tables[0]["rows"] == [["Species", "Count"], ["Heron", "3"]]
    assert any(part.page_number == 1 and part.metadata["kind"] == "heading" for part in result.segments)
    assert result.segments[-1].page_number == 2
    assert result.segments[-1].section_title == "Second survey"
    assert extractor.normalize(result).tables[0]["page_number"] == 1


@pytest.fixture
def scan_pdf(tmp_path):
    path = tmp_path / "scan.pdf"
    with pymupdf.open() as text_doc, pymupdf.open() as scan:
        text_page = text_doc.new_page(width=420, height=230)
        text_page.insert_text((30, 85), "FIELD RESEARCH REPORT", fontsize=24)
        text_page.insert_text((30, 120), "This page contains a scanned report.", fontsize=15)
        image = text_page.get_pixmap(matrix=pymupdf.Matrix(2, 2))
        page = scan.new_page(width=420, height=230)
        page.insert_image(page.rect, pixmap=image)
        scan.save(path)
    return SourceInput(path=path)


def test_pdf_detects_scanned_page_without_inventing_text(scan_pdf):
    result = PdfExtractor().extract(scan_pdf)
    assert result.metadata["scanned_pages"] == [1]
    assert result.metadata["warnings"][0]["code"] == "ocr_disabled"
    assert not result.segments


def test_pdf_scanned_page_uses_real_tesseract(scan_pdf):
    try:
        tessdata = pymupdf.get_tessdata()
    except RuntimeError as exc:
        pytest.skip(str(exc))
    if not tessdata or not (Path(tessdata) / "eng.traineddata").exists():
        pytest.skip("English Tesseract data unavailable")
    result = PdfExtractor(ocr=True, tessdata=tessdata).extract(scan_pdf)
    assert result.method == "pymupdf+ocr"
    assert "FIELD RESEARCH REPORT" in " ".join(segment.text for segment in result.segments)
    assert all(segment.page_number == 1 and segment.metadata["ocr"] for segment in result.segments)


def test_invalid_pdf_header(tmp_path):
    with pytest.raises(SourceError, match="PDF header"):
        PdfExtractor().validate(_path(tmp_path, "bad.pdf", b"ordinary text"))


def test_docx_preserves_block_order_lists_and_table(tmp_path):
    file = tmp_path / "report.docx"
    document = Document()
    document.core_properties.title = "Wetlands"
    document.core_properties.author = "Jordan"
    document.add_heading("Observations", level=1)
    document.add_paragraph("Habitat", style="List Bullet")
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Species"
    table.rows[0].cells[1].text = "Count"
    document.add_paragraph("End.")
    document.save(file)
    extractor = DocxExtractor()
    source = SourceInput(path=file)
    extractor.validate(source)
    result = extractor.extract(source)
    assert (result.title, result.author) == ("Wetlands", "Jordan")
    assert [block["kind"] for block in result.raw_content["blocks"]] == ["heading", "list_item", "table", "paragraph"]
    assert result.segments[1].metadata["list_format"] == "bullet"
    assert result.tables[0]["rows"] == [["Species", "Count"]]
    assert result.segments[2].section_title == "Observations"
    assert result.segments[2].metadata["block_index"] == 2


def test_markdown_preserves_structure_fences_and_exact_offsets(tmp_path):
    text = "Overview\n========\n\nExample\n```\n# inside code\n```\n\n## Analysis\nResult\n"
    source = _path(tmp_path, "research.md", text.encode("utf-8-sig"))
    extractor = build_registry().for_file("research.MD")
    result = extractor.extract(source)
    assert result.title == "Overview"
    assert result.metadata["encoding"] == "utf-8-sig"
    assert [item.section_title for item in result.segments] == ["Overview", "Analysis"]
    assert all(text[item.metadata["char_start"]:item.metadata["char_end"]] == item.text for item in result.segments)
    assert extractor.normalize(result).text == text


def test_txt_preserves_bom_encoding_and_crlf(tmp_path):
    text = "Первый абзац.\r\n\r\nВторой абзац.\r\n"
    extractor = build_registry().for_file("research.txt")
    source = _path(tmp_path, "research.txt", text.encode("utf-16"))
    result = extractor.extract(source)
    assert result.raw_content == text
    assert result.metadata["encoding"] == "utf-16"
    assert [item.metadata["line_start"] for item in result.segments] == [1, 3]


def test_xlsx_preserves_coordinates_formulas_cached_values_and_dates(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Field notes"
    sheet["B2"] = 2
    sheet["D2"] = "=B2+3"
    sheet["F2"] = ArrayFormula("F2:F3", "=B2*2")
    sheet["C4"] = datetime(2026, 1, 2)
    workbook.create_sheet("Empty")
    stream = io.BytesIO()
    workbook.save(stream)
    stream.seek(0)
    patched = io.BytesIO()
    with zipfile.ZipFile(stream) as archive, zipfile.ZipFile(patched, "w") as new:
        for name in archive.namelist():
            content = archive.read(name)
            if name == "xl/worksheets/sheet1.xml":
                content = content.replace(b"<f>B2+3</f><v></v>", b"<f>B2+3</f><v>5</v>")
            new.writestr(name, content)
    source = _path(tmp_path, "report.xlsx", patched.getvalue())
    extractor = XlsxExtractor()
    extractor.validate(source)
    result = extractor.extract(source)
    assert result.metadata["sheet_names"] == ["Field notes", "Empty"]
    sheet, empty = result.tables
    assert sheet["cell_range"] == "B2:F4" and empty["cell_range"] is None
    assert result.segments[0].cell_range == "B2:F2"
    assert result.segments[0].sheet_name == "Field notes"
    first_row = sheet["rows"][0]["cells"]
    assert first_row[1]["coordinate"] == "D2" and first_row[1]["formula"] == "=B2+3" and first_row[1]["value"] == 5
    assert first_row[2]["formula"] == {"t": "array", "ref": "F2:F3", "text": "=B2*2"}
    assert first_row[2]["value"] is None
    assert sheet["rows"][1]["cells"][0]["value"] == "2026-01-02T00:00:00"


def test_csv_encoding_delimiter_multiple_lines_and_data_types(tmp_path):
    text = 'code;qty;price;day;note\r\n001;12;10,250;2026-10-25;"Line 1\r\nLine 2"\r\n'
    result = CsvExtractor().extract(_path(tmp_path, "data.csv", text.encode("utf-8-sig")))
    assert result.metadata == {"encoding": "utf-8-sig", "delimiter": ";"}
    table, = result.tables
    assert table["headers"] == ["code", "qty", "price", "day", "note"]
    row, = table["rows"]
    assert [cell["value"] for cell in row["cells"]] == ["001", 12, "10.250", "2026-10-25", "Line 1\r\nLine 2"]
    assert row["cell_range"] == "A2:E2"
    assert (row["line_start"], row["line_end"]) == (2, 3)


def test_youtube_bridge_calls_phase1_and_preserves_timestamps(monkeypatch):
    from open_notebook.services import extraction

    def phase_one(url, **settings):
        assert url == "https://www.youtube.com/watch?v=aJCten0pe9A"
        assert settings["model"] == "custom.bin"
        return ExtractionResult(
            video_id="aJCten0pe9A", source_url=url, title="Video title", channel="Author",
            duration_seconds=10, language="en", extraction_method=Method.TRANSCRIPT_API,
            status=Status.SUCCESS, processing_time=0.1, transcript="Word",
            segments=[Segment(text="Word", start=0.25, end=1.125)],
        )

    monkeypatch.setattr(extraction, "extract_youtube", phase_one)
    result = YouTubeExtractor(model="custom.bin").extract(SourceInput(url="https://youtu.be/aJCten0pe9A"))
    assert (result.title, result.author) == ("Video title", "Author")
    assert result.segments[0].timestamp_start == 0.25 and result.segments[0].timestamp_end == 1.125


def test_youtube_bridge_preserves_phase1_error_details(monkeypatch):
    from open_notebook.services import extraction

    error = ExtractionError(method=Method.YT_DLP, code="proxy_denied", message="Proxy denied", http_status=403)
    result = ExtractionResult(
        video_id="aJCten0pe9A", source_url=None, status=Status.ERROR, processing_time=0.1, errors=[error],
    )
    monkeypatch.setattr(extraction, "extract_youtube", lambda *_args, **_kwargs: result)
    with pytest.raises(SourceError) as caught:
        YouTubeExtractor().extract(SourceInput(url="https://youtu.be/aJCten0pe9A"))
    assert caught.value.details[0]["http_status"] == 403


@pytest.mark.parametrize(("raw", "value", "kind"), [
    ("9.02.2026", "2026-02-09", "date"),
    ("02/19/2026", "2026-02-19", "date"),
    ("03/04/2026", "03/04/2026", "string"),
    ("7.50e-2", "0.0750", "decimal"),
])
def test_csv_parses_unambiguous_dates_and_exponents(raw, value, kind):
    from open_notebook.sources.text import csv_cell

    assert csv_cell(raw, ";") == {"raw": raw, "value": value, "type": kind}
