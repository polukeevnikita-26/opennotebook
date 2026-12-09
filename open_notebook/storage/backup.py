import json
import zipfile
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ValidationError
from sqlalchemy import insert, select

from open_notebook.models.research import ContentSegment, Notebook, ProcessingStatus, Source
from open_notebook.models.studio import Note
from open_notebook.services.research import ResearchService, notebook_model, require_row, segment_model, segment_values, source_model
from open_notebook.sources.base import SourceError, SourceInput
from open_notebook.storage.blobs import safe_filename, valid_hash
from open_notebook.storage.database import ContentRow, NotebookRow, NoteRow, SegmentRow, SourceRow


class Manifest(BaseModel):
    format: Literal["open-notebook/1"]
    notebook: Notebook
    source_ids: list[UUID]


class BackupItem(BaseModel):
    source: Source
    segments: list[ContentSegment]
    attempts: int = 0


class NotebookBackup:
    def __init__(self, service: ResearchService, archive_limit: int):
        self.service = service
        self.archive_limit = archive_limit

    def export(self, notebook_id: str) -> Path:
        with NamedTemporaryFile(dir=self.service.blobs.temp, prefix="open-notebook-export-", suffix=".zip", delete=False) as file:
            path = Path(file.name)
        try:
            self._export(notebook_id, path)
            if path.stat().st_size > self.archive_limit:
                raise SourceError("archive_too_large", "The notebook exceeds the configured backup limit.")
            return path
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _export(self, notebook_id: str, path: Path) -> None:
        with self.service.db.sessions() as session, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            notebook = notebook_model(require_row(session, NotebookRow, notebook_id))
            ids = list(session.scalars(select(SourceRow.id).filter_by(notebook_id=notebook_id)
                                       .order_by(SourceRow.imported_at, SourceRow.id)))
            if len(ids) > 4000:
                raise SourceError("archive_too_large", "The notebook contains too many sources for one backup.")
            manifest = Manifest(format="open-notebook/1", notebook=notebook, source_ids=[UUID(value) for value in ids])
            archive.writestr("manifest.json", manifest.model_dump_json())
            expanded = 0
            notes = list(session.scalars(select(NoteRow).where(NoteRow.notebook_id == notebook_id)))
            if len(notes) > 1000:
                raise SourceError("archive_too_large", "The notebook contains too many notes for one backup.")
            if notes:
                document = json.dumps([Note(**{k: getattr(row, k) for k in Note.model_fields}).model_dump(mode="json")
                                       for row in notes], ensure_ascii=False).encode()
                if len(document) > min(16 * 1024**2, self.archive_limit * 4):
                    raise SourceError("archive_too_large", "Notebook notes exceed the backup size limit.")
                expanded += len(document)
                archive.writestr("studio.json", document)
            for source_id in ids:
                row = session.get(SourceRow, source_id)
                content = session.get(ContentRow, source_id)
                summary = source_model(row, self.service.blobs)
                segments = session.scalars(select(SegmentRow).filter_by(source_id=row.id).order_by(SegmentRow.sequence_number))
                backup = BackupItem(
                    source=Source(**summary.model_dump(), raw_content=content.raw_content if content else None,
                                  normalized_content=content.normalized_content if content else None),
                    segments=[segment_model(segment) for segment in segments],
                    attempts=row.attempts,
                )
                document = backup.model_dump_json().encode()
                if len(document) > 96 * 1024**2:
                    raise SourceError("archive_too_large", "A source exceeds the per-source backup limit.")
                expanded += len(document)
                if row.file_hash:
                    original = self.service.blobs.path(row.file_hash)
                    if not original.is_file():
                        raise SourceError("missing_original", "A source original is missing from storage.")
                    expanded += original.stat().st_size
                    archive.write(original, summary.original_file_path)
                archive.writestr(f"sources/{row.id}.json", document)
                if expanded > self.archive_limit * 4 or path.stat().st_size > self.archive_limit:
                    raise SourceError("archive_too_large", "The notebook exceeds the configured backup limit.")

    def restore(self, stream: BinaryIO) -> Notebook:
        with self.service.blobs.stage(stream, self.archive_limit) as (staged, _digest, _size):
            try:
                with zipfile.ZipFile(staged) as archive:
                    restored = self._restore(archive)
            except (zipfile.BadZipFile, ValidationError, KeyError, ValueError, NotImplementedError, RuntimeError) as exc:
                raise SourceError("invalid_backup", "The archive is not a valid Open Notebook backup.") from exc
        self.service.worker.wake()
        return restored

    def _restore(self, archive: zipfile.ZipFile) -> Notebook:
        files = archive.infolist()
        names = {item.filename for item in files}
        if (len(files) != len(names) or len(files) > 8002 or
                sum(item.file_size for item in files) > self.archive_limit * 4 or
                any(item.flag_bits & 1 for item in files)):
            raise SourceError("invalid_backup", "Invalid archive entries or expanded size limit exceeded.")
        manifest = Manifest.model_validate_json(self._read_json(archive, "manifest.json", 2 * 1024**2))
        if len(set(manifest.source_ids)) != len(manifest.source_ids) or len(manifest.source_ids) > 4000:
            raise SourceError("invalid_backup", "The archive contains duplicate or excessive source IDs.")
        expected = {"manifest.json"}
        originals = []
        notebook = manifest.notebook.model_copy(update={"id": str(uuid4())})
        with ExitStack() as staged_files, self.service.db.write() as session:
            session.add(NotebookRow(
                id=notebook.id, title=notebook.title, description=notebook.description, info=notebook.metadata,
                created_at=notebook.created_at.isoformat(), updated_at=notebook.updated_at.isoformat(),
            ))
            session.flush()
            file_hashes = set()
            urls = set()
            source_map = {}
            for source_id in manifest.source_ids:
                member = f"sources/{source_id}.json"
                expected.add(member)
                item = BackupItem.model_validate_json(self._read_json(archive, member, 96 * 1024**2))
                source = item.source
                if source.id != str(source_id) or source.notebook_id != manifest.notebook.id or item.attempts < 0:
                    raise SourceError("invalid_backup", "A source has inconsistent archive identifiers.")
                digest = source.content_hash
                if digest is not None and not valid_hash(digest):
                    raise SourceError("invalid_backup", "A source has an invalid content hash.")
                if source.original_file_path and not source.original_url:
                    if not digest or digest in file_hashes or self.service.blobs.relative_path(digest) != source.original_file_path:
                        raise SourceError("invalid_backup", "A source has an invalid original file reference.")
                    file_hashes.add(digest)
                    filename = safe_filename(source.metadata["filename"])
                    extractor = self.service.registry.for_file(filename)
                    if extractor.source_type != source.source_type:
                        raise SourceError("invalid_backup", "An original file does not match the declared source type.")
                    expected.add(source.original_file_path)
                    with archive.open(source.original_file_path) as original:
                        staged, actual, size = staged_files.enter_context(self.service.blobs.stage(original, self.service.upload_limit))
                    if digest != actual or source.metadata.get("file_size") != size:
                        raise SourceError("invalid_backup", "An original file failed integrity validation.")
                    extractor.validate(SourceInput(path=staged))
                    originals.append((staged, digest))
                elif source.original_url and not source.original_file_path:
                    extractor, url = self.service.registry.for_url(source.original_url)
                    if url != source.original_url or url in urls or extractor.source_type != source.source_type:
                        raise SourceError("invalid_backup", "A source has an invalid or duplicate URL.")
                    urls.add(url)
                else:
                    raise SourceError("invalid_backup", "A source must declare one original file or one URL.")
                source_map[source.id] = (self._restore_item(session, notebook.id, item), source)
            if "studio.json" in names:
                expected.add("studio.json")
                documents = json.loads(self._read_json(archive, "studio.json", 16 * 1024**2))
                if not isinstance(documents, list) or len(documents) > 1000:
                    raise SourceError("invalid_backup", "Invalid notebook notes.")
                for document in documents:
                    note = Note.model_validate(document)
                    if note.notebook_id != manifest.notebook.id or len(note.body) > 100_000 or len(note.title) > 300:
                        raise SourceError("invalid_backup", "Invalid note identifiers or size.")
                    report = note.report.model_copy(deep=True) if note.report else None
                    if report:
                        for item in report.citations:
                            citation = item.citation
                            old_id = citation.source_id
                            if old_id in source_map:
                                new_id, source = source_map[old_id]
                                citation.source_id = new_id
                                citation.segment_id = str(uuid5(UUID(new_id), str(citation.sequence_number)))
                                if source.original_url:
                                    citation.href = source.original_url
                                    if source.source_type == "youtube" and citation.timestamp_start is not None:
                                        from open_notebook.services.retrieval import citation_href
                                        citation.href = citation_href({"source_id": new_id, "source_type": source.source_type,
                                                                     "original_url": source.original_url,
                                                                     "timestamp_start": citation.timestamp_start})
                                else:
                                    citation.href = f"/api/sources/{new_id}/original"
                                    if citation.page_number is not None:
                                        citation.href += f"#page={citation.page_number}"
                            else:
                                citation.href = ""
                        report.sources = [{**s, "id": source_map[s["id"]][0] if s["id"] in source_map else s["id"]}
                                          for s in report.sources]
                    session.add(NoteRow(id=str(uuid4()), notebook_id=notebook.id, title=note.title, body=note.body,
                                        kind=note.kind, report=report.model_dump(mode="json") if report else None,
                                        version=1, archived=note.archived, created_at=note.created_at.isoformat(),
                                        updated_at=note.updated_at.isoformat()))
            if names != expected:
                raise SourceError("invalid_backup", "The archive contains unexpected files.")
            for staged, digest in originals:
                self.service.blobs.publish(staged, digest)
        return notebook

    @staticmethod
    def _read_json(archive: zipfile.ZipFile, member: str, limit: int) -> bytes:
        if archive.getinfo(member).file_size > limit:
            raise SourceError("invalid_backup", "A backup document exceeds its size limit.")
        return archive.read(member)

    @staticmethod
    def _restore_item(session, notebook_id: str, item: BackupItem) -> str:
        source = item.source
        pair = (source.raw_content, source.normalized_content)
        if ((source.processing_status == ProcessingStatus.READY or item.segments) and pair[1] is None
                or len(item.segments) > 75_000):
            raise SourceError("invalid_backup", "A source has missing or excessive processed content.")
        values = source.model_dump(mode="json", exclude={"id", "notebook_id", "original_file_path", "metadata",
                                                         "raw_content", "normalized_content"})
        if source.processing_status == ProcessingStatus.PROCESSING:
            values["processing_status"] = ProcessingStatus.QUEUED
        new_id = str(uuid4())
        session.add(SourceRow(id=new_id, notebook_id=notebook_id, info=source.metadata, attempts=item.attempts,
                              file_hash=source.content_hash if source.original_file_path else None, **values))
        session.flush()
        if any(value is not None for value in pair):
            session.add(ContentRow(
                source_id=new_id, raw_content=source.raw_content,
                normalized_content=source.normalized_content.model_dump(mode="json") if source.normalized_content else None,
            ))
        segments = []
        for index, segment in enumerate(item.segments):
            if segment.source_id != source.id or segment.sequence_number != index:
                raise SourceError("invalid_backup", "A source has inconsistent segment locations.")
            segments.append(segment_values(segment, new_id, index))
        if segments:
            session.execute(insert(SegmentRow), segments)
        return new_id
