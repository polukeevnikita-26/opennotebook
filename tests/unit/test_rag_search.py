import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError

from open_notebook.models import ExtractionResult, Method, Segment, Status
from open_notebook.models.rag import AskRequest
from open_notebook.models.research import NotebookFields
from open_notebook.services import extraction
from open_notebook.services.rag import DraftParagraph, DraftSentence, NotebookAnswers, SupportReview, SynthesisDraft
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

    def draft(_prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=[1])
        research.delete_source(source.id)
        return _draft("The survey was led by Nadia.")

    service = NotebookAnswers(search, SimpleNamespace(model="test", generate=draft))
    with pytest.raises(SourceError) as raised:
        service.ask(notebook.id, AskRequest(question="Who led the survey?"))
    assert raised.value.code == "evidence_changed"


def test_empty_question_is_rejected():
    with pytest.raises(ValidationError):
        AskRequest(question="  ")


def _draft(text, refs=None):
    return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
        DraftSentence(text=text, evidence_ids=refs or ["E1"]),
    ])], disagreement=False)


def test_ticket_passage_joins_aligned_lines_and_removes_duplicate_pages(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Tickets"))
    with pymupdf.open() as pdf:
        for _ in range(2):
            page = pdf.new_page()
            for x, y, line in [
                (38, 70, "11.02.29"), (48, 85, "Starts"), (43, 100, "at 18:30"),
                (430, 70, "Purchase date"), (430, 86, "04.11.28 10:17"),
                (230, 120, "Main Hall"), (38, 395, "Present this ticket before the performance."),
                (38, 415, "Access rules published on 29.12.2020."),
            ]:
                page.insert_text((x, y), line)
        source, _ = research.add_file(notebook.id, "admission.pdf", BytesIO(pdf.tobytes()))
    assert research.worker.run_once()
    assert research.status(source.id)["processing_status"] == "ready"
    def generate(prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=[1])
        assert json.loads(prompt)["evidence"] == [{
            "id": "E1", "text": "Event date: 2029-02-11\nStart time: 18:30", "kind": "event_schedule",
            "source": "admission.pdf", "source_id": source.id, "page": 1,
        }]
        return _draft("The performance begins on 2029-02-11 at 18:30.")

    answers = NotebookAnswers(search, SimpleNamespace(model="test", generate=generate))

    for question in ("What is the performance date?", "When is the performance?", "What time does the performance start?"):
        result = search.search(notebook.id, question, 8)
        hit, = [item for item in result.hits if item.event_context]
        assert hit.excerpt == "11.02.29\nStarts\nat 18:30"
        assert len(hit.citation.context_segment_ids) == 3
        assert hit == result.hits[0]

        answer = answers.ask(notebook.id, AskRequest(question=question))
        assert answer.status == "answered"
        assert answer.answer == "The performance begins on 2029-02-11 at 18:30. [1]"
        evidence, = answer.citations
        assert evidence.quote == hit.excerpt
        assert evidence.citation.href == f"/api/sources/{source.id}/original#page=1"

    with research.db.sessions.begin() as session:
        segment = session.get(database.SegmentRow, evidence.citation.context_segment_ids[0])
        segment.text = "12.02.29"
    with pytest.raises(SourceError) as changed:
        search.verify_evidence(notebook.id, answer.citations)
    assert changed.value.code == "evidence_changed"


def test_event_dates_show_conflict_without_using_purchase_date_or_another_event(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Расписание"))
    _import(research, notebook, "original.txt", "Концерт Волна состоится 16 мая 2027 в 18:00.")
    _import(research, notebook, "update.txt", "Концерт Волна состоится 17 мая 2027 в 19:00.")
    _import(research, notebook, "other.txt", "Концерт Волна указан в программе. Концерт Остров состоится 18 мая 2027 в 20:00.")
    _import(research, notebook, "receipt.txt", "Дата покупки билета на концерт Волна 11.03.2027, 16:00.")
    def generate(prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=[1, 2])
        refs = {hit["text"].split("Дата события: ")[1][:2]: hit["id"] for hit in json.loads(prompt)["evidence"]}
        assert set(refs) == {"16", "17"}
        first = _draft("В одном расписании концерт указан на 16 мая 2027 в 18:00.", [refs["16"]]).paragraphs[0]
        second = _draft("В другом расписании он назначен на 17 мая 2027 в 19:00.", [refs["17"]]).paragraphs[0]
        return SynthesisDraft(disagreement=True, paragraphs=[first, second])

    answers = NotebookAnswers(search, SimpleNamespace(model="test", generate=generate))
    result = answers.ask(notebook.id, AskRequest(question="Когда будет концерт Волна?", top_k=1))
    assert result.status == "conflicting_evidence"
    assert {line.rsplit(" [", 1)[0] for line in result.answer.split("\n\n")} == {
        "В одном расписании концерт указан на 16 мая 2027 в 18:00.",
        "В другом расписании он назначен на 17 мая 2027 в 19:00.",
    }
    assert {item.citation.title for item in result.citations} == {"original.txt", "update.txt"}


def test_tentative_event_date_is_not_treated_as_confirmed_evidence(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Расписание"))
    _import(research, notebook, "provisional.txt", "Концерт Волна может состояться 16 мая 2027 в 18:00.")
    _import(research, notebook, "other.txt", "Дата концерта Остров: 18 мая 2027 в 20:00.")
    assert all(not hit.event_context for hit in search.search(notebook.id, "Когда концерт Волна?", 8).hits)
    answers = NotebookAnswers(search, SimpleNamespace(model="stub", generate=lambda _, schema: SynthesisDraft(
        paragraphs=[], disagreement=False,
    )))
    assert answers.ask(notebook.id, AskRequest(question="Когда концерт Волна?")).status == "insufficient_evidence"


def test_stemmed_search_ranks_two_terms_over_one_in_large_notebook(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Архив наблюдений"))
    entries = [f"Наблюдение {index}. В архиве описывают гнездование других видов." for index in range(2500)]
    entries.append("В камышах обнаружены гнездовья цапель. За сезон было три находки.")
    _import(research, notebook, "archive.txt", "\n\n".join(entries))
    hit = search.search(notebook.id, "Где обнаружили гнездовье цапли?", 1).hits[0]
    assert "В камышах" in hit.excerpt
    assert hit.citation.sequence_number == 2500
    assert search.search(notebook.id, "Сверхпроводимость", 8).hits == []


@pytest.mark.parametrize(("claim", "review_action", "expected"), [
    ("Аренда длится 25 дней.", "approve", "insufficient_evidence"),
    ("Стороны могут расторгнуть договор досрочно.", "reject", "insufficient_evidence"),
    ("Договор разрешает прекратить аренду раньше срока.", "wrong_id", "insufficient_evidence"),
    ("У аренды есть десятидневный срок.", "approve", "answered"),
])
def test_ask_filters_model_claims_before_showing_them(tmp_path, claim, review_action, expected):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Договор"))
    quote = "Срок аренды составляет 10 дней. Досрочное расторжение договора не предусмотрено."
    _import(research, notebook, "lease.txt", quote)
    prompts = []

    def generate(prompt, *, schema):
        payload = json.loads(prompt)
        prompts.append(payload)
        if schema is SupportReview:
            return SupportReview(supported={"reject": [], "wrong_id": [2], "approve": [1]}[review_action])
        return _draft(claim)

    answer = NotebookAnswers(search, SimpleNamespace(model="stub", generate=generate)).ask(
        notebook.id, AskRequest(question="Что сказано о сроке аренды и расторжении?")
    )
    assert answer.status == expected
    assert len(prompts) == (1 if "25" in claim else 2)
    if expected == "answered":
        assert answer.answer == f"{claim} [1]"
        assert answer.citations[0].quote == quote
    else:
        assert answer.answer is None and not answer.citations


@pytest.mark.parametrize(('claim', 'expected'), [
    ('Влажность снизилась на 12–45 процентов.', 'answered'),
    ('Падение влажности составило от 12% до 45%.', 'answered'),
    ('Влажность изменилась от −12% до 45%.', 'insufficient_evidence'),
    ('Влажность снизилась на 12–55%.', 'insufficient_evidence'),
])
def test_ask_can_rephrase_a_percentage_range_without_changing_its_values(tmp_path, claim, expected):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title='Лабораторные измерения'))
    quote = 'По результатам измерений влажность снизилась на 12-45%.'
    _import(research, notebook, 'measurements.txt', quote)

    def generate(_, *, schema):
        return SupportReview(supported=[1]) if schema is SupportReview else _draft(claim)

    result = NotebookAnswers(search, SimpleNamespace(model='test', generate=generate)).ask(
        notebook.id, AskRequest(question='На сколько снизилась влажность?'),
    )
    assert result.status == expected
    if expected == 'answered':
        assert result.answer == f'{claim} [1]' and result.citations[0].quote == quote
    else:
        assert result.answer is None and not result.citations


def test_overview_synthesizes_across_sources_with_reusable_inline_references(tmp_path):
    research, search = _service(tmp_path)
    notebook = research.create_notebook(NotebookFields(title="Улица"))
    other = research.create_notebook(NotebookFields(title="Чужой блокнот"))
    temperature = _import(research, notebook, "measurements.txt", "Под городской кроной температура была на 3 градуса ниже.")
    interview = _import(research, notebook, "interviews.txt", "Жители просили оставить деревья вдоль тротуара ради тени.")
    _import(research, other, "unrelated.txt", "Цоколь из гранита раскололся.")

    def generate(prompt, *, schema):
        body = json.loads(prompt)
        if schema is SupportReview:
            assert [entry["id"] for entry in body["proposed"]] == [1, 2, 3]
            return SupportReview(supported=[1, 3])
        refs = {hit["text"].split()[0]: hit["id"] for hit in body["evidence"]}
        assert set(refs) == {"Под", "Жители"}
        first = DraftParagraph(sentences=[
            DraftSentence(text="Деревья давали прохладу, а жители хотели сохранить тень на тротуаре.",
                          evidence_ids=[refs["Под"], refs["Жители"]]),
            DraftSentence(text="Деревья стоит убрать.", evidence_ids=[refs["Жители"]]),
        ])
        second = DraftParagraph(sentences=[
            DraftSentence(text="В тени кроны измерили температуру на 3 градуса ниже.", evidence_ids=[refs["Под"]]),
        ])
        return SynthesisDraft(paragraphs=[first, second], disagreement=False)

    result = NotebookAnswers(search, SimpleNamespace(model="test", generate=generate)).ask(
        notebook.id, AskRequest(question="Обобщи основные выводы."),
    )
    assert result.answer == (
        "Деревья давали прохладу, а жители хотели сохранить тень на тротуаре. [1] [2]\n\n"
        "В тени кроны измерили температуру на 3 градуса ниже. [1]"
    )
    assert [citation.citation.source_id for citation in result.citations] == [temperature.id, interview.id]
