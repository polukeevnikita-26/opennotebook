import logging
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from open_notebook.extractors.base import Captions, ContentSource, matches_language
from open_notebook.extractors.errors import ExtractionFailure, diagnostic
from open_notebook.extractors.subtitles import parse_json3, parse_vtt
from open_notebook.models import Metadata, Method

log = logging.getLogger(__name__)
_MAX_CAPTION_BYTES = 16 * 1024 * 1024
_PARSERS = {"json3": parse_json3, "vtt": parse_vtt}


class DownloaderLogger:
    def debug(self, message):
        pass

    def warning(self, message):
        problem = diagnostic(Method.YT_DLP, RuntimeError(message))
        log.debug("yt-dlp: %s", problem.message)

    error = warning


def downloader_options() -> dict:
    runtimes = {name: {} for name in ("deno", "node") if shutil.which(name)}
    return {
        "quiet": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 0,
        "fragment_retries": 0,
        "extractor_retries": 0,
        "skip_unavailable_fragments": False,
        "logger": DownloaderLogger(),
        "js_runtimes": runtimes,
        "extractor_args": {"youtube": {"skip": ["translated_subs"]}},
    }


def ensure_access(info: dict) -> None:
    if info.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
        raise ExtractionFailure("access_restricted", "YouTube reports a restricted video.")
    if (info.get("age_limit") or 0) >= 18:
        raise ExtractionFailure("access_restricted", "YouTube reports an age-restricted video.")
    if info.get("has_drm") or (info.get("_has_drm") and not info.get("formats")):
        raise ExtractionFailure("access_restricted", "YouTube reports protected media.")


def _audio_only(item: dict) -> bool:
    return item.get("vcodec") == "none" and item.get("acodec") not in {None, "none"} and not item.get("has_drm")


def _choose_audio(context: dict):
    # yt-dlp passes formats sorted from worst to best, with original language preferred.
    for item in reversed(context["formats"]):
        if _audio_only(item):
            yield item
            break


class YoutubeMedia:
    """One metadata lookup per video per extraction, including failed lookups."""

    def __init__(self):
        self._info: dict[str, dict] = {}
        self._failures: dict[str, ExtractionFailure] = {}

    def info(self, source: ContentSource) -> dict:
        if source.video_id in self._failures:
            raise self._failures[source.video_id]
        if source.video_id not in self._info:
            try:
                from yt_dlp import YoutubeDL

                options = {**downloader_options(), "ignore_no_formats_error": True}
                with YoutubeDL(options) as downloader:
                    info = downloader.extract_info(source.url, download=False)
                if not info or info.get("id") != source.video_id:
                    raise ExtractionFailure("video_unavailable", "No metadata returned for this video.")
                ensure_access(info)
                self._info[source.video_id] = info
            except Exception as exc:
                problem = diagnostic(Method.YT_DLP, exc)
                self._failures[source.video_id] = ExtractionFailure(
                    problem.code, problem.message, problem.http_status
                )
                raise self._failures[source.video_id] from exc
        return self._info[source.video_id]

    def metadata(self, source: ContentSource) -> Metadata:
        info = self.info(source)
        published = info.get("upload_date") or info.get("release_date")
        published_at = None
        if published:
            try:
                published_at = datetime.strptime(published, "%Y%m%d").date().isoformat()
            except (TypeError, ValueError):
                log.warning("yt-dlp returned an invalid publication date for %s", source.video_id)
        return Metadata(
            title=info.get("title"),
            channel=info.get("channel") or info.get("uploader"),
            description=info.get("description"),
            published_at=published_at,
            duration_seconds=info.get("duration"),
        )

    def original_languages(self, source: ContentSource) -> set[str]:
        return _original_languages(self.info(source))

    def download_audio(self, source: ContentSource, directory: Path) -> Path:
        from yt_dlp import YoutubeDL

        info = self.info(source)
        if info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
            raise ExtractionFailure("audio_unavailable", "A completed video is required for local transcription.")
        if not any(_audio_only(item) for item in info.get("formats", ())):
            raise ExtractionFailure("audio_unavailable", "yt-dlp found no playable, unprotected audio-only format.")

        def audio_filter(audio_info: dict, *, incomplete=False) -> None:
            ensure_access(audio_info)
            if audio_info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
                raise ExtractionFailure("audio_unavailable", "A completed video is required for local transcription.")

        options = {
            **downloader_options(),
            "format": _choose_audio,
            "format_sort": ["lang"],
            "outtmpl": str(directory / "source.%(ext)s"),
            "match_filter": audio_filter,
            "enable_file_urls": False,
        }
        with YoutubeDL(options) as downloader:
            downloader.extract_info(source.url, download=True)
        for candidate in directory.glob("source.*"):
            if candidate.suffix not in {".part", ".ytdl", ".tmp"} and candidate.is_file():
                return candidate
        raise ExtractionFailure("audio_unavailable", "yt-dlp produced no audio file.")


