import hashlib
import json
import logging
import threading
from collections.abc import Mapping
from typing import BinaryIO
from uuid import UUID, uuid4, uuid5

from sqlalchemy import delete, func, insert, select, update

from open_notebook.models.research import (
    ContentSegment, Notebook, NotebookFields, ProcessingStatus, SourceContent, SourceSummary,
)
from open_notebook.sources.base import SourceError, SourceInput
from open_notebook.sources.registry import SourceExtractorRegistry
from open_notebook.storage.blobs import BlobStore, safe_filename
from open_notebook.storage.database import ContentRow, Database, NotebookRow, SegmentRow, SourceRow, now

log = logging.getLogger(__name__)
_MAX_CONTENT_BYTES = 48 * 1024**2
_MAX_SEGMENTS = 75_000


def notebook_model(row: NotebookRow) -> Notebook:
    return Notebook(**{name: getattr(row, name) for name in Notebook.model_fields if name != "metadata"}, metadata=row.info)


def source_model(row: SourceRow, blobs: BlobStore) -> SourceSummary:
    return SourceSummary(
        **{name: getattr(row, name) for name in SourceSummary.model_fields if name not in {"metadata", "original_file_path"}},
        metadata=row.info,
        original_file_path=blobs.relative_path(row.file_hash) if row.file_hash else None,
    )


def segment_model(row: SegmentRow) -> ContentSegment:
    return ContentSegment(
        **{name: getattr(row, name) for name in ContentSegment.model_fields if name != "metadata"}, metadata=row.info,
    )


def segment_values(segment, source_id: str, index: int) -> dict:
    values = segment.model_dump(mode="json", exclude={"id", "source_id", "sequence_number", "metadata"})
    return {
        **values, "id": str(uuid5(UUID(source_id), str(index))), "source_id": source_id,
        "sequence_number": index, "info": segment.metadata,
    }


def require_row(session, table, row_id):
    row = session.get(table, row_id)
    if row is None:
        raise SourceError("not_found", "The requested notebook or source does not exist.")
    return row


