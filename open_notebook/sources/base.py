import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from pydantic import JsonValue

from open_notebook.models.research import NormalizedContent, SegmentLocation


class SourceError(Exception):
    def __init__(self, code: str, message: str, details: JsonValue = None):
        super().__init__(message)
        self.code = code
        self.details = details


@dataclass(frozen=True)
class SourceInput:
    path: Path | None = None
    url: str | None = None

    def file(self) -> Path:
        if self.path is None or not self.path.is_file():
            raise SourceError("missing_original", "The original source file is unavailable.")
        return self.path


@dataclass
class ExtractedSource:
    method: str
    raw_content: JsonValue
    segments: list[SegmentLocation] = field(default_factory=list)
    title: str | None = None
    author: str | None = None
    published_at: str | None = None
    language: str | None = None
    metadata: dict[str, JsonValue] = field(default_factory=dict)
    tables: list[dict[str, JsonValue]] = field(default_factory=list)


class BaseSourceExtractor(ABC):
    source_type: str
    extensions: tuple[str, ...] = ()
    accepts_url = False

    @abstractmethod
    def validate(self, source: SourceInput) -> None: ...

    @abstractmethod
    def extract(self, source: SourceInput) -> ExtractedSource: ...

    def normalize(self, extracted: ExtractedSource) -> NormalizedContent:
        return NormalizedContent(
            text="\n\n".join(segment.text for segment in extracted.segments if segment.text),
            tables=extracted.tables,
        )


def validate_zip_document(path: Path, required: str) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > 4000 or sum(member.file_size for member in members) > 128 * 1024**2:
                raise SourceError("document_too_large", "The expanded document exceeds the processing limit.")
            names: set[str] = set()
            for member in members:
                name = PurePosixPath(member.filename)
                if name.is_absolute() or ".." in name.parts or "\\" in member.filename or member.filename in names:
                    raise SourceError("invalid_file", "The document contains invalid archive paths.")
                if member.flag_bits & 1:
                    raise SourceError("invalid_file", "Encrypted document archives are unsupported.")
                names.add(member.filename)
            if required not in names or "[Content_Types].xml" not in names:
                raise SourceError("invalid_file", "The archive does not match the document type.")
    except zipfile.BadZipFile as exc:
        raise SourceError("invalid_file", "Invalid Office document archive.") from exc
