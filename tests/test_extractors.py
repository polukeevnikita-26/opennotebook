import io
import json
from types import SimpleNamespace

import pytest
import youtube_transcript_api
from pydantic import ValidationError
from requests import HTTPError, Response
from yt_dlp import YoutubeDL

from open_notebook.extractors.errors import ExtractionFailure, diagnostic
from open_notebook.extractors.subtitles import parse_json3, parse_vtt
from open_notebook.extractors.transcript_api import TranscriptAPIExtractor
from open_notebook.extractors.youtube import youtube_source
from open_notebook.extractors.yt_dlp import YoutubeMedia, YtDlpExtractor, _choose_audio
from open_notebook.models import Method, Segment

VIDEO_ID = "aJCten0pe9A"
SOURCE = youtube_source(f"https://youtu.be/{VIDEO_ID}?is=discarded")


@pytest.mark.parametrize("url", [
    f"https://youtu.be/{VIDEO_ID}?is=discarded",
    f"https://youtube.com/watch?v={VIDEO_ID}&list=playlist",
    f"https://m.youtube.com/shorts/{VIDEO_ID}",
    f"https://www.youtube.com/live/{VIDEO_ID}",
    f"https://www.youtube.com/embed/{VIDEO_ID}",
])
def test_url_normalizes_one_video(url):
    assert youtube_source(url) == SOURCE
    assert SOURCE.url == f"https://www.youtube.com/watch?v={VIDEO_ID}"


@pytest.mark.parametrize("url", [
    f"https://youtube.com.evil.test/watch?v={VIDEO_ID}",
    f"https://youtu.be@evil.test/{VIDEO_ID}",
    f"https://youtu.be/{VIDEO_ID}/extra",
    f"https://www.youtube.com/watch?v={VIDEO_ID}&v=AAAAAAAAAAA",
    "https://www.youtube.com/playlist?list=PLabc",
    "file:///etc/passwd",
])
def test_url_rejects_non_video_targets(url):
    with pytest.raises(ExtractionFailure, match="Expected"):
        youtube_source(url)


@pytest.mark.parametrize(("exc", "code", "status"), [
    (RuntimeError("Tunnel connection failed: 403 Forbidden"), "proxy_denied", 403),
    (RuntimeError("HTTP Error 403: Forbidden"), "http_forbidden", 403),
    (RuntimeError("HTTP Error 403. Try using a proxy."), "http_forbidden", 403),
    (RuntimeError("HTTP Error 429: Too Many Requests"), "rate_limited", 429),
    (RuntimeError("Sign in to confirm you’re not a bot"), "ip_blocked", None),
    (RuntimeError("This video is DRM protected"), "access_restricted", None),
    (RuntimeError("Video unavailable"), "video_unavailable", None),
    (TimeoutError("timed out"), "network_error", None),
    (ModuleNotFoundError("missing"), "missing_dependency", None),
    (MemoryError("failure"), "out_of_memory", None),
])
def test_diagnostics(exc, code, status):
    item = diagnostic(Method.YT_DLP, exc)
    assert (item.code, item.http_status) == (code, status)


def test_diagnostic_reads_http_response_status():
    response = Response()
    response.status_code = 429
    item = diagnostic(Method.TRANSCRIPT_API, HTTPError("limited", response=response))
    assert item.http_status == 429
    assert item.code == "rate_limited"


def test_api_prefers_creator_caption_for_spoken_language(monkeypatch):
    def track(lang, auto):
        return SimpleNamespace(
            language_code=lang, is_generated=auto,
            fetch=lambda: [SimpleNamespace(text=" Привет ", start=0.25, duration=0.5)],
        )

    tracks = [track("en", False), track("ru", True), track("ru-RU", False)]
    api = SimpleNamespace(list=lambda _: iter(tracks))
    monkeypatch.setattr(youtube_transcript_api, "YouTubeTranscriptApi", lambda **_: api)
    result = TranscriptAPIExtractor().extract(SOURCE)
    assert result.language == "ru-RU"
    assert result.segments == [Segment(text="Привет", start=0.25, end=0.75)]
    tracks.pop()
    assert TranscriptAPIExtractor().extract(SOURCE).language == "ru"


def test_api_uses_manual_track_without_auto_catalog(monkeypatch):
    track = SimpleNamespace(
        language_code="ja", is_generated=False,
        fetch=lambda: [SimpleNamespace(text="こんにちは", start=3.0, duration=0.25)],
    )
    api = SimpleNamespace(list=lambda _: iter([track]))
    monkeypatch.setattr(youtube_transcript_api, "YouTubeTranscriptApi", lambda **_: api)
    assert TranscriptAPIExtractor().extract(SOURCE).language == "ja"


def test_json3_preserves_ms_and_skips_layout_events():
    packet = {"events": [
        {"id": 1, "tStartMs": 0},
        {"tStartMs": 1491, "dDurationMs": 600, "segs": [{"utf8": "ka "}, {"utf8": "ki &amp; ku"}]},
        {"tStartMs": 2000, "dDurationMs": 900, "segs": [{"utf8": "\n"}]},
    ]}
    assert parse_json3(json.dumps(packet).encode()) == [Segment(text="ka ki & ku", start=1.491, end=2.091)]


