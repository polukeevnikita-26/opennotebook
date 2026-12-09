from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from open_notebook.models.rag import Evidence


class NoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(default="", max_length=100_000)


class NoteUpdate(NoteInput):
    version: int = Field(ge=1)


class ReportSection(BaseModel):
    title: str
    text: str


class ResearchReport(BaseModel):
    model: str
    sections: list[ReportSection]
    citations: list[Evidence]
    sources: list[dict[str, str]]
    reviewed_segments: int
    total_segments: int
    model_calls: int
    followup_query: str | None = None
    limitations: list[str]


class NoteSummary(BaseModel):
    id: str
    notebook_id: str
    title: str
    kind: Literal["note", "research"]
    version: int
    archived: bool
    created_at: datetime
    updated_at: datetime


class Note(NoteSummary):
    body: str
    report: ResearchReport | None = None


class DeepResearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: str = Field(min_length=1, max_length=500)
    source_ids: list[UUID] = Field(min_length=1, max_length=8)


class ResearchJob(BaseModel):
    id: str
    notebook_id: str
    topic: str
    source_ids: list[str]
    model: str
    status: Literal["queued", "running", "cancelling", "completed", "failed", "cancelled", "interrupted"]
    progress: int
    stage: str
    note_id: str | None
    error: dict | None
    created_at: datetime
    updated_at: datetime
