"""Regression tests for superlinear regex sites (ReDoS hardening).

Each rewritten site must keep the exact result of the original pattern while
its cost grows linearly with input length. Differential tests compare the
rewrite against the original regex on random inputs; timing tests check that
a 4x larger adversarial input costs far less than 16x the time.
"""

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
        got = [(m.start(1), m.end(1)) for m in draft_quality._MD_LINK_RE.finditer(text)]
        assert got == _orig_md_links(text), text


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
        (lambda s: list(draft_quality._MD_LINK_RE.finditer(s)), lambda n: "[" * n),
    ],
    ids=[
        "untrusted_tag",
        "toc_leader-ws",
        "toc_leader-dots",
        "mail_subject_bracket",
        "json_fence",
        "nested_array",
        "markdown_link",
    ],
)
def test_linear_growth(fn, make):
    small, large = make(20_000), make(80_000)
    t_small = max(_best_time(fn, small), 1e-5)
    t_large = _best_time(fn, large)
    # Quadratic growth would be ~16x for 4x input; allow generous slack.
    assert t_large / t_small < 6, (t_small, t_large)
