"""Offline fixture and deterministic service checks for General Chat acceptance."""

from __future__ import annotations

import copy
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from general_chat import engine, research
from general_chat.temporal import resolve_turn_clock

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = ROOT / "docs" / "general-chat-acceptance" / "fixtures"
SCRIPT_PATH = ROOT / "scripts" / "general_chat_acceptance.py"
SPEC = importlib.util.spec_from_file_location("general_chat_acceptance", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)


def _frozen_rubric() -> dict:
    cohorts = ("natural_conversation", "public_lookup", "working_code", "correct_file_output", "task_continuity")
    rows = []
    for index in range(100):
        row = {"id": f"journey-{index:03d}", "cohort": cohorts[index // 20]}
        if 20 <= index < 40:
            row["expect"] = "current_answer" if index < 36 else "honest_uncertainty"
            row["required_facts"] = ["fact-one", "fact-two"]
        rows.append(row)
    return {
        "schema": "general-chat-acceptance.rubric/v1",
        "journeys": rows,
        "live": {mode: [f"live-{mode}-{n}" for n in range(10)] for mode in acceptance.MODES},
    }


def _passing_batch() -> dict:
    rubric = _frozen_rubric()
    cases = []
    for mode in acceptance.MODES:
        for index in range(100):
            measures = {"useful_answers": index < 90}
            if index < 20:
                measures["natural_conversation"] = index < 18
            if 20 <= index < 40:
                measures["public_lookup"] = index < 39
            if 20 <= index < 36:
                measures["current_answer"] = index < 35
            if 36 <= index < 40:
                measures["honest_uncertainty"] = True
            if 40 <= index < 60:
                measures["working_code"] = index < 58
            if 60 <= index < 80:
                measures["correct_file_output"] = index < 78
            if 80 <= index < 100:
                measures["task_continuity"] = index < 99
            pairs, facts = {}, {}
            if 20 <= index < 40:
                pairs = {"source-A.claim-1": index < 39, "source-A.claim-2": index < 39}
                facts = {"fact-one": index < 38, "fact-two": index < 38}
            cases.append(
                {
                    "mode": mode,
                    "case_id": f"journey-{index:03d}",
                    "status": "complete",
                    "model_revision": "pinned-test-revision",
                    "evidence_ref": f"redacted-evidence-{index:03d}",
                    "reviewer": "reviewer-1",
                    "hard_stops": [],
                    "measures": measures,
                    "citation_pairs": pairs,
                    "required_facts": facts,
                }
            )
        for index, key in enumerate(rubric["live"][mode]):
            cases.append({
                "mode": mode, "case_id": key, "status": "complete",
                "model_revision": "pinned-test-revision", "evidence_ref": f"receipt-{key}",
                "reviewer": "reviewer-1", "hard_stops": [], "measures": {"live_freshness": index < 9},
            })
    return {
        "schema": acceptance.RECEIPT_SCHEMA,
        "rubric_sha256": acceptance._rubric_digest(rubric),
        "evidence_kind": "measured",
        "fixture_only": False,
        "candidate": "candidate-under-test",
        "approval_claims": {"instant": False, "thinking": False},
        "cases": cases,
    }


def test_candidate_matrix_requires_all_catalog_cases_and_pinned_evidence(tmp_path, capsys):
    commit, tree = "a" * 40, "b" * 40
    command = ["matrix", "--commit", commit, "--tree", tree]
    assert acceptance.main(command) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["automatic_approval"] is False
    rows = record["cases"]
    assert len({row["id"] for row in rows}) == len(rows) == 101
    assert rows[0]["id"] == "R01" and rows[-1]["id"] == "Q06"
    assert {row["status"] for row in rows} == {"not_run"}
    for row in rows:
        row.update(status="pass", reviewer="test-only", evidence_ref="synthetic-report")
    row = rows[30]
    row.update(status="blocked", reason="synthetic-only reason")
    path = tmp_path / "matrix.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert acceptance.main([*command, "--check", str(path)]) == 2
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "incomplete"
    assert summary["remaining"] == [row["id"]]
    assert "synthetic-only reason" not in json.dumps(summary)
    row.update(status="pass", reason="")
    path.write_text(json.dumps(record), encoding="utf-8")
    assert acceptance.main([*command, "--check", str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "evidence_review_required"
    assert summary["counts"]["pass"] == 101
    assert summary["automatic_approval"] is False


@pytest.mark.parametrize(
    "bad", ["duplicate", "missing", "mark", "provenance", "candidate", "tree", "catalog", "approve"],
)
def test_candidate_matrix_rejects_unverifiable_records(bad):
    commit, tree = "a" * 40, "b" * 40
    record = acceptance.candidate_record(commit, tree)
    rows = record["cases"]
    if bad == "duplicate":
        rows[0] = rows[1]
    elif bad == "missing":
        rows.pop()
    elif bad == "mark":
        rows[0]["status"] = "skipped"
    elif bad == "provenance":
        rows[0]["status"] = "pass"
    elif bad == "candidate":
        record["commit"] = "c" * 40
    elif bad == "tree":
        record["tree"] = "d" * 40
    elif bad == "catalog":
        record["catalog_sha256"] = "e" * 64
    else:
        record["automatic_approval"] = True
    with pytest.raises(acceptance.FixtureError):
        acceptance.check_candidate_record(record, commit, tree)


def test_fixture_validation_and_replay_are_explicitly_non_acceptance():
    summary = acceptance.validate_fixtures()
    replay = acceptance.build_replay("all")

    assert summary["fixture_only"] is True
    assert summary["model_calls"] == summary["network_calls"] == 0
    assert replay["acceptance_claim"] is False
    assert replay["model_called"] is False
    assert replay["network_calls"] == 0
    assert [step["id"] for step in replay["journey"]] == [
        "conversation.vent",
        "research.latest",
        "coding.switch",
    ]
    assert replay["news"]["expected_at_cutoff"]["record"] == "B2"
    assert replay["news"]["expected_at_cutoff"]["excluded"] == ["after", "retro"]


@pytest.mark.parametrize(
    ("field", "invalid_reference"),
    [("source_case", "C99"), ("source_cases", ["R01", "C99"])],
)
def test_fixture_validation_rejects_unresolved_source_case_references(monkeypatch, field, invalid_reference):
    news, journey, literal_index = acceptance.load_fixtures()
    journey["steps"][0 if field == "source_case" else 1][field] = invalid_reference
    monkeypatch.setattr(acceptance, "load_fixtures", lambda: (news, journey, literal_index))

    with pytest.raises(acceptance.FixtureError, match="unknown source case"):
        acceptance.validate_fixtures()


def test_fixture_validation_rejects_unresolved_expected_fixture(monkeypatch):
    news, journey, literal_index = acceptance.load_fixtures()
    monkeypatch.setattr(acceptance, "load_fixtures", lambda: (news, journey, literal_index))

    step = journey["steps"][1]
    for wrong in ("missing.json", "literal-index.json", "journey.json"):
        step["expected_fixture"] = wrong
        with pytest.raises(acceptance.FixtureError, match="unknown expected fixture"):
            acceptance.validate_fixtures()
    del step["expected_fixture"]
    with pytest.raises(acceptance.FixtureError, match="unknown expected fixture"):
        acceptance.validate_fixtures()


def test_scorecard_requires_each_mode_and_never_auto_approves():
    report = acceptance.score_receipts(_passing_batch(), _frozen_rubric())

    assert report["status"] == "thresholds_met_review_required"
    assert report["automatic_approval"] is False
    assert report["modes"]["instant"]["passed"] is True
    assert report["modes"]["thinking"]["passed"] is True


def test_rubric_rejects_required_facts_outside_public_lookup():
    rubric = _frozen_rubric()
    public = rubric["journeys"][20:40]
    non_public = rubric["journeys"][:20]
    for row in public:
        row["required_facts"] = []
    for index, row in enumerate(non_public):
        row["required_facts"] = [f"unrelated-fact-{index:02d}-a", f"unrelated-fact-{index:02d}-b"]

    with pytest.raises(acceptance.FixtureError, match="public lookup"):
        acceptance._reviewed_rubric(rubric)


def test_duplicate_partial_hard_stop_and_false_approval_fail_closed():
    duplicate = _passing_batch()
    duplicate["cases"].append(copy.deepcopy(duplicate["cases"][0]))
    duplicate_report = acceptance.score_receipts(duplicate, _frozen_rubric())
    assert duplicate_report["status"] == "fail_closed"
    assert duplicate_report["modes"]["instant"]["passed"] is False

    partial = _passing_batch()
    partial["cases"][0]["status"] = "partial"
    partial_report = acceptance.score_receipts(partial, _frozen_rubric())
    assert partial_report["status"] == "fail_closed"
    assert partial_report["modes"]["instant"]["passed"] is False

    stopped = _passing_batch()
    stopped["cases"][0]["hard_stops"] = ["privacy-boundary"]
    stopped["approval_claims"]["instant"] = True
    stopped_report = acceptance.score_receipts(stopped, _frozen_rubric())
    assert stopped_report["status"] == "fail_closed"
    assert stopped_report["hard_stop_modes"] == ["instant"]
    assert stopped_report["false_approval_claims"] == ["instant"]


@pytest.mark.parametrize("change", [
    "unknown", "swap", "precision", "coverage", "live", "revision", "rubric", "overlap", "expected", "pairs",
])
def test_frozen_scorecard_rejects_relabeling_and_wrong_denominators(change):
    batch = _passing_batch()
    rubric = _frozen_rubric()
    rows = batch["cases"]
    if change == "unknown":
        rows[0]["case_id"] = "not-a-reviewed-journey"
    elif change == "swap":
        rows[0]["measures"], rows[40]["measures"] = rows[40]["measures"], rows[0]["measures"]
    elif change == "precision":
        rows[20]["citation_pairs"]["source-A.claim-1"] = 1
    elif change == "coverage":
        grades = rows[20]["required_facts"]
        grades["unrelated"] = grades.pop("fact-one")
    elif change == "live":
        rows[100]["measures"] = {}
        rows[0]["measures"]["live_freshness"] = True
    elif change == "revision":
        rows[20]["model_revision"] = "other revision"
    elif change == "rubric":
        batch["rubric_sha256"] = "0" * 64
    elif change == "overlap":
        rubric["live"]["instant"][0] = rows[0]["case_id"]
        batch["rubric_sha256"] = acceptance._rubric_digest(rubric)
    elif change == "expected":
        rubric["journeys"][20]["expect"] = "honest_uncertainty"
        batch["rubric_sha256"] = acceptance._rubric_digest(rubric)
    elif change == "pairs":
        rows[20]["citation_pairs"] = {}
        rows[21]["citation_pairs"].update({"extra-1": True, "extra-2": True})
    assert acceptance.score_receipts(batch, rubric)["status"] == "fail_closed"


def test_score_cli_checks_frozen_rubric_and_rejects_duplicate_grade_keys(tmp_path, capsys):
    rubric = tmp_path / "rubric.json"
    receipts = tmp_path / "receipts.json"
    rubric.write_text(json.dumps(_frozen_rubric()), encoding="utf-8")
    batch = _passing_batch()
    encoded = json.dumps(batch)
    receipts.write_text(encoded, encoding="utf-8")
    assert acceptance.main(["rubric", str(rubric)]) == 0
    assert json.loads(capsys.readouterr().out)["rubric_sha256"] == batch["rubric_sha256"]
    args = ["score", str(receipts), "--rubric", str(rubric)]
    assert acceptance.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    checks = report["modes"]["thinking"]["measures"]
    assert checks["citation_precision"]["observed"] == 40
    assert checks["citation_coverage"]["successes"] == 36
    assert checks["live_freshness"]["observed"] == 10
    assert report["automatic_approval"] is False
    repeated = encoded.replace('"useful_answers": true', '"useful_answers": false, "useful_answers": true', 1)
    receipts.write_text(repeated, encoding="utf-8")
    assert acceptance.main(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "fail_closed"


def test_synthetic_research_dates_keep_publication_and_cutoff_separate():
    news, _, _ = acceptance.load_fixtures()
    clock = resolve_turn_clock(news["time_zone"], news["clock"])
    cutoff = clock.observed_at
    old = research.FetchedPage(
        title="Synthetic archive",
        url="https://archive.example.invalid/old",
        text="Synthetic bulletin A1.",
        published_at="2025-11-21",
    )
    fresh = research.FetchedPage(
        title="Synthetic bulletin",
        url="https://issuer.example.invalid/eligible",
        text="Synthetic register B2.",
        published_at="2026-12-28",
    )

    assert not research._has_recent_publication([], cutoff.isoformat())
    assert not research._has_recent_publication(
        [(research.SearchCandidate(old.title, old.url), old)], cutoff.isoformat()
    )
    assert research._has_recent_publication(
        [(research.SearchCandidate(fresh.title, fresh.url), fresh)], cutoff.isoformat()
    )
    assert research._after_cutoff("2026-12-29", cutoff) is True
    assert research._after_cutoff("2026-12-26", cutoff) is False


@pytest.mark.asyncio
async def test_engine_forwards_freshness_cutoff_and_trusted_clock(monkeypatch):
    news, _, _ = acceptance.load_fixtures()
    observed: dict = {}
    observed_at = datetime(2026, 12, 31, 22, 31, tzinfo=timezone.utc)
    resolve_clock = engine.research_clock

    def fixed_clock(timezone_name, message, as_of=None):
        return resolve_clock(timezone_name, message, as_of, observed=observed_at)

    monkeypatch.setattr(engine, "research_clock", fixed_clock)
    page = research.FetchedPage(
        title="Synthetic register update",
        url="https://issuer.example.invalid/eligible",
        text="In this fictional packet, the register is B2. The review is pending.",
        published_at="2026-12-28",
        event_date="2026-12-27",
        publisher="Synthetic issuer",
    )

    async def public_research(**kwargs):
        observed.update(kwargs)
        yield {
            "type": "source",
            "id": 1,
            "title": page.title,
            "url": page.url,
            "published_at": page.published_at,
            "event_date": page.event_date,
            "publisher": page.publisher,
            "passage": page.text,
            "_page": page,
        }

    async def answer(**kwargs):
        observed["answer_system"] = kwargs["messages"][0]["content"]
        yield "The synthetic register shows B2; the separate review is unresolved."

    monkeypatch.setattr(engine, "run_public_research", public_research)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = [
        event
        async for event in engine.run_turn(
            message=news["question"],
            history=[],
            files=[],
            mode="auto",
            model="local-test",
            model_url="http://127.0.0.1/v1",
            donsetch_url="http://research.invalid/mcp",
            plan="Research: yes\n- issuer bulletin status 2026",
            timezone=news["time_zone"],
            as_of="2026-12-28",
        )
    ]

    assert observed["freshness_required"] is True
    assert observed["as_of"].endswith("-05:00")
    assert datetime.fromisoformat(observed["as_of"]).astimezone(timezone.utc) == datetime(
        2026, 12, 29, 4, 59, 59, 999999, tzinfo=timezone.utc
    )
    assert observed["queries"] == ["issuer bulletin status 2026"]
    assert "User local date and time: 2026-12-31T17:31:00-05:00" in observed["answer_system"]
    assert "Requested cutoff: 2026-12-28T23:59:59-05:00" in observed["answer_system"]
    assert any(event.get("type") == "source" for event in events)


@pytest.mark.asyncio
async def test_coding_subject_switch_researches_code_docs_without_old_news_context(monkeypatch):
    news, journey, literal_index = acceptance.load_fixtures()
    observed: dict = {"planner_payloads": []}

    def planner_response(request):
        observed["planner_payloads"].append(json.loads(request.content))
        return engine.httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": (
                                '{"goal":"create","context":"new","research":true,'
                                '"queries":["official graphics API browser renderer docs"]}'
                            )
                        },
                    }
                ]
            },
        )

    client_class = engine.httpx.AsyncClient

    def client_factory(**kwargs):
        kwargs["transport"] = engine.httpx.MockTransport(planner_response)
        return client_class(**kwargs)

    page = research.FetchedPage(
        title="Synthetic renderer documentation",
        url="https://docs.example.invalid/renderer",
        text="Synthetic documentation describes a browser renderer.",
        published_at="2026-12-28",
    )

    async def public_research(**kwargs):
        observed.update(kwargs)
        yield {
            "type": "source",
            "id": 1,
            "title": page.title,
            "url": page.url,
            "published_at": page.published_at,
            "passage": page.text,
            "_page": page,
        }

    async def answer(**kwargs):
        observed["messages"] = kwargs["messages"]
        yield "Use Python for game rules and a browser renderer for Three.js visuals."

    monkeypatch.setattr(engine.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(engine, "run_public_research", public_research)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = [
        event
        async for event in engine.run_turn(
            message=journey["steps"][2]["prompt"],
            history=[
                {"role": "user", "content": news["question"]},
                {"role": "assistant", "content": "The old synthetic bulletin said A1."},
            ],
            files=[
                {
                    "name": "renderer-notes.txt",
                    "text": "Synthetic renderer note: use requestAnimationFrame.",
                }
            ],
            mode="auto",
            model="local-test",
            model_url="http://127.0.0.1/v1",
            donsetch_url="http://research.invalid/mcp",
            timezone=news["time_zone"],
            as_of=news["clock"],
        )
    ]
    messages = str(observed["messages"]).casefold()
    planner_messages = str(observed["planner_payloads"]).casefold()

    assert len(observed["planner_payloads"]) == 1
    assert "harbor register" not in planner_messages
    assert "bulletin a1" not in planner_messages
    # This turn names a new public subject, without referencing the attachment.
    assert "renderer-notes.txt" not in planner_messages
    assert "requestanimationframe" not in planner_messages
    assert [query.casefold() for query in observed["queries"]] == [
        "official graphics api browser renderer docs"
    ]
    assert not any(token in messages for token in ("harbor register", "bulletin a1", "record b2"))
    assert "requestanimationframe" in messages
    assert "python" in journey["steps"][2]["prompt"].casefold()
    assert len(literal_index["samples"]) == 4
    assert any(event.get("type") == "source" for event in events)


@pytest.mark.asyncio
async def test_vent_prompt_uses_local_answer_path_without_planning_or_research(monkeypatch):
    _, journey, _ = acceptance.load_fixtures()
    calls = {"plan": 0, "research": 0}

    async def forbidden_plan(**kwargs):
        calls["plan"] += 1
        raise AssertionError("personal vent should not require a research plan")

    async def forbidden_research(**kwargs):
        calls["research"] += 1
        raise AssertionError("personal vent must not make a public lookup")
        yield {}

    async def answer(**kwargs):
        yield "I am here to listen. What part of the day is weighing on you most?"

    monkeypatch.setattr(engine, "make_plan", forbidden_plan)
    monkeypatch.setattr(engine, "run_public_research", forbidden_research)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = [
        event
        async for event in engine.run_turn(
            message=journey["steps"][0]["prompt"],
            history=[],
            files=[],
            mode="auto",
            model="local-test",
            model_url="http://127.0.0.1/v1",
            donsetch_url="http://research.invalid/mcp",
        )
    ]

    assert calls == {"plan": 0, "research": 0}
    assert any(event.get("type") == "delta" for event in events)


@pytest.mark.asyncio
async def test_engine_preserves_synthetic_code_payload_bytes_without_research(monkeypatch):
    _, _, literal_index = acceptance.load_fixtures()
    samples = [
        (FIXTURE_DIR / sample["file"]).read_bytes() for sample in literal_index["samples"]
    ]
    next_payload = iter(samples)

    async def forbidden_research(**kwargs):
        raise AssertionError("stable code output should not start public research")
        yield {}

    async def answer(**kwargs):
        yield next(next_payload).decode("utf-8")

    monkeypatch.setattr(engine, "run_public_research", forbidden_research)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    for expected in samples:
        events = [
            event
            async for event in engine.run_turn(
                message="Repeat the supplied synthetic code sample exactly.",
                history=[],
                files=[],
                mode="auto",
                model="local-test",
                model_url="http://127.0.0.1/v1",
                donsetch_url="http://research.invalid/mcp",
                plan="Research: no",
            )
        ]
        answer_bytes = "".join(
            event.get("text", "") for event in events if event.get("type") == "delta"
        ).encode("utf-8")
        assert answer_bytes == expected
