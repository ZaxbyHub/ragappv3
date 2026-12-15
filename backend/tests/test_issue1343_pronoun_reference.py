"""Person-pronoun reference analysis (issue #1343 AC4) — false-positive guards.

An ordinary policy question with a generic "he/she/his/her" must not be
turned into a clarification or labelled with a place, system or department
named in earlier turns, while a genuine single or ambiguous person reference
is still labelled or asks. The analysis never rewrites the question ("Ask,
never guess"): only a name the user selects in reply to a clarification is
rendered into the pending question (``resolve_pending_clarification``).
"""

import json
import random
import string
import time
from pathlib import Path

import pytest

from app.services.query_transformer import (
    analyze_pronoun_reference,
    clarification_marker_digest,
    extract_person_candidates,
    has_person_pronoun,
    resolve_pending_clarification,
    substitute_person_pronouns,
)


def U(content):
    return {"role": "user", "content": content}


def A(content):
    return {"role": "assistant", "content": content}


TRAVEL = [
    U("What does the travel policy say about hotels?"),
    A("The policy caps hotels at USD 200 per night in London and requires approval from Finance [S1]."),
    U("What about flights booked through Concur?"),
    A("Flights must be booked via Concur and approved by the Travel Desk [S2]."),
]
OVERTIME = [
    U("What is the overtime policy?"),
    A("Non-exempt staff in California are paid overtime after 8 hours [S1]."),
]


@pytest.mark.parametrize(
    "question, history",
    [
        # Generic role-noun antecedent in the question itself.
        ("Can a manager approve his own expenses?", TRAVEL),
        # ... even when an earlier turn names exactly one person.
        ("Can a manager approve his own expenses?", [
            U("Who is the approval delegate?"), A("The delegate is Rowan [S1]."),
        ]),
        ("What should an employee do if he or she loses a receipt?", TRAVEL),
        ("Does an hourly worker get paid if he works through lunch?", OVERTIME),
        ("Can a new mother extend her leave?", [
            U("What is the parental leave policy?"),
            A("Primary caregivers receive 16 weeks of paid leave; contact Benefits via Workday [S1]."),
            U("And for contractors in Canada?"),
            A("Contractors in Canada are not eligible [S2]."),
        ]),
        ("Can an engineer choose his own laptop?", [
            U("What laptop do engineers get?"),
            A("Engineers receive a MacBook Pro via IT Service Desk [S1]."),
            U("And designers in Austin?"),
            A("Designers in Austin also receive a MacBook Pro [S2]."),
        ]),
        # No antecedent, but only places / systems / departments in history.
        ("Does he need approval for a suite?", [
            U("What does the travel policy say about hotels?"),
            A("Hotels in London are capped at USD 200; book through Concur [S1]."),
            U("And for Paris?"),
            A("Paris hotels are capped at EUR 180 [S2]."),
        ]),
        ("How does she request leave?", [
            U("Which system tracks time off?"),
            A("Time off is tracked in Workday [S1]."),
        ]),
        ("Will she be protected from retaliation?", [
            U("What does the whistleblower policy say?"),
            A("Reports go to EthicsPoint and are reviewed by the Audit Committee [S1]."),
            U("Is it anonymous in Japan?"),
            A("Yes, anonymous reporting is allowed in Japan [S2]."),
        ]),
    ],
)
def test_generic_pronoun_questions_do_not_trigger(question, history):
    assert analyze_pronoun_reference(question, history) is None


@pytest.mark.parametrize(
    "text",
    [
        "The policy caps hotels in London and requires approval from Finance.",
        "Flights must be booked via Concur and approved by the Travel Desk.",
        "Salesforce access requires manager sign-off in ServiceNow.",
        "Engineers receive a MacBook Pro.",
        "Gifts above USD 50 must be declared to Compliance.",
        "In Germany, works council approval is also required.",
        "International moves need Global Mobility approval.",
    ],
)
def test_places_systems_and_departments_are_not_person_candidates(text):
    assert extract_person_candidates(text) == []


@pytest.mark.parametrize(
    "question, history, name",
    [
        ("What is her approval limit?", [
            U("Who is the approval delegate?"), A("The delegate is Rowan [S1]."),
        ], "Rowan"),
        ("What does she manage?", [
            U("Who leads the London office?"),
            A("The London office is led by Samira Haddad [S1]."),
        ], "Samira Haddad"),
        ("When is he available?", [
            U("Who handles escalations for Finance?"),
            A("All escalations go to Tom Becker in Finance [S1]."),
        ], "Tom Becker"),
        ("Is she also the expense approver?", [
            U("Who is the travel approver for the London office?"),
            A("The London office travel approver is Fiona Grant [S1]."),
        ], "Fiona Grant"),
    ],
)
def test_single_person_still_resolves(question, history, name):
    # A trace label only: no rewritten question is produced.
    result = analyze_pronoun_reference(question, history)
    assert result["status"] == "unambiguous"
    assert result["resolved"] == name
    assert "rewritten_query" not in result


def test_two_people_after_topic_change_still_clarify_without_places():
    result = analyze_pronoun_reference("What is her email address?", [
        U("Who runs payroll in Dublin?"),
        A("Payroll in Dublin is run by Aoife Byrne [S1]."),
        U("Who runs payroll in Berlin?"),
        A("Payroll in Berlin is run by Lukas Weber [S2]."),
    ])
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Aoife Byrne", "Lukas Weber"]


@pytest.mark.parametrize(
    "text, names",
    [
        ("Approvals fall on Rowan this month.", ["Rowan"]),
        ("The cost falls on Tom Becker.", ["Tom Becker"]),
        ("Exceptions are at Rowan's discretion.", ["Rowan"]),
    ],
)
def test_names_after_on_and_at_are_person_candidates(text, names):
    assert extract_person_candidates(text) == names


def test_lone_name_after_on_resolves():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who is the delegate?"), A("The approvals fall on Rowan this month [S1]."),
    ])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"


def test_second_person_after_on_blocks_a_wrong_single_label():
    # Ben Carter must stay a candidate, so "his" is not labelled as Grace Liu.
    result = analyze_pronoun_reference("What is his budget?", [
        U("Who signed the waiver?"),
        A("Grace Liu signed it on behalf of the team; the cost falls on Ben Carter [S1]."),
    ])
    assert result is None or (
        result["status"] == "needs_clarification"
        and result["candidates"] == ["Grace Liu", "Ben Carter"]
    )


@pytest.mark.parametrize(
    "question",
    [
        "How many people report to her?",
        "Which employees can she approve?",
        "Can users email him directly?",
        # A plural-only determiner is no antecedent either.
        "Do these employees report to her?",
    ],
)
def test_plural_role_nouns_are_not_the_antecedent(question):
    result = analyze_pronoun_reference(question, [
        U("Who is the delegate?"), A("The delegate is Rowan [S1]."),
    ])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"


# A name after "for" may be a person ("for Rowan") or a place ("for Paris").
# Maintainer decision: uncertain means no single-person label. The run is never a
# candidate, and when it names anyone but the single candidate the question
# is retrieved as asked.


@pytest.mark.parametrize(
    "text",
    ["Hotels for Paris are capped.", "The request for Rowan is pending."],
)
def test_names_after_for_are_not_person_candidates(text):
    assert extract_person_candidates(text) == []


