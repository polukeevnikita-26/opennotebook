from collections.abc import Callable

from requests import Session

from open_notebook.extractors.base import Captions, ContentSource, matches_language
from open_notebook.extractors.errors import ExtractionFailure
from open_notebook.models import Method, Segment


class TimedSession(Session):
    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", (10, 20))
        return super().request(method, url, **kwargs)


class TranscriptAPIExtractor:
    method = Method.TRANSCRIPT_API

    def __init__(self, original_languages: Callable[[ContentSource], set[str]] | None = None):
        self.original_languages = original_languages

    def extract(self, source: ContentSource) -> Captions:
        from youtube_transcript_api import YouTubeTranscriptApi

        with TimedSession() as session:
            tracks = list(YouTubeTranscriptApi(http_client=session).list(source.video_id))
            if not tracks:
                raise ExtractionFailure("subtitles_unavailable", "YouTube reports no caption tracks.")

            generated_languages = {track.language_code for track in tracks if track.is_generated}
            # A single native auto track is a signal for the spoken language.
            original = generated_languages if len(generated_languages) == 1 else set()
            if not original and self.original_languages and len({track.language_code for track in tracks}) > 1:
                try:
                    original = self.original_languages(source)
                except ExtractionFailure:
                    # The service reports metadata failures separately from caption retrieval.
                    pass
            if original:
                tracks = [track for track in tracks if matches_language(track.language_code, original)]
                if not tracks:
                    raise ExtractionFailure("subtitles_unavailable", "No caption track matches the original language.")

            track = min(tracks, key=lambda track: track.is_generated)
            segments = [
                Segment(text=snippet.text.strip(), start=snippet.start, end=snippet.start + snippet.duration)
                for snippet in track.fetch()
                if snippet.text.strip()
            ]
        return Captions(track.language_code, segments)
