"""Regression tests for the role-scan guard in wiki_compiler.extract_entities_from_text.

Without the guard, a long run of capitalised words with no "is" made each role
regex restart at every capitalised word, which is quadratic in the run length.
"""

import time

from app.services.wiki_compiler import extract_entities_from_text


def _cpu_seconds(fn) -> float:
    best = None
    for _ in range(3):
        t0 = time.process_time()
        fn()
        dt = time.process_time() - t0
        best = dt if best is None else min(best, dt)
    return best


def test_long_name_run_without_is_is_linear_time():
    text = " ".join(["Abcd"] * 4000) + " and then more."
    # Before the guard this took several seconds; with it, milliseconds.
    assert _cpu_seconds(lambda: extract_entities_from_text(text)) < 0.5


def test_long_name_run_before_non_role_is_is_linear_time():
    # "is his deputy" has no org-role tail, so the ROLE and ORG scans are skipped.
    text = " ".join(["Abcd"] * 4000) + " is his deputy."
    assert _cpu_seconds(lambda: extract_entities_from_text(text)) < 0.5


def test_sentence_without_is_extracts_nothing_from_role_patterns():
    result = extract_entities_from_text(
        "Justice Sakyi, Major Justin Woods and Alice Smith attended the AFOMIS Chief briefing."
    )
    assert result.role_claims == []
    assert result.persons == []


def test_role_claim_still_extracted_when_is_present():
    result = extract_entities_from_text("Justice Sakyi is the AFOMIS Chief.")
    assert len(result.role_claims) == 1
    assert result.role_claims[0]["subject"] == "AFOMIS"
    assert result.role_claims[0]["predicate"] == "chief"
