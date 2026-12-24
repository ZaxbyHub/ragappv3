"""KMS retrieval service for RAG-first evidence lookup.

Queries user-curated ``kms_entries`` via the ``kms_entries_fts`` full-text index
and returns ranked ``KMSEvidence`` records for injection into the RAG prompt as
``[K#]`` citations — the user-curated counterpart to the AI-extracted ``[W#]``
wiki evidence.

Key design decisions:
- Vault-scoped: ``vault_id=None`` returns ``[]`` immediately (no cross-vault leak).
- Gated by ``settings.kms_enabled`` so the master switch also turns off retrieval.
- Only ``draft`` and ``published`` entries are retrieved; ``archived`` entries are
  explicitly excluded. (Document-sourced entries default to ``draft``, so drafts
  must be eligible for the on-ingest pipeline to surface anything by default.)
- FTS5 operators are sanitized to prefix-matched alnum tokens to avoid
  ``OperationalError`` on punctuation-heavy natural-language queries.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import unicodedata
from dataclasses import dataclass
from itertools import combinations
from typing import Any, List, Optional

from app.config import settings
from app.services.document_retrieval import superseded_file_ids_for
from app.services.fts_query import (
    FTS_SNIPPET_MAX_COLUMN_BYTES,
    build_kms_fts_query,
)
from app.services.store_utils import DualPoolMixin

logger = logging.getLogger(__name__)

# Leading characters of the body used as the prompt/card excerpt.
_EXCERPT_CHARS = 600
# Maximum FTS candidates pulled per query.
_FTS_LIMIT = 8
# Token window for FTS5 snippet() excerpts (match-centered evidence, C22).
_SNIPPET_TOKENS = 24

# Both arms select the same bounded projection. The fallback first chooses
# eight ranked rows using the quorum expression, then runs snippet() on a
# simple OR of unique terms. Repeating phrases across quorum pairs makes the
# snippet cost grow sharply on dense indexed bodies.
_STRICT_QUERY = """
    SELECT
    e.id, e.slug, e.title, e.summary, e.tags_json, e.status, e.source_type, e.file_id,
    substr(e.body, 1, ?) AS body_head,
    CASE WHEN length(CAST(e.summary AS BLOB)) <= ?
         THEN snippet(kms_entries_fts, 1, '<mark>', '</mark>', '…', ?)
    END AS summary_snippet,
    CASE WHEN length(CAST(e.body AS BLOB)) <= ?
         THEN snippet(kms_entries_fts, 2, '<mark>', '</mark>', '…', ?)
    END AS body_snippet
    FROM kms_entries_fts
    JOIN kms_entries e ON kms_entries_fts.rowid = e.id
    WHERE kms_entries_fts MATCH ?
      AND e.vault_id = ?
      AND e.status IN ('draft', 'published')
      /* FILE_VISIBILITY */
    ORDER BY rank
    LIMIT ?
"""

_QUORUM_QUERY = """
    WITH eligible AS MATERIALIZED (
        SELECT e.id, rank AS match_rank
        FROM kms_entries_fts
        JOIN kms_entries e ON kms_entries_fts.rowid = e.id
        WHERE kms_entries_fts MATCH ?
          AND e.vault_id = ?
          AND e.status IN ('draft', 'published')
          /* FILE_VISIBILITY */
        ORDER BY rank
        LIMIT ?
    )
    SELECT
    e.id, e.slug, e.title, e.summary, e.tags_json, e.status, e.source_type, e.file_id,
    substr(e.body, 1, ?) AS body_head,
    CASE WHEN length(CAST(e.summary AS BLOB)) <= ?
         THEN snippet(kms_entries_fts, 1, '<mark>', '</mark>', '…', ?)
    END AS summary_snippet,
    CASE WHEN length(CAST(e.body AS BLOB)) <= ?
         THEN snippet(kms_entries_fts, 2, '<mark>', '</mark>', '…', ?)
    END AS body_snippet
    FROM eligible
    JOIN kms_entries e ON e.id = eligible.id
    CROSS JOIN kms_entries_fts
    WHERE kms_entries_fts.rowid = eligible.id
      AND kms_entries_fts MATCH ?
    ORDER BY eligible.match_rank, eligible.id
