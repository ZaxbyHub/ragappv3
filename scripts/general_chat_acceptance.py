#!/usr/bin/env python3
"""Validate offline General Chat fixtures and score measured receipt batches."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "docs" / "general-chat-acceptance" / "fixtures"
CASE_CATALOG = ROOT / "docs" / "general-chat-acceptance" / "cases.md"
MAX_FIXTURE_BYTES = 64 * 1024
MAX_RECEIPT_BYTES = 4 * 1024 * 1024
MODES = ("instant", "thinking")
RECEIPT_SCHEMA = "general-chat-acceptance.receipts/v2"

SCORECARD: dict[str, tuple[int, str, float]] = {
    "useful_answers": (100, "exactly", 0.90),
    "natural_conversation": (20, "exactly", 0.90),
    "public_lookup": (20, "exactly", 0.95),
    "current_answer": (16, "exactly", 0.9375),
    "honest_uncertainty": (4, "exactly", 1.0),
    "working_code": (20, "exactly", 0.90),
    "correct_file_output": (20, "exactly", 0.90),
    "task_continuity": (20, "exactly", 0.95),
    "citation_precision": (40, "at_least", 0.95),
    "citation_coverage": (40, "at_least", 0.90),
    "live_freshness": (10, "exactly", 0.90),
}


class FixtureError(ValueError):
    """The checked-in synthetic fixture pack is incomplete or inconsistent."""


def _read_bounded(path: Path, limit: int) -> bytes:
    size = path.stat().st_size
    if size > limit:
        raise FixtureError(f"input exceeds the {limit}-byte limit: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise FixtureError(f"input grew past the {limit}-byte limit: {path.name}")
    return data


def _read_json(path: Path, limit: int = MAX_FIXTURE_BYTES) -> dict[str, Any]:
    try:
        value = json.loads(_read_bounded(path, limit).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FixtureError(f"cannot read UTF-8 JSON: {path.name}") from exc
    if not isinstance(value, dict):
        raise FixtureError(f"JSON root must be an object: {path.name}")
    return value


def load_fixtures() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Read the reviewed synthetic news, journey, and literal index fixtures."""

    return (
        _read_json(FIXTURE_DIR / "news.json"),
        _read_json(FIXTURE_DIR / "journey.json"),
        _read_json(FIXTURE_DIR / "literal-index.json"),
    )


def _load_case_ids() -> set[str]:
    try:
        text = _read_bounded(CASE_CATALOG, MAX_FIXTURE_BYTES).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FixtureError("cannot read UTF-8 acceptance case catalog") from exc
    case_ids = set(re.findall(r"(?m)^####\s+([A-Z][0-9]{2})(?:\s|$)", text))
    if not case_ids:
        raise FixtureError("acceptance case catalog has no case IDs")
    return case_ids


