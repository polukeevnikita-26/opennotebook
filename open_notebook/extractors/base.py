from dataclasses import dataclass
from typing import Protocol

from open_notebook.models import Metadata, Method, Segment


@dataclass(frozen=True)
class ContentSource:
    video_id: str
    url: str


@dataclass(frozen=True)
class Captions:
    language: str | None
    segments: list[Segment]


class Extractor(Protocol):
    method: Method

    def extract(self, source: ContentSource) -> Captions: ...


class MetadataProvider(Protocol):
    def metadata(self, source: ContentSource) -> Metadata: ...


def matches_language(language: str, candidates: set[str]) -> bool:
    language = language.casefold()
    base = language.partition("-")[0]
    return any(
        language == candidate.casefold()
        or candidate.casefold() == base
        or language == candidate.casefold().partition("-")[0]
        for candidate in candidates
    )
