"""Notebook notes and a bounded multi-pass, source-only research workflow."""
import re
import threading
from queue import Empty, Queue
from uuid import uuid4

from sqlalchemy import func, select, update

from open_notebook.models.rag import Citation, Evidence, SearchHit
from open_notebook.models.studio import Note, NoteInput, NoteSummary, NoteUpdate, ResearchJob, ResearchReport, ReportSection
from open_notebook.services.rag import _evidence_prompt
from open_notebook.services.research import require_row
from open_notebook.services.retrieval import citation_href
from open_notebook.sources.base import SourceError
from open_notebook.storage.database import Database, NotebookRow, NoteRow, ResearchJobRow, SegmentRow, SourceRow, now

ACTIVE = ("queued", "running", "cancelling")


def note_model(row):
    return Note(**{field: getattr(row, field) for field in Note.model_fields})


def job_model(row):
    return ResearchJob(**{field: getattr(row, field) for field in ResearchJob.model_fields})


def owned(session, table, ident, notebook):
    row = require_row(session, table, ident)
    if row.notebook_id != notebook:
        raise SourceError("not_found", "Материал не найден в выбранном блокноте.")
    return row


class Studio:
    def __init__(self, database: Database, search, generation):
        self.db, self.search, self.generation = database, search, generation
        self.queue = Queue(maxsize=1)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._worker, name="notebook-deep-research", daemon=True)

    def start(self):
        with self.db.write() as session:
            session.execute(update(ResearchJobRow).where(ResearchJobRow.status.in_(ACTIVE)).values(
                status="interrupted", stage="Прервано перезапуском сервера", updated_at=now(),
                error={"code": "research_interrupted", "message": "Сервер перезапущен. Исследование можно запустить заново."}))
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join()

    def notes(self, notebook, archived=False):
        with self.db.sessions() as session:
            require_row(session, NotebookRow, notebook)
            rows = session.scalars(select(NoteRow).where(NoteRow.notebook_id == notebook, NoteRow.archived == archived)
                                   .order_by(NoteRow.updated_at.desc(), NoteRow.id).limit(1000))
            return [NoteSummary(**{k: getattr(row, k) for k in NoteSummary.model_fields}) for row in rows]

    def note(self, notebook, ident):
        with self.db.sessions() as session:
            return note_model(owned(session, NoteRow, ident, notebook))

    def add_note(self, notebook, payload: NoteInput):
        with self.db.write() as session:
            require_row(session, NotebookRow, notebook)
            stamp = now()
            row = NoteRow(id=str(uuid4()), notebook_id=notebook, title=payload.title, body=payload.body,
                          kind="note", report=None, version=1, archived=False, created_at=stamp, updated_at=stamp)
            session.add(row)
            return note_model(row)

    def edit_note(self, notebook, ident, payload: NoteUpdate):
        with self.db.write() as session:
            row = owned(session, NoteRow, ident, notebook)
            if row.kind != "note":
                raise SourceError("report_read_only", "Отчёт исследования нельзя редактировать. Создайте заметку по его выводам.")
            if row.version != payload.version:
                raise SourceError("note_conflict", "Заметка уже изменена в другом окне. Скопируйте свой текст и откройте актуальную версию.")
            row.title, row.body, row.updated_at = payload.title, payload.body, now()
            row.version += 1
            return note_model(row)

    def archive(self, notebook, ident, archived):
        with self.db.write() as session:
            row = owned(session, NoteRow, ident, notebook)
            row.archived, row.updated_at = archived, now()
            row.version += 1
            return note_model(row)

    def jobs(self, notebook):
        with self.db.sessions() as session:
            require_row(session, NotebookRow, notebook)
            return [job_model(row) for row in session.scalars(select(ResearchJobRow).where(ResearchJobRow.notebook_id == notebook)
                    .order_by(ResearchJobRow.created_at.desc(), ResearchJobRow.id).limit(50))]

    def job(self, notebook, ident):
        with self.db.sessions() as session:
            return job_model(owned(session, ResearchJobRow, ident, notebook))

    def submit(self, notebook, payload, engine):
        source_ids = list(dict.fromkeys(str(i) for i in payload.source_ids))
        with self.db.write() as session:
            require_row(session, NotebookRow, notebook)
            for source_id in source_ids:
                source = owned(session, SourceRow, source_id, notebook)
                if source.processing_status != "ready":
                    raise SourceError("source_not_ready", "Дождитесь обработки выбранных источников.")
            if session.scalar(select(func.count()).select_from(ResearchJobRow).where(ResearchJobRow.status.in_(ACTIVE))):
                raise SourceError("model_busy", "Исследование уже выполняется. Дождитесь окончания или остановите его.")
            stamp = now()
            row = ResearchJobRow(id=str(uuid4()), notebook_id=notebook, topic=payload.topic, source_ids=source_ids,
                                 model=engine.model, status="queued", progress=0, stage="Ожидает свободную модель",
                                 note_id=None, error=None, created_at=stamp, updated_at=stamp)
            session.add(row)
            result = job_model(row)
        self.queue.put_nowait((result, engine))
        return result

    def cancel(self, notebook, ident):
        with self.db.write() as session:
            row = owned(session, ResearchJobRow, ident, notebook)
            if row.status in ACTIVE:
                row.status = "cancelling"
                row.stage = "Останавливается после текущего запроса модели"
                row.updated_at = now()
            return job_model(row)

    def _check(self, job):
        if self.stopping.is_set():
            raise SourceError("research_interrupted", "Исследование остановлено вместе с сервером.")
        current = self.job(job.notebook_id, job.id)
        if current.status == "cancelling":
            raise SourceError("research_cancelled", "Исследование остановлено пользователем.")

    def _progress(self, job, percent, stage):
        self._check(job)
        with self.db.write() as session:
            row = owned(session, ResearchJobRow, job.id, job.notebook_id)
            if row.status == "cancelling":
                raise SourceError("research_cancelled", "Исследование остановлено пользователем.")
            row.status, row.progress, row.stage, row.updated_at = "running", percent, stage, now()

    def _worker(self):
        while not self.stopping.is_set() or not self.queue.empty():
            try:
                job, engine = self.queue.get(timeout=.1)
            except Empty:
                continue
            acquired = False
            try:
                while not acquired:
                    self._check(job)
                    acquired = self.generation.acquire(timeout=.1)
                self._research(job, engine)
            except SourceError as error:
                self._fail(job, error)
            except Exception:
                self._fail(job, SourceError("research_failed", "Не удалось завершить исследование. Повторите запуск."))
            finally:
                if acquired:
                    self.generation.release()
                self.queue.task_done()

    def _fail(self, job, error):
        with self.db.write() as session:
            row = session.get(ResearchJobRow, job.id)
            if row:
                row.status = {"research_cancelled": "cancelled", "research_interrupted": "interrupted"}.get(error.code, "failed")
                row.error = {"code": error.code, "message": str(error)}
                row.stage, row.updated_at = str(error), now()

    @staticmethod
    def _hit(source, segment, offset=0):
        location = {k: getattr(segment, k) for k in ("sequence_number", "section_title", "page_number",
                    "timestamp_start", "timestamp_end", "sheet_name", "cell_range")}
        citation = Citation(source_id=source.id, segment_id=segment.id, source_type=source.source_type,
                            title=source.info.get("filename") or source.title, content_hash=source.content_hash,
                            href=citation_href({**location, "source_id": source.id, "source_type": source.source_type,
                                                "original_url": source.original_url}), metadata=segment.info, **location)
        return SearchHit(excerpt=segment.text[offset:offset+700], segment_offset=offset, citation=citation)

    def _collect(self, job):
        """Mix per-source beginning/middle/end samples with topic-ranked local FTS hits."""
        sources, samples, total, hashes = [], [], 0, {}
        with self.db.sessions() as session:
            for ident in job.source_ids:
                source = owned(session, SourceRow, ident, job.notebook_id)
                if source.processing_status != "ready":
                    raise SourceError("evidence_changed", "Выбранный источник изменился или обрабатывается. Запустите исследование заново.")
                hashes[ident] = source.content_hash
                sources.append({"id": ident, "title": source.info.get("filename") or source.title})
                count = session.scalar(select(func.count()).select_from(SegmentRow).where(SegmentRow.source_id == ident))
                total += count
                sample = []
                for index in dict.fromkeys((0, count//2, max(0, count-1))):
                    segment = session.scalar(select(SegmentRow).where(SegmentRow.source_id == ident)
                                             .order_by(SegmentRow.sequence_number).offset(index).limit(1))
                    if segment and segment.text.strip():
                        sample.append(self._hit(source, segment))
                        if len(segment.text) > 1400:
                            sample.append(self._hit(source, segment, len(segment.text)//2))
                samples.append(sample)
        hits = self.search.search(job.notebook_id, job.topic, 24, job.source_ids).hits
        # Give each selected source a first passage before filling with ranked matches.
        candidates = [s[0] for s in samples if s] + hits + [hit for sample in samples for hit in sample[1:]]
        unique = {}
        for hit in candidates:
            key = (hit.citation.segment_id, hit.segment_offset)
            unique.setdefault(key, hit.model_copy(update={"excerpt": hit.excerpt[:700]}))
        return list(unique.values())[:32], sources, total, hashes

    def _research(self, job, engine):
        self._progress(job, 5, "Отбираем фрагменты выбранных источников")
        pending, sources, total, hashes = self._collect(job)
        citations, sections, visited, calls = [], [], set(), 0
        followup = None
        max_bytes = 7000 if engine.model == "qwen2.5:1.5b" else 10_000

        def analyze(candidates, question, heading):
            nonlocal calls
            self._check(job)
            prompt, selected = _evidence_prompt(question, candidates[:8], max_bytes=max_bytes)
            if not selected:
                return set()
            draft = engine.generate(prompt)
            calls += 1
            self._check(job)
            evidence, lines = [], []
            for claim in draft.claims:
                hit = selected.get(claim.evidence_id)
                if hit is None or (offset := hit.excerpt.find(claim.quote)) < 0:
                    raise SourceError("model_citation_invalid", "Модель вернула цитату вне предоставленных фрагментов.")
                item = Evidence(marker=len(citations)+len(evidence)+1, quote=claim.quote,
                                segment_offset=hit.segment_offset+offset, citation=hit.citation)
                evidence.append(item)
                lines.append(f"{claim.text} [{item.marker}]")
            self.search.verify_evidence(job.notebook_id, evidence)
            citations.extend(evidence)
            if lines:
                sections.append(ReportSection(title=heading, text="\n".join(lines)))
            return {(h.citation.segment_id, h.segment_offset) for h in selected.values()}

        # Up to three initial passes, with a fourth reserved for follow-up retrieval.
        for index in range(3):
            if not pending:
                break
            self._progress(job, 15+index*15, f"Анализ материалов · этап {index+1}")
            used = analyze(pending, f"Исследуй тему: {job.topic}\nВыдели подтверждённые факты, важные детали и связи по этим материалам.",
                           f"Разбор источников · этап {index+1}")
            visited.update(used)
            pending = [h for h in pending if (h.citation.segment_id, h.segment_offset) not in used]
            if not used:
                break
        if citations:
            self._progress(job, 65, "Уточняем поиск по найденным выводам")
            followup = (job.topic + " " + " ".join(c.quote for c in citations[:3]))[:1000]
            more = self.search.search(job.notebook_id, followup, 20, job.source_ids).hits
            more = [h for h in more if (h.citation.segment_id, h.segment_offset) not in visited]
            if more:
                used = analyze(more, f"Уточни тему: {job.topic}\nНайди дополнительные детали, подтверждения или противоречия в этих фрагментах.", "Дополнительная проверка")
                visited.update(used)
            self._progress(job, 85, "Сопоставляем результаты и формируем выводы")
            synthesis = []
            seen = set()
            # Include at least one verified quote from each represented source.
            for source in sources:
                item = next((c for c in citations if c.citation.source_id == source["id"]), None)
                if item:
                    synthesis.append(SearchHit(excerpt=item.quote, segment_offset=item.segment_offset, citation=item.citation))
                    seen.add((item.citation.segment_id, item.segment_offset, item.quote))
            for item in citations:
                key = (item.citation.segment_id, item.segment_offset, item.quote)
                if key not in seen and len(synthesis) < 8:
                    synthesis.append(SearchHit(excerpt=item.quote, segment_offset=item.segment_offset, citation=item.citation))
                    seen.add(key)
            before = len(sections)
            analyze(synthesis, f"Итог исследования по теме: {job.topic}\nСопоставь подтверждённые фрагменты и сформулируй главные выводы. Не обобщай сверх подтверждений.", "Главные выводы")
            if len(sections) > before:
                sections.insert(0, sections.pop())
        self._progress(job, 95, "Проверяем цитаты и сохраняем отчёт")
        self.search.verify_evidence(job.notebook_id, citations)
        reviewed = len({segment for segment, offset in visited})
        limitations = ["Исследование ограничено выбранными источниками; поиск в интернете не выполнялся.",
                       "Использованы поисковые и репрезентативные фрагменты до 700 символов; это не полный постраничный разбор.",
                       "Проверена дословность цитат, но достоверность исходных материалов требует оценки читателя."]
        if not citations:
            limitations.append("В просмотренных фрагментах не найдено достаточно данных для подтверждённых выводов по теме.")
        if pending:
            limitations.append("Достигнут лимит этапов анализа; часть отобранных фрагментов не вошла в запросы модели.")
        order = {}
        for section in sections:
            section.text = re.sub(r"\[(\d+)\]", lambda match: f"[{order.setdefault(int(match[1]), len(order)+1)}]", section.text)
        for citation in citations:
            citation.marker = order[citation.marker]
        citations.sort(key=lambda citation: citation.marker)
        report = ResearchReport(model=engine.model, sections=sections, citations=citations, sources=sources, reviewed_segments=reviewed,
                                total_segments=total, model_calls=calls, followup_query=followup, limitations=limitations)
        body = "\n\n".join(section.title+"\n"+section.text for section in sections) or "Недостаточно данных для выводов."
        with self.db.write() as session:
            row = owned(session, ResearchJobRow, job.id, job.notebook_id)
            if self.stopping.is_set() or row.status == "cancelling":
                raise SourceError("research_cancelled", "Исследование остановлено до сохранения отчёта.")
            for ident, digest in hashes.items():
                if owned(session, SourceRow, ident, job.notebook_id).content_hash != digest:
                    raise SourceError("evidence_changed", "Источник изменился во время исследования. Отчёт не сохранён.")
            stamp, ident = now(), str(uuid4())
            session.add(NoteRow(id=ident, notebook_id=job.notebook_id, title=job.topic[:300], body=body,
                                kind="research", report=report.model_dump(mode="json"), version=1, archived=False,
                                created_at=stamp, updated_at=stamp))
            session.flush()
            row.note_id, row.status, row.progress, row.stage, row.updated_at = ident, "completed", 100, "Исследование завершено", stamp
