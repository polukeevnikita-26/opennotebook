import json
import shutil
import signal
import sys
import wave
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from open_notebook import cli
from open_notebook.extractors.base import Captions
from open_notebook.extractors.errors import ExtractionFailure
from open_notebook.extractors.whisper import WhisperExtractor
from open_notebook.extractors.youtube import youtube_source
from open_notebook.models import ExtractionResult, Metadata, Method, Segment, Status
from open_notebook.services.extraction import ExtractionService
from open_notebook.storage import ResultCache, format_time
from open_notebook.transcription import engines
from open_notebook.transcription.engines import WhisperCpp, run_command

URL = "https://youtu.be/aJCten0pe9A"
SOURCE = youtube_source(URL)


@dataclass
class FakeExtractor:
    method: Method
    outcome: Captions | BaseException

    def extract(self, source):
        assert source == SOURCE
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_auto_fallback_preserves_errors_and_sorts_timestamps():
    service = ExtractionService(
        (
            FakeExtractor(Method.TRANSCRIPT_API, ExtractionFailure("subtitles_unavailable", "No tracks.")),
            FakeExtractor(Method.YT_DLP, RuntimeError("HTTP Error 429")),
            FakeExtractor(Method.WHISPER, Captions("ru", [
                Segment(text="Второй", start=1.5, end=1.75),
                Segment(text="Первый", start=0.125, end=0.5),
            ])),
        ),
        SimpleNamespace(metadata=lambda _: Metadata(title="Тест", duration_seconds=2)),
    )
    result = service.extract(URL)
    assert result.status == Status.SUCCESS
    assert result.extraction_method == Method.WHISPER
    assert result.transcript == "Первый\nВторой"
    assert [segment.start for segment in result.segments] == [0.125, 1.5]
    assert [error.code for error in result.errors] == ["subtitles_unavailable", "rate_limited"]
    assert result.title == "Тест"
    assert result.processing_time >= 0


def test_forced_method_does_not_run_other_extractors():
    service = ExtractionService(
        (
            FakeExtractor(Method.TRANSCRIPT_API, Captions("en", [Segment(text="Text", start=0, end=1)])),
            FakeExtractor(Method.WHISPER, ExtractionFailure("missing_model", "Select a model.")),
        ),
        SimpleNamespace(metadata=lambda _: Metadata()),
    )
    result = service.extract(URL, Method.WHISPER)
    assert result.status == Status.ERROR
    assert result.transcript == ""
    assert result.errors[0].code == "missing_model"


def test_success_preserves_text_with_independent_metadata_error():
    def no_metadata(_):
        raise TimeoutError("metadata timed out")

    service = ExtractionService(
        (FakeExtractor(Method.TRANSCRIPT_API, Captions("en", [Segment(text="Text", start=0, end=1)])),),
        SimpleNamespace(metadata=no_metadata),
    )
    result = service.extract(URL)
    assert result.status == Status.SUCCESS
    assert result.title is None
    assert [(error.method, error.code) for error in result.errors] == [(Method.YT_DLP, "network_error")]


def test_empty_caption_falls_through_to_interrupt():
    service = ExtractionService(
        (
            FakeExtractor(Method.TRANSCRIPT_API, Captions("en", [])),
            FakeExtractor(Method.YT_DLP, KeyboardInterrupt()),
            FakeExtractor(Method.WHISPER, Captions("en", [Segment(text="Text", start=0, end=1)])),
        ),
        SimpleNamespace(metadata=lambda _: pytest.fail("No network calls after interruption")),
    )
    result = service.extract(URL)
    assert result.status == Status.INTERRUPTED
    assert [error.code for error in result.errors] == ["no_timed_text", "interrupted"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="System ffmpeg unavailable")
@pytest.mark.parametrize("interrupt", [False, True])
def test_whisper_audio_normalization_and_cleanup(interrupt):
    temporary_dirs = []

    def download(source, directory):
        temporary_dirs.append(directory)
        raw = directory / "source.wav"
        with wave.open(str(raw), "wb") as file:
            file.setparams((2, 2, 8000, 0, "NONE", "not compressed"))
            file.writeframes(b"\0" * 8000 * 4)
        return raw

    def transcribe(audio, directory):
        assert list(directory.glob("source.*")) == []
        with wave.open(str(audio), "rb") as file:
            assert (file.getnchannels(), file.getsampwidth(), file.getframerate(), file.getnframes()) == (1, 2, 16000, 16000)
        if interrupt:
            raise KeyboardInterrupt
        return Captions("ru", [Segment(text="Текст", start=0.875, end=1.03)])

    media = SimpleNamespace(info=lambda _: {}, download_audio=download)
    engine = SimpleNamespace(check=lambda: None, transcribe=transcribe)
    extractor = WhisperExtractor(media, engine)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            extractor.extract(SOURCE)
    else:
        assert extractor.extract(SOURCE).segments == [Segment(text="Текст", start=0.875, end=1.0)]
    assert temporary_dirs and not temporary_dirs[0].exists()


