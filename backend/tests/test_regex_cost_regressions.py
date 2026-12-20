"""Regression tests for superlinear regex sites (ReDoS hardening).

Each rewritten site must keep the exact result of the original pattern while
its cost grows linearly with input length. Differential tests compare the
rewrite against the original regex on random inputs; timing tests check that
a 4x larger adversarial input costs far less than 16x the time.
"""

import os
import random
import re
import time

import pytest

from app.services import (
    content_classifiers,
    draft_prompts,
    draft_quality,
    email_service,
    query_transformer,
    wiki_curator_client,
)

_ALPHABET = [
    "[", "]", "{", "}", "`", "json", " ", "\n", "\t", ".", "…", "1", "2",
    "-", "–", "iv", "x", "a", "(", ")", "<", "/", "untrusted_data", ">",
    "#", "I", "```", "　",
]


def _random_text(rng: random.Random, max_parts: int = 14) -> str:
    return "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, max_parts)))


# --- originals, kept here as the reference the rewrites must match ----------

def _orig_untrusted(text: str) -> str:
    return re.sub(r"<\s*/?\s*untrusted_data\b[^>]*>", "[redacted-boundary-tag]", text, flags=re.I)


def _orig_toc_leader(line: str) -> bool:
    return re.search(
        r"\s*[.…]{2,}\s*(?:\d+(?:\s*[-–]\s*\d+)?|[ivxlcdm]+)\s*$", line, re.I
    ) is not None


def _orig_bracketed(subject: str):
    match = re.search(r"\[([^\]]+)\]", subject)
    return match.group(1) if match else None


def _orig_json_fence(raw: str):
    match = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", raw, re.DOTALL)
    return match.group(1) if match else None


def _orig_fence(text: str):
    match = re.search(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE)
    return match.group(1) if match else None


def _orig_nested_array(text: str):
    match = re.search(r"\[\s*\[.*?\]\s*\]", text, re.DOTALL)
    return match.group(0) if match else None


def _orig_md_links(text: str):
    return [(m.start(1), m.end(1)) for m in re.finditer(r"\[[^\]]*\]\(([^)]*)\)", text)]


# --- differential: rewrite == original on random inputs --------------------

@pytest.mark.parametrize("seed", [1, 2, 3])
def test_rewrites_match_originals_on_random_text(seed):
    rng = random.Random(seed)
    for _ in range(4000):
        text = _random_text(rng)
        assert draft_prompts._neutralize_boundary_tags(text) == _orig_untrusted(text), text
        assert (content_classifiers._TOC_LEADER_RE.search(text) is not None) == _orig_toc_leader(text), text
        assert email_service._first_bracketed(text) == _orig_bracketed(text), text
        assert wiki_curator_client._json_fence_body(text) == _orig_json_fence(text), text
        assert query_transformer._first_nested_array(text) == _orig_nested_array(text), text
        assert query_transformer._fence_body(text) == _orig_fence(text), text
        assert draft_quality._md_link_target_spans(text) == _orig_md_links(text), text


def test_untrusted_tag_pins():
    assert draft_prompts.neutralize_untrusted("a <untrusted_data x> b </untrusted_data>") == (
        "a [redacted-boundary-tag] b [redacted-boundary-tag]"
    )
    # No closing '>' anywhere: the text is left as it is.
    assert draft_prompts._neutralize_boundary_tags("<untrusted_data and more") == "<untrusted_data and more"


def test_bracket_skips_empty_pairs():
    assert email_service._first_bracketed("[] [Vault] x") == "Vault"
    assert email_service._first_bracketed("no brackets") is None
    assert email_service._first_bracketed("[ unclosed") is None


def test_nested_array_and_fence_pins():
    assert query_transformer._first_nested_array('x [["a"], ["b"]] y') == '[["a"], ["b"]]'
    assert wiki_curator_client._json_fence_body('pre ```json\n{"a": 1}\n``` post') == '{"a": 1}'


# --- timing: 4x input must not cost ~16x ----------------------------------

def _best_time(fn, arg, repeats=9):
    best = float("inf")
    for _ in range(repeats):
        start = time.process_time()
        fn(arg)
        best = min(best, time.process_time() - start)
    return best