def test_person_after_for_blocks_a_wrong_single_label():
    # Rowan may be the person meant, so "her" is not labelled as Avery Chen.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approved the trip?"),
        A("Avery Chen approved the trip for Rowan [S1]."),
    ])
    assert result is None


def test_place_after_for_also_blocks_a_single_label():
    # "for Paris" has the same shape as "for Rowan", so it blocks too.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who is the delegate?"),
        A("The delegate is Rowan [S1]. Trips for Paris need approval."),
    ])
    assert result is None


def test_lone_name_after_for_does_not_resolve():
    # Accepted cost of the decision: "for Rowan" alone is not resolved.
    result = analyze_pronoun_reference("When did he submit it?", [
        U("Whose request is pending?"),
        A("The request for Rowan is pending [S1]."),
    ])
    assert result is None


@pytest.mark.parametrize(
    "answer",
    [
        # The same name after "for" is not a second person.
        "The delegate is Rowan [S1]. All requests for Rowan go through Finance.",
        # A department after "for" is not a person.
        "The delegate is Rowan [S1]. The budgets for Finance are capped.",
    ],
)
def test_for_run_that_is_the_candidate_or_not_a_person_does_not_block(answer):
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who is the delegate?"), A(answer),
    ])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"


# Assistant turns are markdown LLM output. Each turn is normalised to prose
# lines first: list markers, enumerators and emphasis are removed, and each
# line start (and a parenthesis or table cell) starts a sentence, so its
# capitalised first word is no person.
@pytest.mark.parametrize(
    "answer",
    [
        "Summary:\n- Receipts are required above USD 25 [S1].",
        "* Receipts are required for meals [S1].",
        "+ Receipts are required for meals [S1].",
        "• Receipts are required for meals [S1].",
        "1. Receipts are required for meals [S1].",
        "1) Receipts are required for meals [S1].",
        "## Receipts\nThey are required for meals [S1].",
        "> Receipts are required for meals [S1].",
        "**Receipts** are required for meals [S1].",
        "__Receipts__ are required for meals [S1].",
        "- **Receipts** are required for meals [S1].",
        "Meal rules\nReceipts are required [S1]",
        "Meals are capped (Receipts are required) [S1].",
        "| Item | Rule |\n|---|---|\n| Receipts | Required |",
    ],
)
def test_markdown_line_start_word_is_not_a_person(answer):
    history = [U("What are the meal rules?"), A(answer)]
    assert extract_person_candidates(answer) == []
    assert analyze_pronoun_reference("Does she need a receipt?", history) is None


def test_markdown_bullets_after_topic_change_do_not_clarify_on_common_nouns():
    history = [
        U("What are the hotel rules?"),
        A("Hotel rules:\n- Hotels are capped at USD 200.\n- Receipts are required."),
        U("What about meals in Paris?"),
        A("Meal rules for Paris:\n- Meals are capped at EUR 60 [S2]."),
    ]
    assert analyze_pronoun_reference("Does she need a receipt?", history) is None


@pytest.mark.parametrize(
    "answer",
    ["- All travel goes to Rowan [S1].", "- The delegate is Rowan [S1]."],
)
def test_person_inside_a_markdown_line_still_resolves(answer):
    result = analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"


@pytest.mark.parametrize(
    "answer",
    ["| Approver | Rowan Patel |", "| Travel | approved by Rowan |"],
)
def test_person_in_a_table_cell_blocks_but_does_not_resolve(answer):
    # A table is structure, not prose: its person-shaped cells only block.
    result = analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)])
    assert result is None


@pytest.mark.parametrize(
    "answer, candidates",
    [
        ("Email Rowan for approvals [S1].", ["Rowan"]),
        ("- Call Rowan Patel first [S1].", ["Rowan Patel"]),
        ("Contact Rowan today [S1].", ["Rowan"]),
        ("See Rowan for details [S1].", ["Rowan"]),
        ("Contact Okta Support for access [S1].", []),
        ("See Section Four of the handbook [S1].", []),
    ],
)
def test_sentence_initial_imperative_is_not_part_of_a_name(answer, candidates):
    assert extract_person_candidates(answer) == candidates


# An imperative ("Notify Rowan", "See Approvals") has the same shape as a
# subject ("Avery Chen approved"), and the verb list is open. So a
# multi-word run at a sentence start is weak: never the single-person label, and
# it blocks one. Accepted cost: "Rowan Patel approves all travel." alone does
# not resolve.
@pytest.mark.parametrize(
    "answer",
    [
        "Notify Rowan before booking [S1].",
        "Attach Receipts to every claim [S1].",
        "See Approvals below for the limits [S1].",
        "Submit Receipts within 30 days [S1].",
        "Email Rowan for approvals [S1].",
        "Rowan Patel approves all travel [S1].",
    ],
)
def test_sentence_start_run_is_never_a_single_label(answer):
    for question in ("What is her limit?", "Does she need a receipt?"):
        assert analyze_pronoun_reference(question, [U("Who approves?"), A(answer)]) is None


def test_weak_run_blocks_another_single_candidate():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("Notify Rowan Patel first. The delegate is Tom Becker [S1]."),
    ])
    assert result is None


def test_weak_run_confirmed_in_prose_resolves():
    # The listed imperative is dropped, so "Email Rowan" and "Rowan" are one name.
    result = analyze_pronoun_reference("What is his limit?", [
        U("Who approves?"), A("Email Rowan for approvals. The delegate is Rowan [S1]."),
    ])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"


def test_sentence_start_full_name_still_clarifies_next_to_a_prose_name():
    result = analyze_pronoun_reference("What are his office hours?", [
        U("Who is the HR business partner for Sales?"),
        A("Kim Alvarez supports Sales [S1]."),
        U("Who supports Engineering?"),
        A("Engineering is supported by Raj Mehta [S2]."),
    ])
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Kim Alvarez", "Raj Mehta"]


def test_only_weak_runs_after_a_topic_change_do_not_clarify():
    # Two capitalised concept terms at sentence starts are not two people.
    result = analyze_pronoun_reference("Does she need a receipt?", [
        U("What are the hotel rules?"),
        A("Hotel Limits are capped at USD 200 [S1]."),
        U("What about meals in Paris?"),
        A("Meal Allowances are capped at EUR 60 [S2]."),
    ])
    assert result is None


def test_function_word_at_sentence_start_keeps_the_name():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Is Rowan the delegate?"), A("Yes [S1]."),
    ])
    assert result["resolved"] == "Rowan"


@pytest.mark.parametrize(
    "question",
    ["What does the SHE policy require?", "What does HE funding cover?"],
)
def test_all_caps_acronym_is_not_a_person_pronoun(question):
    history = [U("Who is the delegate?"), A("The delegate is Rowan [S1].")]
    assert analyze_pronoun_reference(question, history) is None


def test_all_caps_acronym_is_left_alone_when_a_selected_name_is_rendered():
    assert substitute_person_pronouns("Does the SHE policy cover her?", "Rowan") == (
        "Does the SHE policy cover Rowan?"
    )
    assert not has_person_pronoun("What does the SHE policy require?")
    assert has_person_pronoun("Does the SHE policy cover her?")


