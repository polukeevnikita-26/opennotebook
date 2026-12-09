import hashlib
import os
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from open_notebook.sources.base import SourceError

_HASH = re.compile(r"[a-f0-9]{64}")


def valid_hash(digest: str) -> bool:
    return bool(_HASH.fullmatch(digest))


def safe_filename(name: str) -> str:
    if (not isinstance(name, str) or not name or name in {".", ".."} or len(name.encode("utf-8")) > 255 or
            any(char in name for char in ("/", "\\")) or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise SourceError("invalid_filename", "Provide a plain filename without path components.")
    return name


class BlobStore:
    def __init__(self, root: Path):
        self.originals = root / "originals"
        self.temp = root / "temp"
        self.originals.mkdir(exist_ok=True, mode=0o700)
        self.temp.mkdir(exist_ok=True, mode=0o700)

    def cleanup_temp(self) -> None:
        for path in self.temp.glob("open-notebook-*"):
            if path.is_file():
                path.unlink(missing_ok=True)

    def path(self, digest: str) -> Path:
        if not valid_hash(digest):
            raise SourceError("invalid_hash", "The source has an invalid content hash.")
        return self.originals / digest[:2] / digest

    def relative_path(self, digest: str) -> str:
        return self.path(digest).relative_to(self.originals.parent).as_posix()

    @contextmanager
    def stage(self, source: BinaryIO, limit: int):
        temporary = None
        hasher = hashlib.sha256()
        size = 0
        try:
            with NamedTemporaryFile(dir=self.temp, prefix="open-notebook-upload-", delete=False) as target:
                temporary = Path(target.name)
                while chunk := source.read(1024**2):
                    size += len(chunk)
                    if size > limit:
                        raise SourceError("upload_too_large", "The file exceeds the configured size limit.")
                    hasher.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            yield temporary, hasher.hexdigest(), size
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def publish(self, staged: Path, digest: str) -> None:
        path = self.path(digest)
        path.parent.mkdir(exist_ok=True, mode=0o700)
        try:
            os.link(staged, path)
        except FileExistsError:
            pass
