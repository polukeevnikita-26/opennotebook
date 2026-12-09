import re

from open_notebook.models import ExtractionError, Method


class ExtractionFailure(Exception):
    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def exception_chain(error: BaseException):
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        wrapped = getattr(current, "exc_info", None)
        candidates = [current.__cause__, current.__context__, getattr(current, "reason", None)]
        if wrapped:
            candidates.append(wrapped[1])
        pending.extend(item for item in candidates if isinstance(item, BaseException))


def diagnostic(method: Method | None, error: BaseException) -> ExtractionError:
    chain = list(exception_chain(error))
    detail = next((item for item in chain if isinstance(item, ExtractionFailure)), None)
    if detail is not None:
        return ExtractionError(
            method=method, code=detail.code, message=str(detail), http_status=detail.http_status
        )

    names = {type(item).__name__ for item in chain}
    raw_message = " ".join(dict.fromkeys(str(item) for item in chain if str(item)))
    message = raw_message.lower()
    http_status = None
    for item in chain:
        response = getattr(item, "response", None)
        http_status = getattr(item, "status", None) or getattr(response, "status_code", None)
        if isinstance(http_status, int) and not isinstance(http_status, bool):
            break
        http_status = None
    if http_status is None:
        match = re.search(r"(?:http(?: error| status)?\s+|tunnel (?:connection )?failed[,: ]+(?:response\s+)?)([45]\d\d)\b", message)
        if match:
            http_status = int(match[1])

    if isinstance(error, KeyboardInterrupt):
        code = "interrupted"
        raw_message = "Extraction interrupted by user."
    elif isinstance(error, MemoryError) or any(
        item in message for item in ("out of memory", "cannot allocate memory", "failed to allocate", "std::bad_alloc")
    ):
        code = "out_of_memory"
    elif isinstance(error, ImportError) or names & {"ModuleNotFoundError", "ImportError"}:
        code = "missing_dependency"
    elif http_status == 403 and (
        "ProxyError" in names or re.search(r"tunnel (?:connection )?failed", message)
    ):
        code = "proxy_denied"
        raw_message = "The network proxy rejected the HTTPS CONNECT tunnel (HTTP 403)."
    elif http_status == 429:
        code = "rate_limited"
    elif names & {"IpBlocked", "RequestBlocked"} or any(
        item in message for item in ("confirm you’re not a bot", "confirm you're not a bot", "ip is blocked")
    ):
        code = "ip_blocked"
    elif http_status == 403:
        code = "http_forbidden"
    elif names & {"AgeRestricted"} or any(
        item in message for item in ("private video", "members-only", "sign in to confirm your age", "login required", "drm protected")
    ):
        code = "access_restricted"
    elif names & {"VideoUnavailable", "VideoUnplayable"} or "video unavailable" in message or http_status in (404, 410):
        code = "video_unavailable"
    elif names & {"TranscriptsDisabled", "NoTranscriptFound"}:
        code = "subtitles_unavailable"
    elif any(
        name.endswith(("ConnectionError", "Timeout", "ProxyError", "TransportError", "SSLError"))
        for name in names
    ) or isinstance(error, TimeoutError) or any(
        item in message for item in ("timed out", "connection refused", "unable to download api page", "name resolution")
    ):
        code = "network_error"
    elif http_status:
        code = "http_error"
    else:
        code = "extraction_failed"

    # yt-dlp diagnostics may contain signed media URLs or proxy credentials.
    safe_message = re.sub(r"https?://[^\s'\"]+", "[URL]", raw_message)
    safe_message = " ".join(safe_message.split())
    return ExtractionError(
        method=method, code=code, message=safe_message[:1200] or type(error).__name__, http_status=http_status
    )