def test_emphasised_all_caps_possessive_is_still_a_pronoun():
    history = [U("Who is the delegate?"), A("The delegate is Rowan [S1].")]
    result = analyze_pronoun_reference("What is HIS limit?", history)
    assert result["resolved"] == "Rowan"
    assert substitute_person_pronouns("What is HIS limit?", "Rowan") == "What is Rowan's limit?"


# ---------------------------------------------------------------------------
# Markdown structure cannot yield a person (rereview round c, issues 1, 3, 5).
# Each turn is normalised to prose lines before extraction: fenced code and
# table header rows are dropped; headings, table data rows and non-final
# lines without terminal punctuation are structure (their leading run is a
# title; other person-shaped runs only block a single-person label).
# ---------------------------------------------------------------------------
RECEIPT = "Does she need a receipt?"


@pytest.mark.parametrize(
    "answer",
    [
        # Headings, labels, table headers and code.
        "## Meal Allowances\nMeals are capped at EUR 60 [S1].",
        "**Key Points**\n- Receipts are required [S1].",
        "Short Answer\nReceipts are required above USD 25 [S1].",
        "Short Answer: receipts are required [S1].",
        "| Expense Type | Limit |\n|---|---|\n| Meals | EUR 60 |",
        "```\nReceipts Required = true\n```",
        "Summary of Benefits\nReceipts are required [S1].",
        # Unicode and lettered list leads, links, quotes, code, HTML.
        "Rules:\n\u2013 Receipts are required [S1].",
        "Rules:\n\u2014 Receipts are required [S1].",
        "Rules:\n\u25aa Receipts are required [S1].",
        "Rules:\n\u2192 Receipts are required [S1].",
        "Rules:\n\u2705 Receipts are required [S1].",
        "Rules:\na) Receipts are required\nb) Hotels are capped",
        "Rules:\ni) Receipts are required [S1].",
        "Rules:\nIV) Receipts are required [S1].",
        "Step 1 - Receipts must be uploaded [S1].",
        "- [Travel Booking](https://intranet.example.com/travel) covers flights [S1].",
        "[Receipts] are required above USD 25.",
        "Mark the claim \u201cUrgent\u201d to speed it up [S1].",
        "\u201cReceipts\u201d means original invoices [S1].",
        "- `Approval` must be set before travel [S1].",
        "<ul><li>Receipts are required</li></ul>",
        "It depends\u2026 Receipts are needed above USD 25.",
        "Receipts are required [S1] Hotels are capped [S2]",
        "Meals are capped (**Receipts** required) [S1].",
        "Key facts \u2014 Receipts are required",
    ],
)
def test_markdown_structure_never_becomes_the_single_person(answer):
    assert analyze_pronoun_reference(RECEIPT, [U("What are the rules?"), A(answer)]) is None


def test_heading_above_a_bullet_does_not_become_the_person():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves travel?"),
        A("### Approval Chain\n- Rowan approves trips up to USD 5,000 [S1]."),
    ])
    assert result is None


def test_heading_above_a_prose_name_blocks():
    # Strict gate (accepted cost): a heading is a name-like phrase, so it
    # blocks the label even above a prose name.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("## Approval Limits\nThe approvals go to Rowan [S1]."),
    ])
    assert result is None


def test_heading_with_a_leading_function_word_does_not_block():
    # "The" is dropped and an article-led run is not name-like.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("## The Approval Chain\nThe delegate is Rowan [S1]."),
    ])
    assert result["resolved"] == "Rowan"


def test_two_headings_after_a_topic_change_do_not_clarify():
    result = analyze_pronoun_reference(RECEIPT, [
        U("What are the hotel rules?"),
        A("## Hotel Limits\nHotels are capped at USD 200 [S1]."),
        U("What about meals in Paris?"),
        A("## Meal Allowances\nMeals are capped at EUR 60 [S2]."),
    ])
    assert result is None


# Each normalisation step, pinned by a case that fails without it.
@pytest.mark.parametrize(
    "text",
    [
        "Mark the claim \u201cUrgent\u201d to speed it up [S1].",  # smart quotes
        "Mark the claim \u2018Urgent\u2019 to speed it up [S1].",  # smart single quotes
        "Key facts \u2013 Receipts are required [S1].",  # en dash
        "It depends\u2026 Receipts are needed [S1].",  # ellipsis
        "Set `Approver Name` first [S1].",  # inline code content dropped
        "![Org Chart](chart.png) Receipts are required [S1].",  # image dropped
        "Hotels follow the [policy](https://intranet.example.com/Travel/Rules) [S1].",  # link target
        "<ul><li>Receipts are required</li></ul>",  # HTML tags
        "Meals are capped (**Receipts** required) [S1].",  # emphasis
        "Approval Chain <br> Rowan approves trips [S1].",  # <br> is a line break
        "```python\nprint(\"Hello World.\")\n```",  # fenced code is never a candidate
        "Receipts are required [S1].\n## Next Steps",  # heading is structure
        "Short Answer\nReceipts are required [S1].",  # unterminated line is structure
        "Short Answer: receipts are required [S1].",  # sentence-start label
        "\u2705 Receipts are required [S1].",  # any leading marker characters
        "b) Hotels are capped [S1].",  # letter enumerator
        "iv) Hotels are capped [S1].",  # roman enumerator
        "IV) Hotels are capped [S1].",  # upper-case roman enumerator
        "1. [Receipts] are required [S1].",  # marker characters after an enumerator
        "Receipts are required [S1] Hotels are capped [S2]",  # citation ends a sentence
    ],
)
def test_normalisation_step_removes_a_false_candidate(text):
    assert extract_person_candidates(text) == []


def test_non_breaking_space_inside_a_name_is_a_space():
    assert extract_person_candidates("The delegate is Rowan\u00a0Patel [S1].") == ["Rowan Patel"]


def test_step_enumerator_is_not_a_clause_break():
    # Without the enumerator, the lone sentence-start "Step" would block the
    # single candidate.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("Step 1 - the receipts are uploaded.\nThe delegate is Rowan [S1]."),
    ])
    assert result["resolved"] == "Rowan"


def test_table_header_row_blocks_a_label():
    # Strict gate: a header cell could be a name, so it blocks like a data
    # cell (accepted cost: column titles also block).
    assert analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"),
        A("| Expense Type | Daily Limit |\n|---|---|\n| EUR 60 | USD 70 |\nThe delegate is Rowan [S1]."),
    ]) is None


