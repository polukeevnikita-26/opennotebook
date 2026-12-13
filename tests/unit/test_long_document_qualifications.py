"""Offline tests of lexical qualification retrieval, not model reasoning."""
import json
from io import BytesIO
from types import SimpleNamespace

import pymupdf
import pytest

from open_notebook.models.rag import AskRequest
from open_notebook.models.research import NotebookFields
from open_notebook.services.rag import (
    DraftParagraph, DraftSentence, NotebookAnswers, SupportReview, SynthesisDraft,
)
from open_notebook.services.research import ResearchService
from open_notebook.services.retrieval import NotebookSearch
from open_notebook.sources.registry import build_registry
from open_notebook.storage.blobs import BlobStore
from open_notebook.storage.database import Database


@pytest.fixture
def library(tmp_path):
    db = Database(tmp_path / "notebooks.sqlite3")
    db.migrate()
    return ResearchService(db, BlobStore(tmp_path), build_registry(), 1024**2), NotebookSearch(db)


def add_file(research, note, name, data):
    source, _ = research.add_file(note.id, name, BytesIO(data))
    assert research.worker.run_once()
    assert research.status(source.id)["processing_status"] == "ready"
    return source


def test_distant_qualification_survives_many_higher_ranked_matches(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Условия"))
    content = ["Азурит хранится в закрытом контейнере."]
    content += [f"Азурит хранится в закрытом контейнере. Запись {n}." for n in range(160)]
    content += ["Исключение: азурит нельзя хранить в закрытом контейнере при нагреве."]
    source = add_file(research, note, "rules.txt", "\n\n".join(content).encode())
    query = "Как хранится азурит?"
    assert not any("Исключение" in hit.excerpt for hit in search.search(note.id, query, 10).hits)
    prompts = []

    def generate(prompt, *, schema):
        payload = json.loads(prompt)
        prompts.append(payload)
        if schema is SupportReview:
            return SupportReview(supported=[1, 2])
        rule = next(item for item in payload["evidence"] if "Исключение" not in item["text"])
        exception = next(item for item in payload["evidence"] if "Исключение" in item["text"])
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="Азурит хранится в закрытом контейнере.", evidence_ids=[rule["id"]]),
            DraftSentence(text="При нагреве хранение в закрытом контейнере запрещено.",
                          evidence_ids=[exception["id"]]),
        ])], disagreement=False)

    result = NotebookAnswers(search, SimpleNamespace(model="stub", generate=generate)).ask(
        note.id, AskRequest(question=query))
    assert result.status == "answered"
    assert len(result.citations) == 2
    assert all(item.citation.source_id == source.id for item in result.citations)
    assert any("Исключение" in item.quote for item in result.citations)
    assert len(json.dumps(prompts[0], ensure_ascii=False, separators=(",", ":")).encode()) <= 4800


def test_qualification_requires_topic_and_keeps_source_isolation(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Один"))
    other = research.create_notebook(NotebookFields(title="Другой"))
    add_file(research, note, "rules.txt", "Азурит хранится в контейнере.\n\nИсключение: малахит хранится открыто.".encode())
    add_file(research, other, "other.txt", "Исключение: азурит хранится открыто.".encode())
    hits = search.search(note.id, "азурит", 5).hits
    assert search.find_qualifications(note.id, "азурит", hits) == []


def test_page_restriction_applies_to_qualification_search(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Страницы"))
    with pymupdf.open() as pdf:
        for line in ["Азурит хранится в контейнере.", "Исключение: азурит хранится открыто."]:
            page = pdf.new_page()
            page.insert_text((36, 55), line, fontname="china-s")
        add_file(research, note, "rules.pdf", pdf.tobytes())
    hits = search.search(note.id, "азурит на странице 1", 5).hits
    assert hits
    assert search.find_qualifications(note.id, "азурит на странице 1", hits) == []


def test_distant_pdf_qualification_preserves_original_page(library):
    research, search = library
    note = research.create_notebook(NotebookFields(title="Большой PDF"))
    with pymupdf.open() as pdf:
        for n in range(35):
            page = pdf.new_page()
            page.insert_text((36, 55), f"Azurite is stored in a container. Entry {n}.")
        page = pdf.new_page()
        page.insert_text((36, 55), "Exception: azurite must not be stored in a container when heated.")
        source = add_file(research, note, "rules.pdf", pdf.tobytes())
    query = "How is azurite stored?"
    hits = search.search(note.id, query, 10).hits
    qualifications = search.find_qualifications(note.id, query, hits)
    exception = next(hit for hit in qualifications if "Exception" in hit.excerpt)
    assert exception.citation.page_number == 36
    assert exception.citation.href == f"/api/sources/{source.id}/original#page=36"
