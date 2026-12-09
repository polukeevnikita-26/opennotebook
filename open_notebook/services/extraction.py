import logging
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Literal

from open_notebook.extractors.base import ContentSource, Extractor, MetadataProvider
from open_notebook.extractors.errors import ExtractionFailure, diagnostic
from open_notebook.extractors.transcript_api import TranscriptAPIExtractor
from open_notebook.extractors.whisper import WhisperExtractor
from open_notebook.extractors.youtube import youtube_source
from open_notebook.extractors.yt_dlp import YoutubeMedia, YtDlpExtractor
from open_notebook.models import ExtractionError, ExtractionResult, Metadata, Method, Status
from open_notebook.transcription.engines import FasterWhisper, WhisperCpp

log = logging.getLogger(__name__)
Backend = Literal["whisper.cpp", "faster-whisper"]


class ExtractionService:
    def __init__(
        self,
        extractors: tuple[Extractor, ...],
        metadata_provider: MetadataProvider,
        resolve_source: Callable[[str], ContentSource] = youtube_source,
    ):
        self.extractors = extractors
        self.metadata_provider = metadata_provider
        self.resolve_source = resolve_source

    def extract(self, url: str, method: Method | None = None) -> ExtractionResult:
        started = perf_counter()
        errors: list[ExtractionError] = []

        def record(attempt: Method | None, exc: BaseException) -> None:
            problem = diagnostic(attempt, exc)
            errors.append(problem)
            log.warning("%s [%s]: %s", attempt or "input", problem.code, problem.message)

        try:
            source = self.resolve_source(url)
        except ExtractionFailure as exc:
            record(None, exc)
            return ExtractionResult(
                video_id=None, source_url=None, errors=errors,
                status=Status.ERROR, processing_time=perf_counter() - started,
            )

        metadata = Metadata()
        result = None
        selected = None
        status = Status.ERROR
        for extractor in self.extractors:
            if method is not None and extractor.method != method:
                continue
            log.info("Trying %s for %s", extractor.method, source.video_id)
            try:
                captions = extractor.extract(source)
                if not captions.segments:
                    raise ExtractionFailure("no_timed_text", "This method returned no timed text.")
                result = captions
                selected = extractor.method
                status = Status.SUCCESS
                break
            except KeyboardInterrupt as exc:
                record(extractor.method, exc)
                status = Status.INTERRUPTED
                break
            except Exception as exc:
                record(extractor.method, exc)

        if status != Status.INTERRUPTED:
            try:
                metadata = self.metadata_provider.metadata(source)
            except KeyboardInterrupt as exc:
                record(Method.YT_DLP, exc)
                status = Status.INTERRUPTED
            except Exception as exc:
                problem = diagnostic(Method.YT_DLP, exc)
                if problem not in errors:
                    record(Method.YT_DLP, exc)

        segments = sorted(result.segments, key=lambda segment: segment.start) if result else []
        return ExtractionResult(
            video_id=source.video_id,
            source_url=source.url,
            **metadata.model_dump(),
            language=result.language if result else None,
            extraction_method=selected,
            transcript="\n".join(segment.text for segment in segments),
            segments=segments,
            processing_time=perf_counter() - started,
            status=status,
            errors=errors,
        )


def extract_youtube(
    url: str,
    *,
    method: Method | None = None,
    backend: Backend = "whisper.cpp",
    model: str | None = None,
    whisper_binary: str = "whisper-cli",
    threads: int = 4,
) -> ExtractionResult:
    """Extract one video. Call from a synchronous FastAPI route or a worker."""
    media = YoutubeMedia()
    if backend == "whisper.cpp":
        cpp_model = model or "~/.cache/open-notebook/models/ggml-base-q5_1.bin"
        engine = WhisperCpp(Path(cpp_model).expanduser(), binary=whisper_binary, threads=threads)
    else:
        engine = FasterWhisper(model or "base", threads=threads)
    service = ExtractionService(
        (
            TranscriptAPIExtractor(media.original_languages),
            YtDlpExtractor(media),
            WhisperExtractor(media, engine),
        ),
        media,
    )
    return service.extract(url, method)
