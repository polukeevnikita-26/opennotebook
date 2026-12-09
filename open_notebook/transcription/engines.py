import json
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Protocol

from open_notebook.extractors.base import Captions
from open_notebook.extractors.errors import ExtractionFailure
from open_notebook.models import Segment


def find_binary(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise ExtractionFailure("missing_dependency", f"Executable not found: {name}")
    return executable


def run_command(args: list[str], workdir: Path, label: str) -> None:
    log_file = workdir / "process.log"
    with log_file.open("wb") as stream:
        completed = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, check=False
        )
    if completed.returncode == 0:
        return

    with log_file.open("rb") as stream:
        stream.seek(max(0, log_file.stat().st_size - 4000))
        details = stream.read().decode("utf-8", errors="replace")
    if completed.returncode in {-signal.SIGINT, 128 + signal.SIGINT}:
        raise KeyboardInterrupt
    if completed.returncode in {-signal.SIGKILL, 128 + signal.SIGKILL}:
        raise ExtractionFailure(
            "process_killed", f"{label} was killed (SIGKILL). Check available memory or system logs."
        )
    # Classify e.g. explicit allocation failures and HTTP errors in subprocess output.
    raise RuntimeError(f"{label} exited with code {completed.returncode}. {details.strip()}")


def convert_audio(source: Path, target: Path) -> None:
    run_command(
        [
            find_binary("ffmpeg"), "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
            "-i", str(source), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(target),
        ],
        target.parent,
        "ffmpeg",
    )


class TranscriptionEngine(Protocol):
    def check(self) -> None: ...

    def transcribe(self, audio: Path, workdir: Path) -> Captions: ...


@dataclass(frozen=True)
class WhisperCpp:
    model: Path
    binary: str = "whisper-cli"
    threads: int = 4

    def check(self) -> None:
        find_binary(self.binary)
        if not self.model.is_file():
            raise ExtractionFailure(
                "missing_model", f"whisper.cpp model not found: {self.model}. Supply a local GGML file via --model."
            )
        if ".en" in self.model.stem:
            raise ExtractionFailure("invalid_model", "Select a multilingual Whisper model for language detection.")

    def transcribe(self, audio: Path, workdir: Path) -> Captions:
        output = workdir / "whisper"
        run_command(
            [
                find_binary(self.binary), "-m", str(self.model), "-f", str(audio),
                "-t", str(self.threads), "-l", "auto", "-bs", "1", "-bo", "1", "-oj",
                "-of", str(output), "-np",
            ],
            workdir,
            "whisper.cpp",
        )
        result = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
        if result.get("model", {}).get("multilingual") is False:
            raise ExtractionFailure("invalid_model", "Select a multilingual Whisper model for language detection.")
        segments = [
            Segment(
                text=line["text"].strip(),
                start=line["offsets"]["from"] / 1000,
                end=line["offsets"]["to"] / 1000,
            )
            for line in result["transcription"]
            if line["text"].strip()
        ]
        return Captions(result["result"]["language"], segments)


@dataclass(frozen=True)
class FasterWhisper:
    model: str
    threads: int = 4

    def check(self) -> None:
        if find_spec("faster_whisper") is None:
            raise ExtractionFailure("missing_dependency", "Install the Linux extra: python -m pip install '.[linux]'.")
        if self.model.endswith(".en"):
            raise ExtractionFailure("invalid_model", "Select a multilingual Whisper model for language detection.")

    def transcribe(self, audio: Path, workdir: Path) -> Captions:
        output = workdir / "whisper.json"
        run_command(
            [
                sys.executable, "-m", "open_notebook.transcription._faster_worker",
                str(Path(self.model).expanduser()), str(audio), str(output), str(self.threads),
            ],
            workdir,
            "faster-whisper",
        )
        result = json.loads(output.read_text(encoding="utf-8"))
        return Captions(result["language"], [Segment.model_validate(item) for item in result["segments"]])
