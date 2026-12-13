import argparse
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, File, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from sqlalchemy import select
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from open_notebook.config import Settings
from open_notebook.models.rag import AnswerResult, AskRequest, ChatImport, ChatTurnInput, SearchResult
from open_notebook.models.studio import DeepResearchInput, Note, NoteInput, NoteSummary, NoteUpdate, ResearchJob
from open_notebook.models.research import (
    ContentSegment, Notebook, NotebookFields, ProcessingStatus, SourceContent, SourceSummary,
)
from open_notebook.services.rag import NotebookAnswers
from open_notebook.services.providers import ConnectionInput, ConnectionsView, ConnectionView, ModelConnections, provider_catalog
from open_notebook.services.research import ResearchService, require_row
from open_notebook.services.studio import Studio
from open_notebook.services.retrieval import NotebookSearch
from open_notebook.sources.base import SourceError
from open_notebook.sources.registry import SourceExtractorRegistry, build_registry
from open_notebook.storage.backup import NotebookBackup
from open_notebook.storage.blobs import BlobStore
from open_notebook.storage.database import ChatTurnRow, Database, NotebookRow, lock_data_directory, now

Limit = Annotated[int, Query(ge=1, le=1000)]
Offset = Annotated[int, Query(ge=0)]
FileUpload = Annotated[UploadFile, File()]
_NO_SNIFF = {"X-Content-Type-Options": "nosniff"}
_SWAGGER_ASSETS = Path(__file__).with_name("swagger_assets")
_WEB_ASSETS = Path(__file__).with_name("web")
_SWAGGER_VERSION = "5.36.0"


class NotebookPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=300, pattern=r"\S")
    description: str | None = Field(default=None, max_length=20_000)
    metadata: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def check_optional_fields(self):
        for field in ("title", "metadata"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null.")
        return self


class URLImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=4000)


class SourceStatus(BaseModel):
    id: str
    processing_status: ProcessingStatus
    attempts: int
    updated_at: datetime
    error_details: dict[str, JsonValue] | None


class LocalRequestLimits:
    def __init__(self, app, *, upload: int, archive: int):
        self.app = app
        self.upload = upload
        self.archive = archive

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        expected_origin = f'{scope["scheme"]}://{headers.get("host", "")}'
        if origin is not None and origin.lower() != expected_origin.lower():
            await JSONResponse({"detail": "Cross-origin changes are blocked."}, status_code=403)(scope, receive, send)
            return

        path = scope["path"]
        if path == "/api/notebooks/import":
            limit = self.archive + 64 * 1024
        elif path.endswith("/sources/file"):
            limit = self.upload + 64 * 1024
        else:
            limit = 1024**2
        length = headers.get("content-length")
        if length is not None:
            if not length.isascii() or not length.isdecimal() or len(length) > 18:
                await JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)(scope, receive, send)
                return
            if int(length) > limit:
                await JSONResponse({"detail": "Request body exceeds the size limit."}, status_code=413)(scope, receive, send)
                return
        total = 0

        async def limited_receive():
            nonlocal total
            message = await receive()
            total += len(message.get("body", b""))
            if total > limit:
                raise HTTPException(413, "Request body exceeds the size limit.")
            return message

        await self.app(scope, limited_receive, send)


def _service(request: Request) -> ResearchService:
    return request.app.state.research


Research = Annotated[ResearchService, Depends(_service)]


def _error_code(error: SourceError) -> int:
    if error.code == "not_found":
        return 404
    if error.code in {"model_busy", "ollama_unavailable", "codex_unavailable", "model_missing", "provider_unavailable"}:
        return 503
    if error.code in {"model_request_failed", "model_output_invalid", "model_citation_invalid", "provider_auth_failed"}:
        return 502
    if error.code in {"evidence_changed", "note_conflict"}:
        return 409
    if error.code == "model_timeout":
        return 504
    if error.code == "missing_original":
        return 410
    if error.code in {"upload_too_large", "archive_too_large", "document_too_large"}:
        return 413
    if error.code in {"unsupported_type", "invalid_file"}:
        return 415
    return 422