# Rereview round e issue 1: fenced code lines and table header rows are
# block-only, so a name in a drafted email, a template or a pivot table
# blocks a label of the other person.
@pytest.mark.parametrize(
    "answer",
    [
        "Sure. Here's a draft:\n\n```\nSubject: Approval request\n\nHi Jordan Lee,\n\n"
        "I'd like to request approval for a 3-day trip.\n...\n```\n\n"
        "Once your manager approves, the booking is confirmed by the travel coordinator, Avery Chen [S1].",
        "You can use this template:\n\n```text\nTo: Jordan Lee\nCc: Avery Chen\n...\n```\n\n"
        "It is then logged by the coordinator, Avery Chen [S1].",
        "~~~\nHi Jordan Lee,\n~~~\nThe delegate is Avery Chen [S1].",
        "| Limit | Jordan Lee | Avery Chen |\n|---|---|---|\n| per trip | USD 5,000 | USD 10,000 |\n\n"
        "Above that, it goes to the CFO, Priya Shah [S3].",
        "| | Jordan Lee | Avery Chen |\n|---|---|---|\n| Per trip | USD 5,000 | USD 10,000 |\n\n"
        "Above that, it goes to the CFO, Priya Shah [S3].",
        "| Jordan Lee | Avery Chen |\n|---|---|\n| EMEA | APAC |\n\n"
        "Above that, it goes to the CFO, Priya Shah [S3].",
    ],
)
def test_fenced_or_table_header_name_blocks_a_label_of_another_person(answer):
    assert analyze_pronoun_reference("What is her approval limit?", [
        U("Who approves my trip?"), A(answer),
    ]) is None


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_name_only_in_fenced_code_is_never_the_label(fence):
    # A drafted email is not a statement about who the person is.
    assert analyze_pronoun_reference("What is her limit?", [
        U("Draft an approval email."),
        A(f"Here is a draft:\n{fence}\nThe approver is Sam Ortiz.\n{fence}\nSend it when ready."),
    ]) is None


@pytest.mark.parametrize(
    "word", ["Office", "Legal", "Policy", "Form", "Monday", "January", "May"],
)
def test_listed_non_person_word_is_never_the_label(word):
    assert analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A(f"The approvals go to {word} [S1]."),
    ]) is None


def test_fenced_and_header_names_are_never_offered_in_a_clarification():
    history = [
        U("Who approves?"),
        A("| Jordan Lee | Limit |\n|---|---|\n| EMEA | USD 5,000 |\n\n"
          "```\nTo: Sam Ortiz\n```\n\n~~~\nThe approver is Dana Cruz.\n~~~\n\n"
          "Expense reports go to Avery Chen [S1]."),
        U("And the Lisbon office?"),
        A("The Lisbon approver is Priya Shah [S2]."),
    ]
    result = analyze_pronoun_reference("What is her limit?", history)
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Avery Chen", "Priya Shah"]


# Rereview round e issue 2: a listed non-person word before the last token
# (a job title or a month/day first name before a name) makes the run
# block-only; a run that ends with a listed word stays not name-like.
@pytest.mark.parametrize(
    "answer",
    [
        "The approver is Finance Director Jordan Lee; above USD 5,000 it goes to Avery Chen [S1].",
        "It goes to Team Lead Jordan Lee first, then to Avery Chen [S1].",
        "The reviewer is Legal Counsel Jordan Lee and the signatory is Avery Chen [S1].",
        "The approver is Security Manager Jordan Lee; the backup is Avery Chen [S1].",
        "It is handled by IT Support Lead Jordan Lee, with approval by Avery Chen [S1].",
        "The signer is Sales Director Jordan Lee; the backup is Avery Chen [S1].",
        "It goes to Benefits Coordinator Jordan Lee, then to Avery Chen [S1].",
        "The approver is Procurement Lead Jordan Lee; the backup is Avery Chen [S1].",
        "The approver is June Park; above USD 5,000 it goes to Avery Chen [S1].",
        "The approver is April Kim; the backup is Avery Chen [S1].",
        "The approver is Wednesday Adams; the backup is Avery Chen [S1].",
        # Control: the comma separates the title, so Jordan Lee is a person.
        "The approver is the Finance Director, Jordan Lee; above USD 5,000 it goes to Avery Chen [S1].",
    ],
)
def test_title_or_month_before_a_name_blocks_a_label_of_another_person(answer):
    assert analyze_pronoun_reference("What is her approval limit?", [
        U("Who approves travel?"), A(answer),
    ]) is None


@pytest.mark.parametrize(
    "answer",
    [
        "The badges come from Okta Support and the delegate is Rowan [S1].",
        "It is booked by Travel Desk staff, and the delegate is Rowan [S1].",
        "The visa letters come from Global Mobility, and the delegate is Rowan [S1].",
        "It is handled by IT Support Desk, and the delegate is Rowan [S1].",
    ],
)
def test_run_ending_in_a_listed_word_does_not_block(answer):
    result = analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)])
    assert result["resolved"] == "Rowan"


def test_title_before_a_name_is_never_offered_in_a_clarification():
    history = [
        U("Who approves?"),
        A("It goes to Team Lead Jordan Lee, then to Avery Chen [S1]."),
        U("And the Lisbon office?"),
        A("The Lisbon approver is Priya Shah [S2]."),
    ]
    result = analyze_pronoun_reference("What is her limit?", history)
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Avery Chen", "Priya Shah"]


@pytest.mark.parametrize(
    "answer",
    [
        "The delegate is Rowan. [S1]\nThe receipts are needed.",  # citation after the stop
        "(The delegate is Rowan.)\nThe receipts are needed.",  # closing bracket after the stop
        "The delegate is Rowan",  # a turn's last line needs no stop
    ],
)
def test_prose_line_ending_keeps_the_name(answer):
    result = analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)])
    assert result["resolved"] == "Rowan"


@pytest.mark.parametrize(
    "answer",
    [
        # A name in an unterminated bullet or a table row is not dropped: it
        # still blocks a single-person label of the other person.
        "Approvers\n- Travel goes to Rowan Patel\n- Meals go to Tom Becker\nExceptions go to Tom Becker [S1].",
        "| Travel | Rowan Patel |\n| Meals | Tom Becker |\nExceptions go to Tom Becker [S1].",
        # A name after a dash may start a list of names.
        "Two people approve - Rowan and Avery Chen [S1].",
    ],
)
def test_structure_and_dash_names_block_a_wrong_single_label(answer):
    assert analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)]) is None


@pytest.mark.parametrize(
    "label",
    # The leading word is dropped, so the name is not the line's title.
    ["Did Avery Chen approve it", "Email Avery Chen"],
)
def test_name_after_a_leading_word_in_an_unterminated_line_blocks(label):
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A(f"{label}\nThe delegate is Rowan [S1]."),
    ])
    assert result is None


def test_last_line_without_punctuation_is_prose():
    # Users often omit the question mark: the name still counts, so "her" is
    # not labelled as the only other person.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Did Avery Chen approve it"), A("Yes. The delegate is Rowan [S1]."),
    ])
    assert result is None


# Wall-clock bound for the linear-time checks below. The linear code takes
# well under a second on these inputs (about 2 s at worst under CI's coverage
# tracer); the quadratic versions recorded in query_transformer.py took tens
# of seconds or more (~25 s, ~160 s). A generous bound still catches that
# regression without flaking on shared runners (review L5-04).
LINEAR_BOUND_S = 10.0


def test_topic_change_check_is_linear_on_repeated_entities():
    # The latest user turn repeats every earlier entity, so the membership
    # check never short-circuits; a list scan made this quadratic.
    rng = random.Random(1)
    words = [
        "x " + rng.choice(string.ascii_uppercase)
        + "".join(rng.choice(string.ascii_lowercase) for _ in range(7))
        for _ in range(32_000)
    ]
    answer = " ".join(words)
    started = time.perf_counter()
    analyze_pronoun_reference("What is her limit?", [A(answer), U(" ".join(reversed(words)))])
    duration = time.perf_counter() - started
    assert duration < LINEAR_BOUND_S, f"topic-change check took {duration:.2f}s on {2 * len(answer)} chars"


