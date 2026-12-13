import re
from statistics import median

import pymupdf

from open_notebook.models.research import SegmentLocation
from open_notebook.sources.base import BaseSourceExtractor, ExtractedSource, SourceError, SourceInput


class PdfExtractor(BaseSourceExtractor):
    source_type = "pdf"
    extensions = (".pdf",)

    def __init__(self, *, ocr: bool = False, ocr_language: str = "eng", tessdata: str | None = None):
        self.ocr = ocr
        self.ocr_language = ocr_language
        self.tessdata = tessdata

    def validate(self, source: SourceInput) -> None:
        with source.file().open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                raise SourceError("invalid_file", "The file has no PDF header.")

    def extract(self, source: SourceInput) -> ExtractedSource:
        segments: list[SegmentLocation] = []
        pages = []
        tables = []
        warnings = []
        section = None
        flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
        with pymupdf.open(source.file(), filetype="pdf") as document:
            if document.needs_pass:
                raise SourceError("access_restricted", "The PDF is encrypted and requires a password.")
            if len(document) > 500:
                raise SourceError("document_too_large", "The PDF exceeds 500 pages.")
            structure = document.get_toc()
            pages_with_bookmarks = {}
            for level, title, page_number in structure:
                pages_with_bookmarks.setdefault(page_number, title)
            metadata = document.metadata or {}
            for index, page in enumerate(document, 1):
                section = pages_with_bookmarks.get(index, section)
                layout = page.get_text("dict", flags=flags, sort=True)
                characters = sum(len(span["text"].strip()) for block in layout["blocks"]
                                 for line in block.get("lines", []) for span in line["spans"])
                image_areas = [abs(pymupdf.Rect(image["bbox"]) & page.rect) for image in page.get_image_info()]
                scanned = characters < 24 and any(area >= abs(page.rect) * 0.35 for area in image_areas)
                ocr_used = False
                if scanned and self.ocr:
                    try:
                        pixels = page.rect.width * page.rect.height * (160 / 72) ** 2
                        if pixels > 20_000_000:
                            raise ValueError("Page exceeds the OCR pixel limit.")
                        textpage = page.get_textpage_ocr(language=self.ocr_language, dpi=160, full=True, tessdata=self.tessdata)
                        layout = page.get_text("dict", textpage=textpage, sort=True)
                        ocr_used = True
                    except (RuntimeError, ValueError) as exc:
                        warnings.append({"page": index, "code": "ocr_failed", "message": str(exc)[:300]})
                elif scanned:
                    warnings.append({"page": index, "code": "ocr_disabled"})
                elif characters >= 24 and any(area >= abs(page.rect) * 0.10 for area in image_areas):
                    warnings.append({"page": index, "code": "image_content_unchecked"})

                page_tables = []
                if not scanned:
                    try:
                        detected_tables = [
                            {"page_number": index, "bbox": list(table.bbox), "rows": table.extract()}
                            for table in page.find_tables().tables
                        ]
                        page_tables = [table for table in detected_tables if _reliable_table(table, page.rect)]
                        if len(page_tables) != len(detected_tables):
                            warnings.append({"page": index, "code": "table_detection_uncertain"})
                    except (RuntimeError, ValueError) as exc:
                        warnings.append({"page": index, "code": "table_detection_failed", "message": str(exc)[:300]})
                tables.extend(page_tables)
                blocks, section = _page_segments(layout, page_tables, index, section, ocr_used, segments)
                pages.append({"page_number": index, "scanned": scanned, "ocr_used": ocr_used, "blocks": blocks})

        scanned_pages = [page["page_number"] for page in pages if page["scanned"]]
        return ExtractedSource(
            "pymupdf+ocr" if any(page["ocr_used"] for page in pages) else "pymupdf",
            {"pages": pages, "outline": structure}, segments, title=metadata.get("title") or None,
            author=metadata.get("author") or None, tables=tables,
            metadata={"pdf": metadata, "page_count": len(pages), "scanned_pages": scanned_pages, "warnings": warnings},
        )


def _reliable_table(table, page_rect):
    """Reject obvious layout-as-table detections rather than discard page text."""
    rows = table["rows"]
    if len(rows) < 2:
        return False
    columns = max((len(row) for row in rows), default=0)
    if columns < 2 or columns > 12:
        return False
    filled = sum(bool(str(cell).strip()) for row in rows for cell in row if cell is not None)
    if filled < 4 or filled / (len(rows) * columns) < 0.4:
        return False
    return abs(pymupdf.Rect(table["bbox"]) & page_rect) < abs(page_rect) * 0.65


def _page_segments(layout, tables, page_number, section, ocr_used, segments):
    lines = []
    sizes = []
    for block in layout["blocks"]:
        for line in block.get("lines", []):
            spans = line["spans"]
            text = "".join(span["text"] for span in spans).strip()
            if not text:
                continue
            bbox = list(line["bbox"])
            rect = pymupdf.Rect(bbox)
            center = pymupdf.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)
            if any(center in pymupdf.Rect(table["bbox"]) for table in tables):
                continue
            size = max(span["size"] for span in spans)
            sizes.extend(span["size"] for span in spans for word in span["text"].split())
            lines.append({"kind": "line", "text": text, "bbox": bbox, "font_size": size,
                          "block_index": block.get("number")})
    body_size = median(sizes) if sizes else 0
    items = sorted(lines + [{"kind": "table", **table} for table in tables], key=lambda item: (item["bbox"][1], item["bbox"][0]))
    for item in items:
        if item["kind"] == "table":
            for row, values in enumerate(item["rows"], 1):
                segments.append(SegmentLocation(
                    text=" | ".join("" if value is None else value for value in values),
                    section_title=section, page_number=page_number,
                    metadata={"kind": "table_row", "bbox": item["bbox"], "row": row},
                ))
            continue
        if (not ocr_used and item["font_size"] > body_size * 1.18
                and len(item["text"]) < 180 and re.search(r"\w", item["text"])):
            section = item["text"]
            item["kind"] = "heading"
        segments.append(SegmentLocation(
            text=item["text"], section_title=section, page_number=page_number,
            metadata={key: item[key] for key in ("kind", "bbox", "font_size", "block_index")} | {"ocr": ocr_used},
        ))
    return items, section
