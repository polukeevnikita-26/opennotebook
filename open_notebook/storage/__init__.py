import hashlib
import json
import logging
import re
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Literal

from pydantic import ValidationError

from open_notebook.models import ExtractionResult, Status

Format = Literal["json", "markdown", "txt"]
EXTENSIONS = {"json": "json", "markdown": "md", "txt": "txt"}
log = logging.getLogger(__name__)


def format_time(seconds: float) -> str:
    minutes, millis = divmod(round(seconds * 1000), 60_000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{millis / 1000:06.3f}"


def _markdown_text(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]#|!~])", r"\\\1", escape(text, quote=False))


def render(result: ExtractionResult, format: Format) -> str:
    if format == "json":
        return result.model_dump_json(indent=2) + "\n"

    markdown = format == "markdown"
    heading = "## " if markdown else ""
    display = _markdown_text if markdown else str
    title = display(result.title or "YouTube extraction")
    lines = [f"# {title}" if markdown else title, ""]
    fields = {
        "Video ID": result.video_id,
        "Source": result.source_url,
        "Channel": result.channel,
        "Published": result.published_at,
        "Duration (seconds)": result.duration_seconds,
        "Language": result.language,
        "Method": result.extraction_method,
        "Status": result.status,
        "Processing time (seconds)": f"{result.processing_time:.3f}",
    }
    for key, value in fields.items():
        lines.append(f"- {key}: {display(str(value)) if value is not None else '—'}")
    if result.description is not None:
        lines.extend(("", f"{heading}Description", "", display(result.description)))

    lines.extend(("", f"{heading}Transcript", ""))
    if result.segments:
        for segment in result.segments:
            cue = f"{format_time(segment.start)} → {format_time(segment.end)}"
            if markdown:
                cue = f"`{cue}`"
            lines.append(f"{cue}  {display(segment.text)}")
            if markdown:
                lines.append("")
    else:
        lines.append("No timed text available.")

    if result.errors:
        lines.extend(("", f"{heading}Diagnostics", ""))
        for error in result.errors:
            status = f" / HTTP {error.http_status}" if error.http_status else ""
            diagnostic = f"{error.method or 'input'} [{error.code}{status}] {error.message}"
            lines.append(f"- {display(diagnostic)}")
    return "\n".join(lines).rstrip() + "\n"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".open-notebook-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_outputs(result: ExtractionResult, directory: Path, formats: list[Format]) -> list[Path]:
    name = result.video_id or "invalid-url"
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}|invalid-url", name):
        raise ValueError("Invalid video ID for result filename.")
    paths = []
    for format in dict.fromkeys(formats):
        path = directory / f"{name}.{EXTENSIONS[format]}"
        _atomic_write(path, render(result, format))
        paths.append(path)
    return paths


class ResultCache:
    def __init__(self, directory: Path, ttl_seconds: int = 86_400):
        self.directory = directory
        self.ttl_seconds = ttl_seconds

    def path(self, video_id: str, options: tuple[str, ...]) -> Path:
        digest = hashlib.sha256(json.dumps(["v1", video_id, *options]).encode()).hexdigest()
        return self.directory / f"{digest}.json"

    def get(self, video_id: str, options: tuple[str, ...]) -> ExtractionResult | None:
        path = self.path(video_id, options)
        try:
            if time() - path.stat().st_mtime > self.ttl_seconds:
                return None
            result = ExtractionResult.model_validate_json(path.read_bytes())
            if result.video_id == video_id and result.status == Status.SUCCESS and result.segments:
                return result
        except FileNotFoundError:
            pass
        except (OSError, ValidationError) as exc:
            log.debug("Ignoring unusable cache entry %s: %s", path.name, type(exc).__name__)
        return None

    def put(self, result: ExtractionResult, options: tuple[str, ...]) -> None:
        if result.status == Status.SUCCESS and result.video_id and result.title and result.segments:
            _atomic_write(self.path(result.video_id, options), render(result, "json"))