def test_vtt_supports_hour_timestamps_and_cue_settings():
    data = (
        "WEBVTT\r\n\r\n42\r\n01:02:03.125 --> 01:02:03.250 align:start\r\n"
        "<c>hello</c>\r\nworld\r\n\r\n00:03.100 --> 00:04.000\r\nline"
    )
    assert parse_vtt(data.encode()) == [
        Segment(text="hello world", start=3723.125, end=3723.25),
        Segment(text="line", start=3.1, end=4),
    ]


@pytest.mark.parametrize(("start", "end"), [(2, 1), (-1, 0), (0, float("inf")), (float("nan"), 1)])
def test_invalid_timestamps_are_rejected(start, end):
    with pytest.raises(ValidationError):
        Segment(text="text", start=start, end=end)


def test_dlp_metadata_and_cues_reuse_info_and_fall_back_to_vtt(monkeypatch):
    calls = []

    def tracks(label, translated=False):
        suffix = "&tlang=en" if translated else ""
        return [{"url": f"https://www.youtube.com/timedtext?id={label}&fmt={ext}{suffix}", "ext": ext}
                for ext in ("json3", "vtt")]

    info = {
        "id": VIDEO_ID, "title": "Titre", "channel": "Canal", "upload_date": "20240114",
        "duration": 8, "description": "Description", "subtitles": {"fr-CA": tracks("manual")},
        "automatic_captions": {"fr-orig": tracks("auto"), "en": tracks("translated", True)},
    }

    def get_info(self, url, download):
        assert url == SOURCE.url and download is False
        calls.append("metadata")
        return info

    def get_caption(self, request):
        calls.append(request.url)
        if "fmt=json3" in request.url:
            return io.BytesIO(b"")
        return io.BytesIO(b"WEBVTT\n\n00:00:02.500 --> 00:00:03.000\nBon matin\n")

    monkeypatch.setattr(YoutubeDL, "extract_info", get_info)
    monkeypatch.setattr(YoutubeDL, "urlopen", get_caption)
    media = YoutubeMedia()
    assert media.metadata(SOURCE).published_at == "2024-01-14"
    captions = YtDlpExtractor(media).extract(SOURCE)
    assert captions.language == "fr-CA"
    assert captions.segments == [Segment(text="Bon matin", start=2.5, end=3.0)]
    assert calls == [
        "metadata",
        "https://www.youtube.com/timedtext?id=manual&fmt=json3",
        "https://www.youtube.com/timedtext?id=manual&fmt=vtt",
    ]


def test_dlp_uses_native_auto_caption_only(monkeypatch):
    info = {
        "automatic_captions": {
            "en": [{"ext": "json3", "url": "https://www.youtube.com/timedtext?lang=fr&tlang=en"}],
            "fr-orig": [{"ext": "json3", "url": "https://www.youtube.com/timedtext?lang=fr"}],
        }
    }

    def get_caption(self, request):
        assert "tlang" not in request.url
        return io.BytesIO(b'{"events":[{"tStartMs":410,"dDurationMs":160,"segs":[{"utf8":"Oui."}]}]}')

    monkeypatch.setattr(YoutubeDL, "urlopen", get_caption)
    result = YtDlpExtractor(SimpleNamespace(info=lambda _: info)).extract(SOURCE)
    assert result.language == "fr"
    assert result.segments[0].end == 0.57


def test_real_yt_dlp_selector_excludes_video_and_protected_formats():
    def media(media_id, video, drm=None):
        return {
            "url": f"https://example.test/{media_id}", "format_id": media_id, "ext": "mp4",
            "vcodec": video, "acodec": "aac", "has_drm": drm,
        }

    info = {
        "id": VIDEO_ID, "title": "Test",
        "formats": [media("audio", "none"), media("video", "h264"), media("protected", "none", "maybe")],
    }
    with YoutubeDL({"quiet": True, "format": _choose_audio}) as downloader:
        assert downloader.process_ie_result(info, download=False)["format_id"] == "audio"


def test_private_video_blocks_before_download(monkeypatch, tmp_path):
    selections = []

    def get_info(self, url, download):
        selections.append(download)
        return {"id": VIDEO_ID, "availability": "private"}

    monkeypatch.setattr(YoutubeDL, "extract_info", get_info)
    media = YoutubeMedia()
    with pytest.raises(ExtractionFailure, match="restricted"):
        media.download_audio(SOURCE, tmp_path)
    assert selections == [False]
    assert not list(tmp_path.iterdir())


def test_api_resolves_original_audio_language_when_only_manual_tracks_exist(monkeypatch):
    def track(lang):
        return SimpleNamespace(
            language_code=lang, is_generated=False,
            fetch=lambda: [SimpleNamespace(text="Text", start=0, duration=1)],
        )

    api = SimpleNamespace(list=lambda _: iter([track("en"), track("fr")]))
    monkeypatch.setattr(youtube_transcript_api, "YouTubeTranscriptApi", lambda **_: api)
    monkeypatch.setattr(YoutubeDL, "extract_info", lambda *_args, **_kwargs: {
        "id": VIDEO_ID,
        "formats": [{"language": "fr", "format_note": "medium, (original)"}],
    })
    media = YoutubeMedia()
    assert TranscriptAPIExtractor(media.original_languages).extract(SOURCE).language == "fr"


def test_vtt_does_not_read_comment_blocks_as_cues():
    data = b"WEBVTT\n\nNOTE\n00:03.100 --> 00:04.000\nThis is a comment\n"
    assert parse_vtt(data) == []
