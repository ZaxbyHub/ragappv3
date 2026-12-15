"""Focused guardrails for deterministic claim-level support verdicts."""

from app.services.eval_support import score_support, verdict_for_claim


def test_usd_640_claim_quartet_rejects_changed_amount_and_negation():
    answer = (
        "The invoice total is USD 640. The invoice total is USD 310. "
        "The invoice total is USD 641. The invoice total is not USD 640."
    )
    verdicts, checked, state = score_support(answer, ["The invoice total is USD 640."])
    assert checked == 4
    assert state == "partial"
    assert [item.verdict for item in verdicts] == [
        "supported", "unsupported", "unsupported", "unsupported"
    ]


def test_affirmative_support_requires_relation_not_token_recall():
    evidence = ["The config's default hash function favors SHA256 with xxh64 available."]
    assert verdict_for_claim("The default hash function is xxh64.", evidence).verdict == "unsupported"


def test_inverted_assignment_is_supported():
    evidence = ["xxh64 as the checksum algorithm used by the indexer."]
    assert verdict_for_claim(
        "The checksum algorithm used by the indexer is xxh64.", evidence
    ).verdict == "supported"


def test_numeric_normalization():
    for claim, evidence in (
        ("The amount is $640.", "The amount is USD 640."),
        ("The amount is 640,000.", "The amount is 640000."),
        ("The rate is 64.0%.", "The rate is 64%.")
    ):
        assert verdict_for_claim(claim, [evidence]).verdict == "supported"


def test_numeric_prefix_containment_is_not_support():
    # IR-1 regression: the claim numeral must not be certified because it is a
    # string prefix of the evidence numeral; containment is token-boundary
    # aware and the numeric guard applies to every affirmative path.
    assert verdict_for_claim(
        "The invoice total is USD 640.", ["The invoice total is USD 6400."]
    ).verdict == "unsupported"


def test_clause_segments_do_not_swap_entity_amounts():
    evidence = ["Invoice A totals USD 310 and invoice B totals USD 640."]
    assert verdict_for_claim("Invoice B totals USD 310.", evidence).verdict == "unsupported"


def test_unverifiable_citation_is_excluded_from_denominator():
    verdicts, checked, state = score_support("[S2] The invoice total is USD 640.", ["Invoice total USD 640."])
    assert checked == 0
    assert state == "unscored"
    assert verdicts[0].verdict == "unverifiable_citation"


def test_unscored_and_refused_are_distinct():
    _, checked, unscored = score_support("Thank you.", ["The invoice total is USD 640."])
    _, refused_checked, refused = score_support(
        "This information is not available in the provided context.",
        ["The invoice total is USD 640."],
    )
    assert (checked, unscored) == (0, "unscored")
    assert (refused_checked, refused) == (0, "refused")

def test_distinct_assignment_subjects_do_not_cross_certify():
    # PRR-1: two entities sharing a generic word and a value must not
    # certify each other; identity tokens (even stopwords like "a"/"b")
    # are preserved in assignment subjects.
    assert verdict_for_claim("Invoice A is USD 310.", ["Invoice B is USD 310."]).verdict == "unsupported"
    assert verdict_for_claim("Invoice 2024 is USD 310.", ["Invoice 2025 is USD 310."]).verdict == "unsupported"


def test_percent_and_currency_amounts_do_not_collapse():
    # PRR-2: a percentage is materially different from a currency amount.
    assert verdict_for_claim("The amount is 640.", ["The amount is 640%."]).verdict == "unsupported"


def test_refusal_substring_in_factual_sentence_does_not_suppress_claim():
    # PRR-3: a factual sentence that contains a refusal-list substring stays
    # checkable and is scored against evidence.
    verdicts, checked, state = score_support(
        "The retrieved documents say the fee is USD 310.", ["The fee is USD 640."]
    )
    assert checked == 1
    assert state == "unsupported"
    assert verdicts[0].verdict == "unsupported"