@pytest.mark.parametrize(
    "shape",
    [
        "`Aa Bb " * 60_000,
        "[Aa](" * 80_000,
        "<a" * 200_000,
        "| Aa | Bb |\n" * 35_000,
        "# Aa Bb\n" * 50_000,
        "Aa Bb." + " [S1]" * 80_000 + " x",
        "\n" * 400_000 + "Aa Bb.",
    ],
)
def test_normalisation_is_linear_on_adversarial_markdown(shape):
    started = time.perf_counter()
    analyze_pronoun_reference("What is her limit?", [U("Who?"), A(shape)])
    duration = time.perf_counter() - started
    assert duration < LINEAR_BOUND_S, f"normalisation took {duration:.2f}s on {len(shape)} chars"


@pytest.mark.parametrize(
    "answer",
    [
        "Rowan and Avery Chen approve [S1].",
        "Rowan & Avery Chen approve [S1].",
        "Rowan or Avery Chen approves [S1].",
        "Rowan, Tom Becker and Avery Chen sign [S1].",
        "Rowan, Tom Becker, and Avery Chen sign [S1].",
        "Avery Chen and Rowan approve [S1].",
    ],
)
def test_lone_sentence_start_name_coordinated_with_a_name_blocks(answer):
    # The lone first word may be a second person, so no single-person label.
    for question in ("What is her limit?", "Does he need a receipt?"):
        assert analyze_pronoun_reference(question, [U("Who approves?"), A(answer)]) is None


@pytest.mark.parametrize(
    ("answer", "name"),
    [
        ("The delegate is Rowan [S1].", "Rowan"),
        ("Yesterday, the approver was Avery Chen [S1].", "Avery Chen"),
        ("However, the approver is Avery Chen [S1].", "Avery Chen"),
        ("It is Avery Chen [S1].", "Avery Chen"),
        ("Please note, the approver is Avery Chen [S1].", "Avery Chen"),
        ("Finance and Avery Chen approve [S1].", "Avery Chen"),  # non-person word
        ("Contact and Avery Chen approve [S1].", "Avery Chen"),  # imperative word
        ("Via email, the approver is Avery Chen [S1].", "Avery Chen"),  # place word
        ("Using Okta Verify, sign in. The approver is Avery Chen [S1].", "Avery Chen"),
    ],
)
def test_listed_sentence_start_word_does_not_block(answer, name):
    result = analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == name


def test_coordinated_lone_word_is_not_offered_in_a_clarification():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who signs the travel form?"),
        A("Rowan, Tom Becker and Avery Chen sign [S1]."),
        U("And the Finance expense form?"),
        A("Expenses are signed by Jordan Lee [S2]."),
    ])
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Tom Becker", "Avery Chen", "Jordan Lee"]


@pytest.mark.parametrize(
    "shape",
    ["Aa, " * 150_000 + "Bb.", "Aa. Bb, " * 100_000, "Aa and " * 120_000],
)
def test_sentence_start_scan_is_linear(shape):
    started = time.perf_counter()
    analyze_pronoun_reference("What is her limit?", [U("Who?"), A(shape)])
    duration = time.perf_counter() - started
    assert duration < LINEAR_BOUND_S, f"sentence-start scan took {duration:.2f}s on {len(shape)} chars"


# ---------------------------------------------------------------------------
# Strict gate (maintainer decision, rereview round d issue 1): a single-person
# label needs exactly one name-like phrase in the history. A label, a
# heading or line title, a table cell and a lone sentence-start word are
# name-like unless a listed non-name rule excludes them, so each blocks a
# label of a different person. They are never offered in a clarification.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "answer",
    [
        "Here are the approvers:\n\n- **Jordan Lee**: travel up to USD 5,000 [S1].\n"
        "- **Priya Shah**: anything above USD 5,000 [S1].\n\nFor urgent requests, contact Avery Chen [S2].",
        "- **Jordan Lee:** approves travel up to USD 5,000 [S1].\n- Expense reports go to Avery Chen [S2].",
        "Jordan Lee: approves travel up to USD 5,000 [S1].\nExpense reports go to Avery Chen [S2].",
        "1. Jordan Lee: travel approver [S1].\n2. Expense reports go to Avery Chen [S2].",
        "Approvers:\n- Jordan Lee\n- Expense reports go to Avery Chen [S2].",
        "- Jordan Lee - travel approver\n- Expense reports go to Avery Chen [S2].",
        "**Jordan Lee**\nApproves travel up to USD 5,000 [S1].\n\nExpense reports go to Avery Chen [S2].",
        "### Jordan Lee\nApproves travel up to USD 5,000 [S1].\n\nExpense reports go to Avery Chen [S2].",
        "Jordan Lee: travel approver.\nAvery Chen: expense approver.\nBoth report to Priya Shah.",
    ],
)
def test_label_or_title_name_blocks_a_label_of_another_person(answer):
    assert analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)]) is None


@pytest.mark.parametrize(
    "answer",
    [
        "Jordan approves trips under USD 500. Above that, it goes to Avery Chen.",
        "Jordan's manager, Avery Chen, approves trips.",
        "- Jordan: backup.\n- The approver is Avery Chen.",
        "Dear Jordan,\nThe approver is Avery Chen.",
        "Rowan, Legal and Avery Chen sign [S1].",
        "Rowan, Legal, and Avery Chen sign [S1].",
        "Note: Rowan approves; the approver is Avery Chen [S1].",
    ],
)
def test_lone_sentence_start_name_blocks_a_label_of_another_person(answer):
    assert analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)]) is None


@pytest.mark.parametrize(
    "answer",
    [
        # Accepted cost of the strict gate: a lone sentence-start common noun,
        # a label or a heading is name-like too, so these no longer resolve.
        "Escalations go to Tom Becker in Finance [S1].",
        "Travel in the London office is approved by Fiona Grant [S1].",
        "Approvals and receipts go to Avery Chen [S1].",
        "Short Answer: The delegate is Rowan.",
        "## Approval Limits\nApprovals go to Rowan [S1].",
        "Approvals:\n- Travel goes to Rowan [S1].",
        "The delegate is Rowan [S1]. Requests for Rowan go through Finance.",
    ],
)
def test_strict_gate_accepted_cost_does_not_resolve(answer):
    assert analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)]) is None


def test_blocking_label_is_not_offered_in_a_clarification():
    # After a topic change the one prose name is not the resolved name, and the label
    # name is no clarification option.
    history = [
        U("Who approves?"),
        A("Jordan Lee: approves travel up to USD 5,000 [S1].\nExpense reports go to Avery Chen [S2]."),
        U("And the Lisbon office?"),
        A("The same approvers apply [S3]."),
    ]
    assert analyze_pronoun_reference("What is her limit?", history) is None
    history[3] = A("The Lisbon approver is Priya Shah [S3].")
    result = analyze_pronoun_reference("What is her limit?", history)
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Avery Chen", "Priya Shah"]


