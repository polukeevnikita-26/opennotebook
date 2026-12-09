import re
from urllib.parse import parse_qs, urlsplit

from open_notebook.extractors.base import ContentSource
from open_notebook.extractors.errors import ExtractionFailure


def youtube_source(url: str) -> ContentSource:
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise ExtractionFailure("invalid_url", "Malformed YouTube URL.") from exc

    video_id = ""
    if parts.scheme in {"http", "https"} and not parts.username and not parts.password:
        if parts.netloc.lower() in {"youtu.be", "www.youtu.be"}:
            video_id = parts.path.strip("/")
        elif parts.netloc.lower() in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
            path = parts.path.rstrip("/")
            if path == "/watch":
                (video_id, *others) = parse_qs(parts.query).get("v", [""])
                if others:
                    video_id = ""
            elif path.startswith(("/shorts/", "/live/", "/embed/")):
                video_id = path.rsplit("/", 1)[-1] if path.count("/") == 2 else ""

    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ExtractionFailure("invalid_url", "Expected an HTTP(S) YouTube URL for one video.")
    return ContentSource(video_id, f"https://www.youtube.com/watch?v={video_id}")
