import fcntl
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import JSON, Boolean, Column, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, URL, create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Base(DeclarativeBase):
    pass


class NotebookRow(Base):
    __tablename__ = "notebooks"

    id = Column(String(36), primary_key=True)
    title = Column(Text, nullable=False)
    description = Column(Text)
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)
    info = Column("metadata", JSON, nullable=False)


class SourceRow(Base):
    __tablename__ = "sources"
    __table_args__ = (
        UniqueConstraint("notebook_id", "file_hash", name="uq_source_file"),
        UniqueConstraint("notebook_id", "original_url", name="uq_source_url"),
        Index("ix_source_queue", "processing_status", "updated_at", "id"),
        Index("ix_source_notebook", "notebook_id"),
    )

    id = Column(String(36), primary_key=True)
    notebook_id = Column(ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False)
    source_type = Column(String, nullable=False)
    title = Column(Text, nullable=False)
    author = Column(Text)
    original_url = Column(Text)
    file_hash = Column(String(64))
    published_at = Column(String)
    imported_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)
    language = Column(String)
    content_hash = Column(String(64))
    processing_status = Column(String, nullable=False)
    extraction_method = Column(String)
    info = Column("metadata", JSON, nullable=False)
    error_details = Column(JSON(none_as_null=True))
    attempts = Column(Integer, nullable=False)


class ContentRow(Base):
    __tablename__ = "source_content"

    source_id = Column(ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True)
    raw_content = Column(JSON(none_as_null=True))
    normalized_content = Column(JSON(none_as_null=True))


class SegmentRow(Base):
    __tablename__ = "content_segments"
    __table_args__ = (UniqueConstraint("source_id", "sequence_number", name="uq_segment_sequence"),)

    id = Column(String(36), primary_key=True)
    source_id = Column(ForeignKey("sources.id", ondelete="CASCADE"), nullable=False)
    sequence_number = Column(Integer, nullable=False)
    text = Column(Text, nullable=False)
    section_title = Column(Text)
    page_number = Column(Integer)
    timestamp_start = Column(Float)
    timestamp_end = Column(Float)
    sheet_name = Column(Text)
    cell_range = Column(String)
    info = Column("metadata", JSON, nullable=False)


class NoteRow(Base):
    __tablename__ = "notes"
    id = Column(String(36), primary_key=True)
    notebook_id = Column(ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(Text, nullable=False)
    body = Column(Text, nullable=False)
    kind = Column(String, nullable=False)
    report = Column(JSON(none_as_null=True))
    version = Column(Integer, nullable=False)
    archived = Column(Boolean, nullable=False)
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)


class ChatTurnRow(Base):
    __tablename__ = "chat_turns"
    id = Column(Integer, primary_key=True, autoincrement=True)
    notebook_id = Column(ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False)
    question = Column(Text, nullable=False)
    result = Column(JSON, nullable=False)
    created_at = Column(String, nullable=False)


class ResearchJobRow(Base):
    __tablename__ = "research_jobs"
    id = Column(String(36), primary_key=True)
    notebook_id = Column(ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False, index=True)
    topic = Column(Text, nullable=False)
    source_ids = Column(JSON, nullable=False)
    model = Column(Text, nullable=False)
    status = Column(String, nullable=False)
    progress = Column(Integer, nullable=False)
    stage = Column(Text, nullable=False)
    note_id = Column(ForeignKey("notes.id", ondelete="SET NULL"))
    error = Column(JSON(none_as_null=True))
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)


class Database:
    def __init__(self, path: Path):
        self.engine = create_engine(URL.create("sqlite", database=str(path)), connect_args={"timeout": 10})
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)
        self.writer = threading.Lock()

        @event.listens_for(self.engine, "connect")
        def set_sqlite(connection, _):
            connection.isolation_level = None
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.create_function("casefold", 1, str.casefold, deterministic=True)

        @event.listens_for(self.engine, "begin")
        def begin(connection):
            connection.exec_driver_sql("BEGIN")

    def migrate(self) -> None:
        configuration = Config()
        configuration.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
        with self.engine.begin() as connection:
            configuration.attributes["connection"] = connection
            command.upgrade(configuration, "head")

    @contextmanager
    def write(self):
        with self.writer, self.sessions.begin() as session:
            yield session


@contextmanager
def lock_data_directory(root: Path):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / ".server.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("The data directory is already in use by another server process.") from exc
        yield
