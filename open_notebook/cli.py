import argparse
import logging
import os
from pathlib import Path
from time import perf_counter

from open_notebook.extractors.errors import ExtractionFailure
from open_notebook.extractors.youtube import youtube_source
from open_notebook.models import Method, Status
from open_notebook.services.extraction import extract_youtube
from open_notebook.storage import EXTENSIONS, ResultCache, render, save_outputs

log = logging.getLogger(__name__)


def positive_int(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer") from exc
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m open_notebook")
    commands = parser.add_subparsers(dest="command", required=True)
    extract = commands.add_parser("extract", help="Extract timed text from a YouTube video.")
    extract.add_argument("url")
    extract.add_argument("--method", choices=("auto", *Method), default="auto")
    extract.add_argument("--backend", choices=("whisper.cpp", "faster-whisper"), default="whisper.cpp")
    extract.add_argument("--model", default=os.environ.get("OPEN_NOTEBOOK_WHISPER_MODEL"))
    extract.add_argument("--whisper-bin", default=os.environ.get("OPEN_NOTEBOOK_WHISPER_BIN", "whisper-cli"))
    extract.add_argument("--threads", type=positive_int, default=4)
    extract.add_argument("-f", "--format", choices=tuple(EXTENSIONS), action="append", dest="formats")
    extract.add_argument("-o", "--output-dir", type=Path, default=Path("output"))
    extract.add_argument("--no-cache", action="store_true")
    extract.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:
        # Keep network-library debug output from exposing signed media URLs.
        logging.getLogger("urllib3").setLevel(logging.WARNING)
    return run_extract(args)


def run_extract(args: argparse.Namespace) -> int:
    started = perf_counter()
    method = None if args.method == "auto" else Method(args.method)
    formats = args.formats or ["json", "markdown"]
    cache = ResultCache(args.output_dir / ".cache")
    cache_options = (args.method, args.backend, args.model or "", args.whisper_bin, str(args.threads))
    result = None
    if not args.no_cache:
        try:
            source = youtube_source(args.url)
        except ExtractionFailure:
            pass
        else:
            result = cache.get(source.video_id, cache_options)

    if result is not None:
        log.info("Cache hit for %s", result.video_id)
        result.processing_time = perf_counter() - started
    else:
        result = extract_youtube(
            args.url, method=method, backend=args.backend, model=args.model,
            whisper_binary=args.whisper_bin, threads=args.threads,
        )
        if not args.no_cache:
            try:
                cache.put(result, cache_options)
            except OSError as exc:
                log.warning("Could not write result cache: %s", exc)

    try:
        for path in save_outputs(result, args.output_dir, formats):
            log.info("Saved %s", path)
    except OSError as exc:
        log.error("Could not save result: %s", exc)
        print(render(result, formats[0]), end="")
        return 1
    print(render(result, formats[0]), end="")
    return {Status.SUCCESS: 0, Status.ERROR: 1, Status.INTERRUPTED: 130}[result.status]
