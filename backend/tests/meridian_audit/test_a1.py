"""Frozen acceptance checks for the eval verdict surface (issue #1341).

RED at base, GREEN after the fix.

Every check below drives the REAL route (``POST /api/eval/heuristic``) or the
REAL golden-set machinery (``tests.eval.golden_schema``). The response
surface asserted here is the frozen contract the implementation must satisfy:

* ``details["claim_verdicts"]`` - list of ``{"claim": str, "verdict": str}``
  records (an optional ``"reason"`` may accompany them). ``verdict`` is
  ``"supported"`` for a supported claim and ``"unsupported"`` for a claim the
  reference does not support; a claim whose citation label does not resolve
  must carry a THIRD, distinct value.
* ``details["claims_checked"]`` - int; the support denominator (how many claims
  could actually be checked).
* ``details["support_state"]`` - str; the answer-level state. The unscored
  state must be distinct from the refused, partial and fully supported ones.
* the response body must carry an explicit lexical-overlap label, and the
  OpenAPI description of the compatibility score route must distinguish the
  lexical-overlap metrics from an independent claim-level judge.
* ``GoldenCase`` must carry ``reviewer_judgments``, ``adjudications`` and
  ``agreement_count``; an unadjudicated reviewer disagreement must not be
  promotable into the gold set.
"""

import os
import re
import sys
import types
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

for _mod in ("lancedb", "pyarrow"):
    if _mod not in sys.modules:
        try:
            __import__(_mod)
        except ImportError:
            sys.modules[_mod] = types.ModuleType(_mod)

if "lancedb.index" not in sys.modules:
    _lancedb_index = types.ModuleType("lancedb.index")
    _lancedb_index.FTS = type("FTS", (), {})
    _lancedb_index.IvfPq = type("IvfPq", (), {})
    sys.modules["lancedb.index"] = _lancedb_index

from app.api.deps import get_current_active_user, get_embedding_service  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.citation_validator import PROMPT_REFUSAL_SENTENCE  # noqa: E402

CSRF_TEST_POLICY = "naive"

#: The reference passage every AC1 variant is scored against.
INVOICE_REFERENCE = "The invoice total is USD 640."

#: A passage that names a hash WITHOUT identifying it as the default.
HASH_PASSAGE = "[S1] The release notes name xxh64 as the checksum algorithm used by the indexer."

#: A passage carrying two independently checkable facts (total and due date).
TWO_FACT_PASSAGE = "[S1] The invoice total is USD 640. The invoice is due on 15 October 2026."


class _StubEmbeddings:
    """Deterministic local vectors; the check never contacts a provider."""

    async def embed_single(self, text: str) -> List[float]:
        return [0.1] * 384

    async def embed_batch(self, texts: Any, fail_fast: bool = False):  # noqa: ANN401
        return [[0.1] * 384 for _ in texts], []


@pytest.fixture
def eval_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real /api/eval/heuristic route with evaluation enabled."""
    monkeypatch.setattr(settings, "eval_enabled", True)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_active_user,
        lambda: {
            "id": 1,
            "username": "admin",
            "role": "admin",
            "is_active": True,
            "must_change_password": 0,
        },
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_embedding_service,
        lambda: _StubEmbeddings(),
    )
    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()


def _evaluate(
    client: TestClient,
    *,
    answer: str,
    contexts: List[str],
    query: str = "What is the invoice total?",
    ground_truth: Optional[str] = None,
) -> Dict[str, Any]:
    """POST the real route and return the decoded response body."""
    payload: Dict[str, Any] = {
        "query": query,
        "answer": answer,
        "contexts": list(contexts),
    }
    if ground_truth is not None:
        payload["ground_truth"] = ground_truth
    response = client.post("/api/eval/heuristic", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


def _verdicts(body: Dict[str, Any]) -> Set[str]:
    """The set of per-claim verdicts the evaluation reported."""
    details = body.get("details")
    assert isinstance(details, dict), "the response must carry a details object"
    assert "claim_verdicts" in details, (
        "the evaluation must report per-claim verdicts under "
        "details['claim_verdicts'] (got keys: %s)" % sorted(details)
    )
    records = details["claim_verdicts"]
    assert isinstance(records, list) and records, (
        "the evaluation must report one verdict per extracted claim"
    )
    verdicts: Set[str] = set()
    for record in records:
        assert isinstance(record, dict), "each claim verdict must be an object"
        assert "verdict" in record, "each claim verdict must name its verdict"
        verdicts.add(str(record["verdict"]))
    return verdicts


def _walk_strings(value: Any):  # noqa: ANN401
    """Yield every string value nested in a decoded JSON body."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _walk_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_strings(item)


