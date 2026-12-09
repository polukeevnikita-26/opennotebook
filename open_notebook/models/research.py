from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class ProcessingStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class NotebookFields(BaseModel):
    title: str = Field(min_length=1, max_length=300, pattern=r"\S")
    description: str | None = Field(default=None, max_length=20_000)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class Notebook(NotebookFields):
    id: str
    created_at: datetime
    updated_at: datetime


class SegmentLocation(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    text: str
    section_title: str | None = None
    page_number: int | None = Field(default=None, ge=1)
    timestamp_start: float | None = Field(default=None, ge=0)
    timestamp_end: float | None = Field(default=None, ge=0)
    sheet_name: str | None = None
    cell_range: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_time_range(self):
        if (self.timestamp_start is None) != (self.timestamp_end is None):
            raise ValueError("Both timestamps are required for a timed segment.")
        if self.timestamp_end is not None and self.timestamp_end < self.timestamp_start:
            raise ValueError("Segment end precedes its start.")
        return self


class ContentSegment(SegmentLocation):
    id: str
    source_id: str
    sequence_number: int = Field(ge=0)


class NormalizedContent(BaseModel):
    text: str = ""
    tables: list[dict[str, JsonValue]] = Field(default_factory=list)


class SourceSummary(BaseModel):
    id: str
    notebook_id: str
    source_type: str
    title: str
    author: str | None = None
    original_url: str | None = None
    original_file_path: str | None = None
    published_at: str | None = None
    imported_at: datetime
    updated_at: datetime
    language: str | None = None
    content_hash: str | None = None
    processing_status: ProcessingStatus
    extraction_method: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    error_details: dict[str, JsonValue] | None = None


class SourceContent(BaseModel):
    raw_content: JsonValue = None
    normalized_content: NormalizedContent | None = None


class Source(SourceSummary, SourceContent):
    pass
