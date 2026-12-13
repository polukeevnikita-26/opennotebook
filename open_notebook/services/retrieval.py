import json
import re
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.orm import load_only

from open_notebook.models.rag import Citation, Evidence, SearchHit, SearchResult
from open_notebook.services.query import (
    DATE_NOISE, EVENT_START, UNCONFIRMED, dates, event_question, event_terms, keywords, times, word_stem, words,
)
from open_notebook.services.research import require_row
from open_notebook.sources.base import SourceError
from open_notebook.storage.database import Database, NotebookRow, SegmentRow, SourceRow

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
            AND (:page_number IS NULL OR segment.page_number = :page_number)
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

_START_MATCH = '"начало" OR "начинается" OR "состоится" OR "пройдёт" OR "пройдет" OR "starts" OR "begins" OR "takes place"'
_LOCATION = ("sequence_number", "section_title", "page_number", "timestamp_start", "timestamp_end", "sheet_name", "cell_range")
_SENTENCE = re.compile(r"\S.*?(?:[.!?](?=\s|$)|(?=\n|$))")
_QUALIFIER_MATCH = (
    '"исключен"* OR "кроме" OR "за исключением" OR "ограничен"* OR '
    '"запрещ"* OR "не допускается" OR "не применяется" OR "exception"* OR '
    '"except"* OR "unless" OR "exclud"* OR "restrict"* OR "limitation"* OR "does not apply"'
)
_QUALIFIER = re.compile(
    r"\b(?:исключени\w*|кроме|ограничени\w*|запрещ\w*|не допускается|не применяется|"
    r"exceptions?\w*|except\w*|unless|exclud\w*|restrict\w*|limitations?\w*|does not apply)\b",
    re.IGNORECASE,
)
_PAGE_REFERENCE = re.compile(
    r"\b(?:страниц(?:а|е|ы|у|ей|ах)?|стр\.?|page)\s*(?:№|#)?\s*(\d{1,4})\b"
    r"|\b(\d{1,4})(?:-?(?:й|я|ой|ей|й̆|яй))?\s+страниц(?:а|е|ы|у|ей|ах)?\b",
    re.IGNORECASE,
)


def _query_page(query: str) -> tuple[str, int | None]:
    matches = list(_PAGE_REFERENCE.finditer(query))
    if len(matches) != 1:
        return query, None
    match = matches[0]
    return (query[:match.start()] + " " + query[match.end():]).strip(), int(match.group(1) or match.group(2))


def _fuzzy_score(roots: set[str], text: str) -> float:
    """Conservative typo tolerance on bounded candidate text, not semantic matching."""
    present = {word_stem(word) for word in words(text)[:120]}
    score = float(len(roots & present))
    for root in roots - present:
        if len(root) < 5:
            continue
        if any(len(term) >= 5 and root[:3] == term[:3] and abs(len(root) - len(term)) <= 2
               and SequenceMatcher(None, root, term, autojunk=False).ratio() >= .8 for term in present):
            score += .8
    return score


def match_expression(query: str, *, all_terms: bool = False) -> str:
    groups = []
    for word in keywords(query) or list(dict.fromkeys(words(query)))[:24]:
        root = word_stem(word)
        if len(root) >= 4 and any("а" <= char <= "я" for char in word):
            groups.append(f'("{word}" OR "{root}"*)' if root != word else f'"{root}"*')
        else:
            groups.append(f'"{word}"')
    return (" AND " if all_terms else " OR ").join(dict.fromkeys(groups))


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


def segment_hit(source: SourceRow, segment: SegmentRow, offset: int = 0) -> SearchHit:
    location = {field: getattr(segment, field) for field in _LOCATION}
    address = {**location, "source_id": source.id, "source_type": source.source_type,
               "original_url": source.original_url}
    return SearchHit(excerpt=segment.text[offset:offset + 700], segment_offset=offset, citation=Citation(
        source_id=source.id, segment_id=segment.id, source_type=source.source_type,
        title=source.info.get("filename") or source.title, content_hash=source.content_hash,
        href=citation_href(address), metadata=segment.info, **location,
    ))


def _bbox(info):
    box = info.get("bbox")
    if info.get("kind") in {"heading", "line"} and box and len(box) == 4:
        return box
    return None


