"""Current-source eligibility for compiled wiki pages."""

import json

from app.services.document_retrieval import superseded_file_ids_for

# A compiled page can have explicit file attachments, claim provenance, or
# both. Independent non-document claim sources contribute a NULL file marker.
_PAGE_SOURCES = """
    SELECT file_id FROM wiki_page_files
    WHERE page_id = p.id AND vault_id = p.vault_id
    UNION ALL
    SELECT CASE WHEN s.source_kind = 'document' THEN s.file_id END
    FROM wiki_claims AS c
    JOIN wiki_claim_sources AS s ON s.claim_id = c.id
    WHERE c.page_id = p.id AND c.vault_id = p.vault_id
      AND (c.status IS NULL OR c.status = 'active')
"""


def wiki_claim_source_visibility(
    alias: str,
    allowed_file_ids: set[str] | None,
    superseded_file_ids: set[str],
) -> tuple[str, list[str]]:
    """Return a source-row predicate that keeps independent wiki support."""
    if allowed_file_ids is None:
        if not superseded_file_ids:
            return "1=1", []
        return (
            f"({alias}.source_kind <> 'document' OR {alias}.file_id IS NULL OR "  # nosec B608 - Callers supply fixed SQL aliases. File IDs are bound.
            f"CAST({alias}.file_id AS TEXT) NOT IN "
            "(SELECT value FROM json_each(?)))",
            [json.dumps(sorted(superseded_file_ids))],
        )

    visible_file_ids = sorted(
        {str(file_id) for file_id in allowed_file_ids} - superseded_file_ids
    )
    if not visible_file_ids:
        return "0=1", []
    return (
        f"({alias}.source_kind = 'document' AND {alias}.file_id IS NOT NULL AND "  # nosec B608 - Callers supply fixed SQL aliases. File IDs are bound.
        f"CAST({alias}.file_id AS TEXT) IN (SELECT value FROM json_each(?)))",
        [json.dumps(visible_file_ids)],
    )


def wiki_claim_visibility(
    superseded_file_ids: set[str],
    allowed_file_ids: set[str] | None = None,
) -> tuple[str, list[str]]:
    """Keep unscoped independent support or scoped selected-file support."""
    if allowed_file_ids is None and not superseded_file_ids:
        return "1=1", []
    source_predicate, params = wiki_claim_source_visibility(
        "claim_source", allowed_file_ids, superseded_file_ids
    )
    has_eligible_source = (
        "EXISTS (SELECT 1 FROM wiki_claim_sources AS claim_source "  # nosec B608 - Only the internal claim source predicate is interpolated.
        f"WHERE claim_source.claim_id = c.id AND {source_predicate})"
    )
    if allowed_file_ids is not None:
        return has_eligible_source, params
    # Unscoped reads retain curator-created and legacy claims without
    # provenance. Claims with source links need at least one eligible source.
    return (
        "(NOT EXISTS (SELECT 1 FROM wiki_claim_sources AS any_source "  # nosec B608 - Only the internal claim visibility predicate is interpolated.
        f"WHERE any_source.claim_id = c.id) OR {has_eligible_source})",
        params,
    )


def wiki_page_visibility(
    hidden_file_ids: set[str], allowed_file_ids: set[str] | None = None
) -> tuple[str, tuple[str, ...]]:
    """Build a bound eligibility expression for the outer Wiki page alias p."""
    if allowed_file_ids is not None:
        visible = allowed_file_ids - hidden_file_ids
        if not visible:
            return "0", ()
        return (
            # The page source subquery is a module constant. File IDs are bound.
            "EXISTS ( "  # nosec B608
            f"SELECT 1 FROM ({_PAGE_SOURCES}) "
            "WHERE CAST(file_id AS TEXT) IN (SELECT value FROM json_each(?)) "
            ")",
            (json.dumps(sorted(visible)),),
        )
    if not hidden_file_ids:
        return "1", ()
    return (
        # The page source subquery is a module constant. File IDs are bound.
        "COALESCE(( "  # nosec B608
        "SELECT MAX( "
        "file_id IS NULL OR "
        "CAST(file_id AS TEXT) NOT IN (SELECT value FROM json_each(?)) "
        f") FROM ({_PAGE_SOURCES}) "
        "), 1)",
        (json.dumps(sorted(hidden_file_ids)),),
    )


def is_wiki_page_current(conn, vault_id: int, page_id: int) -> bool:
    """Check the page's current eligibility independently of its stored state."""
    hidden = superseded_file_ids_for(conn, vault_id)
    if not hidden:
        return True
    visible, params = wiki_page_visibility(hidden)
    return conn.execute(
        f"SELECT 1 FROM wiki_pages AS p WHERE p.id = ? AND p.vault_id = ? AND {visible}",  # nosec B608 - Fixed page visibility predicate. All values are bound.
        (page_id, vault_id, *params),
    ).fetchone() is not None