"""

_EXCERPT_PARAMS = (
    _EXCERPT_CHARS,
    FTS_SNIPPET_MAX_COLUMN_BYTES,
    _SNIPPET_TOKENS,
    FTS_SNIPPET_MAX_COLUMN_BYTES,
    _SNIPPET_TOKENS,
)


def _quorum_term_key(term: str) -> str:
    """Conservatively group prefixes the FTS index can match to the same token."""
    folded = unicodedata.normalize("NFD", term.casefold())
    without_marks = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(part for part in without_marks.split("_") if part)


def _build_kms_quorum_fts_query(fts_query: str) -> str:
    """Return an OR of independent two-term match groups over capped terms."""
    terms = tuple(dict.fromkeys(fts_query.split()))
    if len(terms) <= 2:
        return ""

    # Terms already contain safe FTS prefix syntax. Keep the original spelling
    # in MATCH. Short prefixes stay eligible for strict search, where another
    # required term constrains them, but cannot count as relaxed votes.
    keys = {term: _quorum_term_key(term[:-1]) for term in terms}
    return " OR ".join(
        f"({first} AND {second})"
        for first, second in combinations(terms, 2)
        if len(keys[first]) >= 2
        and len(keys[second]) >= 2
        and not keys[first].startswith(keys[second])
        and not keys[second].startswith(keys[first])
    )


def _strip_marks(snippet: str) -> str:
    """Remove the ``<mark>``/``</mark>`` highlight tags from an FTS5 snippet.

    KMS evidence excerpts feed the RAG prompt and citation hashing as plain
    text (unlike the documents search API, whose marked excerpts the frontend
    renders), so the tags are dropped while the match-centered window stays.
    """
    return snippet.replace("<mark>", "").replace("</mark>", "")


@dataclass
class KMSEvidence:
    """Evidence record returned by KMSRetrievalService.retrieve()."""

    label_placeholder: str  # "K1", "K2", … — assigned after ranking
    entry_id: int
    slug: str
    title: str
    summary: str
    excerpt: str
    tags: List[str]
    status: str
    source_type: str
    file_id: Optional[int]
    score: float
    score_type: str  # kms_fts

    def to_dict(self) -> dict:
        return {
            "id": f"k_{self.entry_id}",
            "kms_label": self.label_placeholder,
            "entry_id": self.entry_id,
            "slug": self.slug,
            "title": self.title,
            "summary": self.summary,
            "excerpt": self.excerpt,
            "tags": self.tags,
            "status": self.status,
            "source_type": self.source_type,
            "file_id": self.file_id,
            "score": self.score,
            "score_type": self.score_type,
        }


class KMSRetrievalService(DualPoolMixin):
    """Retrieves KMS evidence for RAG queries.

    Takes a connection pool. Supports both pool interfaces in this codebase:
    the production ``SQLiteConnectionPool`` (``get_connection``/
    ``release_connection``) and the lightweight test pools (``get``/``put``)
    via the shared :class:`DualPoolMixin` (F3-4).
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def retrieve(
        self,
        query: str,
        vault_id: Optional[int],
        *,
        allowed_file_ids: set[str] | None = None,
    ) -> List[KMSEvidence]:
        """Return ranked KMSEvidence for the query.

        Returns ``[]`` immediately when ``vault_id`` is None or KMS is disabled.
        """
        if vault_id is None or not settings.kms_enabled:
            return []

        fts_query = build_kms_fts_query(query)
        if not fts_query:
            return []

        conn = self._acquire()
        try:
            superseded_file_ids = superseded_file_ids_for(conn, vault_id)
            return self._retrieve_sync(
                conn,
                fts_query,
                vault_id,
                allowed_file_ids=allowed_file_ids,
                superseded_file_ids=superseded_file_ids,
            )
        except Exception as exc:  # pragma: no cover — defensive
            logger.warning("KMS retrieval failed: %s", exc, exc_info=True)
            return []
        finally:
            self._release(conn)

    def _query_rows(
        self,
        conn: sqlite3.Connection,
        fts_query: str,
        vault_id: int,
        *,
        quorum_query: str = "",
        allowed_file_ids: set[str] | None = None,
        superseded_file_ids: set[str] | None = None,
    ) -> list[sqlite3.Row]:
        """Run one ranked read under the same vault, status and snippet bounds."""
        hidden = superseded_file_ids or set()
        visibility_sql = ""
        visibility_params = ()
        if allowed_file_ids is not None:
            visible_ids = sorted(allowed_file_ids - hidden)
            if not visible_ids:
                return []
            visibility_sql = (
                "AND e.source_type = 'document' "
                "AND CAST(e.file_id AS TEXT) IN (SELECT value FROM json_each(?))"
            )
            visibility_params = (json.dumps(visible_ids),)
        elif hidden:
            visibility_sql = (
                "AND (e.source_type <> 'document' OR e.file_id IS NULL OR "
                "CAST(e.file_id AS TEXT) NOT IN (SELECT value FROM json_each(?)))"
            )
            visibility_params = (json.dumps(sorted(hidden)),)
        # Issue #1002: byte length still measures oversized columns containing
        # NULs. Skip those snippets and use the summary or bounded body prefix.
        if not quorum_query:
            query = _STRICT_QUERY.replace("/* FILE_VISIBILITY */", visibility_sql)
            return conn.execute(
                query,
                (
                    *_EXCERPT_PARAMS,
                    fts_query,
                    vault_id,
                    *visibility_params,
                    _FTS_LIMIT,
                ),
            ).fetchall()

        excerpt_query = " OR ".join(dict.fromkeys(fts_query.split()))
        query = _QUORUM_QUERY.replace("/* FILE_VISIBILITY */", visibility_sql)
        return conn.execute(
            query,
            (
                quorum_query,
                vault_id,
                *visibility_params,
                _FTS_LIMIT,
                *_EXCERPT_PARAMS,
                excerpt_query,
            ),
        ).fetchall()

    def _retrieve_sync(
        self,
        conn: sqlite3.Connection,
        fts_query: str,
        vault_id: int,
        *,
        allowed_file_ids: set[str] | None = None,
        superseded_file_ids: set[str] | None = None,
    ) -> List[KMSEvidence]:
        try:
            rows = self._query_rows(
                conn,
                fts_query,
                vault_id,
                allowed_file_ids=allowed_file_ids,
                superseded_file_ids=superseded_file_ids,
            )
        except sqlite3.OperationalError as exc:
            logger.debug("KMS FTS search error (query=%r): %s", fts_query, exc)
            return []

        if not rows:
            fallback_query = _build_kms_quorum_fts_query(fts_query)
            if not fallback_query:
                return []
            try:
                rows = self._query_rows(
                    conn,
                    fts_query,
                    vault_id,
                    quorum_query=fallback_query,
                    allowed_file_ids=allowed_file_ids,
                    superseded_file_ids=superseded_file_ids,
                )
            except sqlite3.OperationalError:
                logger.debug("KMS FTS fallback search failed", exc_info=True)
                return []

        results: List[KMSEvidence] = []
        for i, row in enumerate(rows):
            d = dict(row)
            try:
                tags = json.loads(d.get("tags_json") or "[]")
                if not isinstance(tags, list):
                    tags = []
            except (json.JSONDecodeError, TypeError):
                tags = []
            body = d.get("body_head") or ""
            summary = d.get("summary") or ""
            # C22 (SEARCH-001, issue #515): match-centered evidence excerpts.
            # snippet() windows the column around the FTS match, so a term
            # beyond the first _EXCERPT_CHARS of the body (or inside a summary
            # that was shadowed by the old summary-first rule) still shows up.
            # A snippet only contains '<mark>' when its column matched; the
            # summary is used only when IT matched, and the legacy
            # summary-or-body-head fallback survives solely for rows where no
            # snippet carries a mark. The highlight tags are stripped: unlike
            # the documents search API (whose <mark> excerpts are rendered by
            # the frontend), this excerpt becomes the RAG
            # RetrievedSource.passage — plain text for the prompt and citation
            # hashing.
            summary_snippet = d.get("summary_snippet") or ""
            body_snippet = d.get("body_snippet") or ""
            if "<mark>" in summary_snippet:
                excerpt = _strip_marks(summary_snippet)
            elif "<mark>" in body_snippet:
                excerpt = _strip_marks(body_snippet)
            else:
                excerpt = summary or body[:_EXCERPT_CHARS]
            results.append(
                KMSEvidence(
                    label_placeholder=f"K{i + 1}",
                    entry_id=d["id"],
                    slug=d.get("slug") or "",
                    title=d.get("title") or "",
                    summary=summary,
                    excerpt=excerpt,
                    tags=tags,
                    status=d.get("status") or "draft",
                    source_type=d.get("source_type") or "manual",
                    file_id=d.get("file_id"),
                    score=max(0.1, 0.7 - i * 0.05),
                    score_type="kms_fts",
                )
            )
        return results


__all__ = ["KMSEvidence", "KMSRetrievalService", "build_kms_fts_query"]
