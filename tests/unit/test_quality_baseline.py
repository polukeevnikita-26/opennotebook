"""Offline quality baseline. All documents and facts in this module are fictional."""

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
from open_notebook.services.providers import HTTPModel
from open_notebook.services.research import ResearchService
from open_notebook.services.retrieval import NotebookSearch
from open_notebook.sources.registry import build_registry
from open_notebook.storage.blobs import BlobStore
from open_notebook.storage.database import Database


@pytest.fixture
def library(tmp_path):
    db = Database(tmp_path / "notebooks.sqlite3")
    db.migrate()
    research = ResearchService(db, BlobStore(tmp_path), build_registry(), 1024**2)
    return research, NotebookSearch(db)


def add_text(research, notebook, name, text):
    source, _ = research.add_file(notebook.id, name, BytesIO(text.encode("utf-8")))
    assert research.worker.run_once()
    assert research.status(source.id)["processing_status"] == "ready"
    return source


def add_pdf(research, notebook, pages):
    with pymupdf.open() as pdf:
        for content in pages:
            page = pdf.new_page()
            for index, line in enumerate(content):
                page.insert_text((36, 55 + index * 24), line, fontname="china-s")
        source, _ = research.add_file(notebook.id, "fictional.pdf", BytesIO(pdf.tobytes()))
    assert research.worker.run_once()
    assert research.status(source.id)["processing_status"] == "ready"
    return source


def capture_context(search, notebook_id, question):
    """Capture what the real answer pipeline gives the model, not its final answer."""
    prompts = []

    def generate(prompt, *, schema):
        prompts.append(json.loads(prompt))
        return SynthesisDraft(paragraphs=[], disagreement=False)

    NotebookAnswers(search, SimpleNamespace(model="offline-stub", generate=generate, full_context_bytes=64000)).ask(
        notebook_id, AskRequest(question=question)
    )
    return prompts[0]["evidence"] if prompts else []


def evidence_text(entries):
    return "\n".join(entry["text"] for entry in entries).casefold()


def test_factual_search_preserves_pdf_page(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Учебные материалы"))
    source = add_pdf(research, notebook, [["Эксперимент начался утром."], ["Температура воды: 18 градусов."]])
    hits = search.search(notebook.id, "Какая температура воды?", 5).hits
    hit = next(hit for hit in hits if "18" in hit.excerpt)
    assert hit.citation.page_number == 2
    assert hit.citation.href == f"/api/sources/{source.id}/original#page=2"


def test_complete_context_citation_still_points_to_original_page(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Документ"))
    source = add_pdf(research, notebook, [["Обзор эксперимента."], ["Температура воды: 18 градусов."]])

    def generate(prompt, *, schema):
        payload = json.loads(prompt)
        if schema is SupportReview:
            return SupportReview(supported=[1])
        entry = next(item for item in payload["evidence"] if "18 градусов" in item["text"])
        assert entry["page"] == 2
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="Температура воды составила 18 градусов.", evidence_ids=[entry["id"]]),
        ])], disagreement=False)

    engine = SimpleNamespace(model="offline-stub", generate=generate, full_context_bytes=64000)
    result = NotebookAnswers(search, engine).ask(notebook.id, AskRequest(question="Какая температура?"))
    assert result.status == "answered"
    citation, = result.citations
    assert citation.citation.page_number == 2
    assert citation.citation.href == f"/api/sources/{source.id}/original#page=2"
    assert "18 градусов" in citation.quote


def test_complete_context_is_bounded_and_never_partially_sent(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Большой документ"))
    add_text(research, notebook, "report.txt", "Факт о температуре: 18 градусов.\n\n" + "Данные. " * 1000)
    assert search.complete_context(notebook.id, 1000) is None
    engine = SimpleNamespace(model="offline-stub", full_context_bytes=1000)
    prompts = []

    def generate(prompt, *, schema):
        prompts.append(json.loads(prompt))
        return SynthesisDraft(paragraphs=[], disagreement=False)

    engine.generate = generate
    NotebookAnswers(search, engine).ask(notebook.id, AskRequest(question="Какая температура?"))
    assert prompts and "18 градусов" in evidence_text(prompts[0]["evidence"])
    assert all(entry["source"] == "report.txt" for entry in prompts[0]["evidence"])


def test_complete_context_does_not_send_unrelated_sources(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Два документа"))
    add_text(research, notebook, "one.txt", "Первый текст.")
    add_text(research, notebook, "two.txt", "Второй текст.")
    assert search.complete_context(notebook.id, 64000) is None


def test_large_source_does_not_hide_another_source_and_identical_quotes(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Сравнение"))
    first = add_pdf(research, notebook, [["Температура воды: 18 градусов."]] * 140)
    second = add_text(research, notebook, "second.txt", "Температура воды: 25 градусов.")
    third = add_pdf(research, notebook, [["Температура воды: 25 градусов."], ["Другое наблюдение."]])
    global_hits = search.search(notebook.id, "Сравни температуру воды в документах", 10).hits
    assert second.id not in {hit.citation.source_id for hit in global_hits}
    entries = capture_context(search, notebook.id, "Сравни температуру воды в документах")
    assert {first.id, second.id, third.id} <= {entry["source_id"] for entry in entries}
    assert any(entry.get("page") and entry["source_id"] == first.id for entry in entries)
    assert sum("25 градусов" in entry["text"] for entry in entries) == 2


def test_comparison_conflict_keeps_verified_citations_for_each_source(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Сравнение"))
    first = add_pdf(research, notebook, [["Температура воды: 18 градусов."]])
    second = add_text(research, notebook, "second.txt", "Температура воды: 25 градусов.")

    def generate(prompt, *, schema):
        payload = json.loads(prompt)
        if schema is SupportReview:
            assert {entry["source_id"] for entry in payload["evidence"]} == {first.id, second.id}
            return SupportReview(supported=[1, 2])
        refs = {entry["source_id"]: entry["id"] for entry in payload["evidence"]}
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="Первый источник указывает 18 градусов.", evidence_ids=[refs[first.id]]),
            DraftSentence(text="Второй источник указывает 25 градусов.", evidence_ids=[refs[second.id]]),
        ])], disagreement=True)

    result = NotebookAnswers(search, SimpleNamespace(model="stub", generate=generate)).ask(
        notebook.id, AskRequest(question="Сравни температуру воды в документах"))
    assert result.status == "conflicting_evidence"
    assert {item.citation.source_id for item in result.citations} == {first.id, second.id}
    pdf_citation = next(item for item in result.citations if item.citation.source_id == first.id)
    assert pdf_citation.citation.page_number == 1
    assert pdf_citation.citation.href.endswith("#page=1")


