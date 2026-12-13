import os
from dataclasses import dataclass, field
from pathlib import Path


def _enabled(name: str) -> bool:
    return os.environ.get(name, "").casefold() in {"1", "true", "yes"}


def _mib(name: str, default: int) -> int:
    value = int(os.environ.get(name, str(default)))
    if not 1 <= value <= 1024:
        raise ValueError(f"{name} must be between 1 and 1024 MiB.")
    return value * 1024**2


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path("~/.local/share/open-notebook").expanduser())
    max_upload_bytes: int = 32 * 1024**2
    max_archive_bytes: int = 128 * 1024**2
    ocr: bool = False
    ocr_language: str = "eng"
    tessdata: str | None = None
    browser: bool = False
    chromium_executable: str | None = None
    whisper_backend: str = "whisper.cpp"
    whisper_binary: str = "whisper-cli"
    whisper_model: str | None = None
    ollama_model: str = "qwen2.5:1.5b"
    ollama_port: int = 11434
    llamacpp_port: int | None = None
    llamacpp_model: str = "qwen3"
    rag_backend: str = "ollama"
    codex_binary: str = "codex"
    codex_model: str | None = None

    def __post_init__(self):
        if self.rag_backend not in {"ollama", "codex", "llamacpp"}:
            raise ValueError("OPEN_NOTEBOOK_RAG_BACKEND must be ollama, codex or llamacpp.")
        if self.llamacpp_port is not None and not 1 <= self.llamacpp_port <= 65535:
            raise ValueError("OPEN_NOTEBOOK_LLAMACPP_PORT must be a valid localhost port.")
        if self.rag_backend == "llamacpp" and self.llamacpp_port is None:
            raise ValueError("Set OPEN_NOTEBOOK_LLAMACPP_PORT to the local llama-server port.")

    @classmethod
    def from_env(cls):
        return cls(
            data_dir=Path(os.environ.get("OPEN_NOTEBOOK_DATA_DIR", "~/.local/share/open-notebook")).expanduser(),
            max_upload_bytes=_mib("OPEN_NOTEBOOK_MAX_UPLOAD_MIB", 32),
            max_archive_bytes=_mib("OPEN_NOTEBOOK_MAX_ARCHIVE_MIB", 128),
            ocr=_enabled("OPEN_NOTEBOOK_OCR"),
            ocr_language=os.environ.get("OPEN_NOTEBOOK_OCR_LANGUAGE", "eng"),
            tessdata=os.environ.get("TESSDATA_PREFIX"),
            browser=_enabled("OPEN_NOTEBOOK_BROWSER"),
            chromium_executable=os.environ.get("OPEN_NOTEBOOK_CHROMIUM_BIN"),
            whisper_backend=os.environ.get("OPEN_NOTEBOOK_WHISPER_BACKEND", "whisper.cpp"),
            whisper_binary=os.environ.get("OPEN_NOTEBOOK_WHISPER_BIN", "whisper-cli"),
            whisper_model=os.environ.get("OPEN_NOTEBOOK_WHISPER_MODEL"),
            ollama_model=os.environ.get("OPEN_NOTEBOOK_RAG_MODEL", "qwen2.5:1.5b"),
            ollama_port=int(os.environ.get("OPEN_NOTEBOOK_OLLAMA_PORT", "11434")),
            llamacpp_port=int(os.environ["OPEN_NOTEBOOK_LLAMACPP_PORT"]) if "OPEN_NOTEBOOK_LLAMACPP_PORT" in os.environ else None,
            llamacpp_model=os.environ.get("OPEN_NOTEBOOK_LLAMACPP_MODEL", "qwen3"),
            rag_backend=os.environ.get("OPEN_NOTEBOOK_RAG_BACKEND", "ollama"),
            codex_binary=os.environ.get("OPEN_NOTEBOOK_CODEX_BIN", "codex"),
            codex_model=os.environ.get("OPEN_NOTEBOOK_CODEX_MODEL") or None,
        )
