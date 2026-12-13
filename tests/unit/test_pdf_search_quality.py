from io import BytesIO
import json
from types import SimpleNamespace

import pymupdf
import pytest

from open_notebook.models.rag import AskRequest, Evidence
from open_notebook.models.research import NotebookFields
from open_notebook.services.research import ResearchService
from open_notebook.services.rag import NotebookAnswers, SynthesisDraft
from open_notebook.services.retrieval import NotebookSearch
from open_notebook.sources.pdf import _reliable_table
from open_notebook.sources.registry import build_registry
from open_notebook.storage.blobs import BlobStore
from open_notebook.storage.database import Database


@pytest.fixture
def library(tmp_path):
    db = Database(tmp_path / "notebooks.sqlite3")
    db.migrate()
    research = ResearchService(db, BlobStore(tmp_path), build_registry(), 1024**2)
    return research, NotebookSearch(db)


def import_pdf(research, note):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=500)
        page.insert_text((40, 100), "Температура воды", fontname="china-s", fontsize=12)
        page.insert_text((200, 100), "18 градусов", fontname="china-s", fontsize=12)
        page.insert_text((40, 200), "Наблюдения проводились утром.", fontname="china-s", fontsize=12)
        page = pdf.new_page(width=400, height=500)
        page.insert_text((40, 100), "Температура воды", fontname="china-s", fontsize=12)
        page.insert_text((200, 100), "25 градусов", fontname="china-s", fontsize=12)
        source, _ = research.add_file(note.id, "observations.pdf", BytesIO(pdf.tobytes()))
    assert research.worker.run_once()
    assert research.status(source.id)["processing_status"] == "ready"
    return source


def test_search_joins_label_with_nearby_value_and_verifies_quote(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Наблюдения"))
    source = import_pdf(research, note)
    hits = search.search(note.id, "Температура воды на странице 1", 5).hits
    hit = next(hit for hit in hits if "18 градусов" in hit.excerpt)
    assert "Температура воды" in hit.excerpt
    assert hit.citation.page_number == 1
    assert hit.citation.source_id == source.id
    search.verify_evidence(note.id, [Evidence(marker=1, quote=hit.excerpt,
                                               segment_offset=hit.segment_offset, citation=hit.citation)])


@pytest.mark.parametrize("query", [
    "темпераутра воды на странице 2",
    "температура воды на 2-й странице",
    "температура воды page 2",
])
def test_page_restriction_and_typo_tolerance(library, query):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Наблюдения"))
    import_pdf(research, note)
    hits = search.search(note.id, query, 5).hits
    assert hits
    assert all(hit.citation.page_number == 2 for hit in hits)
    assert any("25 градусов" in hit.excerpt for hit in hits)
    assert all("18 градусов" not in hit.excerpt for hit in hits)


def test_nonexistent_page_does_not_silently_return_other_pages(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Наблюдения"))
    import_pdf(research, note)
    assert search.search(note.id, "температура воды на странице 9", 5).hits == []


def test_complete_context_respects_explicit_page(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Наблюдения"))
    import_pdf(research, note)
    prompts = []

    def generate(prompt, *, schema):
        prompts.append(json.loads(prompt))
        return SynthesisDraft(paragraphs=[], disagreement=False)

    engine = SimpleNamespace(model="test", full_context_bytes=64000, generate=generate)
    NotebookAnswers(search, engine).ask(note.id, AskRequest(question="Какая температура на странице 2?"))
    assert prompts and {item["page"] for item in prompts[0]["evidence"]} == {2}
    assert "25 градусов" in str(prompts[0])
    assert "18 градусов" not in str(prompts[0])


def test_ambiguous_row_does_not_pair_across_intervening_label(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Два параметра"))
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=500)
        page.insert_text((40, 100), "Alpha", fontsize=12)
        page.insert_text((100, 100), "Beta", fontsize=12)
        page.insert_text((160, 100), "42", fontsize=12)
        research.add_file(note.id, "labels.pdf", BytesIO(pdf.tobytes()))
    assert research.worker.run_once()
    hits = search.search(note.id, "Alpha", 5).hits
    assert hits
    assert "42" not in hits[0].excerpt


def test_suspicious_large_or_sparse_pdf_table_is_not_trusted():
    page = pymupdf.Rect(0, 0, 400, 500)
    assert not _reliable_table({"bbox": [0, 0, 400, 500], "rows": [["a", "b"], ["c", "d"]]}, page)
    assert not _reliable_table({"bbox": [0, 0, 100, 100], "rows": [["a", None], [None, "d"]]}, page)
    assert _reliable_table({"bbox": [0, 0, 100, 100], "rows": [["a", "b"], ["c", "d"]]}, page)
