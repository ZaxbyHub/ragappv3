"""Behavior and scaling guards for General Chat streaming feeders."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time

import httpx
import pytest

from general_chat import engine, repair
from general_chat.claims import (
    _MAX_CLAIMS,
    _MAX_STREAM_CHARS,
    ClaimStream,
    _unique_object,
)
from general_chat.grounding import _MAX_BUFFER, GroundingFilter, _next_boundary
from general_chat.research import FetchedPage


def _claim(text: str = "The supported result is stable.") -> str:
    return json.dumps({"claims": [{"text": text, "source_ids": [1]}]})


def _claim_object(text: str = "The supported result is stable.") -> str:
    return json.dumps({"text": text, "source_ids": [1]})


def _source():
    return [(1, FetchedPage("source", "https://example.test", "The supported result is stable."))]


def _timed(callable_, repeats: int = 5) -> float:
    samples = []
    for _ in range(repeats):
        start = time.perf_counter()
        callable_()
        samples.append(time.perf_counter() - start)
    return min(samples)


def _legacy_think_feed(state, chunk: str, final: bool = False) -> str:
    pending, thinking = state
    pending += chunk
    output = []
    opening, closing = "<think>", "</think>"
    while pending:
        if thinking:
            close_at = pending.find(closing)
            if close_at >= 0:
                pending = pending[close_at + len(closing):]
                thinking = False
                continue
            keep = 0 if final else min(len(pending), len(closing) - 1)
            pending = pending[-keep:] if keep else ""
            break
        open_at = pending.find(opening)
        if open_at >= 0:
            output.append(pending[:open_at])
            pending = pending[open_at + len(opening):]
            thinking = True
            continue
        if final:
            output.append(pending)
            pending = ""
            break
        keep = min(len(pending), len(opening) - 1)
        while keep and not pending.endswith(opening[:keep]):
            keep -= 1
        if keep < len(pending):
            output.append(pending[:-keep] if keep else pending)
        pending = pending[-keep:] if keep else ""
        break
    state[:] = [pending, thinking]
    return "".join(output)


def _legacy_ground_feed(state, text: str, final: bool = False) -> str:
    pending, discarding, filt = state
    pending += text
    out = []
    while pending:
        boundary = _next_boundary(pending)
        if boundary:
            end = boundary.end()
        elif len(pending) > _MAX_BUFFER:
            if not discarding:
                from general_chat.grounding import _UNVERIFIED

                out.append(_UNVERIFIED)
            discarding = True
            pending = pending[-1:]
            break
        elif final:
            end = len(pending)
        else:
            break
        sentence, pending = pending[:end], pending[end:]
        if not discarding:
            out.append(filt._check(sentence))
        discarding = False
    state[:] = [pending, discarding, filt]
    return "".join(out)


class _LegacyClaimStream(ClaimStream):
    """Pre-linearization ClaimStream parser used as a per-call oracle."""

    def __init__(self, valid_ids: set[int], *, allow_local: bool) -> None:
        super().__init__(valid_ids, allow_local=allow_local)
        self._decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
        self._buffer = ""
        self._position = 0

    def feed(self, text: str, final: bool = False) -> str:
        if self._finished:
            return ""
        if not isinstance(text, str):
            raise TypeError("claim stream chunks must be strings")
        if self._invalid or self._overflow:
            if final:
                self._finished = True
                return _unverified() if self._emitted_count == 0 else ""
            return ""
        if len(self._buffer) + len(text) > _MAX_STREAM_CHARS:
            self._overflow = True
            self._buffer = ""
            self._finished = final
            return _unverified() if final and self._emitted_count == 0 else ""
        self._buffer += text
        rendered = self._advance_legacy(final=final)
        if not final:
            return rendered
        self._finished = True
        if self._state != "complete":
            self._invalid = True
        if rendered:
            return rendered
        return _unverified() if self._emitted_count == 0 else ""

    def _skip_whitespace(self) -> None:
        while self._position < len(self._buffer) and self._buffer[self._position] in " \t\r\n":
            self._position += 1

    def _advance_legacy(self, *, final: bool) -> str:
        rendered = []
        while not self._invalid:
            self._skip_whitespace()
            if self._state == "start":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != "{":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "key"
                continue
            if self._state == "key":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != '"':
                    self._invalid = True
                    break
                try:
                    key, end = self._decoder.raw_decode(self._buffer, self._position)
                except json.JSONDecodeError:
                    break
                except (RecursionError, ValueError):
                    self._invalid = True
                    break
                if key != "claims":
                    self._invalid = True
                    break
                self._position = end
                self._state = "colon"
                continue
            if self._state == "colon":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != ":":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "array_start"
                continue
            if self._state == "array_start":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != "[":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "item_or_end"
                continue
            if self._state in {"item_or_end", "item"}:
                if self._position >= len(self._buffer):
                    break
                if self._state == "item_or_end" and self._buffer[self._position] == "]":
                    self._position += 1
                    self._state = "object_end"
                    continue
                if self._buffer[self._position] != "{":
                    self._invalid = True
                    break
                try:
                    value, end = self._decoder.raw_decode(self._buffer, self._position)
                except json.JSONDecodeError:
                    break
                except (RecursionError, ValueError):
                    self._invalid = True
                    break
                self._position = end
                self._claim_count += 1
                if self._claim_count > _MAX_CLAIMS:
                    self._invalid = True
                    break
                validated = self._validated_claim(value)
                if validated is not None:
                    key, markdown = validated
                    if key not in self._seen:
                        if self._emitted_count:
                            rendered.append("\n")
                        rendered.append(markdown)
                        self._seen.add(key)
                        self._emitted_count += 1
                self._state = "after_item"
                continue
            if self._state == "after_item":
                if self._position >= len(self._buffer):
                    break
                delimiter = self._buffer[self._position]
                if delimiter == ",":
                    self._position += 1
                    self._state = "item"
                elif delimiter == "]":
                    self._position += 1
                    self._state = "object_end"
                else:
                    self._invalid = True
                    break
                continue
            if self._state == "object_end":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != "}":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "trailing"
                continue
            if self._state == "trailing":
                if self._position < len(self._buffer):
                    self._invalid = True
                elif final:
                    self._state = "complete"
                break
            if self._state == "complete":
                if self._position < len(self._buffer):
                    self._invalid = True
                break
            self._invalid = True
        return "".join(rendered)


def _unverified() -> str:
    return "I couldn't verify that detail in the available sources."


def _transcript(filter_, chunks, legacy_feed, state):
    # Every sequence ends with an empty final call and another final call.
    actual = [filter_.feed(chunk) for chunk in chunks]
    actual.append(filter_.feed("", final=True))
    actual.append(filter_.feed("ignored after final", final=True))
    expected = [legacy_feed(state, chunk) for chunk in chunks]
    expected.append(legacy_feed(state, "", final=True))
    expected.append(legacy_feed(state, "ignored after final", final=True))
    assert actual == expected


def _claim_transcript(chunks):
    actual, legacy = ClaimStream({1}, allow_local=False), _LegacyClaimStream({1}, allow_local=False)
    results = []
    for chunk, final in [*((chunk, False) for chunk in chunks), ("", True), ("ignored", True)]:
        pair = (actual.feed(chunk, final=final), legacy.feed(chunk, final=final))
        assert pair[0] == pair[1]
        results.append(pair[0])
    return results


def test_think_filter_matches_legacy_for_marker_tails_and_chunk_splits():
    opening, closing = "<think>", "</think>"
    cases = [["visible <think>private</think> next <think>hidden</think> end"]]
    cases.extend([[opening[:k], "tail"] for k in range(1, len(opening))])
    cases.extend([[opening, "private" + closing[:k], "tail"] for k in range(1, len(closing))])
    cases += [["<think>unterminated"], ["<thi", "nk"], ["ordinary", "", ""]]
    representative = "A<think>secret</think>B"
    cases.append(list(representative))
    for chunks in cases:
        _transcript(engine._ThinkFilter(), chunks, _legacy_think_feed, ["", False])


def test_grounding_matches_legacy_for_tables_protected_periods_and_discard():
    cases = [
        ["  | 2024.01 | A. B. | [1]\n", "| 12.5 [1] |\nNext. [1]"],
        ["\t| Date | Name |\n", "| Jan. 12, 2024 | Dr. A. Smith [1] |\nNext. [1]"],
        ["Jan. 12, 2024. Dr. A. Smith arrived. [1]", " More. [1]"],
        ["A claim [", "1] and more. [1]", " final."],
        ["No boundary " + "x" * (_MAX_BUFFER + 1), "continued", " after. [1]"],
        ["No boundary " + "x" * (_MAX_BUFFER + 1), ". final flush"],
        ["x" * (_MAX_BUFFER + 1), "y" * (_MAX_BUFFER + 1), ". end. [1]"],
        ["x " * 2_100, "Dr. " * 1_100, ". end. [1]"],
        ["a.b " * 1_100],
        ["a.b " * 1_100, "tail", ". Next. [1]"],
        ["5 Jan.\n2026. Then", " next. [1]"],
        ["5 Jan.\n2026.\nThen", " next. [1]"],
        ["One. Two", " final"],
        ["The U.S. team met Dr. J. Smith on Jan. 12, 2024. [1] Next.", " e.g. more. [1]"],
        ["  \t| Col. A. B. Jan. 12 | value. [1] |\n", "  | next | row. [1] |\nTail [1]."],
    ]
    for chunks in cases:
        filt = GroundingFilter(_source())
        _transcript(filt, chunks, _legacy_ground_feed, ["", False, filt])


def test_claim_stream_matches_legacy_for_parser_limits_and_malformed_inputs():
    escaped_key = '{"cl\\u0061ims":[{"text":"A \\\"quote\\\", \\\\ slash, } ] braces.","source_ids":[1]}]}'
    escaped_claim = '{"claims":[{"text":"A \\\"quote\\\", \\\\ slash, } ] braces.","source_ids":[1]}]}'
    valid = _claim_object()
    one = _claim("The supported result is stable.")
    two_claims = '{"claims":[' + _claim_object("First claim.") + ',' + _claim_object("Second claim.") + ']}'
    ten_distinct = '{"claims":[' + ','.join(_claim_object(f"Distinct claim {i}.") for i in range(10)) + ']}'
    eleven_distinct = '{"claims":[' + ','.join(_claim_object(f"Distinct claim {i}.") for i in range(11)) + ']}'
    padded = '{"claims":[]}' + " " * (_MAX_STREAM_CHARS - len('{"claims":[]}'))
    padded_one = one + " " * (_MAX_STREAM_CHARS - len(one))
    all_cuts = []
    for text in (escaped_key, escaped_claim, eleven_distinct):
        for cut in range(1, len(text)):
            all_cuts.append([text[:cut], text[cut:]])
    cases = [
        [escaped_key[i:i + 1] for i in range(len(escaped_key))],
        [escaped_claim],
        ['{"claims":[{"text":"A \\\" } tail","source_ids":[1]}]}'],
        ['{"claims":[{"text":"A \\\\ } tail","source_ids":[1]}]}'],
        ['  {"claims": [ {"text":"Whitespace test.","source_ids":[1]} ] }  '],
        ['{"claims":[{"text":}]}'],
        ['{"claims":[{"text":"The supported result is stable.","source_ids":[1]},', '{"text":}]}'],
        ['{"claims":[{"text":"a","text":"b","source_ids":[1]}]}'],
        ['{"claims":[],"claims":[]}'],
        ['{"claims":[' + ','.join([valid] * 10) + ']}'],
        ['{"claims":[' + ','.join([valid] * 11) + ']}'],
        ['{"claims":[' + ','.join([valid] * 10 + [_claim_object("The other result is stable.")]) + ']}'],
        [ten_distinct],
        [eleven_distinct],
        *all_cuts,
        [two_claims],
        [two_claims[: len(two_claims) // 2], two_claims[len(two_claims) // 2:]],
        [two_claims[i:i + 1] for i in range(len(two_claims))],
        [padded],
        [padded, "x"],
        [padded_one],
        [padded_one, "x"],
        [one + " " * (_MAX_STREAM_CHARS - len(one) - 10), "x" * 11],
        ['{"claims":[{"text":"The supported result is stable.","source_ids":[1]},', '{"text":'],
    ]
    for chunks in cases:
        _claim_transcript(chunks)


def test_think_filter_closed_block_flood_scales_linearly():
    def run(blocks):
        filt = engine._ThinkFilter()
        assert filt.feed("<think>x</think>" * blocks + "answer", final=True) == "answer"

    small = _timed(lambda: run(4_000))
    large = _timed(lambda: run(16_000))
    assert large < small * 7 + 0.02
    assert large / 256_000 < 0.000001


def test_grounding_table_row_fragments_skip_protected_scans(monkeypatch):
    import general_chat.grounding as grounding_module

    class CountingPattern:
        def __init__(self, pattern):
            self.pattern = pattern
            self.finditer_calls = 0

        def finditer(self, text):
            self.finditer_calls += 1
            return self.pattern.finditer(text)

        def __getattr__(self, name):
            return getattr(self.pattern, name)

    wrapped = [
        CountingPattern(pattern)
        for pattern in (
            grounding_module._DATE,
            grounding_module._INITIAL_NAME,
            grounding_module._ABBREVIATION,
        )
    ]
    monkeypatch.setattr(grounding_module, "_DATE", wrapped[0])
    monkeypatch.setattr(grounding_module, "_INITIAL_NAME", wrapped[1])
    monkeypatch.setattr(grounding_module, "_ABBREVIATION", wrapped[2])

    text = "| A. B. value."
    filt = GroundingFilter(_source())
    assert [filt.feed(char) for char in text] == [""] * len(text)
    assert [pattern.finditer_calls for pattern in wrapped] == [0, 0, 0]
    assert filt.feed("", final=True) == GroundingFilter(_source()).feed(text, final=True)


def test_grounding_sentence_flood_scales_linearly():
    def run(count):
        filt = GroundingFilter(_source())
        filt.feed("Hi. " * count, final=True)

    small = _timed(lambda: run(250))
    large = _timed(lambda: run(1_000))
    assert large < small * 7 + 0.05
    assert large / 4_000 < 0.00015


def test_grounding_fragmented_no_boundary_stays_linear():
    def run(count):
        filt = GroundingFilter(_source())
        for _ in range(count):
            assert filt.feed("word ") == ""

    small = _timed(lambda: run(200))
    large = _timed(lambda: run(800))
    assert large < small * 7 + 0.05
    assert large / 4_000 < 0.00005


def test_claim_stream_partial_json_updates_scale_linearly():
    partial = '{"claims":[{"text":"' + "x" * 30_000

    def run(length):
        stream = ClaimStream({1}, allow_local=False)
        for char in partial[:length]:
            stream.feed(char)

    small = _timed(lambda: run(5_000))
    large = _timed(lambda: run(30_000))
    assert large < small * 7 + 0.15
    assert large / 30_000 < 0.00002


def test_complete_once_nonstream_filters_think_markers(monkeypatch):
    body = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": " Visible <think>hidden</think> answer "}}]}).encode()

    def handler(_request):
        return httpx.Response(200, json=json.loads(body))

    monkeypatch.setattr(engine, "embedded", lambda: False)
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        engine.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **{k: v for k, v in kwargs.items() if k != "transport"}),
    )
    result = asyncio.run(engine._complete_once(model="local", model_url="http://127.0.0.1/v1", messages=[], max_tokens=64))
    assert result == "Visible  answer"


def test_repair_proposal_filters_split_think_markers(monkeypatch):
    path = "src/target.txt"
    source = b"old value\n"
    response = json.dumps({"search": "old", "replace": "new"})

    async def deltas(**_kwargs):
        yield response[:12] + "<thi"
        yield "nk>hidden</think>" + response[12:]

    monkeypatch.setattr(repair.engine, "_completion_deltas", deltas)
    result = asyncio.run(repair.propose_repair(
        model="local", model_url="http://127.0.0.1/v1", grant_digest="a" * 64,
        path=path,
        files=[{"path": path, "content": source, "size": len(source), "sha256": hashlib.sha256(source).hexdigest()}],
        record={"paths": [path], "profile": "checks", "checks": [{"id": "logic", "outcome": "failed"}]},
    ))
    assert result == b"new value\n"


def test_public_support_pieces_follow_boundary_oracle():
    from general_chat.public_support import _pieces

    text = "The date was Jan. 12, 2024. Another claim [1]. Final."
    expected = []
    pending = text
    while pending:
        boundary = _next_boundary(pending)
        end = boundary.end() if boundary else len(pending)
        expected.append(pending[:end])
        pending = pending[end:]
    pieces = list(_pieces(text))
    assert [piece for piece, prose in pieces if prose] == expected
    assert "".join(piece for piece, _ in pieces) == text