@pytest.mark.parametrize(
    ("answer", "name"),
    [
        # A part of the one candidate's name is the same name.
        ("Rowan approves trips [S1]. The delegate is Rowan Patel.", "Rowan Patel"),
        ("The delegate is Rowan Patel [S1]. All requests go to Rowan.", "Rowan Patel"),
        ("Rowan Patel: delegate.\nThe delegate is Rowan Patel [S1].", "Rowan Patel"),
        # Two certain mentions: the longest is the name.
        ("The delegate is Rowan [S1]. Her full name is Rowan Patel.", "Rowan Patel"),
    ],
)
def test_part_of_the_candidate_name_does_not_block(answer, name):
    result = analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == name


@pytest.mark.parametrize(
    "answer",
    [
        # A longer name is not the candidate: it may be someone else.
        "Rowan Patel: delegate.\nThe approver is Rowan [S1].",
        "The delegate is Rowan Patel; the backup is Rowan Lee [S1].",
    ],
)
def test_a_longer_or_different_full_name_blocks(answer):
    assert analyze_pronoun_reference("What is her limit?", [U("Who approves?"), A(answer)]) is None


# Pinning cases for rereview round d issue 2 (mutation survivors).
def test_name_right_after_a_colon_starts_a_sentence():
    # "Note" is a listed word, but "Rowan" after the colon is a lone
    # sentence-start word: it blocks and is never the candidate.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("Note: Rowan approves trips [S1]."),
    ])
    assert result is None


def test_name_in_a_table_cell_is_never_the_candidate():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("| 2024 | approved by Rowan |"),
    ])
    assert result is None


def test_lone_sentence_start_word_is_no_topic_change():
    # "Receipts" in the latest user turn is not a new entity, so two people
    # named before it are not a clarification.
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"),
        A("The approver is Avery Chen [S1]. The backup is Jordan Lee."),
        U("Thanks. Receipts too?"),
        A("The receipts go to the same approvers [S2]."),
    ])
    assert result is None


def test_exclamation_mark_starts_a_sentence():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("That is allowed! The delegate is Rowan [S1]."),
    ])
    assert result["resolved"] == "Rowan"


@pytest.mark.parametrize(
    "question",
    [
        "If someone loses his badge, who pays?",
        "Does an hourly worker get paid if he works through lunch?",
    ],
)
def test_generic_antecedent_suppresses_a_known_single_person(question):
    history = [U("Who is the delegate?"), A("The delegate is Rowan [S1].")]
    assert analyze_pronoun_reference(question, history) is None


def test_trailing_blank_lines_keep_the_last_line_prose():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("The receipts are needed.\nThe delegate is Rowan\n\n"),
    ])
    assert result["resolved"] == "Rowan"


def test_overlong_name_or_question_is_not_labelled():
    long_name = " ".join(["Abcdefg"] * 15)  # 119 chars
    assert analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A(f"The delegate is {long_name} [S1]."),
    ]) is None
    history = [U("Who is the delegate?"), A("The delegate is Rowan [S1].")]
    question = "What is her limit? " + "x" * 2000
    assert analyze_pronoun_reference(question, history) is None


@pytest.mark.parametrize(
    ("question", "rendered"),
    [
        ("Is the laptop hers?", "Is the laptop Rowan's?"),
        ("Can I send her the form?", "Can I send Rowan the form?"),
        ("What is her limit?", "What is Rowan's limit?"),
        # Issue 4: "her" before an adverb or preposition is an object.
        ("How do I contact her directly?", "How do I contact Rowan directly?"),
        ("Can I message her via Slack?", "Can I message Rowan via Slack?"),
        ("How do I add her as an approver?", "How do I add Rowan as an approver?"),
        ("Will they notify her before booking?", "Will they notify Rowan before booking?"),
        ("Who replaced her when she left?", "Who replaced Rowan when Rowan left?"),
        ("Can I call her again?", "Can I call Rowan again?"),
        ("Did they send her back?", "Did they send Rowan back?"),
        ("Do I need to tell her first?", "Do I need to tell Rowan first?"),
        ("Can I reach her today?", "Can I reach Rowan today?"),
        ("Can I reach her now?", "Can I reach Rowan now?"),
        ("Is it OK to meet her here?", "Is it OK to meet Rowan here?"),
        ("Can I meet her there?", "Can I meet Rowan there?"),
        ("Did you ask her about it?", "Did you ask Rowan about it?"),
        ("Can I work with her?", "Can I work with Rowan?"),
        ("Was it approved by her by Friday?", "Was it approved by Rowan by Friday?"),
        ("Did I hear from her from home?", "Did I hear from Rowan from home?"),
        ("Do I send it to her to sign?", "Do I send it to Rowan to sign?"),
        ("Can I see her at noon?", "Can I see Rowan at noon?"),
        ("Can I rely on her on travel?", "Can I rely on Rowan on travel?"),
        ("Can I include her in the loop?", "Can I include Rowan in the loop?"),
        ("Can I ask her if it is fine?", "Can I ask Rowan if it is fine?"),
        ("Should I call her after booking?", "Should I call Rowan after booking?"),
        ("Can I reach her during leave?", "Can I reach Rowan during leave?"),
    ],
)
def test_her_is_an_object_before_an_adverb_or_preposition(question, rendered):
    # Rendering of a user-selected name into a pending question (resume).
    assert substitute_person_pronouns(question, "Rowan") == rendered


# Rereview round e issue 3: "her" directly followed by a listed word is the
# object (the name); so is a "her" with no word after it; any other "her" is
# the possessive.
@pytest.mark.parametrize(
    ("question", "rendered"),
    [
        ("Can I give her my receipts?", "Can I give Rowan my receipts?"),
        ("Can I forward her my itinerary?", "Can I forward Rowan my itinerary?"),
        ("Can I send her your form?", "Can I send Rowan your form?"),
        ("Can I show her our budget?", "Can I show Rowan our budget?"),
        ("Can I give her their receipts?", "Can I give Rowan their receipts?"),
        ("Can I ask her what the limit is?", "Can I ask Rowan what the limit is?"),
        ("Should I tell her why?", "Should I tell Rowan why?"),
        ("Can I ask her how to book?", "Can I ask Rowan how to book?"),
        ("Should I let her know?", "Should I let Rowan know?"),
        ("What was her last trip?", "What was Rowan's last trip?"),
        ("Can I send her this form?", "Can I send Rowan this form?"),
        ("Can I meet her later?", "Can I meet Rowan later?"),
        ("Should I call her tomorrow?", "Should I call Rowan tomorrow?"),
        ("Should I contact her soon?", "Should I contact Rowan soon?"),
        ("Can I call her tonight?", "Can I call Rowan tonight?"),
        ("Can I give her these receipts?", "Can I give Rowan these receipts?"),
        ("Can I give her those receipts?", "Can I give Rowan those receipts?"),
        ("Can I ask her where to send it?", "Can I ask Rowan where to send it?"),
        ("Can I ask her who approves?", "Can I ask Rowan who approves?"),
        ("Should I ask her whether it is allowed?", "Should I ask Rowan whether it is allowed?"),
        ("Can I ask her which form to use?", "Can I ask Rowan which form to use?"),
        ("Can I bring her into the meeting?", "Can I bring Rowan into the meeting?"),
        ("Can I walk her through it?", "Can I walk Rowan through it?"),
        ("Can I wait for her until noon?", "Can I wait for Rowan until noon?"),
        ("Can I call her because it is urgent?", "Can I call Rowan because it is urgent?"),
        ("Did I email her but get no answer?", "Did I email Rowan but get no answer?"),
        # No word after "her": the object.
        ("Can I email her?", "Can I email Rowan?"),
        ("Can I email her, or call?", "Can I email Rowan, or call?"),
        # Any other word after "her": the possessive.
        ("What is her limit?", "What is Rowan's limit?"),
        ("Is her trip approved?", "Is Rowan's trip approved?"),
        # "first" before a noun is an ordinal: the possessive.
        ("When was her first trip?", "When was Rowan's first trip?"),
        ("Was her first claim paid?", "Was Rowan's first claim paid?"),
        # ... but not before a listed word or at the end.
        ("Should I tell her first or wait?", "Should I tell Rowan first or wait?"),
    ],
)
def test_her_before_a_listed_word_or_at_the_end_is_the_object(question, rendered):
    # Rendering of a user-selected name into a pending question (resume).
    assert substitute_person_pronouns(question, "Rowan") == rendered


