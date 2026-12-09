from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError

from open_notebook.models import ExtractionResult, Method, Segment, Status
from open_notebook.models.rag import AskRequest
from open_notebook.models.research import NotebookFields
from open_notebook.services import extraction
from open_notebook.services.rag import DraftClaim, GroundedDraft, NotebookAnswers
from open_notebook.services.research import ResearchService
from open_notebook.services.retrieval import NotebookSearch
from open_notebook.sources.base import SourceError
from open_notebook.sources.registry import build_registry
from open_notebook.sources.text import TextExtractor
from open_notebook.storage import database
from open_notebook.storage.blobs import BlobStore
from open_notebook.storage.database import Database


def _service(root, *, prior_version=False):
    db = Database(root / "notebooks.sqlite3")
    if prior_version:
        config = Config()
        config.set_main_option("script_location", str(Path(database.__file__).parent / "migrations"))
        with db.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0001_research")
    else:
        db.migrate()
    research = ResearchService(db, BlobStore(root), build_registry(), 1024**2)
    return research, NotebookSearch(db)


def _import(research, note, name, text):
    source, _ = research.add_file(note.id, name, BytesIO(text.encode()))
    assert research.worker.run_once()
    assert research.status(source.id)["processing_status"] == "ready"
    return source


@pytest.fixture(scope="module")
def benchmark(tmp_path_factory):
    research, search = _service(tmp_path_factory.mktemp("search-benchmark"))
    note = research.create_notebook(NotebookFields(title="Field report"))
    _import(research, note, "weather.md", """# Погода
Утром над озером поднялся туман.

## Полдень
К полудню туман рассеялся.

## Температура
Термометр показал 18 градусов.

## Ветер
Северный ветер усилился к вечеру.
""")
    _import(research, note, "species.txt", """Гнездовья цапель нашли в камышах.

На озере отмечены серые утки и лебеди.

Сокол охотился на южном берегу.
""")
    _import(research, note, "measurements.csv", """Показатель,Величина
Глубина,4.2
Длина,1200
Кислород,7.8
""")
    _import(research, note, "crew.txt", """Maya led the transect survey.

The spare batteries stayed at the ranger station.
""")
    return search, note.id


@pytest.mark.parametrize(("question", "expected"), [
    ("Когда рассеялся туман?", "К полудню"),
    ("Что показал термометр?", "18 градусов"),
    ("Когда усилился северный ветер?", "к вечеру"),
    ("Где нашли гнездовья?", "в камышах"),
    ("Где охотился сокол?", "на южном берегу"),
    ("Где отмечены лебеди?", "серые утки"),
    ("Какая глубина?", "4.2"),
    ("Какая длина?", "1200"),
    ("Сколько кислород?", "7.8"),
    ("Who led the transect survey?", "Maya"),
    ("Where were the spare batteries?", "ranger station"),
])
def test_retrieval_benchmark(benchmark, question, expected):
    search, notebook_id = benchmark
    found = search.search(notebook_id, question, 3)
    assert expected.casefold() in found.hits[0].excerpt.casefold()


def test_migration_indexes_preexisting_documents_and_deletes_cascades(tmp_path):
    research, search = _service(tmp_path, prior_version=True)
    notebook = research.create_notebook(NotebookFields(title="Notebook on 0.2.1"))
    source = _import(research, notebook, "report.md", "# Foxtrot")
    research.db.migrate()
    assert search.search(notebook.id, "foxtrot", 3).hits[0].citation.source_id == source.id
    research.delete_source(source.id)
    assert search.search(notebook.id, "foxtrot", 3).hits == []


def test_search_uses_local_excerpt_and_safe_literal_query(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Notebook"))
    document = "Background. " * 300 + "The landmark is cryptozoology, near the end. " + "More background. " * 30
    _import(research, notebook, "report.txt", document)
    hit, = search.search(notebook.id, '"cryptozoology" OR * - (other)', 3).hits
    assert "near the end" in hit.excerpt
    assert hit.excerpt == document[hit.segment_offset:hit.segment_offset + len(hit.excerpt)]
    assert len(hit.excerpt) <= 900
    assert search.search(notebook.id, '":*()', 3).hits == []


def test_reprocess_replaces_fts_index_after_success(tmp_path):
    class RevisableText(TextExtractor):
        revision = 1

        def extract(self, source):
            result = super().extract(source)
            if self.revision == 2:
                result.segments[0].text = "Revised timesheet"
            return result

    research, search = _service(tmp_path)
    handler = RevisableText("txt", (".txt",))
    research.registry.register(handler)
    notebook = research.create_notebook(NotebookFields(title="Notebook"))
    source = _import(research, notebook, "entry.txt", "Initial schedule")
    assert search.search(notebook.id, "schedule", 3).hits
    handler.revision = 2
    research.reprocess(source.id)
    assert research.worker.run_once()
    assert search.search(notebook.id, "schedule", 3).hits == []
    assert search.search(notebook.id, "timesheet", 3).hits[0].citation.source_id == source.id


def test_search_preserves_youtube_timestamp_link(tmp_path, monkeypatch):
    def youtube(url, **settings):
        return ExtractionResult(
            video_id="aJCten0pe9A", source_url=url, title="Field video",
            extraction_method=Method.TRANSCRIPT_API, status=Status.SUCCESS, processing_time=0.1,
            transcript="The egret rested", segments=[Segment(text="The egret rested", start=42.75, end=45.5)],
        )

    monkeypatch.setattr(extraction, "extract_youtube", youtube)
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Notebook"))
    research.add_url(notebook.id, "https://youtu.be/aJCten0pe9A")
    assert research.worker.run_once()
    hit, = search.search(notebook.id, "egret", 3).hits
    assert hit.citation.timestamp_start == 42.75
    assert hit.citation.href == "https://www.youtube.com/watch?v=aJCten0pe9A&t=42"


def test_rechecks_citations_if_source_disappears_during_generation(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Notebook"))
    source = _import(research, notebook, "report.txt", "Nadia led the survey.")

    def draft(_prompt):
        research.delete_source(source.id)
        return GroundedDraft(claims=[DraftClaim(text="Nadia.", evidence_id="E1", quote="Nadia led the survey.")])

    service = NotebookAnswers(search, SimpleNamespace(model="test", generate=draft))
    with pytest.raises(SourceError) as raised:
        service.ask(notebook.id, AskRequest(question="Who led the survey?"))
    assert raised.value.code == "evidence_changed"


def test_empty_question_is_rejected():
    with pytest.raises(ValidationError):
        AskRequest(question="  ")