def test_whisper_cpp_reads_ms_offsets_and_detected_language(monkeypatch, tmp_path):
    model = tmp_path / "model.bin"
    model.touch()
    audio = tmp_path / "audio.wav"

    def run(args, workdir, label):
        assert args[args.index("-l") + 1] == "auto"
        assert args[args.index("-t") + 1] == "2"
        assert args[args.index("-f") + 1] == str(audio)
        output = Path(args[args.index("-of") + 1]).with_suffix(".json")
        output.write_text(json.dumps({
            "model": {"multilingual": True}, "result": {"language": "es"},
            "transcription": [{"text": " Sí ", "offsets": {"from": 375, "to": 1260}}],
        }))

    monkeypatch.setattr(engines, "run_command", run)
    engine = WhisperCpp(model, binary=sys.executable, threads=2)
    engine.check()
    assert engine.transcribe(audio, tmp_path) == Captions("es", [Segment(text="Sí", start=0.375, end=1.26)])


@pytest.mark.parametrize(("signal_name", "exception"), [(signal.SIGINT, KeyboardInterrupt), (signal.SIGKILL, ExtractionFailure)])
def test_subprocess_termination_propagates(signal_name, exception, tmp_path):
    with pytest.raises(exception) as caught:
        run_command(
            [sys.executable, "-c", f"import os; os.kill(os.getpid(), {int(signal_name)})"],
            tmp_path, "Whisper",
        )
    if exception is ExtractionFailure:
        assert caught.value.code == "process_killed"


def test_cli_saves_all_formats_and_uses_cache(monkeypatch, tmp_path, capsys):
    invoked = []

    def extract(url, **options):
        invoked.append(url)
        return ExtractionResult(
            video_id=SOURCE.video_id, source_url=SOURCE.url, title="Title", status=Status.SUCCESS,
            extraction_method=Method.TRANSCRIPT_API, language="en", transcript="Hello",
            segments=[Segment(text="Hello", start=60.25, end=61.1)], processing_time=0.125,
        )

    monkeypatch.setattr(cli, "extract_youtube", extract)
    args = ["extract", URL, "-o", str(tmp_path), "-f", "json", "-f", "markdown", "-f", "txt"]
    assert cli.main(args) == 0
    assert cli.main(args) == 0
    assert invoked == [URL]
    json_file = tmp_path / f"{SOURCE.video_id}.json"
    assert ExtractionResult.model_validate_json(json_file.read_text()).transcript == "Hello"
    assert "`00:01:00.250 → 00:01:01.100`  Hello" in (tmp_path / f"{SOURCE.video_id}.md").read_text()
    assert "00:01:00.250 → 00:01:01.100  Hello" in (tmp_path / f"{SOURCE.video_id}.txt").read_text()
    assert '"transcript": "Hello"' in capsys.readouterr().out


def test_cache_ignores_corrupt_entries(tmp_path):
    cache = ResultCache(tmp_path)
    cache.path(SOURCE.video_id, ("auto",)).write_text("{ malformed")
    assert cache.get(SOURCE.video_id, ("auto",)) is None


def test_markdown_clock_carries_at_minute_boundary():
    assert format_time(59.9998) == "00:01:00.000"


def test_faster_worker_configures_cpu_transcription_and_serializes_timings(monkeypatch, tmp_path):
    from open_notebook.transcription._faster_worker import main

    output = tmp_path / "whisper.json"

    def initialize(model, **kwargs):
        assert model == "base"
        assert kwargs["device"] == "cpu"
        assert kwargs["compute_type"] == "int8"

        def transcribe(audio, **options):
            assert audio == "audio.wav" and options["task"] == "transcribe" and options["vad_filter"]
            return iter([SimpleNamespace(text=" Tere ", start=0.125, end=0.75)]), SimpleNamespace(language="et")

        return SimpleNamespace(model=SimpleNamespace(is_multilingual=True), transcribe=transcribe)

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=initialize))
    monkeypatch.setattr(sys, "argv", ["worker", "base", "audio.wav", str(output), "2"])
    main()
    assert json.loads(output.read_text()) == {
        "language": "et",
        "segments": [{"text": "Tere", "start": 0.125, "end": 0.75}],
    }
