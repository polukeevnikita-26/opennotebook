from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class Citation(BaseModel):
    source_id: str
    segment_id: str
    source_type: str
    title: str
    href: str
    content_hash: str | None = None
    sequence_number: int
    section_title: str | None = None
    page_number: int | None = None
    timestamp_start: float | None = None
    timestamp_end: float | None = None
    sheet_name: str | None = None
    cell_range: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    context_segment_ids: list[str] = Field(default_factory=list)


class SearchHit(BaseModel):
    excerpt: str
    segment_offset: int
    citation: Citation
    event_context: bool = Field(default=False, exclude=True)


class SearchResult(BaseModel):
    notebook_id: str
    query: str
    hits: list[SearchHit]


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=8)
    history: list[ChatMessage] = Field(default_factory=list, max_length=8)
    persist: bool = False


class Evidence(BaseModel):
    marker: int
    quote: str
    segment_offset: int
    citation: Citation


class AnswerResult(BaseModel):
    status: Literal["answered", "insufficient_evidence", "conflicting_evidence"]
    answer: str | None = None
    model: str | None = None
    citations: list[Evidence] = Field(default_factory=list)


class ChatTurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=500)
    data: AnswerResult


class ChatImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turns: list[ChatTurnInput] = Field(max_length=500)
