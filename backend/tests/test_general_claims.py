"""Contracts for structured General Chat research claims."""

from __future__ import annotations

import json

from general_chat.claims import (
    CLAIMS_FORMAT,
    CLAIMS_PROMPT,
    PUBLIC_CLAIMS_FORMAT,
    ClaimStream,
)


def _payload(*claims: dict[str, object]) -> str:
    return json.dumps({"claims": list(claims)})


def test_response_format_is_strict_and_requires_claim_text_and_source_ids() -> None:
    schema = CLAIMS_FORMAT["json_schema"]

    assert CLAIMS_FORMAT["type"] == "json_schema"
    assert schema["strict"] is True
    assert schema["schema"]["required"] == ["claims"]
    assert schema["schema"]["additionalProperties"] is False
    claims_schema = schema["schema"]["properties"]["claims"]
    assert claims_schema["maxItems"] == 10
    claim_schema = schema["schema"]["properties"]["claims"]["items"]
    assert claim_schema["required"] == ["text", "source_ids"]
    assert claim_schema["additionalProperties"] is False
    assert claim_schema["properties"]["source_ids"]["maxItems"] == 2
    assert claim_schema["properties"]["source_ids"]["items"]["type"] == "integer"
    assert claim_schema["properties"]["source_ids"]["items"]["enum"] == list(range(1, 33))
    public_sources = PUBLIC_CLAIMS_FORMAT["json_schema"]["schema"]["properties"]["claims"][
        "items"
    ]["properties"]["source_ids"]
    assert public_sources["minItems"] == 1
    assert public_sources["maxItems"] == 2
    assert PUBLIC_CLAIMS_FORMAT["json_schema"]["name"] != schema["name"]
    assert "at most two distinct source IDs" in CLAIMS_PROMPT
    assert "Address every part" in CLAIMS_PROMPT


def test_stream_hides_partial_json_and_handles_braces_and_quotes_inside_claims() -> None:
    raw = _payload(
        {
            "text": 'The record stores {"release": "July"} as an example.',
            "source_ids": [1, 2],
        }
    )
    stream = ClaimStream({1, 2}, allow_local=False)

    claim_end = raw.rfind("}]") + 1
    chunks = [stream.feed(character) for character in raw[:claim_end]]
    assert all(chunk == "" for chunk in chunks[:-1])
    rendered = chunks[-1]

    assert rendered == 'The record stores {"release": "July"} as an example [1] [2].'
    assert '"claims"' not in rendered
    assert stream.feed(raw[claim_end:], final=True) == ""
    assert stream.feed("ignored", final=True) == ""


def test_claims_are_independent_deduplicated_and_keep_requested_headings() -> None:
    raw = _payload(
        {"text": "## Summary\nThe result was confirmed.", "source_ids": [1]},
        {"text": "## Summary\nThe result was confirmed.", "source_ids": [2]},
        {"text": "The details are current.", "source_ids": [2]},
    )
    rendered = ClaimStream({1, 2}, allow_local=False).feed(raw, final=True)

    assert rendered == (
        "**Summary** The result was confirmed [1].\n"
        "The details are current [2]."
    )
    assert not any(line.startswith("#") for line in rendered.splitlines())


def test_invalid_ids_inline_markers_and_multi_sentence_claims_are_rejected() -> None:
    raw = _payload(
        {"text": "Unsupported source claim.", "source_ids": [9]},
        {"text": "A bool is not a source ID.", "source_ids": [True]},
        {"text": "The text already cites [1].", "source_ids": [1]},
        {"text": "First statement. Second statement.", "source_ids": [1]},
        {"text": "The supported result is stable.", "source_ids": [1]},
    )

    rendered = ClaimStream({1}, allow_local=False).feed(raw, final=True)

    assert rendered == "The supported result is stable [1]."
    assert "[9]" not in rendered


def test_source_id_outside_schema_enum_is_rejected_even_if_present() -> None:
    raw = _payload({"text": "The result is stable.", "source_ids": [33]})

    assert ClaimStream({33}, allow_local=False).feed(raw, final=True) == (
        "I couldn't verify that detail in the available sources."
    )


def test_claim_with_more_than_two_source_ids_is_rejected() -> None:
    raw = _payload({"text": "The result is stable.", "source_ids": [1, 2, 3]})

    assert ClaimStream({1, 2, 3}, allow_local=False).feed(raw, final=True) == (
        "I couldn't verify that detail in the available sources."
    )


def test_local_claims_need_explicit_permission_and_are_labeled() -> None:
    labeled = _payload({"text": "From your materials: The note says July 2022.", "source_ids": []})
    unlabeled = _payload({"text": "The note says July 2022.", "source_ids": []})

    assert ClaimStream(set(), allow_local=True).feed(labeled, final=True) == (
        "From your materials: The note says July 2022."
    )
    assert ClaimStream(set(), allow_local=True).feed(unlabeled, final=True) == (
        "I couldn't verify that detail in the available sources."
    )
    assert ClaimStream(set(), allow_local=False).feed(labeled, final=True) == (
        "I couldn't verify that detail in the available sources."
    )


def test_complete_claim_is_kept_when_later_json_tail_is_malformed() -> None:
    stream = ClaimStream({1}, allow_local=False)
    claim = json.dumps({"text": "The result is stable.", "source_ids": [1]})

    assert stream.feed('{"claims":[' + claim + ",") == "The result is stable [1]."
    assert stream.feed('{"text":"Unparsed', final=False) == ""
    assert stream.feed(' claim"', final=True) == ""


def test_markdown_only_list_and_code_claims_are_rejected() -> None:
    raw = _payload(
        {"text": "## Heading only", "source_ids": [1]},
        {"text": "- List claim.", "source_ids": [1]},
        {"text": "```json\n{\\\"claim\\\":true}\n```", "source_ids": [1]},
        {"text": "| Table claim |", "source_ids": [1]},
        {"text": "The supported claim is complete.", "source_ids": [1]},
    )

    assert ClaimStream({1}, allow_local=False).feed(raw, final=True) == (
        "The supported claim is complete [1]."
    )


def test_malformed_envelopes_duplicate_keys_and_empty_answers_fail_safely() -> None:
    malformed = '{"claims":[{"text":"Looks supported.","source_ids":[1]}],"extra":true}'
    duplicate_key = '{"claims":[],"claims":[]}'

    assert ClaimStream({1}, allow_local=False).feed(malformed, final=True) == (
        "Looks supported [1]."
    )
    assert ClaimStream({1}, allow_local=False).feed(duplicate_key, final=True) == (
        "I couldn't verify that detail in the available sources."
    )
    assert ClaimStream({1}, allow_local=False).feed(_payload(), final=True) == (
        "I couldn't verify that detail in the available sources."
    )


def test_stream_limit_returns_safe_fallback_without_exposing_json() -> None:
    stream = ClaimStream({1}, allow_local=False)

    assert stream.feed("{" * 65_537) == ""
    assert stream.feed("", final=True) == "I couldn't verify that detail in the available sources."