@pytest.mark.parametrize(("url", "expected"), [
    ("https://api.example.com/v1", 480_000),
    ("http://127.0.0.1:8080/v1", 0),
    ("http://localhost:8080/v1", 0),
    ("http://192.168.1.20:8080/v1", 0),
])
def test_http_context_budget_is_only_enabled_for_external_endpoints(url, expected):
    engine = HTTPModel({"provider_id": "test", "model": "test", "base_url": url})
    assert engine.full_context_bytes == expected


def test_external_http_model_gets_large_complete_context(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Большой текст"))
    text = "Сведения о погоде. " * 5000 + "\n\nВ конце отчёта: температура 18 градусов."
    add_text(research, notebook, "report.txt", text)
    engine = HTTPModel({"provider_id": "test", "model": "test", "base_url": "https://api.example.com/v1"})
    prompts = []

    def generate(prompt, *, schema):
        prompts.append(prompt)
        return SynthesisDraft(paragraphs=[], disagreement=False)

    engine.generate = generate
    NotebookAnswers(search, engine).ask(notebook.id, AskRequest(question="О чём документ?"))
    payload = json.loads(prompts[0])
    assert "18 градусов" in evidence_text(payload["evidence"])
    assert sum(len(entry["text"]) for entry in payload["evidence"]) >= len(text) - 2
    assert len(prompts[0].encode("utf-8")) <= engine.full_context_bytes


def test_evidence_search_isolated_between_notebooks(library):
    research, search = library
    first = research.create_notebook(NotebookFields(title="Первый"))
    second = research.create_notebook(NotebookFields(title="Второй"))
    add_text(research, first, "observations.txt", "Редкий минерал: азурит.")
    assert search.search(first.id, "азурит", 5).hits
    assert not search.search(second.id, "азурит", 5).hits


def test_missing_fact_does_not_invent_answer(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Учебные материалы"))
    add_text(research, notebook, "report.txt", "Наблюдения проводились утром.")
    calls = []
    model = SimpleNamespace(model="offline-stub", generate=lambda *a, **k: calls.append(a))
    result = NotebookAnswers(search, model).ask(notebook.id, AskRequest(question="Какова солёность?"))
    assert result.status == "insufficient_evidence"
    assert result.answer is None
    assert not calls


def test_comparison_context_includes_both_sources(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Сравнение методов"))
    add_text(research, notebook, "method-a.txt", "Метод Альфа требует 3 часа для обработки образца.")
    add_text(research, notebook, "method-b.txt", "Метод Бета требует 7 часов для обработки образца.")
    context = evidence_text(capture_context(search, notebook.id, "Сравни методы Альфа и Бета"))
    assert "3 часа" in context
    assert "7 часов" in context


def test_overview_context_covers_beginning_middle_and_end(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Учебный материал"))
    add_text(research, notebook, "lesson.txt",
             "Введение: круговорот воды начинается с испарения.\n\n"
             "Нагретая вода превращается в пар.\n\n"
             "В атмосфере пар конденсируется в облака.\n\n"
             "Капли объединяются и становятся тяжелее.\n\n"
             "Осадки возвращают воду на поверхность.\n\n"
             "Часть воды попадает в реки.")
    context = evidence_text(capture_context(search, notebook.id, "Сделай обзор документа"))
    assert "испарения" in context
    assert "конденсируется" in context
    assert "осадки" in context


@pytest.mark.parametrize("question", [
    "Какой доход в продукте?",
    "Какая ориентировочная доходность?",
])
def test_income_question_context_includes_coupon(library, question):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Вымышленное предложение"))
    add_text(research, notebook, "terms.txt",
             "Купон составляет 4,7% годовых.\n\n"
             "Информация о доходности носит оценочный характер и доходность не гарантируется.")
    assert "4,7%" in evidence_text(capture_context(search, notebook.id, question))


def test_analysis_context_covers_key_facts_across_short_document(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Исследование"))
    add_pdf(research, notebook, [
        ["Объект исследования: озеро Северное."],
        ["Вода прогрелась до 18 градусов."],
        ["Ограничение: измерения проводились только утром."],
    ])
    context = evidence_text(capture_context(search, notebook.id, "Проанализируй исследование и его ограничения"))
    assert "18 градусов" in context
    assert "только утром" in context


def test_followup_request_accepts_bounded_conversation():
    request = AskRequest.model_validate({
        "question": "А сколько за квартал?",
        "history": [{"role": "user", "content": "Какая годовая ставка?"}],
    })
    assert request.history


def test_followup_history_is_context_not_evidence(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Учебный материал"))
    add_text(research, notebook, "report.txt", "Температура воды составила 18 градусов.")
    seen = []

    def generate(prompt, *, schema):
        payload = json.loads(prompt)
        seen.append(payload)
        if schema is SupportReview:
            return SupportReview(supported=[1])
        assert payload["history"][1]["content"] == "Температура была 99 градусов."
        assert "99" not in evidence_text(payload["evidence"])
        ref = next(entry["id"] for entry in payload["evidence"] if "18 градусов" in entry["text"])
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="В источнике указано 18 градусов.", evidence_ids=[ref]),
        ])], disagreement=False)

    engine = SimpleNamespace(model="offline-stub", generate=generate, full_context_bytes=64000)
    request = AskRequest.model_validate({
        "question": "Проверь предыдущий ответ.",
        "history": [{"role": "user", "content": "Какая температура воды?"},
                    {"role": "assistant", "content": "Температура была 99 градусов."}],
    })
    result = NotebookAnswers(search, engine).ask(notebook.id, request)
    assert result.status == "answered" and "18 градусов" in result.answer
    assert seen[1]["history"] == seen[0]["history"]


def test_partial_answer_is_labeled_when_review_identifies_missing_question_part(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Исследование"))
    add_text(research, notebook, "report.txt", "Температура воды составила 18 градусов.")

    def generate(prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=[0, 1])
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="Температура составила 18 градусов.", evidence_ids=["E1"]),
        ])], disagreement=False)

    answers = NotebookAnswers(search, SimpleNamespace(model="offline-stub", generate=generate))
    result = answers.ask(notebook.id, AskRequest(question="Какая температура и солёность воды?"))
    assert "18 градусов" in result.answer
    assert "Не все части вопроса удалось подтвердить" in result.answer