def _pdf_neighborhood(session, row, citation: Citation):
    box = _bbox(citation.metadata)
    if box is None or row["page_number"] is None:
        return [], []
    number = row["sequence_number"]
    nearby = list(session.scalars(select(SegmentRow).where(
        SegmentRow.source_id == row["source_id"], SegmentRow.page_number == row["page_number"],
        SegmentRow.sequence_number.between(number - 16, number + 16),
    ).order_by(SegmentRow.sequence_number)))
    column = []
    for segment in nearby:
        other = _bbox(segment.info)
        if other is None or abs(other[1] - box[1]) > 50:
            continue
        same_block = citation.metadata.get("block_index") is not None and (
            citation.metadata["block_index"] == segment.info.get("block_index")
        )
        horizontal_overlap = min(box[2], other[2]) > max(box[0], other[0])
        if horizontal_overlap and (same_block or abs(box[0] - other[0]) <= 35):
            column.append(segment)
    # Pair a short label with its nearest numerical value on the same row.
    # Refuse the pair when another label intervenes; ambiguous layouts are
    # better left separate than turned into a misleading quotation.
    anchor = next((segment for segment in nearby if segment.id == citation.segment_id), None)
    if anchor and len(anchor.text) <= 100 and re.search(r"[^\W\d_]", anchor.text) and not re.search(r"\d", anchor.text):
        middle = (box[1] + box[3]) / 2
        candidates = []
        for segment in nearby:
            other = _bbox(segment.info)
            if (other is None or other[0] < box[2] or other[0] - box[2] > 120
                    or abs((other[1] + other[3]) / 2 - middle) > 6
                    or not re.match(r"^\s*[$€£₽]?\s*\d", segment.text)):
                continue
            blocked = any(
                (other_box := _bbox(item.info)) is not None
                and box[2] < other_box[0] < other[0]
                and abs((other_box[1] + other_box[3]) / 2 - middle) <= 6
                and re.search(r"[^\W\d_]", item.text)
                for item in nearby if item.id not in {anchor.id, segment.id}
            )
            if not blocked:
                candidates.append(segment)
        if candidates:
            nearest = min(candidates, key=lambda item: _bbox(item.info)[0])
            if nearest not in column:
                column.append(nearest)
                column.sort(key=lambda item: item.sequence_number)
    return column, nearby


def _passage(parts, hit: SearchHit, *, complete: bool) -> SearchHit:
    before = [part for part in parts if part.sequence_number < hit.citation.sequence_number]
    after = [part for part in parts if part.sequence_number > hit.citation.sequence_number]
    anchor = next((part for part in parts if part.id == hit.citation.segment_id), None)
    if anchor is None:
        return hit
    window = before[-3:] + [anchor] + after[:3] if complete else before[-1:] + [anchor] + after[:1]
    excerpt = "\n".join(part.text for part in window)
    if len(window) < 2 or len(excerpt) > 600:
        return hit
    return SearchHit(excerpt=excerpt, segment_offset=0, citation=hit.citation.model_copy(
        update={"context_segment_ids": [part.id for part in window]},
    ))


def _event_context(hit: SearchHit, terms: set[str], subject: set[str], nearby: str, page_match: bool, intent: str) -> bool:
    excerpt = hit.excerpt
    # The scheduling marker and value must occur together. In PDFs only the aligned
    # passage is used as the quote. Other lines can identify the event, never its date.
    if DATE_NOISE.search(excerpt) or UNCONFIRMED.search(excerpt) or not EVENT_START.search(excerpt):
        return False
    if (intent == "date" and not dates(excerpt)) or (intent == "time" and not times(excerpt)):
        return False
    nearby_terms = event_terms(nearby)
    if not terms.intersection(nearby_terms) and (nearby_terms or not page_match):
        return False
    return subject.issubset({word_stem(word) for word in words(nearby)})


def _schedule_hits(hit: SearchHit, terms: set[str], subject: set[str], nearby: str, page_match: bool, intent: str):
    if hit.citation.source_type == "pdf":
        if _event_context(hit, terms, subject, nearby, page_match, intent):
            yield hit.model_copy(update={"event_context": True})
        return
    for sentence in _SENTENCE.finditer(hit.excerpt):
        quote = sentence.group()
        candidate = hit.model_copy(update={"excerpt": quote, "segment_offset": hit.segment_offset + sentence.start()})
        if _event_context(candidate, terms, subject, quote, False, intent):
            yield candidate.model_copy(update={"event_context": True})


