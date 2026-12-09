from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Method(StrEnum):
    TRANSCRIPT_API = "transcript-api"
    YT_DLP = "yt-dlp"
    WHISPER = "whisper"


class Status(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    INTERRUPTED = "interrupted"


class Segment(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    text: str = Field(min_length=1)
    start: float = Field(ge=0)
    end: float = Field(ge=0)

    @model_validator(mode="after")
    def check_range(self) -> "Segment":
        if self.end < self.start:
            raise ValueError("Segment end must be at or after its start")
        return self


class Metadata(BaseModel):
    title: str | None = None
    channel: str | None = None
    description: str | None = None
    published_at: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ExtractionError(BaseModel):
    method: Method | None
    code: str
    message: str
    http_status: int | None = None


class ExtractionResult(Metadata):
    video_id: str | None
    source_url: str | None
    language: str | None = None
    extraction_method: Method | None = None
    transcript: str = ""
    segments: list[Segment] = Field(default_factory=list)
    processing_time: float = Field(ge=0, allow_inf_nan=False)
    status: Status
    errors: list[ExtractionError] = Field(default_factory=list)
