"""Regression tests for the role-scan guard in wiki_compiler.extract_entities_from_text.

Without the guard, a long run of capitalised words with no "is" made each role
regex restart at every capitalised word, which is quadratic in the run length.
"""

import time

import pytest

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


def test_long_whitespace_run_is_linear_time():
    # A run of whitespace with no "is" must not make the guard quadratic.
    # The control is the same length with no whitespace run at all: the ratio
    # bounds the cost so that a quadratic guard fails this test.
    spaced = "Abcd" + " " * 16000 + "end."
    control = "Abcd" + "x" * 16000 + "end."
    t_spaced = _cpu_seconds(lambda: extract_entities_from_text(spaced))
    t_control = _cpu_seconds(lambda: extract_entities_from_text(control))
    assert t_spaced < 0.5
    assert t_spaced < 20 * max(t_control, 1e-3)


def test_whitespace_run_before_is_still_extracts_role():
    result = extract_entities_from_text(" " * 200 + "Justice Sakyi is the AFOMIS Chief.")
    assert len(result.role_claims) == 1
    assert result.role_claims[0]["predicate"] == "chief"


@pytest.mark.parametrize("pronoun", ["his", "her", "their", "its"])
def test_pronoun_tail_is_gated_and_matched(pronoun):
    # Pronoun claims need an org context from an earlier "X stands for Y" sentence.
    # The pronoun guard must not drop a sentence that uses any of these pronouns.
    text = (
        "AFOMIS stands for Air Force Operations Management Information System. "
        f"Justice Sakyi is {pronoun} AFOMIS Chief."
    )
    result = extract_entities_from_text(text)
    claims = [c for c in result.role_claims if c["object_person"] == "Justice Sakyi"]
    assert len(claims) == 1
    assert claims[0]["subject"] == "AFOMIS"
    assert "chief" in claims[0]["predicate"]


def test_possessive_org_is_extracted_when_gate_matches():
    result = extract_entities_from_text("Justice Sakyi is AFOMIS's Chief.")
    assert any(c.get("subject") == "AFOMIS" for c in result.role_claims)


@pytest.mark.parametrize("keyword", ["Deputy", "Director", "Lead", "Analyst", "Engineer"])
def test_non_chief_keywords_still_match_role_tail(keyword):
    result = extract_entities_from_text(f"Justice Sakyi is the AFOMIS {keyword}.")
    assert any(c["predicate"] == keyword.lower() for c in result.role_claims)