def test_a1_ac01(eval_client: TestClient) -> None:
    """A wrong number fails factual support even with identical vocabulary overlap."""
    control = _evaluate(
        eval_client,
        answer="The invoice total is USD 640.",
        contexts=[INVOICE_REFERENCE],
        ground_truth=INVOICE_REFERENCE,
    )
    control_score = control["metrics"]["faithfulness"]
    assert isinstance(control_score, (int, float)), (
        "the faithfulness metric must stay numeric for an answer with checkable claims "
        f"(got {control_score!r})"
    )
    for answer in (
        "The invoice total is USD 310.",
        "The invoice total is USD 641.",
        "The invoice total is not USD 640.",
    ):
        body = _evaluate(
            eval_client,
            answer=answer,
            contexts=[INVOICE_REFERENCE],
            ground_truth=INVOICE_REFERENCE,
        )
        score = body["metrics"]["faithfulness"]
        assert isinstance(score, (int, float)), (
            f"the faithfulness metric must stay numeric for {answer!r} (got {score!r})"
        )
        assert score < control_score, (
            f"factual support must fail for {answer!r} (score={score!r}) while the "
            f"affirmative control scores {control_score!r}"
        )


def test_a1_ac02(eval_client: TestClient) -> None:
    """A default claim over an xxh64 passage is unsupported, not a label error."""
    unsupported = _evaluate(
        eval_client,
        answer="[S1] The default hash function is xxh64.",
        contexts=[HASH_PASSAGE],
        ground_truth=HASH_PASSAGE,
    )
    supported = _evaluate(
        eval_client,
        answer="[S1] The checksum algorithm used by the indexer is xxh64.",
        contexts=[HASH_PASSAGE],
        ground_truth=HASH_PASSAGE,
    )
    invalid_label = _evaluate(
        eval_client,
        answer="[S2] The default hash function is xxh64.",
        contexts=[HASH_PASSAGE],
        ground_truth=HASH_PASSAGE,
    )

    unsupported_verdicts = _verdicts(unsupported)
    supported_verdicts = _verdicts(supported)
    invalid_label_verdicts = _verdicts(invalid_label)

    assert "unsupported" in unsupported_verdicts, (
        "a passage that only names xxh64 cannot support the claim that xxh64 is the "
        f"default (verdicts={sorted(unsupported_verdicts)})"
    )
    assert supported_verdicts == {"supported"}, (
        "a fully supported answer must be reported as supported "
        f"(verdicts={sorted(supported_verdicts)})"
    )
    assert invalid_label_verdicts != unsupported_verdicts, (
        "an invalid citation label must not be reported as an unsupported claim "
        f"(verdicts={sorted(invalid_label_verdicts)})"
    )
    assert invalid_label_verdicts != supported_verdicts, (
        "an invalid citation label must not be reported as a supported claim "
        f"(verdicts={sorted(invalid_label_verdicts)})"
    )


def test_a1_ac03(eval_client: TestClient) -> None:
    """An answer with no checkable claim is unscored, not zero-support."""
    bodies = {
        "unscored": _evaluate(
            eval_client, answer="Thank you.", contexts=[TWO_FACT_PASSAGE]
        ),
        "refused": _evaluate(
            eval_client, answer=PROMPT_REFUSAL_SENTENCE, contexts=[TWO_FACT_PASSAGE]
        ),
        "partial": _evaluate(
            eval_client,
            answer="[S1] The invoice total is USD 640. The invoice is due on 20 October 2026.",
            contexts=[TWO_FACT_PASSAGE],
        ),
        "supported": _evaluate(
            eval_client,
            answer="[S1] The invoice total is USD 640. The invoice is due on 15 October 2026.",
            contexts=[TWO_FACT_PASSAGE],
        ),
    }

    states: Dict[str, str] = {}
    for name, body in bodies.items():
        details = body.get("details")
        assert isinstance(details, dict), "the response must carry a details object"
        assert "support_state" in details, (
            f"the {name} evaluation must report a support state under "
            "details['support_state'] (got keys: %s)" % sorted(details)
        )
        assert "claims_checked" in details, (
            f"the {name} evaluation must report the support denominator under "
            "details['claims_checked'] (got keys: %s)" % sorted(details)
        )
        state = details["support_state"]
        assert isinstance(state, str) and state, (
            f"the {name} evaluation must report a non-empty support state"
        )
        states[name] = state

    assert states["unscored"] != states["refused"], (
        "an answer with no checkable claim must not be reported as a refusal "
        f"(states={states})"
    )
    assert states["unscored"] != states["partial"], (
        "an answer with no checkable claim must not be reported as partially "
        f"supported (states={states})"
    )
    assert states["unscored"] != states["supported"], (
        "an answer with no checkable claim must not be reported as fully supported "
        f"(states={states})"
    )
    assert states["partial"] != states["supported"], (
        "a partially supported answer must not be reported as fully supported "
        f"(states={states})"
    )

    assert bodies["unscored"]["details"]["claims_checked"] == 0, (
        "an answer with no checkable claim has an empty support denominator"
    )
    assert bodies["supported"]["details"]["claims_checked"] >= 1, (
        "a fully supported answer must have a non-empty support denominator"
    )


