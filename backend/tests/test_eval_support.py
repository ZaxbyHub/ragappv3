"""Focused guardrails for deterministic claim-level support verdicts."""

import re
from unittest.mock import patch

import app.services.eval_support as eval_support
from app.services.eval_support import (
    score_support,
    score_support_with_budget,
    verdict_for_claim,
)


def test_request_work_budget_counts_comparisons_and_fails_closed(monkeypatch):
    import app.services.eval_support as support

    observed = []
    original = support._WorkBudget.consume_comparison

    def count_comparison(self):
        allowed = original(self)
        observed.append(allowed)
        return allowed

    monkeypatch.setattr(support._WorkBudget, "consume_comparison", count_comparison)
    verdicts, checked, _state, _skipped, exhausted = score_support_with_budget(
        "[S1] Revenue was 640. [S2] Profit was 310.",
        ["Revenue was 640.", "Profit was 310."],
        max_comparisons=1,
    )

    assert checked == 1
    assert exhausted is True
    assert observed == [True, False]
    assert verdicts[0].verdict == "supported"
    assert verdicts[1].verdict == "unevaluated"
    assert verdicts[1].reason == "request work budget exhausted"
    assert sum(item.verdict == "unevaluated" for item in verdicts) == 1


def test_default_comparison_ceiling_bounds_many_claims_and_segments(monkeypatch):
    import app.services.eval_support as support

    comparisons = []
    original = support._WorkBudget.consume_comparison

    def count_comparison(self):
        allowed = original(self)
        comparisons.append(allowed)
        return allowed

    monkeypatch.setattr(support._WorkBudget, "consume_comparison", count_comparison)
    claim_count = 65
    segment_count = 65
    context = "; ".join(
        f"archive fragment {index} unrelated content"
        for index in range(segment_count)
    )
    answer = " ".join(
        f"[S1] Revenue was {10_000 + index}." for index in range(claim_count)
    )

    verdicts, checked, _state, _skipped, exhausted = score_support_with_budget(
        answer, [context]
    )

    unevaluated = sum(item.verdict == "unevaluated" for item in verdicts)
    assert exhausted is True
    assert comparisons.count(True) == support._MAX_REQUEST_COMPARISONS
    assert comparisons[-1] is False
    assert checked == support._MAX_REQUEST_COMPARISONS // (segment_count * 2)
    assert unevaluated == claim_count - checked
    assert all(
        item.reason == "request work budget exhausted"
        for item in verdicts
        if item.verdict == "unevaluated"
    )


def test_request_comparison_ceiling_is_pinned_to_4096():
    assert eval_support._MAX_REQUEST_COMPARISONS == 4096


def test_prepared_comparison_invocations_obey_request_ceiling():
    support_calls = 0
    conflict_calls = 0
    original_support = eval_support._has_support_prepared
    original_conflict = eval_support._has_conflict_prepared

    def count_support(*args, **kwargs):
        nonlocal support_calls
        support_calls += 1
        return original_support(*args, **kwargs)

    def count_conflict(*args, **kwargs):
        nonlocal conflict_calls
        conflict_calls += 1
        return original_conflict(*args, **kwargs)

    claim_count = 65
    segment_count = 65
    context = "; ".join(
        f"archive fragment {index} unrelated content"
        for index in range(segment_count)
    )
    answer = " ".join(
        f"[S1] Revenue was {10_000 + index}." for index in range(claim_count)
    )

    with (
        patch.object(eval_support, "_has_support_prepared", count_support),
        patch.object(eval_support, "_has_conflict_prepared", count_conflict),
    ):
        verdicts, _checked, _state, _skipped, exhausted = score_support_with_budget(
            answer, [context]
        )

    unevaluated_count = sum(item.verdict == "unevaluated" for item in verdicts)
    assert support_calls + conflict_calls <= 4096
    assert exhausted is True
    assert unevaluated_count >= 1


def test_comparison_ceiling_bounds_one_long_unpunctuated_segment(monkeypatch):
    import app.services.eval_support as support

    comparisons = []
    original = support._WorkBudget.consume_comparison

    def count_comparison(self):
        allowed = original(self)
        comparisons.append(allowed)
        return allowed

    monkeypatch.setattr(support._WorkBudget, "consume_comparison", count_comparison)
    # This service-level stress input intentionally exceeds the 20,000-char route cap.
    long_segment = " ".join(
        f"Metric is value{index:05d}"
        for index in range(support._MAX_REQUEST_COMPARISONS + 1)
    )
    verdicts, checked, state, _skipped, exhausted = score_support_with_budget(
        "[S1] Metric is exceptional.", [long_segment]
    )

    assert exhausted is True
    assert comparisons.count(True) == support._MAX_REQUEST_COMPARISONS
    assert comparisons[-1] is False
    assert checked == 0
    assert state == "partial"
    assert len(verdicts) == 1
    assert verdicts[0].verdict == "unevaluated"
    assert verdicts[0].reason == "request work budget exhausted"


def test_exactly_20k_unpunctuated_segment_stays_within_ceiling(monkeypatch):
    """For THIS fixture (a route-cap-sized 20,000 char context of ~950 long
    assignment phrases) a single in-cap segment does not exhaust the 4096
    comparison ceiling. No general in-cap bound is claimed: a segment of much
    shorter phrases holds more assignments, and the request-wide cross product
    of many claims and many segments can exhaust the ceiling (see the 65x65
    test above); exhaustion is reported as `unevaluated`, never as support."""
    import app.services.eval_support as support

    comparisons = []
    original = support._WorkBudget.consume_comparison

    def count_comparison(self, *args, **kwargs):
        allowed = original(self, *args, **kwargs)
        comparisons.append(allowed)
        return allowed

    monkeypatch.setattr(support._WorkBudget, "consume_comparison", count_comparison)
    exact_cap_segment = ("Metric is value00000 " * 1000)[:20_000]
    assert len(exact_cap_segment) == 20_000
    verdicts, checked, _state, _skipped, exhausted = score_support_with_budget(
        "[S1] Metric is exceptional.", [exact_cap_segment]
    )

    assert exhausted is False
    # The budget meter must actually have been consulted (an empty list would
    # make ``all`` vacuously true if the charge sites were removed).
    assert comparisons
    assert all(comparisons)
    assert len(comparisons) <= support._MAX_REQUEST_COMPARISONS
    assert checked == 1
    assert len(verdicts) == 1
    assert verdicts[0].verdict != "unevaluated"


def test_context_preprocessing_counts_do_not_scale_with_claim_count():
    contexts = [
        "Reference alpha describes annual plans for existing customers.",
        "Reference beta describes monthly plans for new customers.",
        "Reference gamma describes trial plans for returning customers.",
    ]

    def preprocessing_counts(claim_count):
        counts = {"evidence": 0, "segments": 0}
        original_evidence = eval_support._prepare_evidence
        original_segment = eval_support._prepare_segment

        def count_evidence(evidence, *, canonical=False):
            counts["evidence"] += 1
            return original_evidence(evidence, canonical=canonical)

        def count_segment(segment, *, canonical=False):
            counts["segments"] += 1
            return original_segment(segment, canonical=canonical)

        answer = " ".join(
            f"Claim item {index} concerns an unverified launch."
            for index in range(claim_count)
        )
        with (
            patch.object(eval_support, "_prepare_evidence", count_evidence),
            patch.object(eval_support, "_prepare_segment", count_segment),
        ):
            _verdicts, checked, _state, _skipped = score_support(answer, contexts)

        assert checked == claim_count
        return counts

    one_claim_work = preprocessing_counts(1)
    many_claims_work = preprocessing_counts(10)

    assert one_claim_work == many_claims_work == {"evidence": 3, "segments": 3}


def test_ten_typical_contexts_and_unsupported_claims_do_not_exhaust_budget():
    contexts = [
        ". ".join(
            (
                f"Revenue was {640 + index} units in the northern region during the archived annual reporting cycle recorded in the internal finance summary",
                "The plan includes the spring operations review alongside its retained regional planning archive",
                f"Region North reported {12 + index} units in the consolidated shipment record for the selected distribution window",
                f"The quarterly sample recorded customer retention at {80 + index}% in the historical service analysis",
                f"The central warehouse register lists {300 + index} units across the locations included in the reconciliation record",
                "A facilities note records the equipment inspection schedule for the west office and its covered storage locations",
                "The archive index groups these observations by reporting window and preserves the source note for later reference",
                f"Travel expense was {70 + index} dollars per person in the dated administrative sample reviewed by the operations team",
                "Analysts recorded the coverage boundaries for each sampling period in a memorandum stored with the annual summary",
                "The original source packet includes a sequence label and a descriptive note for the dataset version used in this example",
                f"The pending launch status appears in the historical planning memo captured before the year-end regional review meeting {index}",
                "The regional committee reviewed its calendar after the reporting period and documented the next routine meeting for the next scheduled planning cycle",
                "The complete file includes the archival review notes retained in its original local collection",
            )
        )
        for index in range(10)
    ]
    answer = " ".join(
        f"Orion appendix metric {index} was {900_000 + index} units."
        for index in range(10)
    )

    assert all(1400 <= len(context) <= 1600 for context in contexts)
    support_calls = 0
    conflict_calls = 0
    original_support = eval_support._has_support_prepared
    original_conflict = eval_support._has_conflict_prepared

    def count_support(*args, **kwargs):
        nonlocal support_calls
        support_calls += 1
        return original_support(*args, **kwargs)

    def count_conflict(*args, **kwargs):
        nonlocal conflict_calls
        conflict_calls += 1
        return original_conflict(*args, **kwargs)

    with (
        patch.object(eval_support, "_has_support_prepared", count_support),
        patch.object(eval_support, "_has_conflict_prepared", count_conflict),
    ):
        verdicts, checked, state, skipped, exhausted = score_support_with_budget(
            answer, contexts
        )

    prepared_comparison_calls = support_calls + conflict_calls
    # 10 claims x 10 contexts x 13 segments x 2 passes = 2,600 outer calls.
    # Two assignment relations/context add <= 10 x 10 x 2 x 3 = 600 nested
    # checks across support, conflict, and conflict-values: <= 3,200 total,
    # leaving a 896-call margin below 4,096.
    unevaluated = sum(item.verdict == "unevaluated" for item in verdicts)
    assert prepared_comparison_calls < 4096
    assert unevaluated == 0
    assert exhausted is False
    assert checked == 10
    assert state == "unsupported"
    assert skipped == []
    assert len(verdicts) == 10
    assert all(item.verdict == "unsupported" for item in verdicts)


def test_budget_exhaustion_streams_only_needed_prepared_segments(monkeypatch):
    import app.services.eval_support as support

    yielded = []
    original_prepare = support._prepare_evidence

    class TrackedSegments:
        def __init__(self, segments):
            self.segments = segments

        def __iter__(self):
            for segment in self.segments:
                yielded.append(segment.text)
                yield segment

    def track_prepared(evidence, *, canonical=False):
        return TrackedSegments(original_prepare(evidence, canonical=canonical))

    monkeypatch.setattr(support, "_prepare_evidence", track_prepared)
    context = ". ".join(f"Fact {index} has unrelated evidence" for index in range(40))
    verdicts, checked, _state, _skipped, exhausted = score_support_with_budget(
        "Revenue was 640.", [context], max_comparisons=0
    )

    assert exhausted is True
    assert checked == 0
    assert verdicts[0].verdict == "unevaluated"
    assert verdicts[0].reason == "request work budget exhausted"
    # A flattening list comprehension would walk every prepared segment before
    # applying the zero-comparison budget; streaming touches only the first.
    assert len(yielded) == 1


