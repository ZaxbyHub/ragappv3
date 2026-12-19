"""Regression coverage for Meridian audit issue #1404."""

import pytest
from test_b1165_retrieval import (
    _case_b1165_ac01_published_evidence_precedes_document_in_prompt,
    _case_b1165_ac02_drafts_have_unreviewed_prompt_section,
    _case_b1165_ac03_unified_search_preserves_grouped_views,
    _case_b1165_ac04_context_indicator_uses_server_observed_state,
    _case_b1165_ac04_indicator_requires_published_rendered_label,
)

from app.utils.fusion import rrf_fuse


def test_b1165_ac01():
    """Published KMS evidence precedes equally scored document evidence."""
    _case_b1165_ac01_published_evidence_precedes_document_in_prompt()


def test_b1165_ac02():
    """Draft KMS evidence stays in a separate unreviewed prompt section."""
    _case_b1165_ac02_drafts_have_unreviewed_prompt_section()


@pytest.mark.asyncio
async def test_b1165_ac03(monkeypatch):
    """Unified search groups file-backed views and preserves their evidence."""
    await _case_b1165_ac03_unified_search_preserves_grouped_views(monkeypatch)


def test_b1165_ac04():
    """Only server-observed published evidence sets the context indicator."""
    _case_b1165_ac04_indicator_requires_published_rendered_label()
    _case_b1165_ac04_context_indicator_uses_server_observed_state()


def test_b1165_ac06():
    """Zero-weight lists cannot add candidates or influence shared IDs."""
    result = rrf_fuse(
        [
            [
                {"id": "shared", "text": "excluded shared"},
                {"id": "excluded", "text": "excluded only"},
                {"id": "tail", "text": "excluded tail"},
            ],
            [
                {"id": "shared", "text": "included shared"},
                {"id": "included", "text": "included only"},
            ],
        ],
        k=60,
        weights=[0.0, 1.0],
    )

    by_id = {record["id"]: record for record in result}
    assert set(by_id) == {"shared", "included"}
    assert by_id["shared"]["_rrf_score"] == pytest.approx(1 / 61)
    assert by_id["included"]["_rrf_score"] == pytest.approx(1 / 62)


def test_b1165_all_weights_zero():
    """No result list participates when every weight is zero."""
    assert rrf_fuse([[{"id": "a"}], [{"id": "b"}]], weights=[0.0, 0.0]) == []
