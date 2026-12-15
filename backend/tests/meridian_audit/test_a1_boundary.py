"""Adversarial boundary matrix for claim support and golden promotion."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.eval_support import score_support, verdict_for_claim
from tests.eval.eval_harness import GoldenCase, load_jsonl
from tests.eval.golden_schema import parse_cases


@pytest.mark.parametrize(
    ("claim", "evidence"),
    [
        ("The default hash function defaults to xxh64.", "The release notes name xxh64 as the checksum algorithm used by the indexer."),
        ("The default hash function is xxh64.", "The release notes name xxh64 as a checksum algorithm. The default hash function is SHA256."),
        ("The default hash function is xxh64.", "The checksum algorithm is xxh64, while the default hash function is SHA256."),
        ("Invoice B totals USD 310.", "Invoice A totals USD 310 and invoice B totals USD 640."),
        ("The default hash function is xxh64.", "The config's default hash function favors SHA256 with xxh64 available."),
        ("The default hash function is xxh64.", "The default hash function is SHA256 per the config with xxh64 named only as an alternative."),
        ("The invoice total is USD 640.", "The invoice total is USD 6400."),
    ],
)
def test_adverse_relations_fail_closed(claim, evidence):
    assert verdict_for_claim(claim, [evidence]).verdict == "unsupported"


def test_inverted_assignment_positive_control():
    assert verdict_for_claim(
        "The checksum algorithm used by the indexer is xxh64.",
        ["xxh64 as the checksum algorithm used by the indexer."],
    ).verdict == "supported"


def test_invalid_citation_only_answer_is_unscored():
    verdicts, checked, state = score_support("[S2] The invoice total is USD 640.", ["The invoice total is USD 640."])
    assert checked == 0
    assert state == "unscored"
    assert verdicts[0].verdict == "unverifiable_citation"


def test_mixed_refusal_and_claim_preserves_claim_verdict():
    verdicts, checked, state = score_support(
        "This information is not available in the provided context. The invoice total is USD 640.",
        ["The invoice total is USD 640."],
    )
    assert checked == 1
    assert state == "supported"
    assert len(verdicts) == 1


def _judgments(first="supported", second="unsupported"):
    return [
        {"reviewer": "reviewer_a", "item_id": "fact", "judgment": first},
        {"reviewer": "reviewer_b", "item_id": "fact", "judgment": second},
    ]


def test_golden_reviewer_validation_matrix():
    with pytest.raises(ValueError):
        GoldenCase(
            id="dup",
            query="q",
            reviewer_judgments=_judgments() + [_judgments()[0]],
            adjudications=[{"item_id": "fact", "disagreement": "d", "adjudication": "supported"}],
        )
    with pytest.raises(ValueError):
        GoldenCase(
            id="third",
            query="q",
            reviewer_judgments=[{"reviewer": "reviewer_c", "item_id": "fact", "judgment": "supported"}],
        )
    agreed = [
        {"reviewer": "reviewer_a", "item_id": "fact", "judgment": "supported"},
        {"reviewer": "reviewer_b", "item_id": "fact", "judgment": "supported"},
    ]
    with pytest.raises(ValueError):
        GoldenCase(
            id="stale",
            query="q",
            reviewer_judgments=agreed,
            adjudications=[{"item_id": "fact", "disagreement": "d", "adjudication": "supported"}],
            agreement_count=1,
        )
    with pytest.raises(ValueError):
        GoldenCase(id="count", query="q", reviewer_judgments=agreed, agreement_count=0)
    with pytest.raises(ValueError):
        GoldenCase(
            id="bad-adjudication",
            query="q",
            reviewer_judgments=_judgments(),
            adjudications=[{"item_id": "fact", "disagreement": "d", "adjudication": "maybe"}],
        )


def test_v1_golden_record_parses_with_empty_review_defaults():
    case = parse_cases('{"schema_version":"1","id":"legacy","query":"q"}')[0]
    assert case.reviewer_judgments == []
    assert case.adjudications == []
    assert case.agreement_count is None


def test_run_eval_loader_round_trips_reviewer_fields(tmp_path: Path):
    payload = {
        "id": "reviewed",
        "query": "q",
        "reviewer_judgments": [
            {"reviewer": "reviewer_a", "item_id": "fact", "judgment": "supported"},
            {"reviewer": "reviewer_b", "item_id": "fact", "judgment": "supported"},
        ],
        "adjudications": [],
        "agreement_count": 1,
    }
    path = tmp_path / "reviewed.jsonl"
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    loaded = load_jsonl(path)[0]
    assert loaded.reviewer_judgments == payload["reviewer_judgments"]
    assert loaded.adjudications == []
    assert loaded.agreement_count == 1


def test_mutation_after_construction_cannot_reach_the_gold_set():
    # IR-2 regression: the records are mutable, so the promotion gate must
    # re-run at serialization time - a case that was valid when constructed
    # but mutated into an unadjudicated disagreement cannot be written.
    case = GoldenCase(
        id="mutated",
        query="q",
        reviewer_judgments=[
            {"reviewer": "reviewer_a", "item_id": "fact", "judgment": "supported"},
            {"reviewer": "reviewer_b", "item_id": "fact", "judgment": "supported"},
        ],
    )
    case.reviewer_judgments.append(
        {"reviewer": "reviewer_b", "item_id": "fact2", "judgment": "unsupported"}
    )
    case.reviewer_judgments.append(
        {"reviewer": "reviewer_a", "item_id": "fact2", "judgment": "supported"}
    )
    from tests.eval.golden_schema import dump_cases

    with pytest.raises(ValueError):
        dump_cases([case])
