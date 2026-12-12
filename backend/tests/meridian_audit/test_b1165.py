"""Regression coverage for Meridian audit issue #1404."""

import pytest

from app.utils.fusion import rrf_fuse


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