class ResearchService:
    def __init__(self, database: Database, blobs: BlobStore, registry: SourceExtractorRegistry, upload_limit: int):
        self.db = database
        self.blobs = blobs
        self.registry = registry
        self.upload_limit = upload_limit
        self.worker = SourceWorker(self)

    def list_notebooks(self, limit: int, offset: int) -> list[Notebook]:
        with self.db.sessions() as session:
            rows = session.scalars(select(NotebookRow).order_by(NotebookRow.created_at, NotebookRow.id).limit(limit).offset(offset))
            return [notebook_model(row) for row in rows]

    def get_notebook(self, notebook_id: str) -> Notebook:
        with self.db.sessions() as session:
            return notebook_model(require_row(session, NotebookRow, notebook_id))

    def create_notebook(self, values: NotebookFields) -> Notebook:
        with self.db.write() as session:
            timestamp = now()
            row = NotebookRow(
                id=str(uuid4()), title=values.title.strip(), description=values.description, info=values.metadata,
                created_at=timestamp, updated_at=timestamp,
            )
            session.add(row)
            return notebook_model(row)

    def update_notebook(self, notebook_id: str, changes: Mapping) -> Notebook:
        with self.db.write() as session:
            row = require_row(session, NotebookRow, notebook_id)
            for name, value in changes.items():
                setattr(row, "info" if name == "metadata" else name, value.strip() if name == "title" else value)
            if changes:
                row.updated_at = now()
            return notebook_model(row)

    def delete_notebook(self, notebook_id: str) -> None:
        with self.db.write() as session:
            session.delete(require_row(session, NotebookRow, notebook_id))

    def list_sources(self, notebook_id: str, q: str | None, limit: int, offset: int) -> list[SourceSummary]:
        with self.db.sessions() as session:
            require_row(session, NotebookRow, notebook_id)
            query = select(SourceRow).where(SourceRow.notebook_id == notebook_id)
            if q:
                query = query.where(func.casefold(SourceRow.title).contains(q.casefold(), autoescape=True))
            rows = session.scalars(query.order_by(SourceRow.imported_at, SourceRow.id).limit(limit).offset(offset))
            return [source_model(row, self.blobs) for row in rows]

    def get_source(self, source_id: str) -> SourceSummary:
        with self.db.sessions() as session:
            return source_model(require_row(session, SourceRow, source_id), self.blobs)

    def get_content(self, source_id: str) -> SourceContent:
        with self.db.sessions() as session:
            require_row(session, SourceRow, source_id)
            content = session.get(ContentRow, source_id)
            return SourceContent(raw_content=content.raw_content, normalized_content=content.normalized_content) if content else SourceContent()

    def get_segments(self, source_id: str, limit: int, offset: int) -> list[ContentSegment]:
        with self.db.sessions() as session:
            require_row(session, SourceRow, source_id)
            rows = session.scalars(
                select(SegmentRow).where(SegmentRow.source_id == source_id)
                .order_by(SegmentRow.sequence_number).limit(limit).offset(offset)
            )
            return [segment_model(row) for row in rows]

    def status(self, source_id: str) -> dict:
        with self.db.sessions() as session:
            row = require_row(session, SourceRow, source_id)
            return {"id": row.id, "processing_status": row.processing_status, "attempts": row.attempts,
                    "updated_at": row.updated_at, "error_details": row.error_details}

    def original(self, source_id: str):
        with self.db.sessions() as session:
            row = require_row(session, SourceRow, source_id)
            if not row.file_hash:
                raise SourceError("not_found", "This source has no original file.")
            path = self.blobs.path(row.file_hash)
            if not path.is_file():
                raise SourceError("missing_original", "The original source file is unavailable.")
            return path, row.info["filename"]

    def add_url(self, notebook_id: str, url: str) -> tuple[SourceSummary, bool]:
        extractor, url = self.registry.for_url(url)
        extractor.validate(SourceInput(url=url))
        with self.db.write() as session:
            notebook = require_row(session, NotebookRow, notebook_id)
            row = session.scalar(select(SourceRow).filter_by(notebook_id=notebook_id, original_url=url))
            if row is not None:
                return source_model(row, self.blobs), False
            row = self._enqueue(session, notebook, extractor.source_type, url, original_url=url)
        self.worker.wake()
        return source_model(row, self.blobs), True

    def add_file(self, notebook_id: str, filename: str, stream: BinaryIO) -> tuple[SourceSummary, bool]:
        filename = safe_filename(filename)
        extractor = self.registry.for_file(filename)
        self.get_notebook(notebook_id)
        with self.blobs.stage(stream, self.upload_limit) as (staged, digest, size):
            extractor.validate(SourceInput(path=staged))
            with self.db.write() as session:
                notebook = require_row(session, NotebookRow, notebook_id)
                row = session.scalar(select(SourceRow).filter_by(notebook_id=notebook_id, file_hash=digest))
                if row is not None:
                    return source_model(row, self.blobs), False
                self.blobs.publish(staged, digest)
                row = self._enqueue(
                    session, notebook, extractor.source_type, filename, file_hash=digest, content_hash=digest,
                    metadata={"filename": filename, "file_size": size},
                )
        self.worker.wake()
        return source_model(row, self.blobs), True

    @staticmethod
    def _enqueue(session, notebook: NotebookRow, source_type: str, title: str, *, metadata=None, **fields) -> SourceRow:
        stamp = now()
        row = SourceRow(
            id=str(uuid4()), notebook_id=notebook.id, source_type=source_type, title=title,
            imported_at=stamp, updated_at=stamp, processing_status=ProcessingStatus.QUEUED,
            attempts=0, info=metadata or {}, **fields,
        )
        notebook.updated_at = stamp
        session.add(row)
        return row

    def reprocess(self, source_id: str, *, web_only: bool = False) -> SourceSummary:
        with self.db.write() as session:
            row = require_row(session, SourceRow, source_id)
            if web_only and row.source_type != "web":
                raise SourceError("not_web", "Refresh is only available for web pages. Use reprocess for other sources.")
            if row.processing_status not in {ProcessingStatus.QUEUED, ProcessingStatus.PROCESSING}:
                row.processing_status = ProcessingStatus.QUEUED
                row.updated_at = now()
                row.error_details = None
            result = source_model(row, self.blobs)
        self.worker.wake()
        return result

    def delete_source(self, source_id: str) -> None:
        with self.db.write() as session:
            row = require_row(session, SourceRow, source_id)
            require_row(session, NotebookRow, row.notebook_id).updated_at = now()
            session.delete(row)


