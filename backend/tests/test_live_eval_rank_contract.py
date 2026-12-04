"""Regression checks for live evaluation depth and file-level nDCG."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def live_eval_client(monkeypatch, tmp_path):
    from app.api.deps import get_current_active_user, get_rag_engine
    from app.config import settings
    from app.main import app

    engine = MagicMock(spec=["query_retrieve_only"])
    engine.query_retrieve_only = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_rag_engine, lambda: engine)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_active_user,
        lambda: {
            "id": 1,
            "username": "eval-admin",
            "role": "admin",
            "is_active": True,
            "must_change_password": False,
        },
    )
    monkeypatch.setattr(settings, "eval_enabled", True, raising=False)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return TestClient(app), engine, tmp_path


def _benchmark_item(query_id: str, query: str = "rank these sources") -> dict:
    return {
        "id": query_id,
        "query": query,
        "relevant_ids": ["A", "B"],
    }


def test_live_eval_reports_requested_and_effective_depth_and_persists_metric_version(
    live_eval_client,
):
    client, engine, data_dir = live_eval_client
    engine.query_retrieve_only.return_value = ["A"]

    response = client.post(
        "/api/eval/live",
        json={"benchmark": [_benchmark_item("short")], "top_k": 200},
    )

    assert response.status_code == 200, response.text
    returned = response.json()
    assert returned["top_k"] == 200
    assert returned["metric_version"] == "file-rank-v2"
    query = returned["query_metrics"][0]
    assert query["effective_top_k"] == 1
    assert query["ndcg_at_k"] == pytest.approx(0.613147193, abs=1e-6)
    engine.query_retrieve_only.assert_awaited_once_with(
        query="rank these sources",
        vault_id=None,
        top_k=200,
    )

    records = [
        json.loads(line)
        for line in (Path(data_dir) / "eval-runs" / "runs.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert len(records) == 1
    assert records[0]["top_k"] == returned["top_k"]
    assert records[0]["metric_version"] == returned["metric_version"]
    assert records[0]["query_metrics"][0]["effective_top_k"] == 1


def test_live_eval_ndcg_credits_each_file_once_without_shifting_rank_slots(
    live_eval_client,
):
    client, engine, _ = live_eval_client
    engine.query_retrieve_only = AsyncMock(
        side_effect=[
            ["A", "A", "B"],
            ["A", "B", "A"],
        ]
    )

    response = client.post(
        "/api/eval/live",
        json={
            "benchmark": [
                _benchmark_item("duplicate-first"),
                _benchmark_item("distinct-first"),
            ],
            "top_k": 2,
        },
    )

    assert response.status_code == 200, response.text
    query_metrics = {
        row["query_id"]: row for row in response.json()["query_metrics"]
    }
    assert query_metrics["duplicate-first"]["ndcg_at_k"] == pytest.approx(
        0.613147193, abs=1e-6
    )
    assert query_metrics["distinct-first"]["ndcg_at_k"] == pytest.approx(1.0)
