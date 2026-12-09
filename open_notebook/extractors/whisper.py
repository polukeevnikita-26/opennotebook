import wave
from pathlib import Path
from tempfile import TemporaryDirectory

from open_notebook.extractors.base import Captions, ContentSource
from open_notebook.extractors.errors import ExtractionFailure
from open_notebook.extractors.yt_dlp import YoutubeMedia
from open_notebook.models import Method, Segment
from open_notebook.transcription.engines import TranscriptionEngine, convert_audio, find_binary


class WhisperExtractor:
    method = Method.WHISPER

    def __init__(self, media: YoutubeMedia, engine: TranscriptionEngine):
        self.media = media
        self.engine = engine

    def extract(self, source: ContentSource) -> Captions:
        # Fail before touching the local engine when YouTube has denied access.
        self.media.info(source)
        self.engine.check()
        find_binary("ffmpeg")
        with TemporaryDirectory(prefix="open-notebook-") as tmp:
            directory = Path(tmp)
            downloaded = self.media.download_audio(source, directory)
            audio = directory / "audio.wav"
            convert_audio(downloaded, audio)
            downloaded.unlink()
            with wave.open(str(audio), "rb") as track:
                audio_duration = track.getnframes() / track.getframerate()
            if audio_duration == 0:
                raise ExtractionFailure("audio_unavailable", "Downloaded audio is empty.")
            result = self.engine.transcribe(audio, directory)
            # Whisper windows can extend past the last audio sample due to padding.
            segments = [
                Segment(text=segment.text, start=segment.start, end=min(segment.end, audio_duration))
                for segment in result.segments
                if segment.start < audio_duration
            ]
        return Captions(result.language, segments)