def test_repeated_citations_preserve_first_seen_evidence_order(monkeypatch):
    import app.services.eval_support as support

    prepared_order = []
    original_prepare = support._prepare_evidence

    def record_prepared(evidence, *, canonical=False):
        prepared_order.extend(evidence)
        return original_prepare(evidence, canonical=canonical)

    monkeypatch.setattr(support, "_prepare_evidence", record_prepared)
    verdicts, checked, state, _skipped, exhausted = score_support_with_budget(
        "[S2] [S1] [S2] Revenue was 640.",
        ["Profit was 300.", "Revenue was 640."],
    )

    assert exhausted is False
    assert checked == 1
    assert state == "supported"
    assert verdicts[0].verdict == "supported"
    assert prepared_order == ["Revenue was 640.", "Profit was 300."]


def test_request_input_size_budget_retains_claims_and_citation_semantics():
    verdicts, checked, state, skipped, exhausted = score_support_with_budget(
        "[S2] Revenue was 640. Revenue was 640.",
        ["Revenue was 640."],
        max_input_chars=10,
    )

    assert exhausted is True
    assert checked == 0
    assert state == "partial"
    assert skipped == []
    assert [item.verdict for item in verdicts] == [
        "unverifiable_citation",
        "unevaluated",
    ]
    assert verdicts[1].reason == "request work budget exhausted"


def test_shared_prepared_path_preserves_normal_claim_verdicts():
    answer = "Revenue was 640. [S2] Profit was 310."
    contexts = ["Revenue was 640.", "Profit was 310."]
    verdicts, checked, state, _skipped = score_support(answer, contexts)

    assert checked == 2
    assert state == "supported"
    assert [item.verdict for item in verdicts] == ["supported", "supported"]
    assert all(item.reason is None for item in verdicts)
    assert verdicts == [
        verdict_for_claim("Revenue was 640.", contexts),
        verdict_for_claim("[S2] Profit was 310.", [contexts[1]]),
    ]


def test_assignment_tokenization_work_scales_linearly():
    class CountingTokenRegex:
        def __init__(self, pattern):
            self.pattern = pattern
            self.input_chars = 0

        def findall(self, text):
            self.input_chars += len(text)
            return self.pattern.findall(text)

        def finditer(self, text):
            self.input_chars += len(text)
            return self.pattern.finditer(text)

    def measured_work(assignment_count):
        text = "; ".join(
            f"metric {index} is value {index}" for index in range(assignment_count)
        )
        counter = CountingTokenRegex(eval_support._TOKEN_RE)
        with patch.object(eval_support, "_TOKEN_RE", counter):
            assignments = eval_support._assignments(text)
        assert len(assignments) == assignment_count
        return counter.input_chars

    small_work = measured_work(24)
    large_work = measured_work(96)

    # Four times as many assignments should stay far below the ~16x token
    # traversal caused by rescanning every full prefix and suffix per verb.
    assert large_work < small_work * 8


def test_assignment_long_partial_token_is_bounded_and_fails_closed():
    long_hyphenated_token = "a-" * 5000
    original = eval_support._bounded_assignment_fragment
    observed_lengths = []

    def record_fragment_work(text, start, end, *, leading):
        observed_lengths.append(end - start)
        return original(text, start, end, leading=leading)

    with patch.object(eval_support, "_bounded_assignment_fragment", record_fragment_work):
        assert eval_support._assignments(f"{long_hyphenated_token}is value") == []
        assert eval_support._assignments(f"entity is-{long_hyphenated_token}") == []

    assert len(observed_lengths) == 2
    assert all(length > eval_support._MAX_ASSIGNMENT_PARTIAL_TOKEN_CHARS for length in observed_lengths)


def test_conflict_canonicalization_work_scales_linearly():
    class CountingCanonicalizer:
        def __init__(self, original):
            self.original = original
            self.input_chars = 0

        def __call__(self, text):
            self.input_chars += len(text)
            return self.original(text)

    def measured_work(assignment_count):
        text = "; ".join(
            f"metric {index:04d} is value {index:04d}"
            for index in range(assignment_count)
        )
        counter = CountingCanonicalizer(eval_support._canonicalize)
        with patch.object(eval_support, "_canonicalize", counter):
            eval_support._has_conflict("unrelated 0000 is different", text)
        return counter.input_chars

    small_work = measured_work(12)
    large_work = measured_work(48)

    # The per-value scan may do bounded work, but must not recanonicalize each
    # growing prefix of the segment (which grows quadratically).
    assert large_work < small_work * 8


def test_usd_640_claim_quartet_rejects_changed_amount_and_negation():
    answer = (
        "The invoice total is USD 640. The invoice total is USD 310. "
        "The invoice total is USD 641. The invoice total is not USD 640."
    )
    verdicts, checked, state, skipped = score_support(answer, ["The invoice total is USD 640."])
    assert checked == 4
    assert state == "partial"
    assert skipped == []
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


def test_citation_index_leading_zeroes_are_bounded_safely():
    verdicts, checked, state, _ = score_support(
        "[S" + "0" * 5000 + "1] Revenue was 640.", ["Revenue was 640."]
    )
    assert checked == 1
    assert state == "supported"
    assert verdicts[0].verdict == "supported"


def test_unverifiable_citation_is_excluded_from_denominator():
    verdicts, checked, state, skipped = score_support("[S2] The invoice total is USD 640.", ["Invoice total USD 640."])
    assert checked == 0
    assert state == "unscored"
    assert verdicts[0].verdict == "unverifiable_citation"


def test_unscored_and_refused_are_distinct():
    _, checked, unscored, skipped = score_support("Thank you.", ["The invoice total is USD 640."])
    _, refused_checked, refused, refused_skipped = score_support(
        "This information is not available in the provided context.",
        ["The invoice total is USD 640."],
    )
    assert (checked, unscored) == (0, "unscored")
    assert (refused_checked, refused) == (0, "refused")
    # N-02: short non-refusal sentences that fall below the checkability
    # threshold are reported as skipped, never silently dropped. A bare
    # courtesy sentence is uncheckable material, so it is listed there.
    assert skipped == ["Thank you."]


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
    verdicts, checked, state, skipped = score_support(
        "The retrieved documents say the fee is USD 310.", ["The fee is USD 640."]
    )
    assert checked == 1
    assert state == "unsupported"
    assert skipped == []
    assert verdicts[0].verdict == "unsupported"


# ---------------------------------------------------------------------------
# N-02: skipped sentences are reported and block a "supported" answer state
# ---------------------------------------------------------------------------


def test_skipped_sentences_are_reported_and_block_supported_state():
    # N-02: a sentence below the checkability threshold (<4 content tokens,
    # no number, no citation) must not silently inflate the answer state.
    verdicts, checked, state, skipped = score_support(
        "Revenue was 640. Paris is big.", ["Revenue was 640."]
    )
    assert checked == 1
    assert [item.verdict for item in verdicts] == ["supported"]
    assert state == "partial"
    assert len(skipped) == 1
    assert "Paris is big." in skipped[0]


def test_refusal_substring_without_digits_stays_checkable():
    # N-02: a factual sentence that merely contains a refusal-list substring
    # ("the retrieved documents") but asserts something affirmative, with no
    # digits and no citation, is a claim, not a refusal. The old rule dropped
    # it from the denominator and certified the remaining claim as fully
    # supported.
    verdicts, checked, state, skipped = score_support(
        "Revenue was 640. The retrieved documents show the CEO fled.",
        ["Revenue was 640."],
    )
    assert checked == 2
    assert skipped == []
    # One supported claim + one unsupported claim = mixed verdicts, so the
    # honest state is "partial" — the N-02 defect was the CEO sentence being
    # skipped entirely (state was "supported" with checked==1 before).
    assert state == "partial"
    assert verdicts[1].verdict == "unsupported"


def test_availability_denial_naming_the_documents_is_scored_as_a_claim():
    # R3/R5: no lexical rule can separate an availability denial that names
    # the documents ("do not contain the answer") from a factual statement
    # about them ("show no evidence of fraud"), so the bare phrase is no
    # longer refusal material. The sentence becomes a checkable claim and
    # scores unsupported against evidence that lacks the answer, so a
    # misclassification costs a checked claim rather than a skipped one. Only
    # the exact prompt refusal sentence is recognized as a refusal; no
    # negated-phrase or substring rule remains.
    verdicts, checked, state, skipped = score_support(
        "The retrieved documents do not contain the answer. Revenue was 640.",
        ["Revenue was 640."],
    )
    assert checked == 2
    assert skipped == []
    assert state == "partial"
    assert verdicts[0].verdict == "unsupported"
    assert verdicts[1].verdict == "supported"


def test_factual_finding_sharing_document_vocabulary_stays_checkable():
    # R5 (round-2 falsifier): "no" right after the document phrase does not
    # make a factual finding a refusal — the sentence stays checkable.
    verdicts, checked, state, skipped = score_support(
        "Revenue was 640. The retrieved documents show no evidence of fraud.",
        ["Revenue was 640."],
    )
    assert checked == 2
    assert skipped == []
    assert verdicts[1].verdict == "unsupported"


def test_paraphrased_refusal_is_scored_never_recognized():
    # R8 class closure: only the exact prompt refusal sentence is a refusal.
    # In this fixture a paraphrased refusal is scored as an ordinary claim and,
    # because no context contains it, is unsupported. (It could be supported if
    # the same sentence also appeared in the contexts; that limitation is
    # recorded, so no "deflate only" guarantee is made.) The substring
    # false-refusal class is abolished.
    verdicts, checked, state, skipped = score_support(
        "I don't have enough information to answer. Revenue was 640.",
        ["Revenue was 640."],
    )
    assert checked == 2
    assert skipped == []
    assert verdicts[0].verdict == "unsupported"
    assert verdicts[1].verdict == "supported"


def test_first_person_factual_statement_is_scored():
    # R8 falsifier: "I don't have enough money to pay the invoice." is a
    # factual statement, not a denial of retrieved-context availability.
    verdicts, checked, state, skipped = score_support(
        "I don't have enough money to pay the invoice.",
        ["The invoice total is USD 640."],
    )
    assert checked == 1
    assert state == "unsupported"
    assert skipped == []


def test_exact_prompt_refusal_is_still_refused():
    # R8 positive control: the contractually-defined refusal wording keeps
    # the refused state.
    verdicts, checked, state, skipped = score_support(
        "This information is not available in the provided context.",
        ["The invoice total is USD 640."],
    )
    assert (checked, state) == (0, "refused")
    assert skipped == []


def test_mixed_refusal_and_claim_preserves_claim_verdict():
    verdicts, checked, state, skipped = score_support(
        "This information is not available in the provided context. The invoice total is USD 640.",
        ["The invoice total is USD 640."],
    )
    assert checked == 1
    assert len(verdicts) == 1
    assert verdicts[0].verdict == "supported"


# ---------------------------------------------------------------------------
# N-03: sign, scale and contrast must not over-certify the covered forms
# ---------------------------------------------------------------------------


def test_negative_amount_does_not_match_positive_evidence():
    # N-03 sign: the matcher must not drop the sign of the covered spellings
    # below (hyphen, U+2212 minus, the accounting-negative parenthesis form);
    # the disclosed sign residuals are pinned by their own tests.
    for claim in (
        "Net income was -640.",
        "Net income was \u2212640.",
        "Net income was (640).",
    ):
        assert verdict_for_claim(claim, ["Net income was 640."]).verdict == "unsupported", claim
    # Same polarity on both sides still matches.
    assert verdict_for_claim(
        "Net income was -640.", ["Net income was (640)."]
    ).verdict == "supported"
    # A positive claim does not match negative evidence either.
    assert verdict_for_claim(
        "Net income was 640.", ["Net income was -640."]
    ).verdict == "unsupported"


