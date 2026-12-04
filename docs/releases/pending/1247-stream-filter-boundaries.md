# Streamed answer starts no longer depend on chunk boundaries; truncated or endless streams fail honestly (#1247)

## Summary

Before any answer text has streamed, the text `LLMClient.chat_completion_stream` yields is
now the same however the provider splits the SSE content into chunks. A stream that ends without signalling completion,
or runs past a total time budget, is now reported as a failure instead of a complete
answer.

## Behavior changes

- **The reasoning filter is chunk-independent at the start of the response.** The content-channel filter moved into a
  small private `_ThinkStreamFilter` (`feed` per delta, `finish` at stream end):
  - An answer that follows `Thinking Process: ... </think>` in the same chunk is
    delivered. Before, the rest of that chunk and the whole answer were dropped.
  - `_rhs` closes only a block opened by `_lhs`; `</think>` closes `<think ...>` and
    `Thinking Process:` blocks. An identifier such as `expr_rhs` inside a `<think>`
    block no longer ends it and leaks the remaining reasoning plus a literal `</think>`.
  - Text held as a possible marker prefix (`<`, `Th`, leading whitespace) is flushed at
    `[DONE]` (before the tail drain) or when the stream ends. Before, it was silently dropped. An unterminated reasoning block is
    still never shown.
  - At the start of a response, leading whitespace and a `<think` tag split inside its
    attributes (`<think ` + `type="r">`) are held until the tag completes, so the block is
    filtered. Before, `"\n<thi"` + `"nk>..."` and the attribute split leaked the reasoning.
    A held prefix longer than `_PREFIX_HOLD_LIMIT` (4096 characters) that has still not
    completed a marker is released as answer text, which bounds the filter's per-chunk cost.
  - A reasoning block that closes before any answer text keeps the filter at the start of
    the response, so a second `<think>` block split across chunks is still filtered.
  - Leading whitespace before `Thinking Process:` or `_lhs` at the start of the response
    is kept and the block after it is filtered (a whitespace-prefixed `Thinking Process:`
    was previously passed through as answer text).
- **A stream with neither `[DONE]` nor a `finish_reason` is incomplete.** The content
  received is still yielded, then `LLMError` is raised and `last_metrics["status"]` is
  `"incomplete"`. The circuit breaker is neither credited nor charged. A stream that
  omits `[DONE]` but reported a `finish_reason` is still a complete answer. The chat
  stream surfaces the error as an `LLM_ERROR` event after the partial answer, and the Draft
  Room compile call raises `LLMError` instead of returning the truncated text, which the
  Draft Room retries as transient up to `draft_transient_retry_limit` before failing the
  stage as provider-unavailable. `/metrics` provider-call telemetry counts both
  `incomplete` and `deadline_exceeded` as `partial` (previously such streams were `ok`).
- **One streamed generation has a total deadline.** The `stream_total_deadline_seconds`
  setting (`STREAM_TOTAL_DEADLINE_SECONDS`, default 3600 s) bounds the whole SSE read loop; httpx's timeout only bounds each read. On
  expiry `LLMError` is raised, `last_metrics["status"]` is `"deadline_exceeded"`, the
  breaker is not charged, and a held HALF_OPEN trial slot is released. The deadline is
  measured from the start of the stream and enforced only while waiting on the provider:
  time the caller spends between chunks counts toward it, but that work is never
  cancelled; the caller gets `LLMError` on its next read. The post-`[DONE]` tail drain stays outside it, bounded by its own 5 s per-read idle timeout.

## Not changed

- The reasoning channel (`ReasoningDelta`, #554) and the non-streaming sanitizer.
- Once answer text has streamed, bare `_lhs` / `Thinking Process:` are ordinary text
  (#227), and a `<think>` tag is recognised only when it arrives complete in one chunk.
- The 1 MB thinking-buffer overflow guard (now pinned by tests).

## Migration

No migration required.
