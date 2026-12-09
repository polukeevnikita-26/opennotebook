import json
import sys
from pathlib import Path


def main() -> None:
    from faster_whisper import WhisperModel

    model_name, audio, output, threads = sys.argv[1:]
    model = WhisperModel(
        model_name, device="cpu", compute_type="int8", cpu_threads=int(threads), num_workers=1, use_auth_token=False
    )
    if not model.model.is_multilingual:
        raise ValueError("Select a multilingual Whisper model for language detection.")
    segments, info = model.transcribe(audio, task="transcribe", beam_size=1, vad_filter=True)
    data = {
        "language": info.language,
        "segments": [
            {"text": segment.text.strip(), "start": segment.start, "end": segment.end}
            for segment in segments
            if segment.text.strip()
        ],
    }
    Path(output).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