class SourceWorker:
    def __init__(self, service: ResearchService):
        self.service = service
        self.event = threading.Event()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="source-worker", daemon=True)

    def start(self) -> None:
        with self.service.db.write() as session:
            session.execute(update(SourceRow).where(SourceRow.processing_status == ProcessingStatus.PROCESSING)
                            .values(processing_status=ProcessingStatus.QUEUED, updated_at=now()))
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        self.wake()
        self.thread.join()

    def wake(self) -> None:
        self.event.set()

    def _run(self) -> None:
        while not self.stopping.is_set():
            try:
                if self.run_once():
                    continue
            except Exception:
                log.exception("The source worker encountered a database or queue error.")
            self.event.wait(0.5)
            self.event.clear()

    def run_once(self) -> bool:
        with self.service.db.write() as session:
            row = session.scalar(
                select(SourceRow).where(SourceRow.processing_status == ProcessingStatus.QUEUED)
                .order_by(SourceRow.updated_at, SourceRow.id).limit(1)
            )
            if row is None or self.stopping.is_set():
                return False
            row.processing_status = ProcessingStatus.PROCESSING
            row.attempts += 1
            row.updated_at = now()
        try:
            extractor = self.service.registry.get(row.source_type)
            source = SourceInput(path=self.service.blobs.path(row.file_hash) if row.file_hash else None, url=row.original_url)
            extractor.validate(source)
            extracted = extractor.extract(source)
            normalized = extractor.normalize(extracted).model_dump(mode="json")
            data = json.dumps(normalized, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
            raw_size = len(json.dumps(extracted.raw_content, ensure_ascii=False, allow_nan=False).encode())
            if len(extracted.segments) > _MAX_SEGMENTS or raw_size + len(data) > _MAX_CONTENT_BYTES:
                raise SourceError("content_too_large", "The extracted source exceeds the processed content limit.")
            segments = [segment_values(segment, row.id, index) for index, segment in enumerate(extracted.segments)]
            content_hash = row.file_hash or hashlib.sha256(data).hexdigest()
            with self.service.db.write() as session:
                current = session.get(SourceRow, row.id)
                if current is None or current.processing_status != ProcessingStatus.PROCESSING:
                    return True
                session.merge(ContentRow(source_id=row.id, raw_content=extracted.raw_content, normalized_content=normalized))
                session.execute(delete(SegmentRow).where(SegmentRow.source_id == row.id))
                if segments:
                    session.execute(insert(SegmentRow), segments)
                current.title = extracted.title or current.info.get("filename") or current.original_url
                current.author = extracted.author
                current.published_at = extracted.published_at
                current.language = extracted.language
                current.extraction_method = extracted.method
                current.content_hash = content_hash
                current.info = {**extracted.metadata, **{key: current.info[key] for key in ("filename", "file_size")
                                                           if key in current.info}}
                current.processing_status = ProcessingStatus.READY
                current.error_details = None
                current.updated_at = now()
                require_row(session, NotebookRow, current.notebook_id).updated_at = current.updated_at
        except KeyboardInterrupt:
            self._fail(row.id, SourceError("interrupted", "Source processing was interrupted."))
        except (MemoryError, SourceError) as exc:
            self._fail(row.id, exc if isinstance(exc, SourceError) else SourceError("out_of_memory", "Source processing ran out of memory."))
        except Exception as exc:
            log.exception("Source %s failed", row.id)
            self._fail(row.id, SourceError("processing_error", f"{type(exc).__name__}: {str(exc)[:400]}"))
        return True

    def _fail(self, source_id: str, error: SourceError) -> None:
        with self.service.db.write() as session:
            row = session.get(SourceRow, source_id)
            if row is not None and row.processing_status == ProcessingStatus.PROCESSING:
                row.processing_status = ProcessingStatus.FAILED
                row.updated_at = now()
                row.error_details = {"code": error.code, "message": str(error), "details": error.details}
                require_row(session, NotebookRow, row.notebook_id).updated_at = row.updated_at
