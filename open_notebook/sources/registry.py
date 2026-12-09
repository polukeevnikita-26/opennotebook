from pathlib import Path

from open_notebook.extractors.errors import ExtractionFailure
from open_notebook.extractors.youtube import youtube_source
from open_notebook.models import Status
from open_notebook.models.research import SegmentLocation
from open_notebook.services import extraction as youtube
from open_notebook.sources.base import BaseSourceExtractor, ExtractedSource, SourceError, SourceInput
from open_notebook.sources.network import canonical_url
from open_notebook.sources.office import DocxExtractor, XlsxExtractor
from open_notebook.sources.pdf import PdfExtractor
from open_notebook.sources.text import CsvExtractor, TextExtractor
from open_notebook.sources.web import WebExtractor

_YOUTUBE_HOSTS = {"youtu.be", "www.youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


class YouTubeExtractor(BaseSourceExtractor):
    source_type = "youtube"
    accepts_url = True

    def __init__(self, *, backend="whisper.cpp", binary="whisper-cli", model=None):
        self.backend = backend
        self.binary = binary
        self.model = model

    @staticmethod
    def normalize_url(url: str) -> str:
        try:
            return youtube_source(url).url
        except ExtractionFailure as exc:
            raise SourceError("invalid_url", str(exc)) from exc

    def validate(self, source: SourceInput) -> None:
        self.normalize_url(source.url or "")

    def extract(self, source: SourceInput) -> ExtractedSource:
        result = youtube.extract_youtube(
            self.normalize_url(source.url), backend=self.backend, whisper_binary=self.binary, model=self.model,
        )
        if result.status != Status.SUCCESS:
            raise SourceError("youtube_extraction_failed", "The YouTube cascade could not extract timed text.",
                              [error.model_dump(mode="json") for error in result.errors])
        return ExtractedSource(
            result.extraction_method.value, result.model_dump(mode="json"),
            [SegmentLocation(text=part.text, timestamp_start=part.start, timestamp_end=part.end)
             for part in result.segments],
            title=result.title, author=result.channel, published_at=result.published_at, language=result.language,
            metadata={"video_id": result.video_id, "duration_seconds": result.duration_seconds,
                      "description": result.description},
        )


class SourceExtractorRegistry:
    def __init__(self):
        self.extractors: dict[str, BaseSourceExtractor] = {}
        self.extensions: dict[str, str] = {}
        self.hosts: dict[str, str] = {}

    def register(self, extractor: BaseSourceExtractor, *, hosts=()) -> None:
        self.extractors[extractor.source_type] = extractor
        self.extensions.update(dict.fromkeys(extractor.extensions, extractor.source_type))
        self.hosts.update(dict.fromkeys(hosts, extractor.source_type))

    def get(self, source_type: str) -> BaseSourceExtractor:
        if source_type not in self.extractors:
            raise SourceError("unsupported_type", "No extractor is registered for this source type.")
        return self.extractors[source_type]

    def for_file(self, name: str) -> BaseSourceExtractor:
        return self.get(self.extensions.get(Path(name).suffix.lower(), ""))

    def for_url(self, url: str) -> tuple[BaseSourceExtractor, str]:
        from urllib.parse import urlsplit

        url = canonical_url(url)
        extractor = self.get(self.hosts.get(urlsplit(url).hostname, "web"))
        normalize = getattr(extractor, "normalize_url", canonical_url)
        return extractor, normalize(url)


def build_registry(
    *, ocr=False, ocr_language="eng", tessdata=None, browser=False, chromium_executable=None,
    whisper_backend="whisper.cpp", whisper_binary="whisper-cli", whisper_model=None,
) -> SourceExtractorRegistry:
    registry = SourceExtractorRegistry()
    registry.register(
        YouTubeExtractor(backend=whisper_backend, binary=whisper_binary, model=whisper_model), hosts=_YOUTUBE_HOSTS,
    )
    registry.register(WebExtractor(browser=browser, chromium_executable=chromium_executable))
    registry.register(PdfExtractor(ocr=ocr, ocr_language=ocr_language, tessdata=tessdata))
    registry.register(DocxExtractor())
    registry.register(TextExtractor("markdown", (".md", ".markdown")))
    registry.register(TextExtractor("txt", (".txt",)))
    registry.register(XlsxExtractor())
    registry.register(CsvExtractor())
    return registry