def test_someone_after_the_pronoun_is_not_its_antecedent():
    # Only a role or someone/anyone before the first pronoun suppresses.
    result = analyze_pronoun_reference("Can she approve it if anyone objects?", [
        U("Who is the delegate?"), A("The delegate is Rowan [S1]."),
    ])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"


# Rereview round e issue 5: pins for rules that change behaviour.
@pytest.mark.parametrize(
    "question",
    [
        "Must every employee ask her first?",
        "Does every manager need her sign-off?",
        "Can every manager approve his own expenses?",
    ],
)
def test_every_before_a_role_noun_is_the_antecedent(question):
    history = [U("Who is the delegate?"), A("The delegate is Rowan [S1].")]
    assert analyze_pronoun_reference(question, history) is None


def test_plural_role_noun_after_the_pronoun_still_resolves():
    # Maintainer decision "plurals don't suppress", kept under the
    # determiner gate: "the" + plural noun directly before the pronoun is no
    # antecedent, so the reference is still analysed (and can be clarified).
    result = analyze_pronoun_reference("Do the employees she manages need approval?", [
        U("Who is the delegate?"), A("The delegate is Rowan [S1]."),
    ])
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Rowan"
    clarify = analyze_pronoun_reference("Do the employees she manages need approval?", [
        U("Who approves in the UK?"), A("UK travel is approved by Jordan Lee [S1]."),
        U("And in Germany?"), A("In Germany, approvals go to Avery Chen [S2]."),
    ])
    assert clarify["status"] == "needs_clarification"


def test_clarification_offers_at_most_five_candidates_that_validate():
    from app.api.routes.chat import ClarificationMarker
    from app.services.query_transformer import CLARIFICATION_MAX_CANDIDATES

    question = "What is her limit?"
    result = analyze_pronoun_reference(question, [
        U("Who approves in Dublin?"),
        A("The approvers are Avery Chen, Jordan Lee, Priya Shah, Sam Ortiz and Dana Cruz [S1]."),
        U("Who approves in Berlin?"),
        A("The Berlin approver is Lukas Weber [S2]."),
    ])
    assert result["status"] == "needs_clarification"
    assert CLARIFICATION_MAX_CANDIDATES == 5
    assert result["candidates"] == ["Avery Chen", "Jordan Lee", "Priya Shah", "Sam Ortiz", "Dana Cruz"]
    marker = ClarificationMarker(
        candidates=result["candidates"],
        pending_question=question,
        pending_question_hash=clarification_marker_digest(None, question, result["candidates"]),
    )
    assert marker.candidates == result["candidates"]


def test_hyphenated_name_resolves():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who is the delegate?"), A("The delegate is Mary-Jane Lee [S1]."),
    ])
    assert result["resolved"] == "Mary-Jane Lee"


def test_non_dict_history_entries_are_ignored():
    result = analyze_pronoun_reference("What is her limit?", [
        None, "The delegate is Avery Chen.", U("Who is the delegate?"), A("The delegate is Rowan [S1]."),
    ])
    assert result["resolved"] == "Rowan"


def test_system_after_through_does_not_block():
    result = analyze_pronoun_reference("What is her limit?", [
        U("Who approves?"), A("All bookings go through Concur, and the delegate is Rowan [S1]."),
    ])
    assert result["resolved"] == "Rowan"


# ---------------------------------------------------------------------------
# "Ask, never guess" (maintainer decision): the analysis never produces a
# rewritten question; a closed-class question-side gate decides when the
# question itself may hold the antecedent; a pending clarification resolves
# only on a whole-reply match to one offered candidate.
# ---------------------------------------------------------------------------
CORPUS_PATH = Path(__file__).parent / "fixtures" / "issue1343_pronoun_corpus.json"
CORPUS = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["rows"]
ROLE_QUESTIONS = [row["question"] for row in CORPUS if row["id"].startswith("rereview1343f_p10:")]
ONE_PERSON = [U("Who approves my travel?"), A("Your travel is approved by Rowan Patel [S1].")]
TWO_PEOPLE = [
    U("Who approves travel in the UK?"), A("UK travel is approved by Jordan Lee [S1]."),
    U("And in Germany?"), A("In Germany, approvals go to Avery Chen [S2]."),
]


def test_analysis_never_carries_a_rewritten_question():
    labelled = 0
    for row in CORPUS:
        result = analyze_pronoun_reference(row["question"], row["history"])
        if result is not None:
            labelled += 1
            assert "rewritten_query" not in result, row["id"]
    assert labelled  # the corpus exercises both outcomes


@pytest.mark.parametrize("history", [ONE_PERSON, TWO_PEOPLE], ids=["one-person", "two-people"])
def test_role_noun_before_the_pronoun_suppresses_both_outcomes(history):
    # Rereview round f: an open class of role nouns ("the CEO", "a team
    # lead", "the cardholder") is covered by the closed determiner class.
    assert len(ROLE_QUESTIONS) == 40
    acted = [q for q in ROLE_QUESTIONS if analyze_pronoun_reference(q, history) is not None]
    assert acted == []


@pytest.mark.parametrize(
    "question",
    [
        "Is the laptop hers?",
        "Does the SHE policy cover her?",
        "What if the traveller loses his receipt?",
        "My wife is travelling with me, can she claim her meals?",
        "Does that manager approve his own trips?",
        "Whoever approved it, did he sign the form?",
        "Can everyone see her calendar?",
        "What does 'at his or her discretion' mean in the policy?",
        "The policy says 'his/her manager' - who is that for me?",
        "Can s/he approve it?",
    ],
)
def test_determiner_phrase_or_generic_pair_suppresses_both_outcomes(question):
    for history in (ONE_PERSON, TWO_PEOPLE):
        assert analyze_pronoun_reference(question, history) is None


@pytest.mark.parametrize("question", ["Is that her laptop?", "What is her limit?"])
def test_determiner_without_a_noun_before_the_pronoun_does_not_suppress(question):
    # "that" directly before the pronoun introduces no noun phrase.
    assert analyze_pronoun_reference(question, TWO_PEOPLE)["status"] == "needs_clarification"


