import json
import re
from html import unescape

from open_notebook.models import Segment


def _clean_vtt(text: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", "", text)).split())


def parse_json3(data: bytes) -> list[Segment]:
    segments = []
    for event in json.loads(data)["events"]:
        text = "".join(part.get("utf8", "") for part in event.get("segs", ()))
        text = " ".join(unescape(text).split())
        if text:
            start_ms = event["tStartMs"]
            end_ms = start_ms + event["dDurationMs"]
            segments.append(Segment(text=text, start=start_ms / 1000, end=end_ms / 1000))
    return segments


_VTT_RANGE = re.compile(
    r"^((?:\d{2,}:)?\d{2}:\d{2}\.\d{3})\s+-->\s+((?:\d{2,}:)?\d{2}:\d{2}\.\d{3})(?:\s|$)"
)


def _seconds(timestamp: str) -> float:
    return sum(float(part) * 60**index for index, part in enumerate(reversed(timestamp.split(":"))))


def parse_vtt(data: bytes) -> list[Segment]:
    content = data.decode("utf-8-sig").replace("\r\n", "\n")
    if not content.startswith("WEBVTT"):
        raise ValueError("Invalid WebVTT header.")
    segments = []
    for block in re.split(r"\n[ \t]*\n", content):
        lines = block.splitlines()
        if not lines or lines[0].partition(" ")[0] in {"NOTE", "STYLE", "REGION"}:
            continue
        for index, line in enumerate(lines[:2]):
            match = _VTT_RANGE.match(line)
            if match:
                text = _clean_vtt(" ".join(lines[index + 1 :]))
                if text:
                    segments.append(Segment(text=text, start=_seconds(match[1]), end=_seconds(match[2])))
                break
    return segments