def _native_formats(formats: list[dict]):
    for item in formats:
        url = item.get("url")
        if url and item.get("ext") in _PARSERS and urlsplit(url).scheme == "https":
            if "tlang" not in parse_qs(urlsplit(url).query, keep_blank_values=True):
                yield item


def _original_languages(info: dict) -> set[str]:
    automatic = info.get("automatic_captions") or {}
    original = {key.removesuffix("-orig") for key in automatic if key.endswith("-orig")}
    if original:
        return original
    if info.get("language"):
        return {info["language"]}
    original = {
        media["language"] for media in info.get("formats", ())
        if media.get("language") and "(original)" in (media.get("format_note") or "").lower()
    }
    if original:
        return original
    native_auto = {key for key, formats in automatic.items() if any(_native_formats(formats))}
    return native_auto if len(native_auto) == 1 else set()


def _subtitle_tracks(info: dict):
    original = _original_languages(info)
    automatic = info.get("automatic_captions") or {}
    for catalog in (info.get("subtitles") or {}, automatic):
        seen = set()
        keys = sorted(catalog, key=lambda key: not key.endswith("-orig"))
        for key in keys:
            language = key.removesuffix("-orig")
            if original and not matches_language(language, original):
                continue
            for item in sorted(_native_formats(catalog[key]), key=lambda item: item["ext"] != "json3"):
                identity = (language, item["url"])
                if identity not in seen:
                    seen.add(identity)
                    yield language, item


class YtDlpExtractor:
    method = Method.YT_DLP

    def __init__(self, media: YoutubeMedia):
        self.media = media

    def extract(self, source: ContentSource) -> Captions:
        from yt_dlp import YoutubeDL
        from yt_dlp.networking import Request

        info = self.media.info(source)
        failure = None
        with YoutubeDL(downloader_options()) as downloader:
            for language, track in _subtitle_tracks(info):
                try:
                    http_headers = {**(info.get("http_headers") or {}), **(track.get("http_headers") or {})}
                    request = Request(track["url"], headers=http_headers)
                    with downloader.urlopen(request) as response:
                        data = response.read(_MAX_CAPTION_BYTES + 1)
                    if len(data) > _MAX_CAPTION_BYTES:
                        raise ExtractionFailure("subtitles_too_large", "Caption file exceeds 16 MiB.")
                    if not data.strip():
                        raise ExtractionFailure("subtitles_unavailable", "YouTube returned an empty caption file.")
                    try:
                        segments = _PARSERS[track["ext"]](data)
                    except (ValueError, KeyError, TypeError) as exc:
                        raise ExtractionFailure("invalid_subtitles", "Could not parse YouTube caption timestamps.") from exc
                    if segments:
                        return Captions(language, segments)
                    raise ExtractionFailure("subtitles_unavailable", "Caption file contained no timed text.")
                except Exception as exc:
                    problem = diagnostic(self.method, exc)
                    log.debug("Caption %s (%s): %s", language, track["ext"], problem.message)
                    failure = failure or problem
                    if problem.code in {"rate_limited", "proxy_denied", "out_of_memory"}:
                        failure = problem
                        break
        if failure is not None:
            raise ExtractionFailure(failure.code, failure.message, failure.http_status)
        raise ExtractionFailure("subtitles_unavailable", "yt-dlp found no supported original-language caption track.")