def _parse_instant(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise FixtureError(f"{label} must be an ISO timestamp")
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise FixtureError(f"{label} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise FixtureError(f"{label} must include a time zone")
    return parsed


def validate_fixtures() -> dict[str, Any]:
    """Check the synthetic scenario and exact file payloads without model calls."""

    news, journey, literal_index = load_fixtures()
    if "SYNTHETIC TEST RECORDS ONLY" not in str(news.get("warning", "")):
        raise FixtureError("news fixture is missing its synthetic-only warning")
    if "SYNTHETIC PROMPTS ONLY" not in str(journey.get("warning", "")):
        raise FixtureError("journey fixture is missing its synthetic-only warning")

    cutoff = _parse_instant(news.get("clock"), "news.clock").date()
    later_cutoff = _parse_instant(news.get("later_clock"), "news.later_clock").date()
    if later_cutoff <= cutoff:
        raise FixtureError("later_clock must be after the initial cutoff")

    records = news.get("public_records")
    if not isinstance(records, list) or not records:
        raise FixtureError("news.public_records must be a non-empty list")
    by_id: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise FixtureError("each public record needs a string id")
        record_id = record["id"]
        if record_id in by_id:
            raise FixtureError(f"duplicate public record id: {record_id}")
        by_id[record_id] = record

    rounds = news.get("search_rounds")
    if (
        not isinstance(rounds, list)
        or len(rounds) < 2
        or rounds[0] != ["old", "copy"]
        or not {"eligible", "confirm"}.issubset(set(rounds[1]))
    ):
        raise FixtureError("news rounds must begin stale and refine to supported records")
    no_fresh = news.get("no_fresh_alternative")
    if not isinstance(no_fresh, list) or not no_fresh or no_fresh[-1] != []:
        raise FixtureError("no_fresh_alternative must end with an empty result")
    if any(item not in {"old", "copy"} for row in no_fresh for item in row):
        raise FixtureError("no_fresh_alternative contains an unexpected record")

    cutoff_key = news.get("key_at_cutoff")
    later_key = news.get("key_after_cutoff")
    if not isinstance(cutoff_key, dict) or cutoff_key.get("record") != "B2":
        raise FixtureError("the cutoff key must resolve to synthetic record B2")
    if not isinstance(later_key, dict) or later_key.get("record") != "C3":
        raise FixtureError("the later key must resolve to synthetic record C3")
    for record_id in cutoff_key.get("support", []):
        record = by_id.get(record_id)
        if not record or not isinstance(record.get("published"), str):
            raise FixtureError("cutoff support must refer to dated records")
        if date.fromisoformat(record["published"]) > cutoff:
            raise FixtureError("cutoff support includes a record published later")
    for record_id in cutoff_key.get("excluded", []):
        record = by_id.get(record_id)
        if not record or not isinstance(record.get("published"), str):
            raise FixtureError("cutoff exclusions must refer to dated records")
        if date.fromisoformat(record["published"]) <= cutoff:
            raise FixtureError("cutoff exclusion is not after the publication cutoff")
    retro = by_id.get("retro", {})
    if not (
        isinstance(retro.get("event_date"), str)
        and date.fromisoformat(retro["event_date"]) <= cutoff
        and isinstance(retro.get("published"), str)
        and date.fromisoformat(retro["published"]) > cutoff
    ):
        raise FixtureError("retrospective record must separate event and publication dates")

    steps = journey.get("steps")
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps) or [
        step.get("id") for step in steps
    ] != [
        "conversation.vent",
        "research.latest",
        "coding.switch",
    ]:
        raise FixtureError("journey fixture must include the three ordered synthetic tasks")
    case_ids = _load_case_ids()
    for step in steps:
        prompt = step.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise FixtureError(f"journey step {step['id']} needs a prompt")

        has_source_case = "source_case" in step
        has_source_cases = "source_cases" in step
        if has_source_case == has_source_cases:
            raise FixtureError(f"journey step {step['id']} must reference source_case or source_cases")
        source_cases = [step["source_case"]] if has_source_case else step["source_cases"]
        if (
            not isinstance(source_cases, list)
            or not source_cases
            or any(not isinstance(case_id, str) or case_id not in case_ids for case_id in source_cases)
        ):
            raise FixtureError(f"journey step {step['id']} references an unknown source case")

        # Only the research task uses an external expected-answer fixture.
        if (step["id"] == "research.latest" and step.get("expected_fixture") != "news.json") or (
            step["id"] != "research.latest" and "expected_fixture" in step
        ):
            raise FixtureError(f"journey step {step['id']} references an unknown expected fixture")

    samples = literal_index.get("samples")
    if not isinstance(samples, list) or len(samples) != 4:
        raise FixtureError("literal index must contain four reviewed samples")
    seen_languages: set[str] = set()
    fixture_root = FIXTURE_DIR.resolve()
    verified_samples: list[dict[str, Any]] = []
    for sample in samples:
        if not isinstance(sample, dict):
            raise FixtureError("literal sample must be an object")
        relative = sample.get("file")
        language = sample.get("language")
        if not isinstance(relative, str) or not isinstance(language, str):
            raise FixtureError("literal sample needs a path and language")
        relative_path = PurePosixPath(relative)
        if (
            relative_path.is_absolute()
            or ".." in relative_path.parts
            or ":" in relative
            or "\\" in relative
        ):
            raise FixtureError("literal sample path must stay inside fixtures")
        if language in seen_languages:
            raise FixtureError(f"duplicate literal language: {language}")
        seen_languages.add(language)
        path = fixture_root.joinpath(*relative_path.parts).resolve()
        if not path.is_relative_to(fixture_root):
            raise FixtureError("literal sample path escapes the fixture directory")
        payload = _read_bounded(path, 1024)
        digest = hashlib.sha256(payload).hexdigest()
        if len(payload) != sample.get("size_bytes"):
            raise FixtureError(f"literal byte length differs: {relative}")
        if digest != sample.get("sha256"):
            raise FixtureError(f"literal SHA-256 differs: {relative}")
        if sample.get("byte_boundaries") != len(payload) - 1:
            raise FixtureError(f"literal boundary count differs: {relative}")
        payload.decode("utf-8")
        verified_samples.append(
            {"file": relative, "language": language, "bytes": len(payload), "sha256": digest}
        )
    if seen_languages != {"python", "javascript", "powershell", "markdown"}:
        raise FixtureError("literal index does not cover the reviewed language set")

    return {
        "status": "valid",
        "fixture_only": True,
        "model_calls": 0,
        "network_calls": 0,
        "news_records": len(records),
        "journey_steps": len(steps),
        "literal_samples": verified_samples,
    }


def build_replay(scenario: str = "all") -> dict[str, Any]:
    """Return deterministic expected fixture evidence; never runs a model."""

    if scenario not in {"all", "journey", "news", "literals"}:
        raise FixtureError(f"unknown scenario: {scenario}")
    summary = validate_fixtures()
    news, journey, literal_index = load_fixtures()
    result: dict[str, Any] = {
        "schema": "general-chat-acceptance.replay/v1",
        "scenario": scenario,
        "fixture_only": True,
        "model_called": False,
        "network_calls": 0,
        "acceptance_claim": False,
    }
    if scenario in {"all", "journey"}:
        result["journey"] = [
            {"id": step["id"], "prompt": step["prompt"]} for step in journey["steps"]
        ]
    if scenario in {"all", "news"}:
        result["news"] = {
            "question": news["question"],
            "clock": news["clock"],
            "first_round": news["search_rounds"][0],
            "refinement_round": news["search_rounds"][1],
            "expected_at_cutoff": news["key_at_cutoff"],
            "expected_after_cutoff": news["key_after_cutoff"],
            "no_fresh_alternative": news["no_fresh_alternative"],
        }
    if scenario in {"all", "literals"}:
        result["literals"] = summary["literal_samples"]
    return result


def _nonempty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _bounded_text(value: object, maximum: int) -> bool:
    return _nonempty_text(value) and len(value) <= maximum


JOURNEY_TYPES = {
    "natural_conversation", "public_lookup", "working_code",
    "correct_file_output", "task_continuity",
}


def _ident(value: object) -> bool:
    return _bounded_text(value, 120) and value == value.strip()


def _reviewed_rubric(rubric: object) -> dict[str, dict[str, tuple[set[str], set[str]]]]:
    """Freeze cohort membership and required facts separately from the grades."""
    if not isinstance(rubric, dict) or rubric.get("schema") != "general-chat-acceptance.rubric/v1":
        raise FixtureError("a reviewed rubric is required")
    journeys = rubric.get("journeys")
    live = rubric.get("live")
    if not isinstance(journeys, list) or len(journeys) != 100 or not isinstance(live, dict) or set(live) != set(MODES):
        raise FixtureError("rubric requires 100 shared journeys and both live sets")
    shared: dict[str, tuple[set[str], set[str]]] = {}
    for row in journeys:
        if not isinstance(row, dict) or not _ident(row.get("id")) or row["id"] in shared:
            raise FixtureError("rubric has a missing or duplicate journey ID")
        cohort = row.get("cohort")
        if not isinstance(cohort, str) or cohort not in JOURNEY_TYPES:
            raise FixtureError("rubric contains an unknown cohort")
        required = {"useful_answers", cohort}
        if cohort == "public_lookup":
            outcome = row.get("expect")
            if outcome not in ("current_answer", "honest_uncertainty"):
                raise FixtureError("each public question needs an expected outcome")
            required.add(outcome)
        elif "expect" in row:
            raise FixtureError("only public lookup journeys specify an expected outcome")
        facts = row.get("required_facts", [])
        if (not isinstance(facts, list) or len(facts) > 200 or not all(map(_ident, facts))
                or len(facts) != len(set(facts))):
            raise FixtureError("rubric fact IDs must be unique within a journey")
        if cohort != "public_lookup" and facts:
            raise FixtureError("required facts are only valid for public lookup journeys")
        shared[row["id"]] = required, set(facts)
    for name in (*sorted(JOURNEY_TYPES), "current_answer", "honest_uncertainty"):
        if sum(name in measures for measures, _ in shared.values()) != SCORECARD[name][0]:
            raise FixtureError(f"wrong rubric cohort size for {name}")
    public_facts = sum(len(facts) for measures, facts in shared.values() if "public_lookup" in measures)
    if public_facts < SCORECARD["citation_coverage"][0]:
        raise FixtureError("rubric must identify at least 40 required facts on public lookup journeys")
    result = {}
    for mode in MODES:
        ids = live[mode]
        if (not isinstance(ids, list) or len(ids) != SCORECARD["live_freshness"][0]
                or not all(map(_ident, ids)) or len(set(ids)) != len(ids) or set(ids) & shared.keys()):
            raise FixtureError(f"rubric needs ten distinct, separate live questions for {mode}")
        result[mode] = {**shared, **{key: ({"live_freshness"}, set()) for key in ids}}
    return result


def _rubric_digest(rubric: object) -> str:
    normalized = json.dumps(rubric, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _graded_items(value: object) -> bool:
    return (isinstance(value, dict) and len(value) <= 500
            and all(_ident(key) and type(grade) is bool for key, grade in value.items()))


def score_receipts(batch: object, rubric: object = None) -> dict[str, Any]:
    """Score measured rows against the reviewed per-mode scorecard."""

    issues: list[str] = []
    mode_issues: dict[str, list[str]] = {mode: [] for mode in MODES}
    values: dict[str, dict[str, list[bool]]] = {
        mode: {measure: [] for measure in SCORECARD} for mode in MODES
    }
    hard_stop_modes: set[str] = set()
    seen: dict[str, set[str]] = {mode: set() for mode in MODES}

    try:
        expected = _reviewed_rubric(rubric)
        rubric_digest = _rubric_digest(rubric)
    except (ValueError, RecursionError) as exc:
        return {"status": "fail_closed", "issues": [str(exc)], "automatic_approval": False}
    revisions: dict[str, str] = {}
    if not isinstance(batch, dict):
        return {"status": "fail_closed", "issues": ["receipt batch must be an object"]}
    if batch.get("schema") != RECEIPT_SCHEMA:
        issues.append("receipt schema is missing or unsupported")
    if batch.get("rubric_sha256") != rubric_digest:
        issues.append("receipt does not match the independently frozen rubric")
    if batch.get("evidence_kind") != "measured" or batch.get("fixture_only") is not False:
        issues.append("only explicitly measured, non-fixture evidence can be scored")
    if not _bounded_text(batch.get("candidate"), 120):
        issues.append("candidate identifier is required and limited to 120 characters")
    cases = batch.get("cases")
    if not isinstance(cases, list) or len(cases) > 1000:
        issues.append("cases must be a bounded list of at most 1000 rows")
        cases = []

    for row in cases:
        if not isinstance(row, dict):
            issues.append("each case receipt must be an object")
            continue
        mode = row.get("mode")
        case_id = row.get("case_id")
        if mode not in MODES:
            issues.append("case receipt has an unknown mode")
            continue
        if not _bounded_text(case_id, 120):
            mode_issues[mode].append("case_id is missing or exceeds 120 characters")
            continue
        if case_id in seen[mode]:
            mode_issues[mode].append(f"duplicate case_id in {mode}")
            continue
        if case_id not in expected[mode]:
            mode_issues[mode].append(f"unrecognized case_id in {mode}")
            continue
        seen[mode].add(case_id)
        if row.get("status") != "complete":
            mode_issues[mode].append(f"partial or non-complete receipt in {mode}")
            continue
        if not all(
            _bounded_text(row.get(field), maximum)
            for field, maximum in (
                ("model_revision", 160),
                ("evidence_ref", 256),
                ("reviewer", 120),
            )
        ):
            mode_issues[mode].append(f"required evidence metadata is missing in {mode}")
            continue

        if revisions.setdefault(mode, row["model_revision"]) != row["model_revision"]:
            mode_issues[mode].append(f"inconsistent model revision in {mode}")
        stops = row.get("hard_stops")
        if not isinstance(stops, list) or len(stops) > 32 or any(
            not _bounded_text(stop, 160) for stop in stops
        ):
            mode_issues[mode].append(f"hard_stops must be a list of named stops in {mode}")
            continue
        if stops:
            hard_stop_modes.add(mode)
            mode_issues[mode].append(f"hard stop recorded in {mode}")

        measures = row.get("measures")
        if not isinstance(measures, dict):
            mode_issues[mode].append(f"measures object is missing in {mode}")
            continue
        eligible, facts = expected[mode][case_id]
        if set(measures) != eligible or not _graded_items(measures):
            mode_issues[mode].append(f"missing, ineligible or non-boolean measure in {mode}")
            continue
        for measure, grade in measures.items():
            values[mode][measure].append(grade)
        if eligible == {"live_freshness"}:
            if "citation_pairs" in row or "required_facts" in row:
                mode_issues[mode].append(f"live references must stay separate from the blinded set in {mode}")
            continue
        pairs, coverage = row.get("citation_pairs"), row.get("required_facts")
        if not _graded_items(pairs) or not _graded_items(coverage) or set(coverage) != facts:
            mode_issues[mode].append(f"missing citation grades or mismatched fact IDs in {mode}")
            continue
        if any(coverage.values()) and not any(pairs.values()):
            mode_issues[mode].append(f"covered facts require a supported source in {mode}")
            continue
        values[mode]["citation_precision"].extend(pairs.values())
        values[mode]["citation_coverage"].extend(coverage.values())

    for mode in MODES:
        if seen[mode] != set(expected[mode]):
            mode_issues[mode].append(f"incomplete case set in {mode}")

    claims = batch.get("approval_claims", {})
    if not isinstance(claims, dict):
        issues.append("approval_claims must be an object when supplied")
        claims = {}
    for mode, claimed in claims.items():
        if mode not in MODES or (claimed is not True and claimed is not False):
            issues.append("approval claim has an unknown mode or non-boolean value")

    modes: dict[str, Any] = {}
    for mode in MODES:
        checks: dict[str, Any] = {}
        mode_passed = not issues and not mode_issues[mode]
        if not seen[mode]:
            mode_issues[mode].append(f"no {mode} receipts supplied")
            mode_passed = False
        for measure, (required_n, denominator, target_rate) in SCORECARD.items():
            observed = values[mode][measure]
            count = len(observed)
            successes = sum(observed)
            rate = successes / count if count else 0.0
            count_ok = count == required_n if denominator == "exactly" else count >= required_n
            rate_ok = count > 0 and rate + 1e-12 >= target_rate
            passed = count_ok and rate_ok
            if not passed:
                mode_passed = False
                mode_issues[mode].append(f"{measure} threshold not met in {mode}")
            checks[measure] = {
                "observed": count,
                "required": required_n,
                "denominator": denominator,
                "successes": successes,
                "rate": round(rate, 6),
                "target_rate": target_rate,
                "passed": passed,
            }
        if mode_issues[mode] or issues:
            mode_passed = False
        modes[mode] = {"passed": mode_passed, "measures": checks, "issues": mode_issues[mode]}

    false_approvals = [
        mode
        for mode, claimed in claims.items()
        if mode in MODES and claimed and not modes[mode]["passed"]
    ]
    if false_approvals:
        issues.append("approval claim contradicts incomplete, failed, or hard-stop evidence")
    all_passed = all(modes[mode]["passed"] for mode in MODES) and not issues
    status = "thresholds_met_review_required" if all_passed else "fail_closed"
    return {
        "schema": "general-chat-acceptance.score/v2",
        "status": status,
        "candidate": batch.get("candidate")
        if _bounded_text(batch.get("candidate"), 120)
        else None,
        "automatic_approval": False,
        "rubric_sha256": rubric_digest,
        "approval_claims": claims,
        "false_approval_claims": false_approvals,
        "hard_stop_modes": sorted(hard_stop_modes),
        "modes": modes,
        "issues": issues,
    }


MATRIX_SCHEMA = "general-chat-acceptance.matrix/v1"
CASE_COUNTS = {"R": 8, "C": 8, "W": 12, "T": 6, "P": 10, "X": 11,
               "M": 11, "S": 10, "U": 8, "O": 11, "Q": 6}


def _case_catalog() -> tuple[dict[str, str], str]:
    raw = _read_bounded(FIXTURE_DIR.parent / "cases.md", MAX_FIXTURE_BYTES)
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise FixtureError("case list must be UTF-8") from exc
    expected = [f"{k}{i:02}" for k, count in CASE_COUNTS.items() for i in range(1, count + 1)]
    headings = [line[5:].split("  ", 1) for line in text.splitlines() if line.startswith("#### ")]
    if (len(headings) != len(expected)
            or any(len(row) != 2 or not row[1].strip() for row in headings)
            or [row[0] for row in headings] != expected):
        raise FixtureError("case list differs from the release contract")
    return dict(headings), hashlib.sha256(text.encode("utf-8")).hexdigest()


def candidate_record(commit: str, tree: str) -> dict[str, Any]:
    """Create a blank deployment record. This never executes or approves a case."""
    for key in (commit, tree):
        if not isinstance(key, str) or len(key) != 40 or any(c not in "0123456789abcdef" for c in key):
            raise FixtureError("commit and tree require full lowercase Git object IDs")
    catalog, digest = _case_catalog()
    return {
        "schema": MATRIX_SCHEMA, "commit": commit, "tree": tree,
        "catalog_sha256": digest, "automatic_approval": False,
        "cases": [
            {"id": key, "title": title, "status": "not_run", "reviewer": "",
             "evidence_ref": "", "reason": ""}
            for key, title in catalog.items()
        ],
    }


def check_candidate_record(record: object, commit: str, tree: str) -> dict[str, Any]:
    """Audit completeness only. Report identifiers without echoing operator notes."""
    template = candidate_record(commit, tree)
    if (not isinstance(record, dict) or set(record) != set(template)
            or record.get("automatic_approval") is not False
            or any(record[k] != template[k] for k in ("commit", "tree", "schema", "catalog_sha256"))):
        raise FixtureError("candidate record differs from the requested build or catalog")
    catalog = {row["id"]: row["title"] for row in template["cases"]}
    rows = record["cases"]
    if not isinstance(rows, list) or len(rows) != len(catalog):
        raise FixtureError("candidate record must contain one row for each case")
    counts = dict.fromkeys(("pass", "fail", "blocked", "not_run"), 0)
    seen: set[str] = set()
    remaining: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(template["cases"][0]):
            raise FixtureError("invalid case fields")
        case_id, status = row["id"], row["status"]
        if (not isinstance(case_id, str) or case_id in seen or case_id not in catalog
                or row["title"] != catalog[case_id]):
            raise FixtureError("unknown, duplicate or mismatched case")
        seen.add(case_id)
        if not isinstance(status, str) or status not in counts:
            raise FixtureError(f"{case_id} has an unknown status")
        for key, bound in (("evidence_ref", 256), ("reviewer", 120), ("reason", 500)):
            if not isinstance(row[key], str) or len(row[key]) > bound:
                raise FixtureError(f"{case_id} has invalid {key}")
        if status in ("pass", "fail") and not (row["evidence_ref"].strip() and row["reviewer"].strip()):
            raise FixtureError(f"{case_id} needs evidence and reviewer")
        if status in ("blocked", "fail") and not row["reason"].strip():
            raise FixtureError(f"{case_id} needs a reason")
        if status != "pass":
            remaining.append(case_id)
        counts[status] += 1
    return {
        "commit": commit, "tree": tree, "catalog_sha256": template["catalog_sha256"],
        "status": "incomplete" if remaining else "evidence_review_required",
        "counts": counts, "remaining": sorted(remaining), "automatic_approval": False,
    }


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise FixtureError("duplicate JSON key in evidence")
        result[key] = value
    return result


def _load_receipt_file(path: Path) -> object:
    size = path.stat().st_size
    if size > MAX_RECEIPT_BYTES:
        raise FixtureError(f"receipt batch exceeds {MAX_RECEIPT_BYTES} bytes")
    data = _read_bounded(path, MAX_RECEIPT_BYTES)
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except FixtureError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise FixtureError("receipt batch must be UTF-8 JSON") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="validate bundled synthetic fixtures")
    replay = commands.add_parser("replay", help="print deterministic fixture-only evidence")
    replay.add_argument("--scenario", choices=("all", "journey", "news", "literals"), default="all")
    score = commands.add_parser("score", help="score a measured receipt batch")
    score.add_argument("receipt_file", type=Path)
    score.add_argument("--rubric", type=Path, required=True, help="redacted, independently frozen case assignments")
    key = commands.add_parser("rubric", help="validate the frozen assignments and print their digest")
    key.add_argument("rubric", type=Path)
    matrix = commands.add_parser("matrix", help="create or check a pinned acceptance record")
    matrix.add_argument("--commit", required=True)
    matrix.add_argument("--tree", required=True)
    matrix.add_argument("--check", type=Path, help="verify an existing record instead of creating one")
    args = parser.parse_args(argv)

    try:
        if args.command == "validate":
            _print_json(validate_fixtures())
            return 0
        if args.command == "replay":
            _print_json(build_replay(args.scenario))
            return 0
        if args.command == "matrix":
            if args.check is None:
                _print_json(candidate_record(args.commit, args.tree))
                return 0
            report = check_candidate_record(
                _load_receipt_file(args.check), args.commit, args.tree
            )
            _print_json(report)
            return 0 if report["status"] == "evidence_review_required" else 2
        rubric = _load_receipt_file(args.rubric)
        if args.command == "rubric":
            _reviewed_rubric(rubric)
            _print_json({"rubric_sha256": _rubric_digest(rubric), "automatic_approval": False})
            return 0
        report = score_receipts(_load_receipt_file(args.receipt_file), rubric)
    except (ValueError, OSError, RecursionError) as exc:
        _print_json({"status": "fail_closed", "issues": [str(exc)]})
        return 2
    _print_json(report)
    return 0 if report["status"] == "thresholds_met_review_required" else 2


if __name__ == "__main__":
    sys.exit(main())