class NotebookSearch:
    def __init__(self, database: Database):
        self.database = database

    def complete_context(self, notebook_id: str, max_bytes: int) -> list[SearchHit] | None:
        """Return all extracted text for one small, ready source, or fall back to search.

        Every passage remains anchored to real segments on a single page. Limits
        apply before text reaches a model, including exceptionally fragmented PDFs.
        """
        with self.database.sessions() as session:
            require_row(session, NotebookRow, notebook_id)
            sources = session.scalars(select(SourceRow).where(
                SourceRow.notebook_id == notebook_id,
            ).order_by(SourceRow.imported_at, SourceRow.id).limit(2)).all()
            if len(sources) != 1 or sources[0].processing_status != "ready":
                return None
            source = sources[0]
            segments = session.scalars(select(SegmentRow).where(
                SegmentRow.source_id == source.id,
            ).order_by(SegmentRow.sequence_number).limit(4001)).all()
            if not segments or len(segments) > 4000:
                return None
            hits = []
            group = []
            group_size = 0
            total = 0

            def flush():
                nonlocal group, group_size
                if not group:
                    return
                anchor = segment_hit(source, group[0])
                hits.append(anchor.model_copy(update={
                    "excerpt": "\n".join(segment.text for segment in group),
                    "citation": anchor.citation.model_copy(update={
                        "context_segment_ids": [segment.id for segment in group],
                    }),
                }))
                group, group_size = [], 0

            for segment in segments:
                if not segment.text.strip():
                    continue
                total += len(segment.text.encode("utf-8")) + 1
                if total > max_bytes:
                    return None
                if len(segment.text) > 1000:
                    flush()
                    for offset in range(0, len(segment.text), 700):
                        hits.append(segment_hit(source, segment, offset))
                else:
                    if group and (segment.page_number != group[-1].page_number
                                  or group_size + len(segment.text) + 1 > 1000):
                        flush()
                    group.append(segment)
                    group_size += len(segment.text) + 1
            flush()
            return hits or None

    def overview(self, notebook_id: str, limit: int) -> list[SearchHit]:
        """Sample across sources first and then across each source for overview questions."""
        with self.database.sessions() as session:
            sources = session.scalars(select(SourceRow).options(load_only(
                SourceRow.id, SourceRow.source_type, SourceRow.original_url, SourceRow.title,
                SourceRow.content_hash, SourceRow.info,
            )).where(
                SourceRow.notebook_id == notebook_id, SourceRow.processing_status == "ready",
                select(SegmentRow.id).where(SegmentRow.source_id == SourceRow.id).exists(),
            ).order_by(SourceRow.imported_at, SourceRow.id).limit(limit)).all()
            samples = []
            for source in sources:
                scope = select(SegmentRow).where(SegmentRow.source_id == source.id)
                total = session.scalar(select(func.count()).select_from(SegmentRow).where(SegmentRow.source_id == source.id))
                parts = []
                for position in dict.fromkeys((0, total // 2, total - 1)):
                    segment = session.scalar(scope.order_by(SegmentRow.sequence_number).offset(position).limit(1))
                    if segment and segment.text.strip():
                        parts.append(segment_hit(source, segment))
                samples.append(parts)
            return [parts[index] for index in range(3) for parts in samples if index < len(parts)][:limit]

    def search(self, notebook_id: str, query: str, limit: int, source_ids: list[str] | None = None,
               *, qualifiers_only: bool = False) -> SearchResult:
        search_query, requested_page = _query_page(query)
        expression = match_expression(search_query)
        with self.database.sessions() as session:
            require_row(session, NotebookRow, notebook_id)
            if not expression:
                return SearchResult(notebook_id=notebook_id, query=query, hits=[])
            params = {"notebook_id": notebook_id, "max_hits": min(max(limit * 8, 24), 128), "page_number": requested_page,
                       "all_sources": int(source_ids is None), "source_ids": source_ids or []}
            def constrained(value):
                return f"({value}) AND ({_QUALIFIER_MATCH})" if qualifiers_only else value

            rows = []
            if len(keywords(search_query)) > 1:
                rows.extend(session.execute(_MATCH, dict(params, expression=constrained(match_expression(search_query, all_terms=True)),
                                                        max_hits=min(limit * 3, 24))).mappings())
            rows.extend(session.execute(_MATCH, dict(params, expression=constrained(expression))).mappings())
            fuzzy_terms = [word for word in keywords(search_query) if 5 <= len(word) <= 30][:6]
            if fuzzy_terms:
                fuzzy_expression = " OR ".join(f'"{word[:3]}"*' for word in fuzzy_terms)
                rows.extend(session.execute(_MATCH, dict(params, expression=constrained(fuzzy_expression))).mappings())
            intent, subject = event_question(query)
            terms = event_terms(query) if intent else set()
            matched_pages = {
                (row["source_id"], row["page_number"]) for row in rows
                if row["page_number"] is not None and terms.intersection(event_terms(row["excerpt"]))
            } if intent else set()
            if intent:
                rows += list(session.execute(_MATCH, dict(params, expression=_START_MATCH)).mappings())
            roots = {word_stem(word) for word in (keywords(search_query) or list(dict.fromkeys(words(search_query)))[:24])}
            candidates = []
            seen_ids = set()
            for row in rows:
                if row["segment_id"] in seen_ids or row["segment_offset"] < 0 or not row["excerpt"].strip():
                    continue
                seen_ids.add(row["segment_id"])
                citation = Citation(**{field: row[field] for field in ("segment_id", "source_id", "source_type", "title", "content_hash", *_LOCATION)},
                                    href=citation_href(row), metadata=json.loads(row["metadata"]))
                hit = SearchHit(excerpt=row["excerpt"], segment_offset=row["segment_offset"], citation=citation)
                nearby = []
                if citation.source_type == "pdf":
                    parts, nearby = _pdf_neighborhood(session, row, citation)
                    hit = _passage(parts, hit, complete=bool(intent and EVENT_START.search(hit.excerpt)))
                context = "\n".join(part.text for part in nearby) if nearby else hit.excerpt
                page_match = (row["source_id"], row["page_number"]) in matched_pages
                scheduled = list(_schedule_hits(hit, terms, subject, context, page_match, intent)) if intent else []
                for candidate in scheduled or [hit]:
                    # Preserve FTS rank as the tie-breaker, using query coverage to demote incidental matches.
                    score = _fuzzy_score(roots, candidate.excerpt)
                    if (score or candidate.event_context) and (not qualifiers_only or _QUALIFIER.search(candidate.excerpt)):
                        candidates.append(((candidate.event_context, score), candidate))

        hits = []
        seen_passages = set()
        for _, hit in sorted(candidates, key=lambda item: item[0], reverse=True):
            key = (hit.citation.source_id, " ".join(hit.excerpt.casefold().split()))
            if key in seen_passages:
                continue
            seen_passages.add(key)
            hits.append(hit)
            if len(hits) == limit:
                break
        return SearchResult(notebook_id=notebook_id, query=query, hits=hits)

    def search_across_sources(self, notebook_id: str, query: str, limit: int) -> SearchResult:
        """Supplement global matches with independently searched, ready sources.

        Bound the number of per-source searches. Sources without a lexical match
        are not evidence and must not be added merely to fill a quota.
        """
        result = self.search(notebook_id, query, max(8, limit * 2))
        with self.database.sessions() as session:
            source_ids = list(session.scalars(select(SourceRow.id).where(
                SourceRow.notebook_id == notebook_id, SourceRow.processing_status == "ready",
            ).order_by(SourceRow.imported_at, SourceRow.id).limit(32)))
        if len(source_ids) < 2:
            return result
        represented = {hit.citation.source_id for hit in result.hits}
        additions = []
        for source_id in source_ids:
            if source_id not in represented:
                additions.extend(self.search(notebook_id, query, 2, source_ids=[source_id]).hits)
        # Preserve the best global hit, then introduce otherwise missing sources.
        return result.model_copy(update={"hits": result.hits[:1] + additions + result.hits[1:]})

    def find_qualifications(self, notebook_id: str, query: str, hits: list[SearchHit]) -> list[SearchHit]:
        """Find topic-matching limitations in the already matched sources, bounded to eight."""
        source_ids = list(dict.fromkeys(hit.citation.source_id for hit in hits))[:8]
        found = []
        for source_id in source_ids:
            found.extend(self.search(notebook_id, query, 2, source_ids=[source_id], qualifiers_only=True).hits)
        return found

    def verify_evidence(self, notebook_id: str, citations: list[Evidence]) -> None:
        """Verify the cited quote and its original page or segment after generation."""
        with self.database.sessions() as session:
            for evidence in citations:
                citation = evidence.citation
                ids = citation.context_segment_ids or [citation.segment_id]
                rows = session.execute(select(
                    SegmentRow.id, SegmentRow.text, SegmentRow.info.label("metadata"), SourceRow.content_hash,
                    *(getattr(SegmentRow, field) for field in _LOCATION),
                ).join(SourceRow, SourceRow.id == SegmentRow.source_id).where(
                    SegmentRow.id.in_(ids), SourceRow.id == citation.source_id, SourceRow.notebook_id == notebook_id,
                ).order_by(SegmentRow.sequence_number)).mappings().all()
                anchor = next((row for row in rows if row["id"] == citation.segment_id), None)
                passage = "\n".join(row["text"] for row in rows)
                start = evidence.segment_offset
                if (anchor is None or [row["id"] for row in rows] != ids
                        or any(row["page_number"] != citation.page_number for row in rows)
                        or any(anchor[field] != getattr(citation, field) for field in (*_LOCATION, "content_hash", "metadata"))
                        or start < 0 or passage[start:start + len(evidence.quote)] != evidence.quote):
                    raise SourceError("evidence_changed", "Source evidence changed during generation. Ask the question again.")
