import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import bindparam, func, select, text

from open_notebook.models.rag import Citation, Evidence, SearchHit, SearchResult
from open_notebook.services.research import require_row
from open_notebook.sources.base import SourceError
from open_notebook.storage.database import Database, NotebookRow, SegmentRow, SourceRow

_WORD = re.compile(r"[^\W_]+")
_STOP_WORDS = set("""
    a an and are as at be by can do does for from how i in is it of on or please tell that the
    there this to was were what when where which who why will with would you
    в во для за и из или как когда к на над о об от по под при про с со у что где кто
    какой какая какое какие какому чем почему сколько был была были это ли мне
    расскажи скажи можно узнать пожалуйста
""".split())

_MATCH = text("""
    WITH results AS MATERIALIZED (
        SELECT segment.rowid AS row_id,
               substr(trim(snippet(segment_search, 0, '', '', char(31), 56), char(31)), 1, 900) AS excerpt,
               bm25(segment_search, 1.0, 0.55, 0.7, 0.7) AS score
          FROM segment_search
          JOIN content_segments AS segment ON segment.rowid = segment_search.rowid
          JOIN sources AS source ON source.id = segment.source_id
         WHERE segment_search MATCH :expression AND source.notebook_id = :notebook_id
           AND (:all_sources = 1 OR source.id IN :source_ids)
         ORDER BY score, segment.rowid
         LIMIT :max_hits
    )
    SELECT s.id AS segment_id, s.source_id, s.sequence_number, s.section_title, s.page_number,
           s.timestamp_start, s.timestamp_end, s.sheet_name, s.cell_range, s.metadata,
           source.source_type, source.title, source.original_url, source.content_hash,
           results.excerpt, instr(s.text, results.excerpt) - 1 AS segment_offset
      FROM results
      JOIN content_segments AS s ON s.rowid = results.row_id
      JOIN sources AS source ON source.id = s.source_id
     ORDER BY results.score, results.row_id
""").bindparams(bindparam("source_ids", expanding=True))


def match_expression(query: str) -> str:
    words = list(dict.fromkeys(_WORD.findall(query.casefold())))
    keywords = [word for word in words if word not in _STOP_WORDS]
    # The tokenizer only admits letter and number runs, so user text never becomes FTS operators.
    return " OR ".join(f'"{word}"' for word in (keywords or words)[:24])


def citation_href(row) -> str:
    if row["original_url"]:
        parts = urlsplit(row["original_url"])
        if row["source_type"] == "youtube" and row["timestamp_start"] is not None:
            query = parse_qsl(parts.query, keep_blank_values=True)
            query.append(("t", str(int(row["timestamp_start"]))))
            return urlunsplit(parts._replace(query=urlencode(query)))
        return row["original_url"]
    href = f"/api/sources/{row['source_id']}/original"
    if row["source_type"] == "pdf" and row["page_number"] is not None:
        return f"{href}#page={row['page_number']}"
    return href


class NotebookSearch:
    def __init__(self, database: Database):
        self.database = database

    def search(self, notebook_id: str, query: str, limit: int, source_ids: list[str] | None = None) -> SearchResult:
        expression = match_expression(query)
        with self.database.sessions() as session:
            require_row(session, NotebookRow, notebook_id)
            if not expression:
                return SearchResult(notebook_id=notebook_id, query=query, hits=[])
            rows = session.execute(_MATCH, {"expression": expression, "notebook_id": notebook_id, "max_hits": limit,
                                           "all_sources": int(source_ids is None), "source_ids": source_ids or []})
            hits = []
            for row in rows.mappings():
                if row["segment_offset"] < 0 or not row["excerpt"].strip():
                    continue
                location = {
                    field: row[field] for field in Citation.model_fields if field not in {"href", "metadata"}
                }
                hits.append(SearchHit(
                    excerpt=row["excerpt"], segment_offset=row["segment_offset"],
                    citation=Citation(**location, href=citation_href(row), metadata=json.loads(row["metadata"])),
                ))
        return SearchResult(notebook_id=notebook_id, query=query, hits=hits)

    def verify_evidence(self, notebook_id: str, citations: list[Evidence]) -> None:
        """Verify that the cited text and its location still exist after generation."""
        location = (
            "sequence_number", "section_title", "page_number", "timestamp_start",
            "timestamp_end", "sheet_name", "cell_range",
        )
        with self.database.sessions() as session:
            for evidence in citations:
                citation = evidence.citation
                row = session.execute(
                    select(
                        func.substr(SegmentRow.text, evidence.segment_offset + 1, len(evidence.quote)).label("quote"),
                        SourceRow.content_hash, SegmentRow.info.label("metadata"),
                        *(getattr(SegmentRow, field) for field in location),
                    )
                    .join(SourceRow, SourceRow.id == SegmentRow.source_id)
                    .where(
                        SegmentRow.id == citation.segment_id,
                        SourceRow.id == citation.source_id,
                        SourceRow.notebook_id == notebook_id,
                    )
                ).mappings().one_or_none()
                if (row is None or row["quote"] != evidence.quote
                        or any(row[field] != getattr(citation, field) for field in (*location, "content_hash", "metadata"))):
                    raise SourceError("evidence_changed", "Source evidence changed during generation. Ask the question again.")