@pytest.mark.parametrize(
    "fn, make",
    [
        (draft_prompts._neutralize_boundary_tags, lambda n: "<" + " " * n + "untrusted_data"),
        (lambda s: content_classifiers._TOC_LEADER_RE.search(s), lambda n: "a ." + " " * n + "x"),
        (lambda s: content_classifiers._TOC_LEADER_RE.search(s), lambda n: "." * n + "!"),
        (email_service._first_bracketed, lambda n: "[" * n),
        (wiki_curator_client._json_fence_body, lambda n: "```[" * (n // 4)),
        (query_transformer._first_nested_array, lambda n: "[ " * n),
        (query_transformer._fence_body, lambda n: "```" + "\n " * (n // 2)),
        (draft_quality._md_link_target_spans, lambda n: "[a](" * (n // 4)),
    ],
    ids=[
        "untrusted_tag",
        "toc_leader-ws",
        "toc_leader-dots",
        "mail_subject_bracket",
        "json_fence",
        "nested_array",
        "fence_body",
        "markdown_link",
    ],
)
@pytest.mark.skipif(
    os.environ.get("RAG_WINDOWS_CONTAINER") == "1",
    reason=(
        "timing-based growth bound; flaky under the process-isolated Windows "
        "container runner load (also fails locally under load). The linear "
        "property is verified on the faster CI runners."
    ),
)
def test_linear_growth(fn, make):
    small, large = make(20_000), make(80_000)
    t_small = max(_best_time(fn, small), 1e-5)
    t_large = _best_time(fn, large)
    # Quadratic growth would be ~16x for 4x input; allow generous slack.
    assert t_large / t_small < 6, (t_small, t_large)


# --- entry-point pins: the public callers, not the private helpers ----------

def test_markdown_link_masks_target_via_mask_excluded_spans():
    text = "see [docs](https://example.com/a) now"
    masked = draft_quality.mask_excluded_spans(text).masked
    assert len(masked) == len(text)
    assert "example.com" not in masked
    assert masked.startswith("see [docs](") and masked.endswith(") now")


def test_json_fence_extract_json_entry():
    assert wiki_curator_client.extract_json('pre ```json\n{"a": 1}\n``` post') == {"a": 1}
    assert wiki_curator_client.extract_json("```json\n[1, 2]\n```") == [1, 2]


def test_nested_array_planner_entry():
    planner = query_transformer.QueryPlanner.__new__(query_transformer.QueryPlanner)
    assert planner._parse_plan_response('Plan: ["alpha", "beta"] done') == ["alpha", "beta"]
    assert planner._parse_plan_response('x [["a"], ["b"]] y') == ["a"]


def test_fence_body_pins():
    assert query_transformer._fence_body('pre ```json\n["a"]\n``` post') == '["a"]'
    assert query_transformer._fence_body("```\n[1]\n```") == "[1]"
    assert query_transformer._fence_body("```json [1]```") is None
    assert query_transformer._fence_body("no fence here") is None


def test_nested_array_bracket_only_still_raises_recursion_error():
    # Bracket-only input is not valid JSON. The parse error is not caught, so
    # RecursionError escapes from both public parsers. This pins that behaviour.
    with pytest.raises(RecursionError):
        wiki_curator_client.extract_json("[" * 100_000)
    planner = query_transformer.QueryPlanner.__new__(query_transformer.QueryPlanner)
    with pytest.raises(RecursionError):
        planner._parse_plan_response("[" * 100_000)


def test_mail_subject_vault_name_entry():
    service = email_service.EmailIngestionService.__new__(email_service.EmailIngestionService)
    assert service._extract_vault_name("[] [Vault] x") == "Vault"
    assert service._extract_vault_name("Re: notes #Work") == "Work"
    assert service._extract_vault_name("[ unclosed #tag") == "tag"
    assert service._extract_vault_name("nothing here") is None


def test_toc_leader_classification_entry():
    toc = "Contents\nIntro .......... 1\nMethod ...... 2-4\nAppendix ...... iv"
    assert content_classifiers.is_toc_only_text(toc)
    assert content_classifiers.is_toc_text("Intro .......... 1\nMethod ...... 2-4\nAppendix ...... iv")
    assert not content_classifiers.is_toc_only_text("Intro is 5 long.\nMore is 6 long.")


def test_planner_entry_adversarial_fence_returns_fast():
    # Entry-point pin for the changed caller: the pathological fence input
    # goes through the public parser, not only the helper. It must return
    # promptly, and at most one item, which plan() collapses to the original
    # query (the fallback). A multi-item plan here would be a regression.
    import time

    planner = query_transformer.QueryPlanner.__new__(query_transformer.QueryPlanner)
    raw = "```" + "\n " * 20_000
    started = time.perf_counter()
    parsed = planner._parse_plan_response(raw)
    assert time.perf_counter() - started < 1.0
    assert len(parsed) <= 1