def test_scaled_amount_does_not_match_bare_amount():
    # N-03 scale: 640k / 640 million / 640,000 are materially not 640.
    for evidence in (
        "Revenue was 640k.",
        "Revenue was $640 million.",
        "Revenue was 640,000.",
        "Revenue was 640 billion.",
    ):
        assert verdict_for_claim("Revenue was 640.", [evidence]).verdict == "unsupported", evidence
    # The same scale on both sides still matches, across the scale spellings.
    assert verdict_for_claim(
        "Revenue was 640k.", ["Revenue was USD 640,000."]
    ).verdict == "supported"
    assert verdict_for_claim(
        "Revenue was 640 million.", ["Revenue was 640k."],
    ).verdict == "unsupported"


def test_attached_non_scale_letter_is_not_certifiable():
    # A digit run immediately followed by an unknown word ("640kitten") is
    # not a certifiable number; it can only match through literal containment.
    assert verdict_for_claim(
        "The code is 640kitten.", ["The code is 640."]
    ).verdict == "unsupported"
    assert verdict_for_claim(
        "The code is 640kitten.", ["The code is 640kitten."]
    ).verdict == "supported"


def test_swapped_contrast_amounts_are_not_supported():
    # N-03 swap: "640 instead of 700" asserts a different relation than
    # "700 instead of 640"; the asserted value order must agree.
    assert verdict_for_claim(
        "Profit was 640 instead of 700.", ["Profit was 700 instead of 640."]
    ).verdict == "unsupported"
    assert verdict_for_claim(
        "Profit was 640 instead of 700.", ["Profit was 640 rather than 700."]
    ).verdict == "supported"


def test_contrast_nonnumeric_values_must_agree():
    # R1: the contrast rule compares the full canonical value sequence, so
    # swapped nonnumeric values cannot certify each other through an empty
    # numeric comparison.
    assert verdict_for_claim(
        "The status is ready instead of pending.",
        ["The status is pending instead of ready."],
    ).verdict == "unsupported"
    assert verdict_for_claim(
        "The status is ready instead of pending.",
        ["The status is ready instead of pending."],
    ).verdict == "supported"


def test_contrast_units_must_agree():
    # R1: unit tokens that canonicalization retains are part of the certified
    # value sequence (a one-letter scale suffix is folded first: disclosed residual).
    assert verdict_for_claim(
        "The price was 640 USD instead of 700 EUR.",
        ["The price was 640 EUR instead of 700 USD."],
    ).verdict == "unsupported"


def test_adjacent_large_integers_do_not_collapse():
    # R2: labels are exact canonical strings; binary float rounding cannot
    # make distinct 18-digit amounts equal.
    assert verdict_for_claim(
        "The id was 999999999999999998.", ["The id was 999999999999999999."]
    ).verdict == "unsupported"
    assert verdict_for_claim(
        "The id was 999999999999999998.", ["The id was 999999999999999998."]
    ).verdict == "supported"


def test_close_decimals_do_not_collapse():
    # R2: distinct decimals keep distinct labels (the pre-rewrite float
    # formatting rounded to 6 significant digits and collapsed these).
    assert verdict_for_claim(
        "The ratio was 640.123456.", ["The ratio was 640.123457."]
    ).verdict == "unsupported"
    assert verdict_for_claim(
        "The ratio was 640.123456.", ["The ratio was 640.123456."]
    ).verdict == "supported"


def test_negated_fact_sharing_refusal_vocabulary_stays_checkable():
    # R3: a negated FACT later in the sentence is not an availability denial;
    # the sentence stays checkable and is scored against evidence.
    verdicts, checked, state, skipped = score_support(
        "Revenue was 640. The retrieved documents show the CEO did not flee.",
        ["Revenue was 640."],
    )
    assert checked == 2
    assert skipped == []
    assert verdicts[1].verdict == "unsupported"


def test_factual_no_relevant_sentence_stays_checkable():
    # R6 (round-3 falsifier): "no relevant" also introduces factual
    # assertions; the fragment must not drop this sentence from scoring.
    verdicts, checked, state, skipped = score_support(
        "Revenue was 640. No relevant evidence supports the allegation of fraud.",
        ["Revenue was 640."],
    )
    assert checked == 2
    assert skipped == []
    assert verdicts[1].verdict == "unsupported"


def test_mixed_refusal_template_is_reported_not_silent():
    # R6 class fix: a refusal-template sentence inside a mixed answer is
    # reported in the skipped echo and downgrades the state to partial:
    # never silently dropped, never able to inflate the verdict.
    verdicts, checked, state, skipped = score_support(
        "This information is not available in the provided context. The invoice total is USD 640.",
        ["The invoice total is USD 640."],
    )
    assert checked == 1
    assert len(skipped) == 1
    assert "This information is not available" in skipped[0]
    assert state == "partial"
    assert verdicts[0].verdict == "supported"


def test_decimal_comma_is_not_a_thousands_separator():
    # N-03 (lower severity): "1,5" is 1.5 in decimal-comma locales, never 15.
    assert verdict_for_claim("The ratio was 1,5.", ["The ratio was 15."]).verdict == "unsupported"
    assert verdict_for_claim("The ratio was 1,5.", ["The ratio was 1.5."]).verdict == "supported"


def test_zero_width_space_cannot_hide_a_negation():
    # N-03 (lower severity): a zero-width space inside "not" must not defeat
    # polarity matching ("n\u200bot 640" is a negated claim).
    assert verdict_for_claim(
        "The invoice total is n\u200bot 640.", ["The invoice total is USD 640."]
    ).verdict == "unsupported"


def test_huge_digit_run_does_not_certify_a_shorter_number():
    # N-04/EXPL-07 follow-up: a digit run beyond the certifiable magnitude
    # carries no numeric label, so it can never match a shorter numeral via
    # the numeric or assignment paths (containment still works for identical
    # literals).
    giant = "9" * 5000
    assert verdict_for_claim(
        f"Revenue was {giant}.", ["Revenue was 999999999999999."]
    ).verdict == "unsupported"
    assert verdict_for_claim(
        f"Revenue was {giant}.", [f"Revenue was {giant}."]
    ).verdict == "supported"


def test_over_limit_amount_with_shared_unit_does_not_match_shorter_amount():
    claim = "Revenue was 9999999999999999999 dollars."
    assert verdict_for_claim(
        claim, ["Revenue was 5 dollars."]
    ).verdict == "unsupported"


def test_over_limit_amount_identical_literal_remains_supported():
    claim = "Revenue was 9999999999999999999 dollars."
    assert verdict_for_claim(claim, [claim]).verdict == "supported"


def test_over_limit_evidence_amount_does_not_support_shorter_claim():
    assert verdict_for_claim(
        "Revenue was 5 dollars.",
        ["Revenue was 9999999999999999999 dollars."],
    ).verdict == "unsupported"


def test_over_limit_opposite_sign_amounts_do_not_match_either_direction():
    positive = "Revenue was 9999999999999999999 dollars."
    negative = "Revenue was -9999999999999999999 dollars."

    assert verdict_for_claim(positive, [negative]).verdict == "unsupported"
    assert verdict_for_claim(negative, [positive]).verdict == "unsupported"


def test_over_limit_signed_literals_remain_supported_when_identical():
    positive = "Revenue was 9999999999999999999 dollars."
    negative = "Revenue was -9999999999999999999 dollars."

    assert verdict_for_claim(positive, [positive]).verdict == "supported"
    assert verdict_for_claim(negative, [negative]).verdict == "supported"


def test_over_limit_percentage_and_bare_amount_do_not_match_either_direction():
    percentage = "Revenue was 9999999999999999999%."
    bare = "Revenue was 9999999999999999999."

    assert verdict_for_claim(percentage, [bare]).verdict == "unsupported"
    assert verdict_for_claim(bare, [percentage]).verdict == "unsupported"


def test_over_limit_percentage_literals_remain_supported_when_identical():
    positive = "Revenue was 9999999999999999999%."
    negative = "Revenue was -9999999999999999999%."

    assert verdict_for_claim(positive, [positive]).verdict == "supported"
    assert verdict_for_claim(negative, [negative]).verdict == "supported"


def test_normal_numeric_amounts_and_units_keep_existing_matching():
    assert verdict_for_claim(
        "Revenue was 640 dollars.", ["Revenue was 640 dollars."]
    ).verdict == "supported"
    assert verdict_for_claim(
        "Revenue was 640 dollars.", ["Revenue was 5 dollars."]
    ).verdict == "unsupported"