def create_app(settings: Settings | None = None, registry: SourceExtractorRegistry | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        with lock_data_directory(settings.data_dir):
            database = Database(settings.data_dir / "notebooks.sqlite3")
            try:
                database.migrate()
                blobs = BlobStore(settings.data_dir)
                blobs.cleanup_temp()
                handlers = registry or build_registry(
                    ocr=settings.ocr, ocr_language=settings.ocr_language, tessdata=settings.tessdata,
                    browser=settings.browser, chromium_executable=settings.chromium_executable,
                    whisper_backend=settings.whisper_backend,
                    whisper_binary=settings.whisper_binary, whisper_model=settings.whisper_model,
                )
                research = ResearchService(database, blobs, handlers, settings.max_upload_bytes)
                app.state.research = research
                app.state.search = NotebookSearch(database)
                app.state.models = ModelConnections(settings)
                app.state.answers = NotebookAnswers(app.state.search, app.state.models.engine())
                app.state.studio = Studio(database, app.state.search, app.state.answers.generation)
                app.state.studio.start()
                research.worker.start()
                try:
                    yield
                finally:
                    app.state.studio.stop()
                    research.worker.stop()
            finally:
                database.engine.dispose()

    app = FastAPI(title="Open Notebook LM", version="0.3.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(LocalRequestLimits, upload=settings.max_upload_bytes, archive=settings.max_archive_bytes)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "::1", "[::1]"], www_redirect=False)
    app.mount("/docs-assets", StaticFiles(directory=_SWAGGER_ASSETS), name="Swagger assets")
    app.mount("/assets", StaticFiles(directory=_WEB_ASSETS), name="Web assets")

    @app.get("/", include_in_schema=False)
    def web_interface():
        return FileResponse(_WEB_ASSETS / "index.html", headers=_NO_SNIFF)

    @app.get("/docs", include_in_schema=False)
    def documentation():
        return get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title="Open Notebook LM API",
            swagger_js_url=f"/docs-assets/swagger-ui-bundle.js?v={_SWAGGER_VERSION}",
            swagger_css_url=f"/docs-assets/swagger-ui.css?v={_SWAGGER_VERSION}",
            swagger_favicon_url="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'/%3E",
            swagger_ui_parameters={"validatorUrl": None},
        )

    @app.exception_handler(SourceError)
    async def source_error(_request, error):
        return JSONResponse(
            {"detail": {"code": error.code, "message": str(error), "details": error.details}},
            status_code=_error_code(error),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        if request.url.path.startswith("/api/model-connections"):
            # Pydantic's default 'input' field may contain the submitted API key.
            errors = [{"loc": e["loc"], "type": e["type"], "msg": "Проверьте значение поля."} for e in error.errors()]
            return JSONResponse({"detail": {"message": "Проверьте настройки подключения.", "errors": errors}}, status_code=422)
        return await request_validation_exception_handler(request, error)

    @app.get("/api/model-providers", tags=["Models"])
    def model_providers():
        return provider_catalog()

    @app.get("/api/model-connections", tags=["Models"])
    def model_connections(request: Request, response: Response) -> ConnectionsView:
        response.headers["Cache-Control"] = "no-store"
        return request.app.state.models.view()

    @app.post("/api/model-connections", tags=["Models"], status_code=201)
    def add_model_connection(payload: ConnectionInput, request: Request) -> ConnectionView:
        return request.app.state.models.save(payload)

    @app.put("/api/model-connections/{id}", tags=["Models"])
    def update_model_connection(id: UUID, payload: ConnectionInput, request: Request) -> ConnectionView:
        return request.app.state.models.save(payload, str(id))

    @app.delete("/api/model-connections/{id}", tags=["Models"], status_code=204)
    def delete_model_connection(id: UUID, request: Request) -> Response:
        request.app.state.models.delete(str(id))
        return Response(status_code=204)

    @app.post("/api/model-connections/{id}/activate", tags=["Models"])
    def activate_model_connection(id: str, request: Request) -> ConnectionsView:
        return request.app.state.models.activate(id)

    @app.post("/api/model-connections/{id}/test", tags=["Models"])
    def test_model_connection(id: str, request: Request):
        lock = request.app.state.answers.generation
        if not lock.acquire(blocking=False):
            raise SourceError("model_busy", "Другой ответ ещё генерируется. Повторите проверку позже.")
        try:
            return request.app.state.models.test(id)
        finally:
            lock.release()

    @app.get("/api/health", tags=["System"])
    def health(research: Research):
        return {"status": "ok", "worker_running": research.worker.thread.is_alive()}

    @app.get("/api/notebooks", tags=["Notebooks"])
    def list_notebooks(research: Research, limit: Limit = 100, offset: Offset = 0) -> list[Notebook]:
        return research.list_notebooks(limit, offset)

    @app.post("/api/notebooks", status_code=201, tags=["Notebooks"])
    def create_notebook(payload: NotebookFields, research: Research) -> Notebook:
        return research.create_notebook(payload)

    @app.post("/api/notebooks/import", status_code=201, tags=["Backups"])
    def import_notebook(file: FileUpload, research: Research) -> Notebook:
        return NotebookBackup(research, settings.max_archive_bytes).restore(file.file)

    @app.get("/api/notebooks/{id}", tags=["Notebooks"])
    def get_notebook(id: UUID, research: Research) -> Notebook:
        return research.get_notebook(str(id))

    @app.patch("/api/notebooks/{id}", tags=["Notebooks"])
    def update_notebook(id: UUID, payload: NotebookPatch, research: Research) -> Notebook:
        return research.update_notebook(str(id), payload.model_dump(exclude_unset=True))

    @app.delete("/api/notebooks/{id}", status_code=204, tags=["Notebooks"])
    def delete_notebook(id: UUID, research: Research, confirm: bool = False) -> Response:
        if not confirm:
            raise HTTPException(409, "Set confirm=true to delete the notebook and its source records.")
        research.delete_notebook(str(id))
        return Response(status_code=204)

    @app.get("/api/notebooks/{id}/search", tags=["RAG"])
    def search_notebook(
        id: UUID, request: Request,
        q: Annotated[str, Query(min_length=1, max_length=1000)],
        limit: Annotated[int, Query(ge=1, le=20)] = 8,
    ) -> SearchResult:
        """Find matching passages with citations using the notebook's local full-text index."""
        return request.app.state.search.search(str(id), q, limit)

    @app.get("/api/notebooks/{id}/chat", tags=["Chat"])
    def list_chat(id: UUID, research: Research, response: Response) -> list[ChatTurnInput]:
        response.headers["Cache-Control"] = "no-store"
        with research.db.sessions() as session:
            require_row(session, NotebookRow, str(id))
            rows = session.scalars(select(ChatTurnRow).where(ChatTurnRow.notebook_id == str(id))
                                   .order_by(ChatTurnRow.id)).all()
            return [ChatTurnInput(question=row.question, data=AnswerResult.model_validate(row.result)) for row in rows]

    @app.post("/api/notebooks/{id}/chat/import", tags=["Chat"], status_code=201)
    def import_chat(id: UUID, payload: ChatImport, research: Research):
        # Import browser history only into an empty server history; never overwrite it.
        with research.db.write() as session:
            require_row(session, NotebookRow, str(id))
            if session.scalar(select(ChatTurnRow.id).where(ChatTurnRow.notebook_id == str(id)).limit(1)) is not None:
                raise HTTPException(409, "Chat history already exists.")
            for turn in payload.turns:
                session.add(ChatTurnRow(notebook_id=str(id), question=turn.question,
                                        result=turn.data.model_dump(mode="json"), created_at=now()))
        return {"imported": len(payload.turns)}

    @app.post("/api/notebooks/{id}/ask", tags=["RAG"], response_model=AnswerResult, responses={
        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
        409: {"description": "Cited source content changed during generation."},
        502: {"description": "Invalid output or error from the configured model."},
        503: {"description": "Local model unavailable, missing, or busy."},
        504: {"description": "Model timed out."},
    })
    def ask_notebook(id: UUID, payload: AskRequest, request: Request) -> AnswerResult | StreamingResponse:
        """Synthesize an answer with verified citations. SSE clients receive progress and the final result."""
        answers = request.app.state.answers
        engine = request.app.state.models.engine()
        def generate():
            result = answers.ask(str(id), payload, engine)
            if payload.persist:
                with request.app.state.research.db.write() as session:
                    require_row(session, NotebookRow, str(id))
                    session.add(ChatTurnRow(notebook_id=str(id), question=payload.question,
                                            result=result.model_dump(mode="json"), created_at=now()))
            return result
        if "text/event-stream" not in request.headers.get("accept", ""):
            return generate()

        async def events():
            work = asyncio.create_task(run_in_threadpool(generate))
            try:
                yield ": preparing\n\n"
                while not work.done():
                    if not (await asyncio.wait({work}, timeout=5))[0]:
                        yield ": checking sources\n\n"
                result = await work
                message = {"result": result.model_dump(mode="json")}
            except SourceError as error:
                message = {"error": {"code": error.code, "message": str(error), "status": _error_code(error)}}
            finally:
                if not work.done():
                    work.cancel()
            yield "data: " + json.dumps(message, ensure_ascii=False) + "\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/notebooks/{id}/notes", tags=["Studio"])
    def list_notes(id: UUID, request: Request, archived: bool = False) -> list[NoteSummary]:
        return request.app.state.studio.notes(str(id), archived)

    @app.post("/api/notebooks/{id}/notes", tags=["Studio"], status_code=201)
    def create_note(id: UUID, payload: NoteInput, request: Request) -> Note:
        return request.app.state.studio.add_note(str(id), payload)

    @app.get("/api/notebooks/{id}/notes/{note_id}", tags=["Studio"])
    def get_note(id: UUID, note_id: UUID, request: Request) -> Note:
        return request.app.state.studio.note(str(id), str(note_id))

    @app.put("/api/notebooks/{id}/notes/{note_id}", tags=["Studio"])
    def update_note(id: UUID, note_id: UUID, payload: NoteUpdate, request: Request) -> Note:
        return request.app.state.studio.edit_note(str(id), str(note_id), payload)

    @app.post("/api/notebooks/{id}/notes/{note_id}/archive", tags=["Studio"])
    def archive_note(id: UUID, note_id: UUID, request: Request, archived: bool = True) -> Note:
        return request.app.state.studio.archive(str(id), str(note_id), archived)

    @app.post("/api/notebooks/{id}/deep-research", tags=["Studio"], status_code=202)
    def start_deep_research(id: UUID, payload: DeepResearchInput, request: Request) -> ResearchJob:
        return request.app.state.studio.submit(str(id), payload, request.app.state.models.engine())

    @app.get("/api/notebooks/{id}/deep-research", tags=["Studio"])
    def list_deep_research(id: UUID, request: Request) -> list[ResearchJob]:
        return request.app.state.studio.jobs(str(id))

    @app.get("/api/notebooks/{id}/deep-research/{job_id}", tags=["Studio"])
    def get_deep_research(id: UUID, job_id: UUID, request: Request) -> ResearchJob:
        return request.app.state.studio.job(str(id), str(job_id))

    @app.post("/api/notebooks/{id}/deep-research/{job_id}/cancel", tags=["Studio"])
    def cancel_deep_research(id: UUID, job_id: UUID, request: Request) -> ResearchJob:
        return request.app.state.studio.cancel(str(id), str(job_id))

    @app.get("/api/notebooks/{id}/export", tags=["Backups"], response_class=FileResponse)
    def export_notebook(id: UUID, research: Research):
        path = NotebookBackup(research, settings.max_archive_bytes).export(str(id))
        return FileResponse(
            path, media_type="application/zip", filename=f"notebook-{id}.zip", headers=_NO_SNIFF,
            background=BackgroundTask(path.unlink, missing_ok=True),
        )

    @app.get("/api/notebooks/{id}/sources", tags=["Sources"])
    def list_sources(
        id: UUID, research: Research, q: Annotated[str | None, Query(max_length=300)] = None,
        limit: Limit = 100, offset: Offset = 0,
    ) -> list[SourceSummary]:
        return research.list_sources(str(id), q, limit, offset)

    @app.post("/api/notebooks/{id}/sources/url", status_code=202, tags=["Sources"], responses={200: {"model": SourceSummary}})
    def import_url(id: UUID, payload: URLImport, response: Response, research: Research) -> SourceSummary:
        source, created = research.add_url(str(id), payload.url)
        if not created:
            response.status_code = 200
        return source

    @app.post("/api/notebooks/{id}/sources/file", status_code=202, tags=["Sources"], responses={200: {"model": SourceSummary}})
    def import_file(id: UUID, file: FileUpload, response: Response, research: Research) -> SourceSummary:
        source, created = research.add_file(str(id), file.filename or "", file.file)
        if not created:
            response.status_code = 200
        return source

    @app.get("/api/sources/{id}", tags=["Sources"])
    def get_source(id: UUID, research: Research) -> SourceSummary:
        return research.get_source(str(id))

    @app.get("/api/sources/{id}/content", tags=["Sources"])
    def get_content(id: UUID, research: Research) -> SourceContent:
        return research.get_content(str(id))

    @app.get("/api/sources/{id}/segments", tags=["Sources"])
    def get_segments(id: UUID, research: Research, limit: Limit = 100, offset: Offset = 0) -> list[ContentSegment]:
        return research.get_segments(str(id), limit, offset)

    @app.get("/api/sources/{id}/status", tags=["Sources"])
    def get_status(id: UUID, research: Research) -> SourceStatus:
        return SourceStatus.model_validate(research.status(str(id)))

    @app.get("/api/sources/{id}/original", tags=["Sources"], response_class=FileResponse)
    def get_original(id: UUID, research: Research):
        path, name = research.original(str(id))
        return FileResponse(path, filename=name, media_type="application/octet-stream", headers=_NO_SNIFF)

    @app.post("/api/sources/{id}/reprocess", status_code=202, tags=["Sources"])
    def reprocess(id: UUID, research: Research) -> SourceSummary:
        return research.reprocess(str(id))

    @app.post("/api/sources/{id}/refresh", status_code=202, tags=["Sources"])
    def refresh(id: UUID, research: Research) -> SourceSummary:
        return research.reprocess(str(id), web_only=True)

    @app.delete("/api/sources/{id}", status_code=204, tags=["Sources"])
    def delete_source(id: UUID, research: Research) -> Response:
        research.delete_source(str(id))
        return Response(status_code=204)

    return app


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser(prog="python -m open_notebook.api")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.data_dir is not None:
        from dataclasses import replace

        settings = replace(settings, data_dir=args.data_dir.expanduser())
    uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port, proxy_headers=False)