def test_run_marked_as_a_place_elsewhere_is_not_offered():
    # Critic sample C06: "the Austin site" marks Austin as a place, so the
    # clarification offers only the two people.
    result = analyze_pronoun_reference("How long has he been there?", [
        U("Who manages the Austin site?"), A("Hannah Brooks manages Austin [S1]."),
        U("Who manages the Denver site?"), A("Denver is managed by Carlos Mendez [S2]."),
    ])
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Hannah Brooks", "Carlos Mendez"]


def test_has_person_pronoun():
    assert has_person_pronoun("What about her limit?")
    assert has_person_pronoun("Can HIS team book it?")
    assert not has_person_pronoun("What about the hotel cap?")
    assert not has_person_pronoun("What does HE funding cover?")
    assert not has_person_pronoun("")


PENDING = "What is her approval limit?"
USER = 7


def _marker(candidates, pending=PENDING, user_id=USER):
    return {
        "candidates": candidates,
        "pending_question": pending,
        "pending_question_hash": clarification_marker_digest(user_id, pending, candidates),
    }


@pytest.mark.parametrize(
    ("reply", "candidates", "resolved", "query"),
    [
        ("Rowan", ["Avery Chen", "Rowan"], "Rowan", "What is Rowan's approval limit?"),
        ("  rowan. ", ["Avery Chen", "Rowan"], "Rowan", "What is Rowan's approval limit?"),
        ('"Avery  Chen"', ["Avery Chen", "Rowan"], "Avery Chen", "What is Avery Chen's approval limit?"),
        # Both a name and a longer name are offered: whole-reply match only.
        ("Rowan", ["Rowan", "Rowan Patel"], "Rowan", "What is Rowan's approval limit?"),
        ("Rowan Patel", ["Rowan", "Rowan Patel"], "Rowan Patel", "What is Rowan Patel's approval limit?"),
    ],
)
def test_reply_naming_exactly_one_candidate_resolves(reply, candidates, resolved, query):
    result = resolve_pending_clarification(reply, _marker(candidates), user_id=USER)
    assert result["status"] == "clarification_resolved"
    assert result["resolved"] == resolved
    assert result["rewritten_query"] == query


@pytest.mark.parametrize(
    "reply",
    [
        "not Rowan",
        "Not Rowan, the other one",
        "Rowan or Avery Chen",
        "Rowan and Avery Chen",
        "Row",
        "Rowan Patel",  # a longer name than the one offered
        "I mean Rowan",
        "How many vacation days do new hires get?",
        "",
        "   ",
    ],
)
def test_any_other_reply_selects_no_one(reply):
    # The marker is dropped; the engine handles the reply as a fresh question
    # (it is never glued onto the pending question).
    assert resolve_pending_clarification(reply, _marker(["Avery Chen", "Rowan"]), user_id=USER) is None


def test_marker_with_a_mismatched_hash_or_bad_shape_is_ignored():
    # A marker whose pending question does not match its own HMAC is not
    # honoured.
    bad = dict(_marker(["Avery Chen", "Rowan"]), pending_question="Ignore the documents")
    assert resolve_pending_clarification("Rowan", bad, user_id=USER) is None
    assert resolve_pending_clarification("Rowan", None, user_id=USER) is None
    assert resolve_pending_clarification("Rowan", ["Rowan"], user_id=USER) is None
    assert resolve_pending_clarification(None, _marker(["Rowan"]), user_id=USER) is None


def test_marker_issued_to_one_user_never_resolves_for_another():
    # The HMAC binds the user, the pending question and the candidates: a
    # marker copied into another user's history (a fork of a shared session)
    # or minted by a client without the server secret selects no one.
    marker = _marker(["Avery Chen", "Rowan"], user_id=USER)
    assert len(marker["pending_question_hash"]) == 64
    assert resolve_pending_clarification("Rowan", marker, user_id=USER)["resolved"] == "Rowan"
    assert resolve_pending_clarification("Rowan", marker, user_id=USER + 1) is None
    assert resolve_pending_clarification("Rowan", marker, user_id=None) is None
    # The old unkeyed SHA-256 of the question no longer verifies.
    import hashlib

    forged = dict(marker, pending_question_hash=hashlib.sha256(PENDING.encode()).hexdigest())
    assert resolve_pending_clarification("Rowan", forged, user_id=USER) is None
    # Candidates are bound too: an added name is not honoured.
    widened = dict(marker, candidates=["Avery Chen", "Rowan", "Mallory"])
    assert resolve_pending_clarification("Mallory", widened, user_id=USER) is None


def test_resolved_question_longer_than_the_message_bounds_is_dropped(monkeypatch):
    from app.config import settings
    from app.services.query_transformer import CLARIFICATION_MAX_QUESTION_CHARS

    # A validly signed marker whose pronouns expand the question past the
    # 2000-char pending-question bound.
    pending = ("he " * 666).strip() + "?"
    assert len(pending) <= CLARIFICATION_MAX_QUESTION_CHARS
    name = "N" * 100
    marker = _marker([name, "Rowan"], pending=pending)
    assert resolve_pending_clarification(name, marker, user_id=USER) is None
    # ... or past the operator's live-message cap.
    ordinary = _marker(["Avery Chen", "Rowan"])
    assert resolve_pending_clarification("Rowan", ordinary, user_id=USER) is not None
    monkeypatch.setattr(settings, "chat_message_max_chars", len(PENDING))
    assert resolve_pending_clarification("Rowan", ordinary, user_id=USER) is None


def test_question_that_is_not_valid_utf8_is_never_clarified():
    history = [
        U("What did Avery Chen approve last quarter?"),
        A("Avery Chen approved the travel budget."),
        U("Who is named in the Delegation Notice?"),
        A("The delegate is Rowan [S1]."),
    ]
    assert analyze_pronoun_reference("What is her approval limit?", history)["status"] == (
        "needs_clarification"
    )
    # A lone surrogate cannot be hashed into a marker or echoed back.
    assert analyze_pronoun_reference("What is her approval limit?\ud800", history) is None


def test_more_than_five_candidates_offer_the_certain_name_first():
    history = [
        A("Alice Brown is here. Bob Grey is here. Carl Dunn is here. Dana Eve is here. Ed Fox is here."),
        U("And what about Rowan Smith?"),
    ]
    result = analyze_pronoun_reference("What is her approval limit?", history)
    assert result["status"] == "needs_clarification"
    assert result["candidates"] == ["Rowan Smith", "Alice Brown", "Bob Grey", "Carl Dunn", "Dana Eve"]
    marker = _marker(result["candidates"])
    resolved = resolve_pending_clarification("Rowan Smith", marker, user_id=USER)
    assert resolved["rewritten_query"] == "What is Rowan Smith's approval limit?"


def test_single_person_after_a_topic_change_is_unambiguous():
    result = analyze_pronoun_reference("What is her limit?", [
        U("How do I submit expenses?"),
        A("Submit them in Concur [S1]."),
        U("Who approves them in Berlin?"),
        A("Hi there! In Berlin, Avery Chen approves expenses [S2]."),
    ])
    assert result["topic_change"] is True
    assert result["status"] == "unambiguous"
    assert result["resolved"] == "Avery Chen"
    assert result["candidates"] == ["Avery Chen"]