def test_contrast_sign_order_is_preserved_with_identical_controls():
    negative_first = "Profit was -640 instead of 640."
    positive_first = "Profit was 640 instead of -640."

    assert verdict_for_claim(negative_first, [positive_first]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(positive_first, [negative_first]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(negative_first, [negative_first]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(positive_first, [positive_first]).verdict == eval_support.SUPPORTED

    negative_percent_first = "Margin was -5% instead of 5%."
    positive_percent_first = "Margin was 5% instead of -5%."
    assert verdict_for_claim(
        negative_percent_first, [positive_percent_first]
    ).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(
        positive_percent_first, [negative_percent_first]
    ).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(
        negative_percent_first, [negative_percent_first]
    ).verdict == eval_support.SUPPORTED


def test_distinct_over_limit_arabic_indic_numerals_do_not_match():
    first = "\u0661" * 19
    second = "\u0662" * 19
    claim = f"Revenue was {first} dollars."
    other = f"Revenue was {second} dollars."

    assert verdict_for_claim(claim, [other]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(other, [claim]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(claim, [claim]).verdict == eval_support.SUPPORTED


def test_nested_assignment_work_stays_within_request_budget(monkeypatch):
    counts = {
        "assignment_matches": 0,
        "conflict_calls": 0,
        "conflict_assignment_matches": 0,
    }
    original_match = eval_support._assignment_matches
    original_conflict = eval_support._has_conflict_prepared

    def count_match(*args, **kwargs):
        counts["assignment_matches"] += 1
        return original_match(*args, **kwargs)

    def count_conflict(*args, **kwargs):
        counts["conflict_calls"] += 1
        before = counts["assignment_matches"]
        result = original_conflict(*args, **kwargs)
        counts["conflict_assignment_matches"] += (
            counts["assignment_matches"] - before
        )
        return result

    # Each claim costs roughly 2 comparisons per segment on the support pass
    # (segment + assignment) before an early conflict, ~100 for 50 segments, so
    # 80 claims (~8,000) must exceed the 4,096 request ceiling.
    claim_count = 80
    sentence_count = 50
    context = " ".join(
        f"Revenue was evidencevalue{index}." for index in range(sentence_count)
    )
    answer = " ".join(
        "[S1] Revenue was claimantvalue." for _ in range(claim_count)
    )

    monkeypatch.setattr(eval_support, "_assignment_matches", count_match)
    monkeypatch.setattr(eval_support, "_has_conflict_prepared", count_conflict)
    _verdicts, _checked, _state, _skipped, exhausted = score_support_with_budget(
        answer, [context]
    )

    assert exhausted is True
    assert counts["conflict_calls"] > 0
    assert counts["conflict_assignment_matches"] > 0
    assert counts["assignment_matches"] <= 4096
    assert counts["conflict_assignment_matches"] <= 4096


def test_clause_segments_split_delimiters_without_whitespace_regex():
    support = eval_support
    assert support._clause_segments(
        "alpha, beta; gamma and delta but epsilon"
    ) == ["alpha", "beta", "gamma", "delta", "epsilon"]

    whitespace_run = "alpha" + " " * 5000 + "omega"
    assert support._clause_segments(whitespace_run) == [whitespace_run]
    # A leading \s* would be retried at every position of this delimiter-free
    # whitespace run, making the clause regex quadratic.
    assert "\\s" not in support._CLAUSE_RE.pattern


def test_accounting_percent_sign_order():
    # Canonicalization changes (5%) to -5%; _signed then lets
    # _splice_number_labels and _mark_negative_numerals preserve sign and order.
    first_order = "Margin was (5%) instead of 5%."
    reverse_order = "Margin was 5% instead of (5%)."

    assert verdict_for_claim(first_order, [reverse_order]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(reverse_order, [first_order]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(first_order, [first_order]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(reverse_order, [reverse_order]).verdict == eval_support.SUPPORTED

    negative = "Margin was (5%)."
    positive = "Margin was 5%."
    assert verdict_for_claim(negative, [positive]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(positive, [negative]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(negative, [negative]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(positive, [positive]).verdict == eval_support.SUPPORTED


def test_exact_nested_accounting_oracle(monkeypatch):
    context = "Revenue was alpha was beta was gamma."
    claim = "Quarterly margin internally was claimantvalue."
    prepared_segment = eval_support._prepare_segment(context)
    assignment_count = len(prepared_segment.assignments)
    conflict_value_count = len(prepared_segment.conflict_values)
    assert assignment_count >= 3

    # _verdict_for_prepared charges one per segment on both passes. The claim
    # has an assignment, no subject overlap, and no literal support, so support
    # checks all k evidence assignments; conflict checks all k assignments and
    # all m prepared conflict values without an early return.
    expected_comparisons = (
        1 + assignment_count + 1 + assignment_count + conflict_value_count
    )
    counts = {"calls": 0, "successful_calls": 0, "successful": 0}
    original = eval_support._WorkBudget.consume_comparison

    def count_comparison(self, *args, **kwargs):
        count = kwargs.get("count", args[0] if args else 1)
        counts["calls"] += 1
        allowed = original(self, *args, **kwargs)
        if allowed:
            counts["successful_calls"] += 1
            counts["successful"] += count
        return allowed

    monkeypatch.setattr(eval_support._WorkBudget, "consume_comparison", count_comparison)
    verdicts, checked, _state, _skipped, exhausted = score_support_with_budget(
        claim, [context]
    )

    assert checked == 1
    assert verdicts[0].verdict != eval_support.UNEVALUATED
    assert exhausted is False
    assert counts["calls"] == expected_comparisons
    assert counts["successful_calls"] == expected_comparisons
    assert counts["successful"] == expected_comparisons


def test_currency_identity_guardrails_and_recorded_bare_number_residual():
    # _currencies maps equivalent markers to normalized ISO codes. The support
    # guard rejects different named currencies before number/literal matching.
    for claim, evidence in (
        ("Revenue was USD 640.", "Revenue was EUR 640."),
        ("Revenue was EUR 640.", "Revenue was USD 640."),
        ("Revenue was $640.", "Revenue was \u20ac640."),
        ("Revenue was \u20ac640.", "Revenue was $640."),
        ("Revenue was GBP 640.", "Revenue was USD 640."),
        ("Revenue was USD 640.", "Revenue was GBP 640."),
        ("Revenue was 640 EUR.", "Revenue was 640 USD."),
        ("Revenue was 640 USD.", "Revenue was 640 EUR."),
    ):
        assert verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED

    # Dollar-sign/USD and euro-sign/EUR aliases normalize to the same code;
    # identical currency claims also keep ordinary exact support.
    assert verdict_for_claim(
        "Revenue was USD 640.", ["Revenue was $640."]
    ).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(
        "Revenue was EUR 640.", ["Revenue was \u20ac640."]
    ).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(
        "Revenue was GBP 640.", ["Revenue was GBP 640."]
    ).verdict == eval_support.SUPPORTED

    # RECORDed residual (critic FB-047): currency vs bare number is not blocked.
    # The guard requires both currency sets to be nonempty; without an evidence
    # currency, number/literal and assignment matching can support the amount.
    assert verdict_for_claim(
        "Revenue was USD 640.", ["Revenue was 640."]
    ).verdict == eval_support.SUPPORTED

    # The evidence sentence is split at "and"; its Revenue segment carries
    # USD, so the claim currency is a subset of that segment's currency set.
    assert verdict_for_claim(
        "Revenue was USD 640.",
        ["Revenue was USD 640 and cost was EUR 310."],
    ).verdict == eval_support.SUPPORTED


def test_non_usd_currency_symbol_sign_is_preserved():
    # Stage B round 3 (FB-049): the minus / accounting parentheses around a
    # euro, pound or yen amount used to be lost because only "$"/"USD" were
    # absorbed by the numeral pattern, so "(EUR 640)" certified "EUR 640".
    for symbol in ("\u20ac", "\u00a3", "\u00a5"):
        negative = f"Revenue was -{symbol}640."
        accounting = f"Revenue was ({symbol}640)."
        positive = f"Revenue was {symbol}640."
        for claim, evidence in (
            (negative, positive),
            (positive, negative),
            (accounting, positive),
            (positive, accounting),
        ):
            assert (
                verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED
            ), (claim, evidence)
        # identical signed claims keep ordinary exact support
        for text in (negative, accounting, positive):
            assert verdict_for_claim(text, [text]).verdict == eval_support.SUPPORTED, text
        # a negative written two ways is the same amount
        assert (
            verdict_for_claim(negative, [accounting]).verdict == eval_support.SUPPORTED
        )

    # code words behave like the symbols
    assert (
        verdict_for_claim("Revenue was (EUR 640).", ["Revenue was EUR 640."]).verdict
        == eval_support.UNSUPPORTED
    )


def test_non_usd_currency_sign_order_in_contrast_is_preserved():
    negative_first = "Profit was (\u20ac640) instead of \u20ac640."
    positive_first = "Profit was \u20ac640 instead of (\u20ac640)."
    assert (
        verdict_for_claim(negative_first, [positive_first]).verdict
        == eval_support.UNSUPPORTED
    )
    assert (
        verdict_for_claim(positive_first, [negative_first]).verdict
        == eval_support.UNSUPPORTED
    )
    for text in (negative_first, positive_first):
        assert verdict_for_claim(text, [text]).verdict == eval_support.SUPPORTED, text


def test_currency_is_bound_to_its_own_amount():
    # Stage B round 3 (FB-047 follow-up): segment-wide currency SETS cannot tell
    # swapped bindings apart; each marker must stay attached to its amount.
    claim = "Exchange rate was USD 640 for EUR 310."
    swapped = "Exchange rate was EUR 640 for USD 310."
    assert verdict_for_claim(claim, [swapped]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(swapped, [claim]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(claim, [claim]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(swapped, [swapped]).verdict == eval_support.SUPPORTED
    # the symbol and code spellings of one currency are the same binding
    assert (
        verdict_for_claim(
            "Exchange rate was $640 for \u20ac310.", [claim]
        ).verdict
        == eval_support.SUPPORTED
    )


def test_currency_amounts_use_linear_marker_lookups():
    amounts = eval_support._currency_amounts
    assert amounts("USD 640") == {"640": (frozenset({"USD"}),)}
    assert amounts("$640") == {"640": (frozenset({"USD"}),)}
    assert amounts("640 EUR") == {"640": (frozenset({"EUR"}),)}
    assert amounts("\u20ac5") == {"5": (frozenset({"EUR"}),)}
    assert amounts("a bare 640 amount") == {}
    # A marker with no numeral, and a marker followed by a very long whitespace
    # run, bind nothing (each numeral only looks back over ITS OWN whitespace).
    assert amounts("$" + " " * 19000 + "X") == {}
    assert amounts("EUR" + " " * 19000 + "X") == {}
    # The earlier free-running adjacency regex (two adjacent \s* around an
    # optional minus) backtracked quadratically on such whitespace runs.
    assert not hasattr(eval_support, "_CURRENCY_ADJACENT_RE")
    for pattern in (
        eval_support._CURRENCY_AFTER_RE.pattern,
        eval_support._CURRENCY_END_RE.pattern,
    ):
        assert "\\s*-?\\s*" not in pattern
    # the old fixed-width window (which a symbol expanded to a 3-letter code could
    # push the marker out of) is gone
    assert not hasattr(eval_support, "_CURRENCY_WINDOW")
    assert not hasattr(eval_support, "_CURRENCY_TAIL_RE")


def test_scaled_amount_binds_a_suffix_currency():
    # Stage B round 4: a currency marker that follows the scale word
    # ("640 million EUR") must bind to the whole scaled amount; before, the
    # lookup started at the scale word and both markers were dropped, so
    # different currencies certified each other.
    amounts = eval_support._currency_amounts
    assert amounts("640 million \u20ac") == {"640000000": (frozenset({"EUR"}),)}
    assert amounts("640 million \u00a3") == {"640000000": (frozenset({"GBP"}),)}
    for claim, evidence in (
        ("Revenue was 640 million \u20ac.", "Revenue was 640 million \u00a3."),
        ("Revenue was 640 million \u00a3.", "Revenue was 640 million \u20ac."),
        ("Revenue was 640 million EUR.", "Revenue was 640 million USD."),
    ):
        assert verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED, (
            claim,
            evidence,
        )
    same = "Revenue was 640 million \u20ac."
    assert verdict_for_claim(same, [same]).verdict == eval_support.SUPPORTED
    assert (
        verdict_for_claim(same, ["Revenue was 640 million EUR."]).verdict
        == eval_support.SUPPORTED
    )


def test_over_limit_dollar_spellings_are_the_same_amount():
    # Stage B round 4: "$" and "USD" are one currency, so an over-limit amount
    # spelled both ways is the same span; a different digit string is not.
    big = "9" * 19
    other = "8" * 19
    assert (
        verdict_for_claim(f"Revenue was ${big}.", [f"Revenue was USD {big}."]).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim(f"Revenue was USD {big}.", [f"Revenue was ${big}."]).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim(f"Revenue was ${big}.", [f"Revenue was USD {other}."]).verdict
        == eval_support.UNSUPPORTED
    )


def test_equal_amounts_in_different_currencies_keep_their_order():
    # Stage B round 4: two equal amounts with different currencies used to merge
    # into one set, so the reversed binding certified the original.
    forward = "Exchange rate was USD 640 for EUR 640."
    reverse = "Exchange rate was EUR 640 for USD 640."
    assert verdict_for_claim(forward, [reverse]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(reverse, [forward]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(forward, [forward]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(reverse, [reverse]).verdict == eval_support.SUPPORTED
    assert eval_support._currency_amounts(forward) == {
        "640": (frozenset({"USD"}), frozenset({"EUR"}))
    }
    # Stage B round 5: evidence that merely REPEATS the claim's matching amount
    # still contains the claim, so the ordered comparison must be an embedding
    # (in-order subsequence), not strict sequence equality.
    assert (
        verdict_for_claim(
            "Revenue was USD 640.", ["Revenue was USD 640 for USD 640."]
        ).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim(
            "Revenue was \u20ac640.", ["Revenue was EUR 640 for EUR 640."]
        ).verdict
        == eval_support.SUPPORTED
    )
    contained = eval_support._occurrences_contained
    usd, eur = frozenset({"USD"}), frozenset({"EUR"})
    assert contained((usd,), (usd, usd))
    assert contained((usd,), (eur, usd))
    assert contained((usd, eur), (usd, usd, eur))
    assert not contained((usd, eur), (eur, usd))
    assert not contained((usd,), (eur, eur))
    assert not contained((usd, usd), (usd,))


def test_failed_accounting_and_nominal_matches_do_not_backtrack_quadratically():
    # Stage B round 4: the accounting-negative pattern had two adjacent \s*
    # stretches, and the nominal "X as Y" fallback let its first word scan a long
    # hyphenated run from every word boundary. Both are bounded now.
    pattern = eval_support._ACCOUNTING_NEGATIVE_RE.pattern
    assert "\\s*%?)\\s*" not in pattern
    assert "(?:\\s*%)?" in pattern
    unchanged = "(" + "1" + " " * 19997 + "x"
    assert eval_support._ACCOUNTING_NEGATIVE_RE.sub(r"-\1", unchanged) == unchanged
    assert eval_support._ACCOUNTING_NEGATIVE_RE.sub(r"-\1", "(5 %)") == "-5 %"
    assert eval_support._ACCOUNTING_NEGATIVE_RE.sub(r"-\1", "(640)") == "-640"

    hyphenated = ("a-" * 9990) + "x."
    assert eval_support._claim_assignment_canonical(hyphenated) is None
    assert eval_support._claim_assignment_canonical("Revenue as growth.") is not None


def test_all_currency_symbol_and_code_spellings_are_one_currency():
    # Stage B round 4 (test engineer): GBP/pound-sign and JPY/yen-sign aliases
    # are pinned independently of the EUR/euro-sign case.
    for code, symbol in (("GBP", "\u00a3"), ("JPY", "\u00a5"), ("EUR", "\u20ac")):
        by_code = f"Revenue was {code} 640."
        by_symbol = f"Revenue was {symbol}640."
        assert verdict_for_claim(by_code, [by_symbol]).verdict == eval_support.SUPPORTED
        assert verdict_for_claim(by_symbol, [by_code]).verdict == eval_support.SUPPORTED


def test_currency_set_guard_rejects_when_the_amount_itself_is_unmarked():
    # Isolates the segment-wide set guard from the per-amount guard: the claim's
    # amount (640) carries no marker in the evidence, so only the set comparison
    # {USD} vs {EUR} can reject it; the literal "revenue was 640" is contained.
    claim = "Revenue was USD 640."
    evidence = "Revenue was 640 for EUR 310."
    assert verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED
    assert eval_support._currency_amounts(evidence) == {
        "310": (frozenset({"EUR"}),)
    }


def test_currency_marker_binds_across_whitespace_only():
    # Stage B round 9: a marker is bound to the numeral that follows it across ANY
    # amount of whitespace (and one "-"), but never across other text.
    amounts = eval_support._currency_amounts
    eur = {"640": (frozenset({"EUR"}),)}
    assert amounts("EUR" + " " * 19000 + "640") == eur
    assert amounts("EUR 640") == eur
    # a minus directly on the numeral is part of its (signed) label key
    assert amounts("EUR -640") == {"-640": (frozenset({"EUR"}),)}
    assert amounts("EUR - 640") == eur
    assert amounts("EUR x 640") == {}
    assert amounts("EUR, 640") == {}
    assert amounts("abEUR 640") == {}


def test_sign_and_currency_survive_any_amount_of_whitespace_after_the_marker():
    # Stage B round 9 (critical): spelling a symbol as a 3-letter code pushed the
    # marker out of a fixed 10-character lookup window, so "-\u20ac        640"
    # (8 spaces) lost its minus and was certified by the positive amount.
    for spaces in (1, 8, 12, 50):
        gap = " " * spaces
        for marker in ("\u20ac", "EUR", "\u00a3", "\u00a5"):
            negative = f"Revenue was -{marker}{gap}640."
            positive = f"Revenue was {marker}{gap}640."
            accounting = f"Revenue was ({marker}{gap}640)."
            for claim, evidence in (
                (negative, positive),
                (positive, negative),
                (accounting, positive),
                (positive, accounting),
            ):
                assert (
                    verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED
                ), (spaces, marker, claim, evidence)
            assert (
                verdict_for_claim(negative, [accounting]).verdict == eval_support.SUPPORTED
            ), (spaces, marker)
            assert (
                verdict_for_claim(positive, [positive]).verdict == eval_support.SUPPORTED
            ), (spaces, marker)
        # a wrong currency across the same gap is still rejected
        assert (
            verdict_for_claim(
                f"Revenue was EUR{gap}640.", [f"Revenue was \u00a3{gap}640."]
            ).verdict
            == eval_support.UNSUPPORTED
        )


def test_over_limit_literal_keeps_sign_and_percent_tokens():
    # The raw-span guard already separates "%" from bare, but the normalized
    # literal must itself carry the percent and sign tokens too.
    literal = eval_support._normalized_literal
    assert "pct" in literal("Revenue was 9999999999999999999%.").split()
    assert "pct" not in literal("Revenue was 9999999999999999999.").split()
    assert "negnum" in literal("Revenue was -9999999999999999999.").split()
    assert "negnum" not in literal("Revenue was 9999999999999999999.").split()


def test_unsupported_claim_plus_unevaluated_claim_stays_unsupported(monkeypatch):
    # Critic ruling (agent-13, critic-rulings-verbatim.md): the state is computed
    # over EVALUATED claims; "If claims_unevaluated > 0, the state can never be
    # supported; it is downgraded to partial. If every evaluated claim is
    # unsupported, it stays unsupported. If nothing was evaluated but some claims
    # were not reached, the state is partial." This pins the middle sentence.
    monkeypatch.setattr(eval_support, "_MAX_REQUEST_COMPARISONS", 2)
    verdicts, checked, state, _skipped, exhausted = score_support_with_budget(
        "The sky appears green today. The ocean appears green today.",
        ["The sky appears blue today."],
    )
    assert exhausted is True
    assert [item.verdict for item in verdicts] == ["unsupported", "unevaluated"]
    assert checked == 1
    assert state == "unsupported"


def test_each_currency_code_and_symbol_maps_to_its_own_code():
    # Pins every arm of the marker table independently (a deleted code OR symbol
    # mapping must fail even when literal matching would still agree).
    amounts = eval_support._currency_amounts
    for code, symbol in (
        ("USD", "$"),
        ("EUR", "\u20ac"),
        ("GBP", "\u00a3"),
        ("JPY", "\u00a5"),
    ):
        expected = {"640": (frozenset({code}),)}
        assert amounts(f"{code} 640") == expected, code
        assert amounts(f"640 {code}") == expected, code
        # (A code glued to the digits, "EUR640", is not a numeral at all: the
        # pre-existing identifier boundary in _NUMBER_RE requires the numeral
        # not to follow a word character. Only "USD"/"$" are absorbed by the
        # numeral pattern itself, so only that spelling is checked glued.)
        if code == "USD":
            assert amounts("USD640") == expected
        assert amounts(f"{symbol}640") == expected, symbol
    assert amounts("640 \u20ac") == {"640": (frozenset({"EUR"}),)}
    assert amounts("CHF 640") == {}


def test_nominal_assignment_fallback_first_word_is_bounded():
    # The "X as Y" fallback only runs when no verb assignment is found (a purely
    # numeric subject has no subject tokens). Its first word is capped at 64
    # characters so a long hyphenated/alphanumeric run cannot be rescanned from
    # every boundary; a 64-character word still matches, 65 does not.
    claim = eval_support._claim_assignment_canonical
    assert claim("1" * 64 + " as growth.") is not None
    assert claim("1" * 65 + " as growth.") is None


def test_accounting_negative_with_scale_or_suffix_currency_keeps_its_sign():
    # Stage B round 6: "(640 million)" / "(640 EUR)" were not matched by the
    # accounting pattern, so the sign was lost and the negative claim was
    # certified by the positive evidence.
    pairs = [
        ("(640 million)", "640 million"),
        ("(640 bn)", "640 bn"),
        ("(640 thousand)", "640 thousand"),
        ("(640 EUR)", "640 EUR"),
        ("(640 \u20ac)", "640 \u20ac"),
        ("(640 million EUR)", "640 million EUR"),
        ("(EUR 640 million)", "EUR 640 million"),
        ("($5m)", "$5m"),
        ("(5 k EUR)", "5 k EUR"),
        ("(USD 640)", "USD 640"),
    ]
    for negative, positive in pairs:
        claim = f"Revenue was {negative}."
        evidence = f"Revenue was {positive}."
        assert verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED, (
            claim,
            evidence,
        )
        assert verdict_for_claim(evidence, [claim]).verdict == eval_support.UNSUPPORTED, (
            evidence,
            claim,
        )
        # each spelling still supports itself
        assert verdict_for_claim(claim, [claim]).verdict == eval_support.SUPPORTED, claim
        assert verdict_for_claim(evidence, [evidence]).verdict == eval_support.SUPPORTED, evidence
    # the parenthesized form IS the explicit-minus form
    for accounting, minus in (
        ("(640 million)", "-640 million"),
        ("(640 EUR)", "-640 EUR"),
        ("($5m)", "-$5m"),
    ):
        assert (
            verdict_for_claim(f"Revenue was {accounting}.", [f"Revenue was {minus}."]).verdict
            == eval_support.SUPPORTED
        ), (accounting, minus)


def test_bare_one_letter_scale_in_parentheses_is_not_an_accounting_negative():
    # Counsel ruling (round 6): "k"/"m" are accepted inside accounting
    # parentheses ONLY next to a recognized currency marker; "(5 m)" is most
    # often a unit, so ordinary parenthetical measurements keep their sign.
    sub = eval_support._ACCOUNTING_NEGATIVE_RE.sub
    assert sub(r"-\1", "(5 m)") == "(5 m)"
    assert sub(r"-\1", "(5 k)") == "(5 k)"
    assert sub(r"-\1", "(5m)") == "(5m)"
    assert sub(r"-\1", "($5m)") == "-$5m"
    assert sub(r"-\1", "(5 k EUR)") == "-5 k EUR"
    assert (
        verdict_for_claim("Length was (5 m).", ["Length was 5 m."]).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim("Length was 5 m.", ["The tank (5 m) is long. Length was 5 m."]).verdict
        == eval_support.SUPPORTED
    )
    # Recorded residual (awaiting the owner's decision, disclosed in the 1341
    # fragment): a bare financial "(5m)" negative is NOT recognized, so it is
    # still certified by "5m". This pins the disclosed behavior, not a goal.
    assert (
        verdict_for_claim("Net cash flow was (5m).", ["Net cash flow was 5m."]).verdict
        == eval_support.SUPPORTED
    )


def test_failed_accounting_matches_with_scale_and_currency_stay_linear():
    sub = eval_support._ACCOUNTING_NEGATIVE_RE.sub
    spaces = " " * 19990
    for text in (
        "(1 million" + spaces + "x",
        "(1" + spaces + "EUR" + spaces + "x",
        "(1 million" + spaces + "EUR" + spaces + "x",
        "(EUR 1" + spaces + "k" + spaces + "x",
        "(1" + spaces + "%" + spaces + "x",
    ):
        assert sub(r"-\1", text) == text


def test_over_limit_currency_key_normalizes_the_dollar_prefix():
    # Pins the SECOND normalization site of FB-063 (the currency-map key),
    # independently of the span comparison: "$" and "USD" over-limit amounts
    # share one digit-only key and one USD binding.
    big = "9" * 19
    amounts = eval_support._currency_amounts
    assert amounts(f"${big}") == {big: (frozenset({"USD"}),)}
    assert amounts(f"USD {big}") == {big: (frozenset({"USD"}),)}
    assert amounts(f"USD {big}") == amounts(f"${big}")
    # ... and the FIRST site (the span identity), asserted on the raw text so
    # canonicalization (which spells "$" as USD) cannot mask a missing strip:
    spans = eval_support._uncertifiable_numbers
    assert spans(f"${big}") == (big,)
    assert spans(f"USD {big}") == (big,)
    assert spans(f"$ {big}") == (big,)


def test_standalone_verdict_input_ceiling_counts_raw_lengths():
    # Stage B round 12: canonicalization expands each "$1" to "USD 1", which must
    # never push an in-cap input over the ceiling at the standalone entry point.
    claim = "$1" * 10
    evidence = ["x" * 40]
    raw_total = len(claim) + sum(map(len, evidence))
    expanded_total = len(eval_support._canonicalize(claim)) + sum(map(len, evidence))
    assert expanded_total > raw_total
    budget = eval_support._WorkBudget(max_input_chars=raw_total)
    verdict = verdict_for_claim(claim, evidence, _budget=budget)
    assert verdict.verdict != eval_support.UNEVALUATED
    over = eval_support._WorkBudget(max_input_chars=raw_total - 1)
    assert (
        verdict_for_claim(claim, evidence, _budget=over).verdict == eval_support.UNEVALUATED
    )

def test_suffix_currency_symbols_equal_their_code_spellings():
    # Stage B round 7: the literal spelled only PREFIX symbols as codes, so
    # "640 EUR" was rejected against "640 \u20ac" (the suffix symbol vanished in
    # the tokenizer while the code word stayed).
    for code, symbol in (("EUR", "\u20ac"), ("GBP", "\u00a3"), ("JPY", "\u00a5")):
        for template in ("Revenue was 640 {}.", "Revenue was 640 million {}."):
            by_code = template.format(code)
            by_symbol = template.format(symbol)
            assert (
                verdict_for_claim(by_code, [by_symbol]).verdict == eval_support.SUPPORTED
            ), (by_code, by_symbol)
            assert (
                verdict_for_claim(by_symbol, [by_code]).verdict == eval_support.SUPPORTED
            ), (by_symbol, by_code)
        # the equivalence must not hide a sign or currency difference
        negative = f"Revenue was (640 {symbol})."
        assert (
            verdict_for_claim(negative, [f"Revenue was (640 {code})."]).verdict
            == eval_support.SUPPORTED
        )
        assert (
            verdict_for_claim(negative, [f"Revenue was 640 {code}."]).verdict
            == eval_support.UNSUPPORTED
        )
    assert (
        verdict_for_claim("Revenue was 640 \u20ac.", ["Revenue was 640 \u00a3."]).verdict
        == eval_support.UNSUPPORTED
    )


def _adjacent_whitespace_stretches(pattern: str) -> list[str]:
    """Walk the PARSED regex and report every whitespace stretch (``\\s*``) that can
    be reached from another one with no required (width >= 1) token in between,
    following optional groups, repeats and alternation. Such a pair lets a failed
    match partition one whitespace run in quadratically many ways."""
    import re._constants as constants
    import re._parser as parser

    def is_ws_star(node) -> bool:
        op, av = node
        if op is not constants.MAX_REPEAT or av[0] != 0:
            return False
        body = list(av[2])
        return (
            len(body) == 1
            and body[0][0] is constants.IN
            and list(body[0][1]) == [(constants.CATEGORY, constants.CATEGORY_SPACE)]
        )

    def walk(seq, open_ws: bool):
        found: list[str] = []
        for node in seq:
            op, av = node
            if is_ws_star(node):
                if open_ws:
                    found.append("adjacent whitespace stretches")
                open_ws = True
            elif op in (constants.ASSERT, constants.ASSERT_NOT, constants.AT):
                continue
            elif op is constants.SUBPATTERN:
                inner, open_ws = walk(av[3], open_ws)
                found += inner
            elif op is constants.BRANCH:
                results = [walk(branch, open_ws) for branch in av[1]]
                for inner, _ in results:
                    found += inner
                open_ws = any(after for _, after in results)
            elif op in (constants.MAX_REPEAT, constants.MIN_REPEAT):
                inner, after = walk(av[2], open_ws)
                found += inner
                open_ws = (open_ws or after) if av[0] == 0 else after
            else:
                open_ws = False  # a literal / class / any: a required token
        return found, open_ws

    return walk(parser.parse(pattern), False)[0]


def test_accounting_negative_grammar_has_no_adjacent_whitespace_stretches():
    # Structural oracle for EVERY alternative of the grammar (output-only tests
    # cannot see failed-match work). It walks the parsed regex, so it follows
    # optional/nullable groups: a nullable currency marker after a whitespace
    # stretch makes it adjacent to the closing stretch, which the old text-level
    # check could not see.
    pattern = eval_support._ACCOUNTING_NEGATIVE_RE.pattern
    assert _adjacent_whitespace_stretches(pattern) == []
    # the two outer-marker one-letter-scale rules obey the same discipline
    assert _adjacent_whitespace_stretches(eval_support._ACCOUNTING_OUTER_CUR_RE.pattern) == []
    assert _adjacent_whitespace_stretches(eval_support._ACCOUNTING_TRAILING_CUR_RE.pattern) == []
    assert pattern.count("\\s*") >= 8

    cur = eval_support._ACC_CUR
    scale_arm_suffix = "(?:\\s*" + cur + ")?"
    assert scale_arm_suffix in pattern
    mutants = {
        # the marker may be empty => the group is "\s*" alone, then "\s*\)"
        "nullable currency suffix": pattern.replace(
            scale_arm_suffix, "(?:\\s*" + cur + "?)?"
        ),
        # a plain doubled stretch
        "doubled stretch": pattern.replace("(?:thousand", "\\s*(?:thousand", 1),
        # an optional stretch before the percent group
        "optional stretch": pattern.replace("(?:\\s*%)?", "(?:\\s*)?(?:\\s*%)?", 1),
    }
    for name, mutant in mutants.items():
        assert mutant != pattern, name
        assert _adjacent_whitespace_stretches(mutant), name


def test_currency_symbols_are_spelled_as_codes_in_place():
    canonical = eval_support._canonicalize
    assert canonical("\u20ac640") == "EUR 640"
    assert canonical("-\u20ac640") == "-EUR 640"
    assert canonical("(\u20ac640)") == "-EUR 640"
    assert canonical("640 \u20ac.") == "640 EUR."
    assert canonical("640\u20ac") == "640 EUR"
    assert canonical("a\u00a35 b\u00a5") == "a GBP 5 b JPY"
    # idempotent, and nothing is invented without a symbol
    assert canonical(canonical("-\u20ac640 and 640 \u00a3")) == canonical(
        "-\u20ac640 and 640 \u00a3"
    )
    assert canonical("Revenue was 640.") == "Revenue was 640."


def test_currency_symbol_and_code_spellings_match_across_marker_positions():
    # Stage B round 8: "EUR 640" vs "640 <symbol>" differ only in marker POSITION
    # and spelling; the symbol vanished in the tokenizer so the assignment
    # values disagreed. All four position/spelling combinations are one amount.
    for code, symbol in (("EUR", "\u20ac"), ("GBP", "\u00a3"), ("JPY", "\u00a5")):
        spellings = [
            f"Revenue was {code} 640.",
            f"Revenue was {symbol}640.",
            f"Revenue was 640 {code}.",
            f"Revenue was 640 {symbol}.",
        ]
        for claim in spellings:
            for evidence in spellings:
                assert (
                    verdict_for_claim(claim, [evidence]).verdict == eval_support.SUPPORTED
                ), (claim, evidence)
        other = "\u00a3" if symbol != "\u00a3" else "\u20ac"
        for claim in spellings:
            # a different currency, a different amount and a different sign
            # are still rejected in every position
            assert (
                verdict_for_claim(claim, [f"Revenue was 640 {other}."]).verdict
                == eval_support.UNSUPPORTED
            ), claim
            assert (
                verdict_for_claim(claim, [f"Revenue was 641 {symbol}."]).verdict
                == eval_support.UNSUPPORTED
            ), claim
            assert (
                verdict_for_claim(claim, [f"Revenue was -{symbol}640."]).verdict
                == eval_support.UNSUPPORTED
            ), claim


def test_spaced_minus_is_punctuation_not_a_sign_disclosed_residual():
    # Only a minus ATTACHED to the amount (or to its currency marker) is a sign;
    # a minus separated by whitespace is read as a dash. That is the existing
    # contract for a bare "- 640" and applies equally in front of a marker, so
    # "Revenue was - EUR 640." is still certified by "Revenue was EUR 640.".
    # This pins the DISCLOSED behavior (1341 fragment, Known limitations; an
    # open owner decision), not a goal: reading a spaced hyphen as a minus
    # would also turn ordinary dashes ("Q1 - EUR 640") into negative signs.
    signed = eval_support._sign_index
    assert signed("Revenue was -EUR 640", len("Revenue was -EUR ")) is not None
    assert signed("Revenue was - EUR 640", len("Revenue was - EUR ")) is None
    assert signed("Revenue was - 640", len("Revenue was - ")) is None
    assert (
        verdict_for_claim("Revenue was - EUR 640.", ["Revenue was EUR 640."]).verdict
        == eval_support.SUPPORTED
    )
    # an ATTACHED minus is still a sign, in every marker position
    assert (
        verdict_for_claim("Revenue was -EUR 640.", ["Revenue was EUR 640."]).verdict
        == eval_support.UNSUPPORTED
    )


def test_usd_and_dollar_sign_spellings_match_across_marker_positions():
    # Stage B round 11: "$" was dropped by the literal while a SUFFIX "USD" kept
    # its code word, so "640 USD" was rejected against "$640". "$" is now spelled
    # as USD in place (like the euro/pound/yen symbols), so every spelling and
    # marker position of one dollar amount agrees.
    canonical = eval_support._canonicalize
    assert canonical("$640") == "USD 640"
    assert canonical("$ 640") == "USD 640"
    assert canonical("-$640") == "-USD 640"
    assert canonical("($5m)") == "-USD 5m"
    assert canonical("640 $") == "640 USD"
    assert canonical("640$") == "640 USD"
    assert canonical("costs $ only") == "costs USD only"
    assert canonical(canonical("$640 and 640 USD")) == canonical("$640 and 640 USD")

    spellings = [
        "Revenue was $640.",
        "Revenue was $ 640.",
        "Revenue was USD 640.",
        "Revenue was 640 USD.",
        "Revenue was 640 $.",
    ]
    for claim in spellings:
        for evidence in spellings:
            assert (
                verdict_for_claim(claim, [evidence]).verdict == eval_support.SUPPORTED
            ), (claim, evidence)
        # a different currency, amount and (attached) sign are still rejected
        for other in (
            "Revenue was 640 EUR.",
            "Revenue was $641.",
            "Revenue was -$640.",
            "Revenue was 640 EUR.",
            "Revenue was 641 $.",
            "Revenue was -640 $.",
            "Revenue was (640 USD).",
        ):
            assert verdict_for_claim(claim, [other]).verdict == eval_support.UNSUPPORTED, (
                claim,
                other,
            )
    assert (
        verdict_for_claim("Revenue was -$640.", ["Revenue was -640 USD."]).verdict
        == eval_support.SUPPORTED
    )


def test_attached_minus_after_a_currency_symbol_keeps_its_sign():
    # Stage B round 13 (critical): spelling "$" or a symbol as a code word made
    # "$-640" read "USD-640", where the attached minus looked like a hyphen after
    # a letter, so a NEGATIVE amount was certified by the positive one. The code
    # word is now separated from an attached minus ("USD -640").
    canonical = eval_support._canonicalize
    for symbol, code in (
        ("$", "USD"),
        ("\u20ac", "EUR"),
        ("\u00a3", "GBP"),
        ("\u00a5", "JPY"),
    ):
        assert canonical(f"{symbol}-640") == f"{code} -640", symbol
        assert canonical(f"-{symbol}640") == f"-{code} 640", symbol
        # an accounting negative directly after the symbol: "$(640)" is -640
        assert canonical(f"{symbol}(640)") == f"{code} -640", symbol
        assert canonical(f"({symbol}640)") == f"-{code} 640", symbol
        accounting = f"Revenue was {symbol}(640) dollars."
        plain = "Revenue was 640 dollars."
        assert verdict_for_claim(accounting, [accounting]).verdict == eval_support.SUPPORTED
        assert verdict_for_claim(plain, [accounting]).verdict == eval_support.UNSUPPORTED
        assert verdict_for_claim(accounting, [plain]).verdict == eval_support.UNSUPPORTED
        negative = f"Revenue was {symbol}-640."
        positive = f"Revenue was {symbol}640."
        bare_positive = "Revenue was 640."
        assert verdict_for_claim(negative, [negative]).verdict == eval_support.SUPPORTED
        assert verdict_for_claim(bare_positive, [negative]).verdict == eval_support.UNSUPPORTED
        assert verdict_for_claim(negative, [bare_positive]).verdict == eval_support.UNSUPPORTED
        assert verdict_for_claim(positive, [negative]).verdict == eval_support.UNSUPPORTED
        assert verdict_for_claim(negative, [positive]).verdict == eval_support.UNSUPPORTED
    # the text-level sign read, on the canonical form
    text = canonical("Revenue was $-640")
    assert eval_support._signed(text, text.index("640")) is True
    text = canonical("Revenue was $640")
    assert eval_support._signed(text, text.index("640")) is False
    text = canonical("Revenue was $(640)")
    assert eval_support._signed(text, text.index("640")) is True


def test_currency_outside_accounting_parentheses_signs_a_one_letter_scale():
    # Stage B round 15: "$(5m)" became "USD (5m)" and stayed UNSIGNED because the
    # one-letter-scale arms accept a marker only INSIDE the parentheses, so the
    # explicit-currency financial negative was certified by "$5m". A marker just
    # outside the parentheses now counts exactly like one inside; a BARE "(5m)"
    # stays unsigned (the disclosed owner-pending residual).
    canonical = eval_support._canonicalize
    for symbol, code in (
        ("$", "USD"),
        ("\u20ac", "EUR"),
        ("\u00a3", "GBP"),
        ("\u00a5", "JPY"),
    ):
        assert canonical(f"{symbol}(5m)") == f"-{code} 5m", symbol
        assert canonical(f"{symbol} (5 k)") == f"-{code} 5 k", symbol
        assert canonical(f"({symbol}5m)") == f"-{code} 5m", symbol
        assert canonical(f"(5m) {symbol}") == f"-5m {code}", symbol
        assert canonical(f"(5m{symbol})") == f"-5m {code}", symbol
        negative = f"Revenue was {symbol}(5m)."
        positive = f"Revenue was {symbol}5m."
        assert verdict_for_claim(negative, [negative]).verdict == eval_support.SUPPORTED
        assert verdict_for_claim(negative, [positive]).verdict == eval_support.UNSUPPORTED
        assert verdict_for_claim(positive, [negative]).verdict == eval_support.UNSUPPORTED
        # the same amount in the parenthesis-inside spelling is one amount
        inside = f"Revenue was ({symbol}5m)."
        assert verdict_for_claim(negative, [inside]).verdict == eval_support.SUPPORTED
        assert verdict_for_claim(inside, [negative]).verdict == eval_support.SUPPORTED
    # bare one-letter scales stay unsigned (disclosed residual awaiting the owner)
    assert canonical("(5m)") == "(5m)"
    assert canonical("(5 k)") == "(5 k)"
    # the explicit-currency scale-word forms keep working
    assert canonical("$(5 million)") == "USD -5 million"


def test_leading_zeros_do_not_consume_the_significant_digit_limit():
    # Stage B round 17: the limit is 18 SIGNIFICANT digits, but the raw digit
    # count included leading zeros, so "0000000000000000001" (one significant
    # digit) was uncertifiable and rejected against "1".
    zeros = "0" * 18
    padded = f"Revenue was {zeros}1 dollars."
    plain = "Revenue was 1 dollars."
    other = f"Revenue was {zeros}2 dollars."
    assert verdict_for_claim(padded, [plain]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(plain, [padded]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(padded, [other]).verdict == eval_support.UNSUPPORTED
    tiny = "Revenue was 0." + "0" * 22 + "1 dollars."
    tiny_other = "Revenue was 0." + "0" * 22 + "2 dollars."
    assert verdict_for_claim(tiny, [tiny]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(tiny, [tiny_other]).verdict == eval_support.UNSUPPORTED
    # a genuinely over-limit numeral (19 significant digits) is still never
    # certified against a shorter one, in either direction
    big = "Revenue was 1" + "0" * 18 + " dollars."
    assert verdict_for_claim(big, [plain]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(plain, [big]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(big, [big]).verdict == eval_support.SUPPORTED
    # the exact boundary, pinned on the raw span and label sites: 18 significant
    # digits (with or without leading zeros) are certifiable, 19 are not
    spans = eval_support._uncertifiable_numbers
    assert spans("0" * 5 + "123456789012345678") == ()
    assert spans("123456789012345678") == ()
    assert spans("1234567890123456789") == ("1234567890123456789",)
    assert spans("0" * 5 + "1234567890123456789") == ("0" * 5 + "1234567890123456789",)
    # fractional leading zeros are place value: the exact label keeps them
    label_key = "0." + "0" * 22 + "1"
    assert eval_support._currency_amounts("USD " + label_key) == {
        label_key: (frozenset({"USD"}),)
    }
    # a trailing fractional zero is not place value: the labelled key is trimmed
    # (a numeral that received no label would keep its raw spelling as the key)
    assert eval_support._currency_amounts("USD " + label_key + "0") == {
        label_key: (frozenset({"USD"}),)
    }

def test_a_marker_shared_by_two_parenthesized_amounts_signs_both():
    # Stage B round 18: "(5m) USD (5m)" - the outer rule consumed the marker
    # needed by the trailing rule, leaving the FIRST amount unsigned.
    canonical = eval_support._canonicalize
    assert canonical("(5m) USD (5m)") == "-5m -USD 5m"
    assert canonical("(5m) $ (5m)") == "-5m -USD 5m"
    both = "Revenue was (5m) USD (5m)."
    first_only = "Revenue was 5m USD (5m)."
    assert verdict_for_claim(both, [both]).verdict == eval_support.SUPPORTED
    # a POSITIVE first amount must not be certified by evidence whose amounts
    # are both negative (before the fix the first "(5m)" was read as positive,
    # so the two spellings compared equal)
    assert verdict_for_claim(first_only, [both]).verdict == eval_support.UNSUPPORTED


def test_parenthesis_glued_to_a_preceding_character_is_not_an_accounting_negative():
    # Stage B round 19: "5(5m) USD" canonicalizes to "5-5m USD"; a minus glued to
    # the previous alphanumeric is a hyphen, so the amount keeps a positive label.
    # This is the long-standing convention of every accounting arm (the main
    # rule gives "x(640)" -> "x-640" the same way) and is DISCLOSED in the 1341
    # fragment's Known limitations with the spaced minus (an open owner ASK); this
    # pins it, it is not a goal.
    canonical = eval_support._canonicalize
    signed = eval_support._sign_index
    assert canonical("5(5m) USD") == "5-5m USD"
    assert signed("5-5m USD", len("5-")) is None
    assert canonical("x(640)") == "x-640"
    assert signed("x-640", len("x-")) is None
    # a space (the ordinary accounting spelling) keeps the sign
    assert canonical("5 (5m) USD") == "5 -5m USD"
    assert signed("5 -5m USD", len("5 -")) is not None


def test_paraphrased_refusal_echoed_in_the_contexts_can_be_supported():
    # Stage B round 20: the 1341 fragment's concrete paraphrase/echo example. A
    # paraphrased refusal that clears the checkability threshold is scored as an
    # ordinary claim: unsupported when no context contains it, but supported when
    # a context contains that same sentence verbatim, so no "deflate only"
    # guarantee is made (a recorded limitation, not a goal).
    sentence = "The retrieved documents do not contain the answer."
    alone, checked_alone, _state, skipped_alone = score_support(
        f"{sentence} Revenue was 640.", ["Revenue was 640."]
    )
    assert (checked_alone, skipped_alone) == (2, [])
    assert alone[0].verdict == "unsupported"
    echoed, checked_echo, _state, skipped_echo = score_support(
        f"{sentence} Revenue was 640.", [f"{sentence} Revenue was 640."]
    )
    assert (checked_echo, skipped_echo) == (2, [])
    assert echoed[0].verdict == "supported"


def test_one_letter_scale_suffix_is_read_as_a_financial_scale_disclosed_residual():
    # Closeout finding: a one-letter scale suffix ("5 m", "5m", "5 k") is folded
    # into its magnitude, so a unit written that way ("5 m" for metres) is
    # certified by "5 million". This is the same unit-versus-scale ambiguity as
    # the bare "(5m)" owner ASK, disclosed in the 1341 fragment's Known
    # limitations; it pins the DISCLOSED behavior, it is not a goal.
    for unit_claim, scale_evidence in (
        ("The length is 5 m.", "The length is 5 million."),
        ("The length is 5m.", "The length is 5 million."),
        ("The length is 5 k.", "The length is 5 thousand."),
    ):
        assert (
            verdict_for_claim(unit_claim, [scale_evidence]).verdict
            == eval_support.SUPPORTED
        ), unit_claim
    # a different magnitude is still rejected
    assert (
        verdict_for_claim("The length is 5 m.", ["The length is 5 thousand."]).verdict
        == eval_support.UNSUPPORTED
    )


def test_trailing_evidence_qualifier_is_not_noticed_disclosed_residual():
    # Closeout finding: a qualifier that appears on only one side and changes
    # the meaning of the amount ("5 mg" against "5 mg per kg") is not noticed,
    # in either direction. It is the recorded plan/forecast-qualifier class
    # (lexical containment cannot read meaning; "Forecast revenue was 640" is
    # the same shape), disclosed in the 1341 fragment's Known limitations; it
    # pins the DISCLOSED behavior, it is not a goal.
    for claim, evidence in (
        ("The dose is 5 mg.", "The dose is 5 mg per kg."),
        ("The dose is 5 mg per kg.", "The dose is 5 mg."),
    ):
        assert (
            verdict_for_claim(claim, [evidence]).verdict == eval_support.SUPPORTED
        ), claim


def test_non_ascii_unit_prefix_is_kept_by_the_tokenizer():
    # Closeout finding: an ASCII-only tokenizer dropped the micro sign, so
    # "5 \u00b5g" (micrograms) and "5 g" normalized to the same literal and the
    # claim was certified by evidence a million times larger. Non-ASCII letters
    # are tokens now, and U+00B5 casefolds to Greek mu.
    assert eval_support._tokens("5 \u00b5g") == ["5", "\u03bcg"]
    for claim, evidence in (
        ("The dose is 5 \u00b5g.", "The dose is 5 g."),
        ("The dose is 5 g.", "The dose is 5 \u00b5g."),
        ("The dose is 5 \u00b5g.", "The dose is 5 mg."),
    ):
        assert (
            verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED
        ), (claim, evidence)
    # the same unit, in either spelling of mu, is still supported
    for claim, evidence in (
        ("The dose is 5 \u00b5g.", "The dose is 5 \u00b5g."),
        ("The dose is 5 \u00b5g.", "The dose is 5 \u03bcg."),
    ):
        assert (
            verdict_for_claim(claim, [evidence]).verdict == eval_support.SUPPORTED
        ), (claim, evidence)


def test_superscript_exponent_is_not_dropped_from_assignment_values():
    # Closeout finding: a superscript digit is a Unicode digit, so the digit-only
    # token filter dropped "5\u00b2" / "5\u00b3" from the assignment values and
    # the two different exponents compared equal. Only plain ASCII digit runs
    # are numbers the numeric guard handles.
    assert eval_support._is_plain_number("640")
    assert not eval_support._is_plain_number("5\u00b2")
    assert not eval_support._is_plain_number("\u0661\u0662")
    claim = "Area is 5\u00b2 meters."
    assert (
        verdict_for_claim(claim, ["Area is about 5\u00b3 meters."]).verdict
        == eval_support.UNSUPPORTED
    )
    # a numeral glued to a superscript is uncertifiable (only an identical
    # literal can match it), so the positive control is the identical text
    assert verdict_for_claim(claim, [claim]).verdict == eval_support.SUPPORTED


def test_over_limit_unicode_numeral_raw_span_identity_is_load_bearing():
    # Closeout test-engineer finding: with a Unicode-aware tokenizer two
    # different over-limit Arabic-Indic numerals already differ in the literal,
    # so the older test no longer needed the raw-span guard. The same numeral
    # spelled with one versus two spaces before "%" normalizes to the same
    # literal and differs only in its raw span, so only the span guard rejects
    # the cross pair.
    digits = "\u0661" * 19
    one = f"Revenue was {digits} % higher."
    two = f"Revenue was {digits}  % higher."
    assert verdict_for_claim(one, [one]).verdict == eval_support.SUPPORTED
    assert verdict_for_claim(one, [two]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(two, [one]).verdict == eval_support.UNSUPPORTED


def test_reordered_numbers_inside_one_clause_are_not_noticed_disclosed_residual():
    # Closeout finding: the same numbers in a different order inside one clause
    # ("5 to 10" against "10 to 5") are not distinguished when no contrast
    # marker binds them: the recorded structural / meaning-level class (the
    # lexical layer compares token sets inside an assignment value). It pins
    # the DISCLOSED behavior, it is not a goal; "instead of" / "rather than"
    # contrasts DO bind order and are pinned elsewhere.
    assert (
        verdict_for_claim("The ratio is 5 to 10.", ["The ratio is 10 to 5."]).verdict
        == eval_support.SUPPORTED
    )


def test_superscript_subject_identifier_is_not_dropped():
    # Closeout finding: the assignment extractor also dropped a superscript
    # (or other non-ASCII digit) subject identifier through str.isdigit(), so
    # "The invoice \u00b2" and "The invoice \u00b3" were one subject. The same
    # plain-number predicate is used at every digit-token filter.
    first = "The invoice \u00b2 is 5 dollars."
    second = "The invoice \u00b3 is 5 dollars."
    assert verdict_for_claim(first, [second]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(second, [first]).verdict == eval_support.UNSUPPORTED
    assert verdict_for_claim(first, [first]).verdict == eval_support.SUPPORTED


def test_superscript_token_counts_as_a_content_token_for_checkability():
    # Test-engineer finding: the checkability threshold (>= 4 content tokens)
    # must count a lone superscript token, which is not a plain ASCII number.
    assert len(eval_support.extract_claims("Area totals \u00b2 meters.")) == 1
    # a plain ASCII number is still not a content token: three words are skipped
    assert eval_support.extract_claims("Area totals meters.") == []


def test_unicode_decimal_citation_label_resolves_by_value():
    # Closeout finding: the label comparison was lexical, so a citation written
    # with a non-ASCII decimal digit ("[S\u0661]") was rejected even when its
    # numeric index was valid. The length bound still keeps int() on few digits.
    contexts = ["The invoice total is USD 640."]
    claim = "The invoice total is USD 640."
    verdicts, _checked, _state, _skipped = score_support(f"[S\u0661] {claim}", contexts)
    assert verdicts[0].verdict == eval_support.SUPPORTED
    verdicts, _checked, _state, _skipped = score_support(f"[S\u0662] {claim}", contexts)
    assert verdicts[0].verdict == eval_support.UNVERIFIABLE_CITATION
    verdicts, _checked, _state, _skipped = score_support(f"[S\u0660] {claim}", contexts)
    assert verdicts[0].verdict == eval_support.UNVERIFIABLE_CITATION
    long_label = "[S" + "9" * 5000 + "]"
    verdicts, _checked, _state, _skipped = score_support(f"{long_label} {claim}", contexts)
    assert verdicts[0].verdict == eval_support.UNVERIFIABLE_CITATION


def test_a_number_attached_to_the_wrong_subject_is_not_noticed_disclosed_residual():
    # Closeout finding: the numeric guard checks that every claim number occurs
    # somewhere in the evidence clause, and assignment subjects ignore plain
    # ASCII numbers, so a number can be attached to the wrong subject when the
    # evidence mentions both ("Invoice 2 is 3 dollars" against "Invoice 3 is 3
    # dollars for invoice 2"). It is the recorded structural / meaning-level
    # class (binding numbers to their roles), disclosed in the 1341 fragment's
    # Known limitations; it pins the DISCLOSED behavior, it is not a goal.
    assert (
        verdict_for_claim(
            "Invoice 2 is 3 dollars.", ["Invoice 3 is 3 dollars for invoice 2."]
        ).verdict
        == eval_support.SUPPORTED
    )


def test_dash_and_hyphen_variants_are_minus_signs():
    # Closeout critic finding: the dash table was a closed list, so a full-width
    # hyphen-minus (or a figure dash, a small hyphen-minus ...) before a numeral
    # dropped its sign and "-640" certified "640".
    for dash in (
        "\u02d7", "\u2010", "\u2011", "\u2012", "\u2212", "\u2796", "\ufe58", "\ufe63", "\uff0d",
    ):
        signed_text = f"The balance is {dash}640."
        assert (
            verdict_for_claim("The balance is 640.", [signed_text]).verdict
            == eval_support.UNSUPPORTED
        ), repr(dash)
        assert (
            verdict_for_claim(signed_text, ["The balance is -640."]).verdict
            == eval_support.SUPPORTED
        ), repr(dash)


def test_soft_hyphen_and_invisible_characters_cannot_hide_a_negation():
    for invisible in (
        "\u00ad", "\u034f", "\u180e", "\u2061", "\u2062", "\u2063", "\u2064",
    ):
        hidden = f"The fee is n{invisible}ot 640."
        assert (
            verdict_for_claim("The fee is 640.", [hidden]).verdict
            == eval_support.UNSUPPORTED
        ), repr(invisible)


def test_numeral_glued_to_a_superscript_or_fraction_is_not_a_plain_number():
    # Closeout critic finding: only a glued LETTER made a numeral uncertifiable,
    # so "5\u00b2" and "5\u00bd" were labelled as the bare number 5.
    for glued in ("\u00b2", "\u00bd"):
        claim = f"The measure is 5{glued} units."
        assert (
            verdict_for_claim("The measure is 5 units.", [claim]).verdict
            == eval_support.UNSUPPORTED
        ), repr(glued)
        assert verdict_for_claim(claim, [claim]).verdict == eval_support.SUPPORTED


def test_space_grouped_numerals_and_unlisted_unit_words_are_disclosed_residuals():
    # Closeout critic finding (recorded, not a goal): a numeral grouped with
    # spaces ("640 000") reads as the two numbers 640 and 0, and a number
    # followed by a unit or scale word outside the closed lists reads as the
    # bare number. Both are disclosed in the 1341 fragment's Known limitations.
    assert (
        verdict_for_claim("The fee is 640.", ["The fee is 640 000."]).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim("The share is 5.", ["The share is 5 percent."]).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim("The fee is 640.", ["The fee is 640\u2019000."]).verdict
        == eval_support.SUPPORTED
    )


def test_numeral_with_a_second_decimal_point_is_not_a_plain_number():
    # Closeout critic finding: "4.2.1" was labelled by its first part "4.2", so
    # a different section number or amount was certified. A numeral followed by
    # a second decimal point (or an Arabic decimal separator) is uncertifiable:
    # only an identical literal can match it.
    pairs = (
        ("Section 4.2.1 is mandatory.", "Section 4.2.7 is mandatory."),
        ("The fee is 1.000.000 euros.", "The fee is 1.000.999 euros."),
        ("The minimum supported version is 3.2.", "The minimum supported version is 3.2.1."),
        ("The fee is 1.", "The fee is 1.000.000."),
        ("The fee is 64.", "The fee is 64,00,000."),
        ("The fee is 640.", "The fee is 640\u066b5."),
    )
    for claim, evidence in pairs:
        assert (
            verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED
        ), (claim, evidence)
    for text in ("Section 4.2.1 is mandatory.", "The fee is 640.", "The fee is 3.5."):
        assert verdict_for_claim(text, [text]).verdict == eval_support.SUPPORTED, text
    # Indian lakh/crore grouping is a thousands-style grouping of the same value
    assert (
        verdict_for_claim("The fee is 6400000.", ["The fee is 64,00,000."]).verdict
        == eval_support.SUPPORTED
    )
    assert (
        verdict_for_claim("The fee is 64.", ["The fee is 64,00,000."]).verdict
        == eval_support.UNSUPPORTED
    )


def test_digit_run_after_a_dot_or_underscore_is_an_uncertifiable_identifier():
    # Closeout critic finding: "No.640", "Clause A.12", "Fig.3" and "_640" are
    # not numerals for the numeric guard (the left boundary excludes them) and
    # the subject comparison drops plain digit tokens, so a different
    # identifier was certified. Such a digit run now only matches an identical
    # literal; ordinary decimals are unaffected.
    pairs = (
        ("Invoice No.640 is paid.", "Invoice No.641 is paid."),
        ("Clause A.12 is mandatory.", "Clause A.13 is mandatory."),
        ("Fig.3 is the revenue chart.", "Fig.4 is the revenue chart."),
        ("Item _640 is paid.", "Item _641 is paid."),
        ("Q1.2024 revenue was 640.", "Q1.2025 revenue was 640."),
    )
    for claim, evidence in pairs:
        assert (
            verdict_for_claim(claim, [evidence]).verdict == eval_support.UNSUPPORTED
        ), (claim, evidence)
    for text in ("Rule R.640 is in force.", "Invoice No.640 is paid.", "The rate is 1.5."):
        assert verdict_for_claim(text, [text]).verdict == eval_support.SUPPORTED, text
    assert (
        verdict_for_claim("The rate is 1.5.", ["The rate is 1.6."]).verdict
        == eval_support.UNSUPPORTED
    )
    assert eval_support._uncertifiable_numbers("The rate is 1.5.") == ()


def test_comma_grouping_normalization_is_linear_and_exact():
    # Closeout reviewer finding: the first Indian-grouping pattern retried every
    # comma group of a malformed run ("1,11,11,...") as a start position, which
    # is quadratic on an in-cap field before any budget charge. A whole comma
    # run is now matched once and then checked against the grouping shape.
    import time

    malformed = "1" + ",11" * 6000 + "."
    start = time.perf_counter()
    eval_support._canonicalize(malformed)
    assert time.perf_counter() - start < 2.0
    assert eval_support._canonicalize("12,34,567") == "1234567"
    assert eval_support._canonicalize("1,23,456.50") == "123456.50"
    assert eval_support._canonicalize("1,234,567") == "1234567"
    assert eval_support._canonicalize("5,50") == "5.50"
    # a malformed run is left to the existing grouping rules, not rewritten
    assert eval_support._canonicalize("1,23,45") != "12345"


def test_edge_digit_spans_are_ordered_and_skip_covered_numerals():
    # Test-engineer finding: pin the helper directly. A digit run after "." or
    # "_" is kept as a span only when no numeral match covers it, the two span
    # sources are merged in text order, and the capture keeps its grouping.
    unc = eval_support._uncertifiable_numbers
    assert unc("The rate is 1.5.") == ()
    assert unc("7 then Item _640") == ("640",)
    assert unc("Item _640 then " + "9" * 19) == ("640", "9" * 19)
    assert unc("Item _640,000.25 paid") == ("640,000.25",)


def test_indian_grouping_shape_predicate_is_exact():
    # Test-engineer finding: pin each clause of the grouping shape on the
    # callback itself, before the Western-thousands and decimal-comma passes can
    # mask a relaxed predicate.
    def run(text):
        match = eval_support._COMMA_RUN_RE.fullmatch(text)
        assert match is not None, text
        return eval_support._normalize_indian_grouping(match)

    assert run("12,34,567") == "1234567"
    assert run("1,23,456.50") == "123456.50"
    # fewer than three groups, a 3-digit first group and a 4-digit last group
    # are NOT Indian grouping: the run is returned unchanged
    assert run("12,345") == "12,345"
    assert run("123,45,678") == "123,45,678"
    assert run("1,23,4567") == "1,23,4567"
    # a 3-digit middle group is not Indian grouping either
    assert run("1,234,567") == "1,234,567"
    # end to end: the malformed run is left to the Western and decimal-comma
    # passes ("23,456" is a thousands group), not rewritten as one number
    assert eval_support._canonicalize("1,23,456,78") == "1.23456.78"