def test_extended_analysis_supports_more_than_nine_verified_sentences(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Учебный материал"))
    add_text(research, notebook, "report.txt", "Вода входит в состав озера.")

    def generate(prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=list(range(1, 11)))
        return SynthesisDraft(paragraphs=[
            DraftParagraph(sentences=[DraftSentence(text="Вода входит в состав озера.", evidence_ids=["E1"])
                                      for _ in range(5)])
            for _ in range(2)
        ], disagreement=False)

    result = NotebookAnswers(search, SimpleNamespace(model="offline-stub", generate=generate)).ask(
        notebook.id, AskRequest(question="Проанализируй состав озера.")
    )
    assert result.answer.count("Вода входит") == 10


def test_calculated_answer_can_use_explicitly_supported_inputs(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Измерения"))
    add_text(research, notebook, "measurements.txt", "Длина маршрута 10 км. Скорость 2 км в час.")

    def generate(prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=[1])
        assert "10" in prompt and "2" in prompt
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="Путь займёт 5 часов: 10 км / 2 км в час.", evidence_ids=["E1"]),
        ])], disagreement=False)

    result = NotebookAnswers(search, SimpleNamespace(model="offline-stub", generate=generate)).ask(
        notebook.id, AskRequest(question="Сколько часов займёт маршрут?")
    )
    assert result.status == "answered"
    assert "5 часов" in result.answer


def test_wrong_arithmetic_result_is_rejected_even_if_review_approves(library):
    research, search = library
    notebook = research.create_notebook(NotebookFields(title="Измерения"))
    add_text(research, notebook, "measurements.txt", "Длина маршрута 10 км. Скорость 2 км в час.")

    def generate(prompt, *, schema):
        if schema is SupportReview:
            return SupportReview(supported=[1])
        return SynthesisDraft(paragraphs=[DraftParagraph(sentences=[
            DraftSentence(text="Путь займёт 6 часов: 10 км / 2 км в час.", evidence_ids=["E1"]),
        ])], disagreement=False)

    result = NotebookAnswers(search, SimpleNamespace(model="offline-stub", generate=generate)).ask(
        notebook.id, AskRequest(question="Сколько часов займёт маршрут?")
    )
    assert result.status == "insufficient_evidence"