def test_a1_ac04(tmp_path: Path) -> None:
    """Both reviewer judgments survive; an unadjudicated disagreement blocks promotion."""
    from dataclasses import fields

    from tests.eval.eval_harness import GoldenCase
    from tests.eval.golden_schema import dump_cases, parse_cases, write_cases

    field_names = {field.name for field in fields(GoldenCase)}
    missing = {"reviewer_judgments", "adjudications", "agreement_count"} - field_names
    assert not missing, (
        "a golden case must carry the blinded-reviewer record "
        f"(missing: {sorted(missing)}; present: {sorted(field_names)})"
    )

    fact_total = "The invoice total is USD 640."
    fact_date = "The invoice is due on 15 October 2026."
    judgments = [
        {"reviewer": "reviewer_a", "item_id": fact_total, "judgment": "supported"},
        {"reviewer": "reviewer_b", "item_id": fact_total, "judgment": "supported"},
        {"reviewer": "reviewer_a", "item_id": fact_date, "judgment": "supported"},
        {"reviewer": "reviewer_b", "item_id": fact_date, "judgment": "unsupported"},
    ]

    def _disagreeing_case():
        return GoldenCase(
            id="a1-ac04-disagreement",
            query="What is the invoice total, and when is it due?",
            expected_facts=[fact_total, fact_date],
            reviewer_judgments=list(judgments),
            adjudications=[],
            agreement_count=1,
        )

    def _adjudicated_case():
        return GoldenCase(
            id="a1-ac04-adjudicated",
            query="What is the invoice total, and when is it due?",
            expected_facts=[fact_total, fact_date],
            reviewer_judgments=list(judgments),
            adjudications=[
                {
                    "item_id": fact_date,
                    "disagreement": (
                        "reviewer_a supported the due date; reviewer_b did not."
                    ),
                    "adjudication": "unsupported",
                }
            ],
            agreement_count=1,
        )

    def _promotion_refused() -> bool:
        """True when the gold-set promotion path refuses the unadjudicated case.

        The refusal may live in the case constructor, in the serializer, in the
        writer, or in the parser; any of them satisfies "adjudication is required
        before promotion to the gold set".
        """
        try:
            case = _disagreeing_case()
        except ValueError:
            return True
        try:
            text = dump_cases([case])
        except ValueError:
            return True
        try:
            write_cases(tmp_path / "unadjudicated.jsonl", [case])
        except ValueError:
            return True
        try:
            parse_cases(text)
        except ValueError:
            return True
        return False

    assert _promotion_refused(), (
        "a reviewer disagreement without an adjudication must not be promotable "
        "into the gold set"
    )

    restored = parse_cases(dump_cases([_adjudicated_case()]))
    assert len(restored) == 1
    case = restored[0]
    assert len(case.reviewer_judgments) == 4, (
        "the gold set must retain BOTH reviewers' judgments "
        f"(got {case.reviewer_judgments!r})"
    )
    assert {
        (entry["reviewer"], entry["item_id"], entry["judgment"])
        for entry in case.reviewer_judgments
    } == {
        ("reviewer_a", fact_total, "supported"),
        ("reviewer_b", fact_total, "supported"),
        ("reviewer_a", fact_date, "supported"),
        ("reviewer_b", fact_date, "unsupported"),
    }, (
        "the gold set must keep each reviewer's own judgment: "
        f"{case.reviewer_judgments!r}"
    )
    assert case.agreement_count == 1, (
        "the gold set must keep the reviewer agreement count "
        f"(got {case.agreement_count!r})"
    )
    assert len(case.adjudications) == 1
    assert case.adjudications[0]["item_id"] == fact_date, (
        "the gold set must keep the adjudication of the disputed item: "
        f"{case.adjudications!r}"
    )


def test_a1_ac05(eval_client: TestClient) -> None:
    """The compatibility score route labels its metrics as lexical overlap."""
    spec = app.openapi()
    operation = spec.get("paths", {}).get("/api/eval/heuristic", {}).get("post", {})
    description = str(operation.get("description", ""))
    assert "lexical" in description.lower(), (
        "the compatibility score route must describe its metrics as lexical overlap "
        f"(description={description!r})"
    )
    assert re.search(r"claim[- ]level|judge|verif|entail", description.lower()), (
        "the compatibility score route must distinguish its lexical-overlap metrics "
        "from an independent claim-level judge "
        f"(description={description!r})"
    )

    body = _evaluate(
        eval_client,
        answer="The invoice total is USD 640.",
        contexts=[INVOICE_REFERENCE],
        ground_truth=INVOICE_REFERENCE,
    )
    labels = [text for text in _walk_strings(body) if "lexical" in text.lower()]
    assert labels, (
        "the results must label the lexical-overlap metrics explicitly "
        f"(body={body!r})"
    )
