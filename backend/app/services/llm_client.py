"""
OpenAI-compatible LLM chat client using httpx.
"""

import asyncio
import hashlib
import json
import logging
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Dict, List, Optional, Set, Union

import httpx

from app.config import settings, settings_publication_lock
from app.services.circuit_breaker import (
    BreakerNeutralError,
    CircuitBreakerError,
    create_llm_circuit_breaker,
    is_outage_status,
)
from app.services.egress_guard import authorize_request_url
from app.services.model_provider_policy import ProviderPolicyError
from app.services.ssrf import URLBlocked, assert_url_safe
from app.services.telemetry import (
    correlation_headers as _correlation_headers,
)
from app.services.telemetry import start_span
from app.utils.assistant_sanitizer import sanitize_assistant_content

logger = logging.getLogger(__name__)

# Dedicated pool for the assistant sanitizer (issue #1215). Route handlers run
# their blocking SQLite work through ``asyncio.to_thread``, i.e. the loop's
# default executor; sanitizer passes dispatched there could occupy every
# worker under concurrent completions and queue that SQL behind them. The
# passes are CPU-bound and serialize on the GIL, so more workers add no
# throughput; two keep one long pass from holding up every other completion.
# Created lazily (importing this module spawns no threads) and recreated after
# the lifespan shutdown releases it (:func:`shutdown_sanitizer_executor`).
_SANITIZER_MAX_WORKERS = 2
_sanitizer_executor: Optional[ThreadPoolExecutor] = None
_sanitizer_executor_lock = threading.Lock()


def _get_sanitizer_executor() -> ThreadPoolExecutor:
    global _sanitizer_executor
    with _sanitizer_executor_lock:
        if _sanitizer_executor is None:
            _sanitizer_executor = ThreadPoolExecutor(
                max_workers=_SANITIZER_MAX_WORKERS,
                thread_name_prefix="llm-sanitize",
            )
        return _sanitizer_executor


def shutdown_sanitizer_executor() -> None:
    """Release the sanitizer pool (lifespan shutdown hygiene).

    Queued passes are cancelled; a running pass finishes on its own (the
    sanitizer is linear in its input, issue #1215). ``wait=False`` so the
    shutdown never blocks on it.
    """
    global _sanitizer_executor
    with _sanitizer_executor_lock:
        if _sanitizer_executor is not None:
            _sanitizer_executor.shutdown(wait=False, cancel_futures=True)
            _sanitizer_executor = None


def _summarize_provider_body(status: int, text: str) -> str:
    """Bounded summary of a provider error body (issue #982 Family A).

    Provider bodies can echo the request payload (token-overflow errors
    quote the offending input), so raised messages that consumers may log
    at default level carry only length + a hex fingerprint; the full body
    is logged at DEBUG at the construction site (embeddings precedent,
    PR #981).
    """
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:10]
    return f"HTTP error {status} (body_len={len(text)}, body_sha256={digest})"


_MAX_THINKING_BUFFER = 1024 * 1024  # 1MB max thinking buffer

# Seconds allowed for the post-``[DONE]`` tail drain (issue #719 / R2-L5-C01).
# The generation is already complete when the drain runs, so the tail is pure
# connection-reuse housekeeping: it must be bounded and must never be able to
# charge the breaker or fail a delivered answer. Short by design — a server
# that trickles keep-alive comments after ``[DONE]`` must not pin the request
# past the read timeout (review PRR-001 / F-1).
_STREAM_TAIL_DRAIN_TIMEOUT = 5.0

# The head of a <think> open tag, case-insensitively (<think>, <THINK>,
# <Think foo="bar">). The complete opener is located by ``_find_think_open``:
# a regex for it would need an unbounded ``[^>]*`` tail, which costs a scan
# of the rest of the buffer at every candidate head (issue #1305).
_THINK_OPEN_HEAD_RE = re.compile(r"<think", re.IGNORECASE)
# Whitespace as the regex engine defines it (the class the old opener used).
_WHITESPACE_RE = re.compile(r"\s")
# One C-level match consumes a leading whitespace run in the prefix hold path.
_WHITESPACE_RUN_RE = re.compile(r"\s*")
# Matches any case variant of </think>
_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
# Matches a ``<think`` open tag whose attribute run has not reached ``>`` yet
# (e.g. ``<think type="r`` split mid-attribute) — the prefix-region filter
# holds such a buffer instead of yielding it (issue #1247).
_THINK_PARTIAL_ATTR_RE = re.compile(r"<think\s[^>]*\Z", re.IGNORECASE)
# Full "Thinking Process:" literal used for the anchored startswith check
# that distinguishes a real qwen3.5-122b prefix marker from a benign
# mid-content occurrence (e.g. quoted from a RAG document).
_THINKING_PROCESS_MARKER = "Thinking Process:"

# Longest response prefix the stream filter holds while it might still be an
# open marker (leading whitespace, a partial ``<think`` attribute run). Bounds
# the per-chunk rescan cost; a longer held prefix is released as answer text.
_PREFIX_HOLD_LIMIT = 4096


def _find_think_open(text: str, start: int = 0) -> Optional[tuple[int, int]]:
    """Bounds of the first complete ``<think ...>`` opener, as
    ``<think(?:\\s[^>]*)?>`` matches it, in time linear in ``len(text)`` (issue #1305)."""
    search_pos = start
    while (head := _THINK_OPEN_HEAD_RE.search(text, search_pos)) is not None:
        start, end = head.start(), head.end()
        if end < len(text):
            if text[end] == ">":
                return start, end + 1
            if _WHITESPACE_RE.match(text, end):
                tag_end = text.find(">", end + 1)
                # no '>' after this head: no later head can have one either
                return None if tag_end < 0 else (start, tag_end + 1)
        search_pos = start + 1
    return None


class _ThinkStreamFilter:
    """Incremental content-channel reasoning filter for streamed answers.

    Before any answer text is yielded, and for complete markers, its output
    does not depend on how the provider split the content into chunks
    (issue #1247). Once answer text has streamed, a ``<think>`` tag is
    recognised only if it arrives whole within one feed (issue #227 rule). ``feed`` returns
    the text safe to yield now (possibly ``""``); ``finish`` returns the
    held non-reasoning text at stream end (``""`` inside a reasoning block,
    so an unterminated block never leaks).

    Modes: ``prefix`` (nothing yielded yet), ``content`` and ``thinking``.
    Open markers: ``<think ...>`` anywhere (``think``); ``Thinking Process:``
    and ``_lhs`` only at the start of the response, after optional
    whitespace (``process`` / ``lhs``) — once answer text has streamed those
    bare substrings are ordinary content (issue #227). Close markers:
    ``</think>`` (any case) closes ``think`` and ``process``; ``_rhs``
    closes only ``lhs``.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._think_chunks: List[str] = []
        self._think_len = 0
        self._think_tail = ""
        self._mode = "prefix"
        self._opener: Optional[str] = None
        # Set once non-whitespace answer text has been returned.
        self._shown = False

    @property
    def buffer(self) -> str:
        if self._mode == "thinking":
            return "".join(self._think_chunks)
        return self._buffer

    @buffer.setter
    def buffer(self, value: str) -> None:
        self._buffer = value

    @property
    def buffer_length(self) -> int:
        return self._think_len if self._mode == "thinking" else len(self._buffer)

    def _append_thinking(self, text: str) -> None:
        if text:
            self._think_chunks.append(text)
            self._think_len += len(text)

    def _trim_thinking(self) -> None:
        if self._think_len > _MAX_THINKING_BUFFER // 2:
            kept = "".join(self._think_chunks)[-256:]
            self._think_chunks = [kept] if kept else []
            self._think_len = len(kept)
            overlap = 3 if self._opener == "lhs" else 7
            self._think_tail = kept[-overlap:]

    def _open(self, opener: str) -> None:
        self._mode = "thinking"
        self._opener = opener
        self._think_chunks.clear()
        self._think_len = 0
        self._think_tail = ""
        self._buffer = ""

    def feed(self, text: str) -> str:
        pending = self._buffer + text
        self._buffer = ""
        cursor = 0
        out: List[str] = []
        out_has_text = False
        while cursor < len(pending) or self._mode == "thinking":
            if self._mode == "thinking":
                close_tag = "_rhs" if self._opener == "lhs" else "</think>"
                overlap = len(close_tag) - 1
                if self._think_tail:
                    new_text = pending[cursor:]
                    window = self._think_tail + new_text
                    if self._opener == "lhs":
                        close_start = window.find(close_tag)
                        close_end = (
                            close_start + len(close_tag) if close_start >= 0 else -1
                        )
                    else:
                        close_match = _THINK_CLOSE_RE.search(window)
                        close_end = close_match.end() if close_match else -1
                    if close_end < 0:
                        self._append_thinking(new_text)
                        self._think_tail = window[-overlap:]
                        self._trim_thinking()
                        break
                    newly_consumed = max(0, close_end - len(self._think_tail))
                    cursor += newly_consumed
                else:
                    if self._opener == "lhs":
                        close_start = pending.find(close_tag, cursor)
                        close_end = (
                            close_start + len(close_tag) if close_start >= 0 else -1
                        )
                    else:
                        close_match = _THINK_CLOSE_RE.search(pending, cursor)
                        close_end = close_match.end() if close_match else -1
                    if close_end < 0:
                        new_text = pending[cursor:]
                        self._append_thinking(new_text)
                        self._think_tail = new_text[-overlap:]
                        self._trim_thinking()
                        break
                    cursor = close_end
                shown = self._shown or out_has_text
                self._mode = "content" if shown else "prefix"
                self._opener = None
                self._think_chunks.clear()
                self._think_len = 0
                self._think_tail = ""
            elif self._mode == "prefix":
                ws_match = _WHITESPACE_RUN_RE.match(pending, cursor)
                ws = ws_match.end() if ws_match is not None else cursor
                if pending.startswith("_lhs", ws):
                    logger.debug(
                        "Filtering thinking content from model response (_lhs/_rhs pattern)"
                    )
                    piece = pending[cursor:ws]
                    out.append(piece)
                    out_has_text = out_has_text or bool(piece.strip())
                    cursor = ws + len("_lhs")
                    self._open("lhs")
                elif pending.startswith(_THINKING_PROCESS_MARKER, ws):
                    logger.debug(
                        "Filtering thinking content from model response (Thinking Process pattern)"
                    )
                    piece = pending[cursor:ws]
                    out.append(piece)
                    out_has_text = out_has_text or bool(piece.strip())
                    cursor = ws + len(_THINKING_PROCESS_MARKER)
                    self._open("process")
                else:
                    open_match = _find_think_open(pending, ws)
                    if open_match is not None and open_match[0] == ws:
                        logger.debug(
                            "Filtering thinking content from model response (<think> pattern)"
                        )
                        piece = pending[cursor:ws]
                        out.append(piece)
                        out_has_text = out_has_text or bool(piece.strip())
                        cursor = open_match[1]
                        self._open("think")
                        continue
                    prefix = pending[ws:]
                    remaining_len = len(pending) - cursor
                    if (
                        "<think".startswith(prefix.lower())
                        or _THINKING_PROCESS_MARKER.startswith(prefix)
                        or "_lhs".startswith(prefix)
                        or _THINK_PARTIAL_ATTR_RE.match(prefix)
                    ) and remaining_len <= _PREFIX_HOLD_LIMIT:
                        self._buffer = pending[cursor:]
                        break
                    self._mode = "content"
            else:
                open_match = _find_think_open(pending, cursor)
                if open_match is None:
                    piece = pending[cursor:]
                    out.append(piece)
                    out_has_text = out_has_text or bool(piece.strip())
                    cursor = len(pending)
                    break
                logger.debug(
                    "Filtering thinking content from model response (<think> pattern)"
                )
                piece = pending[cursor:open_match[0]]
                out.append(piece)
                out_has_text = out_has_text or bool(piece.strip())
                cursor = open_match[1]
                self._open("think")
        result = "".join(out)
        if out_has_text:
            self._shown = True
        return result

    def finish(self) -> str:
        held = "" if self._mode == "thinking" else self.buffer
        self._buffer = ""
        self._think_chunks.clear()
        self._think_len = 0
        self._think_tail = ""
        self._opener = None
        return held

# Legacy hardcoded generation budget; still the signature default of
# chat_completion/chat_completion_stream (a pinned contract test asserts
# the default equals 32768).
_DEFAULT_MAX_TOKENS = 32768

# finish_reason tokens that mean "the generation was cut by the output token
# budget" (issues #1075/#1076). OpenAI-compatible servers report "length";
# Anthropic-compatible servers report "max_tokens" as their stop reason and
# some OpenAI-compatible gateways report "max_length". Every truncation guard
# tests membership in this set — never a literal comparison — so the
# vocabulary has one edit point. Non-truncation tokens ("stop", None, or an
# omitted field) are accepted as complete generations.
TRUNCATION_FINISH_REASONS = frozenset({"length", "max_tokens", "max_length"})
_AUX_REPORTABLE_FINISH_REASONS = frozenset({"stop", "tool_calls", "content_filter"})


@dataclass
class _AuxiliaryCompletion:
    finish_reason: Optional[str] = None
    reasoning_present: Optional[bool] = None


_auxiliary_completion: ContextVar[Optional[_AuxiliaryCompletion]] = ContextVar(
    "auxiliary_completion", default=None,
)


def auxiliary_deadline() -> float:
    """Monotonic deadline that can be shared with a caller's existing retry."""
    return asyncio.get_running_loop().time() + settings.auxiliary_request_timeout_seconds


async def auxiliary_chat_completion(
    client: "LLMClient", site: str, *args: Any, deadline: Optional[float] = None, **kwargs: Any
) -> str:
    """Bound optional provider work while retaining the client's string API."""
    if deadline is None:
        deadline = auxiliary_deadline()
    if asyncio.get_running_loop().time() >= deadline:
        raise LLMError(f"Auxiliary model call {site} exceeded its time budget")

    completion = _AuxiliaryCompletion()
    token = _auxiliary_completion.set(completion)
    try:
        async with asyncio.timeout_at(deadline):
            response = await client.chat_completion(*args, **kwargs)
    except TimeoutError:
        # The auxiliary SLA cancels the attempt without charging the shared
        # provider breaker. Provider-reported failures still use its policy.
        raise LLMError(f"Auxiliary model call {site} exceeded its time budget") from None
    except ProviderPolicyError:
        raise
    except Exception as exc:
        # Keep typed provider diagnostics without forwarding exception text,
        # which may carry URLs, response content, or other provider details.
        cause = exc.__cause__ if isinstance(exc, LLMError) else None
        if isinstance(cause, httpx.HTTPStatusError):
            detail = f"provider returned HTTP {cause.response.status_code}"
        elif isinstance(cause, httpx.TimeoutException):
            detail = "provider request timed out"
        else:
            detail = type(exc).__name__
        raise LLMError(f"Auxiliary model call {site} failed ({detail})") from exc
    finally:
        _auxiliary_completion.reset(token)

    if not response or not response.strip():
        logger.warning(
            "Auxiliary model call %s returned empty content (finish_reason=%s, reasoning_present=%s)",
            site,
            completion.finish_reason or "unknown",
            completion.reasoning_present if completion.reasoning_present is not None else "unknown",
        )
        return ""
    return response


class _UnsetMaxTokens(int):
    """Sentinel for "the caller did not pass ``max_tokens``.

    Compares equal to the legacy default (32768) so the pinned signature
    contract (``inspect.signature(...).parameters["max_tokens"].default
    == 32768``) keeps holding, while ``isinstance`` still distinguishes an
    explicitly-passed 32768 from the default at runtime — an explicit value
    is never overridden by the client's configured per-mode budget
    (ENH-015, issue #494).
    """

    pass


_UNSET_MAX_TOKENS = _UnsetMaxTokens(_DEFAULT_MAX_TOKENS)


@dataclass(frozen=True)
class ReasoningDelta:
    """One provider reasoning chunk, surfaced on its own typed channel.

    ``chat_completion_stream`` yields these alongside (never instead of) the
    plain-``str`` answer-content chunks (issue #554). Consumers that only
    want the answer discriminate with ``isinstance(chunk, str)``; reasoning
    never enters the content pipeline or the think-tag filter.
    """

    text: str


# chat_template_kwargs keys that switch a chat template's reasoning off when
# set to False (issue #554): Qwen3.5+/LFM3 templates read ``enable_thinking``;
# GigaChat 4 templates read ``reasoning`` (default ON when omitted).
NO_THINK_TEMPLATE_KEYS = ("enable_thinking", "reasoning")

_LFM3_RE = re.compile(r"lfm-?3")
_NO_CONTROL_WARNED: set = set()


def _family_no_think_key(model: Optional[str]) -> Optional[str]:
    """Template key verified for the model-name family, or None."""
    name = model.lower() if isinstance(model, str) else ""
    if "qwen" in name or _LFM3_RE.search(name):
        return "enable_thinking"
    if "gigachat" in name:
        return "reasoning"
    return None


def select_no_think_chat_template_kwargs(
    model: Optional[str],
    control: str = "auto",
) -> Optional[Dict[str, Any]]:
    """Select the no-think chat-template control for a model (issue #554).

    ``control`` is the operator's reasoning-control setting:

    * ``"auto"`` — only model families with a *verified* chat-template
      mechanism get a control, matched case-insensitively as a substring of
      the model id: Qwen (``qwen/qwen3.5``, ``Qwen3-Coder-30B``) and LFM3
      (``lfm3-1.7b``, ``LFM-3-Flash``) document
      ``{'enable_thinking': False}``; GigaChat 4 documents
      ``{'reasoning': False}``. Any other family — including empty/missing
      names and models served under an alias — gets ``None``: a warning is
      logged and no control is sent, failing open rather than handing a
      model a kwarg it may not honor.
    * ``"enable_thinking"`` / ``"reasoning"`` — force that key (the
      operator knows the template; e.g. a GigaChat build served as
      ``my-hybrid``).
    * ``"none"`` — never send a template control.
    """
    if control == "none":
        return None
    key = control if control in NO_THINK_TEMPLATE_KEYS else _family_no_think_key(model)
    if key is not None:
        return {key: False}
    # Warn once per model id: factories and hot rebinds re-resolve this on
    # every client construction (each Draft Room stage builds one).
    if model not in _NO_CONTROL_WARNED:
        _NO_CONTROL_WARNED.add(model)
        logger.warning(
            "No verified no-think control for model %r; sending none "
            "(fail open — provider default governs; set the lane's reasoning "
            "control in Settings -> Models to force one)",
            model,
        )
    return None


def family_no_think_template_kwargs(model: Optional[str]) -> Optional[Dict[str, Any]]:
    """Name-based no-think control for clients with no reasoning-control
    setting of their own (wiki curator, multimodal enrichment): verified
    families only, silently ``None`` otherwise (these clients call per item,
    so the ``auto`` fail-open warning would repeat on every request)."""
    key = _family_no_think_key(model)
    return {key: False} if key is not None else None


def requests_no_think(template_kwargs: Optional[Dict[str, Any]]) -> bool:
    """True when ``template_kwargs`` switches the template's reasoning off."""
    return any(
        (template_kwargs or {}).get(key) is False for key in NO_THINK_TEMPLATE_KEYS
    )


def _httpcore_live_pool_counts(
    client: httpx.AsyncClient,
) -> "tuple[Optional[int], Optional[int]]":
    """Best-effort live connection counts from the httpcore pool.

    Returns ``(total_connections, keepalive_connections)`` where the
    keepalive count is the number of connections in httpcore's IDLE state.
    Returns ``(None, None)`` when the pool state cannot be introspected —
    never fabricated zeros (OBS-001, issue #494). A defensive copy of this
    helper lives in ``embeddings.py``; keep the two in sync.
    """
    transport = getattr(client, "_transport", None)
    # SSRFSafeTransport wraps the real httpx.AsyncHTTPTransport as
    # `_transport`, not `_pool` — unwrap it before looking for `_pool`.
    if transport is not None and not hasattr(transport, "_pool"):
        transport = getattr(transport, "_transport", None)
    pool_obj = getattr(transport, "_pool", None)
    live = getattr(pool_obj, "_connections", None)
    if live is None:
        return (None, None)
    keepalive = 0
    for conn in live:
        state = getattr(conn, "state", None)
        if str(getattr(state, "name", state)).upper() == "IDLE":
            keepalive += 1
    return (len(live), keepalive)


class LLMError(Exception):
    """Exception raised for LLM client errors."""

    pass


# Sentinel for LLMClient.reconfigure: "leave chat_template_kwargs unchanged".
# None itself is a meaningful value there (omit the kwarg from the payload).
_KEEP_TEMPLATE_KWARGS = object()

# Sentinel for per-call chat_completion overrides: "leave the client's
# reasoning_effort unchanged for this call". An explicit value (including
# None, which strips the field) wins for that call only (issue #712).
_KEEP_REASONING = object()


class LLMClient:
    """OpenAI-compatible LLM chat client."""

    def __init__(
        self,
        timeout: float = 300.0,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        cb_name: str = "llm",
        chat_template_kwargs: Optional[Dict[str, Any]] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        keep_alive: Optional[str] = None,
        num_ctx: Optional[int] = None,
        ttl: Optional[int] = None,
        context_length: Optional[int] = None,
        api_key: Optional[str] = None,
        no_think_template_kwargs: Optional[Dict[str, Any]] = None,
    ):
        """
        Initialize the LLM client.

        Args:
            timeout: Request timeout in seconds (default 300.0 for model loading)
            base_url: Override for the chat endpoint. Defaults to settings.ollama_chat_url.
            model: Override for the model name. Defaults to settings.chat_model.
            cb_name: Circuit breaker name (for logging / metrics distinction).
            chat_template_kwargs: Per-client chat-template controls (e.g.
                ``{"enable_thinking": False}`` for Qwen-family Instant models;
                selected via :func:`select_no_think_chat_template_kwargs`).
            max_tokens: Default generation budget for chat_completion /
                chat_completion_stream when the caller does not pass an
                explicit ``max_tokens`` (ENH-015, issue #494). ``None`` keeps
                the legacy default of 32768.
            reasoning_effort: Provider-native reasoning control for
                OpenAI-compatible ``/v1/chat/completions`` endpoints (issue
                #554). Ollama documents ``reasoning_effort`` (high/medium/low/
                max/none) on that endpoint; ``None`` sends no control field
                and the provider default governs (``think`` is native
                ``/api/chat``-only and is intentionally not used here).
            keep_alive: Ollama-native residency control (issue #571) sent on
                the :meth:`prime_residency` preload call — ``"-1"`` keeps the
                model loaded, durations like ``"30m"`` or seconds also work.
                ``None`` disables priming for this client.
            num_ctx: Ollama-native context window (issue #571) pinned at model
                load via :meth:`prime_residency`'s ``options.num_ctx``; the
                OpenAI-compatible surface cannot set it per request.
                ``None`` sends no sizing.
            ttl: LM Studio idle TTL in seconds (issue #571) carried on every
                chat payload; the idle timer resets on each request.
                ``None`` sends no TTL field.
            context_length: LM Studio context length (issue #571) requested
                from the native model-load endpoint by
                :meth:`prime_residency`; the OpenAI-compatible surface cannot
                set it per request. ``None`` sends no load call.
            api_key: Operator-supplied bearer credential for keyed remote
                providers (issue #622). When set, every request carries
                ``Authorization: Bearer <key>``; hot-updatable via
                :meth:`reconfigure`. Never logged; write-only through the
                settings pipeline.
            no_think_template_kwargs: The chat-template control that switches
                THIS client's model's reasoning off (e.g.
                ``{"reasoning": False}`` for GigaChat 4). Not sent by default;
                short machine-shaped callers (titles, planners, evaluators)
                pass it per call via ``chat_completion(chat_template_kwargs=
                client.no_think_template_kwargs)`` so a reasoning-on default
                cannot starve a tiny token budget (issue #712). ``None`` means
                no verified control for this model.
        """
        self.base_url = (base_url or settings.ollama_chat_url).rstrip("/")
        # A provider error can echo a prompt. Isolated callers disable this
        # diagnostic on their own client before making any requests.
        self.log_provider_error_bodies = True
        self.model = model or settings.chat_model
        self.api_key = api_key
        self.timeout = timeout
        self.max_tokens = max_tokens
        # Provider residency/context contracts (issue #571). Updated only by
        # an explicit reconfigure() from the settings hot-rebind; ttl rides
        # every payload, the others apply at the next prime_residency.
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx
        self.ttl = ttl
        self.context_length = context_length
        # Per-client template controls (e.g. Qwen-family Instant no-thinking).
        # Copy so callers cannot mutate the live request policy after creation.
        self.chat_template_kwargs = dict(chat_template_kwargs or {})
        # Per-client provider-native reasoning control (issue #554). Changed
        # only by an explicit reconfigure(reasoning_effort=...) — a URL/model
        # rebind alone never flips the thinking posture.
        self.reasoning_effort = reasoning_effort
        self.no_think_template_kwargs = (
            dict(no_think_template_kwargs) if no_think_template_kwargs else None
        )
        assert_url_safe(base_url or settings.ollama_chat_url)
        self._circuit_breaker = create_llm_circuit_breaker(name=cb_name)
        self._client: Optional[httpx.AsyncClient] = None
        # Event loop that owns the transport (captured in start() /
        # _ensure_started()) and pools retired when no loop was known yet;
        # see _retire_client (issue #1246).
        self._owner_loop: Optional[asyncio.AbstractEventLoop] = None
        self._retired_clients: List[httpx.AsyncClient] = []
        # Requests in flight per pool (_acquire_client/_release_client): a
        # retired pool is closed only once its last request ends, so a key
        # change never aborts a running stream. Owner-loop-only state.
        self._inflight: Dict[httpx.AsyncClient, int] = {}
        self._pending_close: Set[httpx.AsyncClient] = set()
        # Strong references so a close task is not garbage-collected mid-run.
        self._close_tasks: Set[asyncio.Task] = set()
        # Configured pool limits; start() replaces these with the live
        # settings values. Kept in sync at construction so _log_pool_stats
        # can report configured caps even for directly injected clients
        # (OBS-001, issue #494).
        self._pool_limits: httpx.Limits = httpx.Limits(
            max_connections=settings.llm_max_connections,
            max_keepalive_connections=settings.llm_max_keepalive_connections,
        )
        self.last_metrics: Dict[str, Any] = {}

    def _approx_tokens(self, text: str) -> int:
        return max(1, len(text) // 4) if text else 0

    def _prompt_token_estimate(self, messages: List[Dict[str, str]]) -> int:
        return sum(
            self._approx_tokens(str(message.get("content", ""))) for message in messages
        )

    def reconfigure(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        chat_template_kwargs: object = _KEEP_TEMPLATE_KWARGS,
        api_key: Optional[str] = None,
        *,
        no_think_template_kwargs: object = _KEEP_TEMPLATE_KWARGS,
        reasoning_effort: object = _KEEP_REASONING,
        ttl: object = _KEEP_REASONING,
        context_length: object = _KEEP_REASONING,
        keep_alive: object = _KEEP_REASONING,
        num_ctx: object = _KEEP_REASONING,
    ) -> None:
        """Hot-update base_url, model, default max_tokens, template kwargs and/or api key in place.

        The keyword-only request-policy fields (``no_think_template_kwargs``,
        ``reasoning_effort``, ``ttl``, ``context_length``, ``keep_alive``,
        ``num_ctx``) use a keep-unchanged sentinel because ``None`` is
        meaningful for each (omit the field / no control). They let a saved
        topology or reasoning-control change reach the running client;
        ``context_length``/``keep_alive``/``num_ctx`` only matter to
        :meth:`prime_residency`, which runs at startup.

        ``chat_template_kwargs`` uses a sentinel default because ``None`` is a
        MEANINGFUL value here (omit the kwarg from the payload — instant-mode
        thinking enabled); pass ``_KEEP_TEMPLATE_KWARGS`` to leave it unchanged.
        ``api_key`` keeps the other parameters' ``None`` = "leave unchanged"
        convention: pass the new value (or ``""`` to clear) and the transport
        pool is dropped so the next ``_ensure_started`` rebuilds the
        AsyncClient with the updated Authorization header — httpx header
        dicts must not be mutated in place (issue #622).

        Per-request URLs are computed from ``self.base_url`` at call time, so
        in-place updates take effect immediately without recreating the
        httpx pool or invalidating any stored references held by callers
        (LLMHealthChecker, background_processor, residency priming tasks, RAGEngine).

        Resets the circuit breaker on any change so a previously opened
        breaker from a now-unreachable endpoint does not block requests to
        the newly configured target. An active half-open trial keeps its
        reservation until that caller finishes.
        """
        changed = False
        if base_url is not None:
            new_base_url = base_url.rstrip("/")
            if new_base_url != self.base_url:
                # Re-validate against SSRF on hot-update: the SettingsUpdate
                # validator only checks URL format, not IP resolution, so an
                # admin pointing this at an internal address (e.g. cloud
                # metadata) must still be rejected here before it takes effect.
                assert_url_safe(new_base_url)
                self.base_url = new_base_url
                changed = True
        if model is not None and model != self.model:
            self.model = model
            changed = True
        if max_tokens is not None and max_tokens != self.max_tokens:
            # Review F5 (PR #576): a saved instant/thinking_max_tokens change
            # must reach the running client, not wait for a restart.
            self.max_tokens = max_tokens
            changed = True
        if chat_template_kwargs is not _KEEP_TEMPLATE_KWARGS:
            normalized = chat_template_kwargs or None
            # The constructor stores ``{}`` for "no control" and reconfigure
            # stores ``None``; both mean the same payload, so an unchanged
            # rebind must not count as a change (issue #1246).
            if normalized != (self.chat_template_kwargs or None):
                self.chat_template_kwargs = normalized
                changed = True
        if no_think_template_kwargs is not _KEEP_TEMPLATE_KWARGS:
            normalized_nt = (
                dict(no_think_template_kwargs) if no_think_template_kwargs else None
            )
            if normalized_nt != self.no_think_template_kwargs:
                self.no_think_template_kwargs = normalized_nt
                changed = True
        for attr, value in (
            ("reasoning_effort", reasoning_effort),
            ("ttl", ttl),
            ("context_length", context_length),
            ("keep_alive", keep_alive),
            ("num_ctx", num_ctx),
        ):
            if value is not _KEEP_REASONING and value != getattr(self, attr):
                setattr(self, attr, value)
                changed = True
        # ``None`` (factory) and ``""`` (settings rebind) both mean "no key";
        # only a real key change retires the pool (issue #1246).
        if api_key is not None and (api_key or None) != (self.api_key or None):
            self.api_key = api_key
            changed = True
            # The running AsyncClient baked the old (or absent) Authorization
            # header at construction; drop it so _ensure_started rebuilds
            # with the new header instead of mutating httpx header state.
            old_client = self._client
            self._client = None
            if old_client is not None:
                self._retire_client(old_client)
        if changed:
            self._circuit_breaker.reset()

    def _retire_client(self, old_client: httpx.AsyncClient) -> None:
        """Close a pool dropped by :meth:`reconfigure` exactly once.

        The close decision runs on the loop that owns the pool, where every
        request takes its lease (:meth:`_acquire_client`), so it cannot race
        one: a pool with requests in flight is closed when the last one ends
        (:meth:`_release_client`). Async callers decide on their own loop
        (PR #644 review PRR-005). The sync settings handlers run in a
        threadpool with no running loop (issue #1246): the decision is handed
        to the owner loop. With no live owner loop the pool is stashed and
        closed by the next :meth:`_ensure_started` or :meth:`close`.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self._finalize_retired(old_client)
            return
        owner = self._owner_loop
        if owner is not None and owner.is_running():
            try:
                # A callable, not a coroutine: if the loop stops before
                # running it, no un-awaited coroutine is left behind.
                owner.call_soon_threadsafe(self._finalize_retired, old_client)
                return
            except RuntimeError:
                # The owner loop closed between the check and the handoff.
                pass
        self._retired_clients.append(old_client)

    def _finalize_retired(self, old_client: httpx.AsyncClient) -> None:
        """Close a retired pool now, or when its last request ends (owner loop only)."""
        if self._inflight.get(old_client):
            self._pending_close.add(old_client)
        else:
            self._spawn_close(old_client)

    def _spawn_close(self, old_client: httpx.AsyncClient) -> None:
        task = asyncio.get_running_loop().create_task(old_client.aclose())
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    async def _acquire_client(self) -> httpx.AsyncClient:
        """Return the live pool with one request lease taken on it.

        Pair every call with :meth:`_release_client` in a ``finally``. There
        is no await between reading the pool and counting the lease, so a
        retire decision (made on this loop) always sees it.
        """
        client = await self._ensure_started()
        self._inflight[client] = self._inflight.get(client, 0) + 1
        return client

    def _release_client(self, client: httpx.AsyncClient) -> None:
        """Drop a request lease; close the pool if it was retired meanwhile."""
        remaining = self._inflight.get(client, 0) - 1
        if remaining > 0:
            self._inflight[client] = remaining
            return
        self._inflight.pop(client, None)
        if client in self._pending_close:
            self._pending_close.discard(client)
            self._spawn_close(client)

    async def _drain_retired_clients(self) -> None:
        """Close pools stashed by :meth:`_retire_client` (each popped once).

        A stashed pool that still has requests in flight is closed when the
        last one ends instead.
        """
        while self._retired_clients:
            old_client = self._retired_clients.pop()
            if self._inflight.get(old_client):
                self._pending_close.add(old_client)
                continue
            try:
                await old_client.aclose()
            except Exception as exc:  # noqa: BLE001 — best-effort pool close
                logger.debug("Retired LLM transport close failed: %s", exc)

    async def _drain_stream_tail(self, events: AsyncGenerator[str, None]) -> None:
        """Consume the SSE tail after ``[DONE]`` so httpx can pool the connection.

        Called only once the generation has completed: everything after the
        marker is legal trailer (blank line, SSE comment, usage frame) that is
        never parsed. A tail that ends badly — a chunked body truncated before
        its terminator, a peer reset, a server that never closes, or a
        keep-alive trickle that resets the per-read timeout — must NOT be
        charged to the circuit breaker nor surfaced to the caller as a failed
        generation, because the answer was already delivered in full
        (issue #719 review PRR-001 / F-1). The drain is bounded by
        ``_STREAM_TAIL_DRAIN_TIMEOUT`` for the same reason.
        """
        while True:
            try:
                await asyncio.wait_for(
                    events.__anext__(), timeout=_STREAM_TAIL_DRAIN_TIMEOUT
                )
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError:
                logger.debug(
                    "Stream tail not drained within %.1fs after [DONE]; the "
                    "generation itself completed (issue #719)",
                    _STREAM_TAIL_DRAIN_TIMEOUT,
                )
                return
            except (httpx.HTTPError, OSError) as exc:
                logger.debug(
                    "Stream tail ended with %s after [DONE]; the generation "
                    "itself completed and is reported as successful (issue #719)",
                    type(exc).__name__,
                )
                return

    async def prime_residency(self) -> bool:
        """One-shot native model-load call pinning residency/context (issue #571).

        Replaces the retired 30-second ``max_tokens=1`` ping loop: Ollama
        clients (``keep_alive``/``num_ctx`` set) preload the model via the
        native ``/api/generate`` surface — an empty prompt loads the model
        without generating, ``keep_alive`` pins residency, and
        ``options.num_ctx`` sizes the loaded instance's context window (the
        OpenAI-compatible surface cannot express either). LM Studio clients
        (``context_length`` set) request the context length from the native
        v1 model-load endpoint (the never-existed ``/api/v0`` fallback was
        removed in issue #719); residency for LM Studio comes
        from the per-payload ``ttl`` every chat request already carries.

        Best-effort by contract: any transport/HTTP failure is logged and
        reported as ``False`` — residency priming must never break startup
        or a chat turn. Returns ``True`` when the native call succeeded.
        """
        if self.keep_alive is None and self.num_ctx is None and self.context_length is None:
            return False
        client = await self._acquire_client()
        try:
            if self.context_length is not None:
                # LM Studio native load via the v1 REST API. The pre-0.4.0
                # `/api/v0/models/load` retry was removed (issue #719): that
                # endpoint never existed in LM Studio's v0 reference, so the
                # fallback 404'd on exactly the old servers it existed for.
                # `ttl` is intentionally not part of the load request: it
                # rides every chat payload instead.
                body = {"model": self.model, "context_length": self.context_length}
                url = f"{self.base_url}/api/v1/models/load"
                response = await client.post(url, json=body)
                if response.status_code == 404:
                    logger.warning(
                        "LM Studio context-length priming returned 404 for %s "
                        "(model %r) - LM_STUDIO_CONTEXT_LENGTH=%s was not "
                        "applied; either this server predates the v1 REST load "
                        "API or it does not know the model id. The model will "
                        "load on demand with provider defaults instead",
                        url,
                        self.model,
                        self.context_length,
                    )
                    return False
                response.raise_for_status()
                logger.info(
                    "Model residency primed via LM Studio load API (%s, ctx=%d)",
                    self.base_url,
                    self.context_length,
                )
                return True
            # Ollama native preload: empty-prompt /api/generate loads the
            # model without generating (documented preload pattern).
            body: Dict[str, Any] = {"model": self.model}
            if self.keep_alive is not None:
                body["keep_alive"] = self.keep_alive
            if self.num_ctx is not None:
                body["options"] = {"num_ctx": self.num_ctx}
            response = await client.post(f"{self.base_url}/api/generate", json=body)
            response.raise_for_status()
            logger.info(
                "Model residency primed via Ollama preload (%s, keep_alive=%s, num_ctx=%s)",
                self.base_url,
                self.keep_alive,
                self.num_ctx,
            )
            return True
        except (httpx.HTTPError, LLMError) as e:
            logger.warning(
                "Residency priming failed for %s (model %s): %s — the model "
                "will load on demand with provider defaults instead",
                self.base_url,
                self.model,
                type(e).__name__ if isinstance(e, LLMError) else str(e),
            )
            return False
        finally:
            self._release_client(client)

    async def start(self):
        """Start the HTTP client. Must be called before using the client."""
        # Configure limits for connection pooling with keep-alive
        limits = httpx.Limits(
            max_keepalive_connections=settings.llm_max_keepalive_connections,
            max_connections=settings.llm_max_connections,
            keepalive_expiry=300.0,  # Keep connections alive for 5 minutes
        )
        # Stored so _log_pool_stats reports the CONFIGURED caps instead of
        # fabricating counts from urllib3-era internals httpx never had
        # (OBS-001, issue #494).
        self._pool_limits = limits
        # Add keep-alive headers to prevent LM Studio from unloading
        headers = {"Connection": "keep-alive", "Keep-Alive": "timeout=300, max=1000"}
        # Keyed remote providers (issue #622): a stored api_key rides as the
        # client-level default so every request carries it; per-request
        # correlation headers merge over (never unset) this default.
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        # SSRFSafeTransport re-validates the resolved IP at request time to
        # close the DNS-rebinding TOCTOU gap the startup-only guard leaves
        # open, while preserving TLS SNI/cert validation. httpx ignores the
        # `limits=` kwarg on AsyncClient whenever a custom `transport=` is
        # supplied, so `limits` must be forwarded into the wrapped transport
        # explicitly or connection-pool sizing silently reverts to httpx's
        # defaults.
        from app.services.ssrf_transport import SSRFSafeTransport

        if getattr(self, "local_inference_only", False):
            from general_chat.local_model import LocalModelTransport

            transport = LocalModelTransport(limits=limits, trust_env=False)
        else:
            transport = httpx.AsyncHTTPTransport(limits=limits)

        self._owner_loop = asyncio.get_running_loop()
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            headers=headers,
            follow_redirects=False,
            transport=SSRFSafeTransport(transport=transport),
        )

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close()

    async def _ensure_started(self) -> httpx.AsyncClient:
        """Ensure the client has been started and return it.

        Lazily starts the client when a caller skipped explicit start()
        (production always starts clients via lifespan; lazy start makes
        direct-construction usage — as in diagnostics and tests — work
        instead of raising, matching EmbeddingService's constructor-built
        client).
        """
        self._owner_loop = asyncio.get_running_loop()
        if self._retired_clients:
            await self._drain_retired_clients()
        if self._client is None:
            await self.start()
        return self._client

    def _log_pool_stats(self) -> None:
        """Log connection pool statistics for monitoring.

        Reports the CONFIGURED limits from the ``httpx.Limits`` stored at
        client creation plus live counts read from httpcore's pool state
        when introspectable. The urllib3-era ``_num_connections`` /
        ``_num_keepalive`` attributes do not exist under httpx's asyncio
        transport, so the previous implementation fabricated zeros from
        getattr defaults; when the live state cannot be read, the log says
        so instead of inventing counts (OBS-001, issue #494).
        """
        try:
            client = self._client
            if client is None:
                return
            max_connections = self._pool_limits.max_connections
            max_keepalive = self._pool_limits.max_keepalive_connections
            connections, keepalive = _httpcore_live_pool_counts(client)
            if connections is None:
                logger.info(
                    f"LLM client pool: live counts unavailable "
                    f"(configured {max_connections} max connections, "
                    f"{max_keepalive} max keepalive)"
                )
            else:
                logger.info(
                    f"LLM client pool: {connections}/{max_connections} connections, "
                    f"{keepalive}/{max_keepalive} keepalive"
                )
        except Exception as e:
            logger.debug("Could not log pool stats: %s", e)

    def _strip_thinking_content(self, content: str) -> str:
        """Delegate to the centralized assistant sanitizer.

        Kept as an instance method for backwards compatibility with tests
        that patch or call it directly. All actual logic lives in
        :func:`app.utils.assistant_sanitizer.sanitize_assistant_content`,
        which handles ``<think>...</think>``, ``_lhs/_rhs``,
        ``Thinking Process:...</think>``, and unterminated thinking tails.
        """
        return sanitize_assistant_content(content)

    async def _sanitize_off_loop(self, content: str) -> str:
        """Run :meth:`_strip_thinking_content` on the dedicated sanitizer
        pool, off the event loop (#1209) and off the loop's default executor
        that handler SQL dispatch uses (#1215).

        The worker is not reclaimable: a cancelled request abandons it and
        the pass runs to completion (linear in the content, issue #1215).
        ``run_in_executor`` does not copy the caller's contextvars; the
        sanitizer is a pure function and reads none.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _get_sanitizer_executor(), self._strip_thinking_content, content
        )

    async def chat_completion(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = _UNSET_MAX_TOKENS,
        response_format: Optional[Dict[str, Any]] = None,
        reasoning_effort: object = _KEEP_REASONING,
        chat_template_kwargs: object = _KEEP_TEMPLATE_KWARGS,
        metrics_sink: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Send a chat completion request and return the full response.

        Args:
            messages: List of message dicts with 'role' and 'content' keys
            temperature: Sampling temperature (default: 0.7)
            max_tokens: Maximum tokens to generate (default: 32768, or the
                client's configured per-mode budget when one was supplied
                at construction — ENH-015, issue #494)
            reasoning_effort: PER-CALL override of the client's reasoning
                control (issue #712). Omit it to keep the client's configured
                value; pass an explicit string (e.g. ``"none"``) to override
                it for this call only; pass ``None`` to REMOVE the field from
                this call's payload without mutating the client.
            chat_template_kwargs: PER-CALL override of the client's
                chat-template controls (issue #712), same sentinel semantics
                as ``reasoning_effort`` — omit to keep the client default,
                pass a dict to override for this call, pass ``None`` to drop
                the field.
            metrics_sink: optional per-call mirror of this call's success
                metrics (issue #1066). The client's ``last_metrics`` is a
                single shared slot, so a caller running concurrent calls
                through one client cannot read it after ``await`` returns
                without racing sibling calls. Pass your own dict and the
                success path REPLACES its contents with this call's metrics
                (finish_reason, status, token counts) before returning — that
                block is synchronous, so the sink is isolated per call even
                when a caller reuses one dict across calls. Unset on failure
                paths (they raise ``LLMError`` instead of returning).

        Returns:
            The generated content string

        Raises:
            LLMError: If the request fails or response is invalid
            RuntimeError: If the client has not been started
        """
        if isinstance(max_tokens, _UnsetMaxTokens):
            # An explicitly passed value always wins over the configured
            # per-mode default; see _UnsetMaxTokens for why the sentinel is
            # needed (the signature default must stay comparable to 32768).
            max_tokens = (
                self.max_tokens if self.max_tokens is not None else _DEFAULT_MAX_TOKENS
            )
        url = f"{self.base_url}/v1/chat/completions"

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # Per-call overrides (issue #712): sentinel keeps the client default;
        # an explicit value — including None, which strips the field — wins
        # for this call only. The retrieval evaluator uses this to ask
        # thinking-mode servers not to reason on its one-word classification
        # call, so the small token budget is not consumed by reasoning.
        effective_template_kwargs = (
            self.chat_template_kwargs
            if chat_template_kwargs is _KEEP_TEMPLATE_KWARGS
            else chat_template_kwargs
        )
        if effective_template_kwargs:
            payload["chat_template_kwargs"] = effective_template_kwargs
        effective_reasoning_effort = (
            self.reasoning_effort
            if reasoning_effort is _KEEP_REASONING
            else reasoning_effort
        )
        if effective_reasoning_effort is not None:
            payload["reasoning_effort"] = effective_reasoning_effort
        if self.ttl is not None:
            # LM Studio idle TTL (issue #571): seconds until an idle JIT-loaded
            # model is unloaded; the timer resets on every request. LM Studio
            # documents this per-payload field on its OpenAI-compatible
            # surface, which is what makes native residency possible without
            # the retired 30-second ping loop.
            payload["ttl"] = self.ttl
        if response_format is not None:
            payload["response_format"] = response_format

        started_at = time.perf_counter()
        prompt_tokens = self._prompt_token_estimate(messages)
        # Per-call metrics state (issue #717): reset at entry so a failed
        # turn can never report the previous call's success.
        self.last_metrics = {
            "provider_url": self.base_url,
            "model": self.model,
            "status": "started",
        }
        # Leased for the whole call; released in the finally (issue #1246).
        client = await self._acquire_client()
        try:
            await authorize_request_url(url)
            # OPS-002 (issue #494): run the POST and the HTTP status check
            # as ONE breaker-wrapped operation so HTTPStatusError trips the
            # breaker (previously raise_for_status() ran outside the wrap,
            # so every error status recorded a SUCCESS). JSON decoding and
            # response validation stay outside — a malformed body is not an
            # outage signal.
            async def _checked_post() -> httpx.Response:
                # E3 telemetry (issue #518): propagate traceparent/X-Request-ID
                # when a correlation identity is bound; the kwarg is omitted
                # when empty so minimal fakes (test doubles with strict
                # signatures) keep working.
                _corr = _correlation_headers()
                if _corr:
                    response = await client.post(
                        url, json=payload, headers=_corr
                    )
                else:
                    response = await client.post(url, json=payload)
                # Only OUTAGE statuses charge the breaker inside the wrap
                # (review RP-002, PR #576): ordinary 4xx are input/config
                # errors that would recur on every retry — raising them
                # here would open the shared breaker off a misconfigured
                # request, not a provider outage. They are raised as
                # NEUTRAL (neither charge nor credit): the old behavior
                # returned them as values, which the breaker recorded as a
                # SUCCESS, erasing accumulated outage evidence for the
                # host (issue #717 review).
                if is_outage_status(response.status_code):
                    response.raise_for_status()
                if response.status_code >= 400:
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as status_exc:
                        raise BreakerNeutralError(status_exc) from status_exc
                return response

            # E3 closure (#518): gen_ai client span for the non-stream
            # chat call — no-op without the optional OTel extra.
            with start_span(
                "gen_ai chat",
                attributes={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": str(payload.get("model", "")),
                },
            ):
                response = await self._circuit_breaker(_checked_post)()
            response.raise_for_status()
            data = response.json()

            if not isinstance(data, dict):
                # A provider returning valid-but-non-object JSON (a list,
                # scalar, or null) must surface as LLMError like any other
                # malformed body, not escape as AttributeError (issue #717
                # review).
                self.last_metrics = {
                    "provider_url": self.base_url,
                    "model": self.model,
                    "status": "invalid_response",
                }
                raise LLMError("Invalid response: expected a JSON object")
            if "choices" not in data or not data["choices"]:
                self.last_metrics = {
                    "provider_url": self.base_url,
                    "model": self.model,
                    "status": "invalid_response",
                }
                raise LLMError("Invalid response: no choices in response")

            message = data["choices"][0].get("message", {})
            content = message.get("content", "")
            # Why the generation stopped — "length" means the answer was cut
            # off by the token limit (issue #511 FULL-ENH-01). None when the
            # provider omits the field.
            finish_reason = data["choices"][0].get("finish_reason")
            auxiliary = _auxiliary_completion.get()
            reasoning_present = bool(message.get("reasoning_content") or message.get("reasoning"))
            truncated = (
                isinstance(finish_reason, str) and finish_reason in TRUNCATION_FINISH_REASONS
            )
            if auxiliary is not None:
                # Provider-controlled values never pass through to the auxiliary diagnostic.
                if isinstance(finish_reason, str) and (
                    truncated or finish_reason in _AUX_REPORTABLE_FINISH_REASONS
                ):
                    auxiliary.finish_reason = finish_reason
                auxiliary.reasoning_present = reasoning_present
            elif (
                not (content or "").strip()
                and truncated
                # A 1-token health probe always stops on length; not starvation.
                and (payload.get("max_tokens") or 0) > 1
                and reasoning_present
            ):
                # Issue #712 starvation signature: the model reasoned until the
                # token limit and produced no answer. Callers treat empty
                # content as a failure; this names the cause for operators.
                logger.warning(
                    "Model %s spent the whole %s-token budget reasoning and "
                    "returned no content; set the lane's reasoning control "
                    "(Settings -> Models) so short calls switch reasoning off",
                    self.model,
                    payload.get("max_tokens"),
                )

            # Log connection pool metrics
            self._log_pool_stats()

            # Run the sanitizer on its dedicated worker pool, not the
            # event-loop thread (#1209's thread-placement contract) and not
            # the default executor (#1215). Each regex pass still holds the
            # GIL for its duration; #1215 made every pass linear, so no
            # single step stalls the loop for long.
            content = await self._sanitize_off_loop(content)
            # Issue #571: prefer provider-exact token counts when the
            # provider reports them (OpenAI-compatible `usage`; Ollama maps
            # prompt_eval_count/eval_count onto these fields). The char-based
            # estimates stay for compatibility and remain the only values
            # when the provider omits `usage`.
            usage = data.get("usage") or {}
            provider_prompt_tokens = usage.get("prompt_tokens")
            provider_completion_tokens = usage.get("completion_tokens")
            metrics = {
                "provider_url": self.base_url,
                "model": self.model,
                "latency_ms": round((time.perf_counter() - started_at) * 1000, 2),
                "prompt_tokens_estimate": prompt_tokens,
                "completion_tokens_estimate": self._approx_tokens(content),
                "finish_reason": finish_reason,
                "status": "ok",
            }
            if provider_prompt_tokens is not None:
                metrics["prompt_tokens"] = provider_prompt_tokens
            if provider_completion_tokens is not None:
                metrics["completion_tokens"] = provider_completion_tokens
            self.last_metrics = metrics
            if metrics_sink is not None:
                # Issue #1066: synchronous mirror for concurrent callers —
                # no await between building the dict and this update, so each
                # caller's sink holds only its own call's values. REPLACE
                # semantics: a caller reusing one dict across calls must not
                # see the previous call's keys linger (review EXT-001).
                metrics_sink.clear()
                metrics_sink.update(metrics)
            return content
        except ProviderPolicyError:
            # Terminal metrics state for the denial, mirroring the sibling
            # error handlers below, so a denial never leaves this client's
            # last_metrics reporting an in-flight request (#1443).
            self.last_metrics = {
                "provider_url": self.base_url,
                "model": self.model,
                "status": "provider_policy_denied",
            }
            raise
        except CircuitBreakerError as e:
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "circuit_open"}
            raise LLMError(
                f"LLM service is currently unavailable (circuit breaker open): {e}"
            ) from e
        except httpx.TimeoutException as e:
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "timeout"}
            raise LLMError(f"Request timed out after {self.timeout}s") from e
        except httpx.HTTPStatusError as e:
            self.last_metrics = {
                "provider_url": self.base_url,
                "model": self.model,
                "status": "http_error",
                "status_code": e.response.status_code,
            }
            if self.log_provider_error_bodies:
                logger.debug("LLM provider error body: %s", e.response.text)
            raise LLMError(
                _summarize_provider_body(e.response.status_code, e.response.text)
            ) from e
        except httpx.RequestError as e:
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "request_error"}
            raise LLMError(f"Request failed: {str(e)}") from e
        except URLBlocked as e:
            # The SSRF guard's request-time re-resolution failure is a
            # transport-layer failure: map it onto LLMError so every
            # LLMError-catching fallback/degrade caller engages (issue #717).
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "url_blocked"}
            raise LLMError(f"LLM provider URL blocked: {e}") from e
        except json.JSONDecodeError as e:
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "invalid_json"}
            raise LLMError(f"Failed to parse response JSON: {str(e)}") from e
        finally:
            self._release_client(client)

    async def chat_completion_stream(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = _UNSET_MAX_TOKENS,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator["Union[str, ReasoningDelta]", None]:
        """
        Send a streaming chat completion request and yield content chunks.

        Args:
            messages: List of message dicts with 'role' and 'content' keys
            temperature: Sampling temperature (default: 0.7)
            max_tokens: Maximum tokens to generate (default: 32768, or the
                client's configured per-mode budget when one was supplied
                at construction — ENH-015, issue #494)
            response_format: Optional provider-side output constraint
                (e.g. a ``json_schema`` dict), forwarded on the streamed
                request exactly as ``chat_completion`` forwards it
                (issue #652: Draft Room structured stages stream with the
                same #571 schema contract as the non-streaming path).

        Yields:
            Plain ``str`` answer-content chunks as they arrive from the SSE
            stream, plus :class:`ReasoningDelta` objects on the distinct
            reasoning channel (issue #554). Consumers that only want the
            answer must discriminate with ``isinstance(chunk, str)``.

        Raises:
            LLMError: If the request fails
            RuntimeError: If the client has not been started
        """
        if isinstance(max_tokens, _UnsetMaxTokens):
            max_tokens = (
                self.max_tokens if self.max_tokens is not None else _DEFAULT_MAX_TOKENS
            )
        # Leased as the first step of the protected try below and released
        # in its finally, which covers the whole generator including the
        # post-[DONE] tail drain (issue #1246).
        client: Optional[httpx.AsyncClient] = None
        url = f"{self.base_url}/v1/chat/completions"

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "temperature": temperature,
            "max_tokens": max_tokens,
            # Issue #571: both supported providers document
            # `stream_options.include_usage` on the OpenAI-compatible
            # surface — the final (choices-less) chunk then carries the
            # authoritative `usage` object, parsed below.
            "stream_options": {"include_usage": True},
        }
        if self.chat_template_kwargs:
            payload["chat_template_kwargs"] = self.chat_template_kwargs
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if self.ttl is not None:
            # LM Studio idle TTL (issue #571) — same semantics as the
            # non-streaming payload above.
            payload["ttl"] = self.ttl
        if response_format is not None:
            payload["response_format"] = response_format
        started_at = time.perf_counter()
        prompt_tokens = self._prompt_token_estimate(messages)
        completion_chars = 0
        # Issue #571: provider-exact usage from the final usage-only chunk,
        # captured before the empty-choices skip so the reporting chunk is
        # never dropped.
        _usage: Dict[str, Any] = {}
        # Per-call metrics state (issue #717): reset at entry so a failed
        # stream can never report the previous call's success.
        self.last_metrics = {
            "provider_url": self.base_url,
            "model": self.model,
            "status": "started",
        }

        # State for filtering thinking content. Handles three open markers:
        #   <think>             — standard (gpt-oss-120b and most others)
        #   _lhs                — legacy Qwen tag style
        #   "Thinking Process:" — qwen3.5-122b prefix style
        # And two close markers: </think> and _rhs.
        # ``reasoning_content`` deltas are *never* streamed to users; they are
        # treated like any other thinking content and suppressed at the source.
        #
        # The bare-substring legacy markers (``_lhs`` and
        # ``"Thinking Process:"``) are only valid as a *prefix* of the model
        # response (Qwen-style models always emit their reasoning up front,
        # before the actual answer). Once any answer text has been streamed,
        # a bare ``_lhs`` or ``"Thinking Process:"`` substring appearing in a
        # later delta is no longer a thinking-block open marker — it is
        # almost certainly legitimate content (e.g. an identifier like
        # ``expr_lhs`` or a section title quoted from a RAG document), and
        # treating it as an open would silently truncate the answer. See
        # issue #227. The rules live in :class:`_ThinkStreamFilter`, whose
        # output does not depend on chunk boundaries (issue #1247).
        _think_filter = _ThinkStreamFilter()
        # The bare legacy reasoning markers ("_lhs", "Thinking Process:") are only
        # ever emitted as a prefix to the whole response. Once any real content has
        # been streamed to the user, a later occurrence of those substrings is
        # genuine answer text (e.g. an identifier like ``expr_lhs``) and must NOT be
        # treated as a thinking marker — otherwise the rest of the answer is
        # silently swallowed. The XML ``<think>`` tag is unambiguous and stays
        # active anywhere.
        _content_emitted = False

        # Last non-null finish_reason observed on the SSE choice deltas
        # (issue #511 FULL-ENH-01). Providers send it on a final, often
        # delta-only chunk (e.g. {"delta": {}, "finish_reason": "length"}),
        # so it must be captured even when no content is streamed.
        _finish_reason: Optional[str] = None

        # Issue #554: provider reasoning deltas (``reasoning_content`` is
        # the OpenAI-compatible field used by e.g. gpt-oss/nemotron;
        # ``reasoning`` is Ollama's /v1 field) are accumulated here and
        # yielded on the distinct ``ReasoningDelta`` channel instead of
        # being silently dropped. They never enter the content pipeline
        # below, so the think-tag filter and the "reasoning never reaches
        # the content channel" invariant are unchanged.
        _reasoning_chars = 0
        _reasoning_started_at: Optional[float] = None
        _reasoning_last_at: Optional[float] = None
        # Issue #719: one-shot-per-stream flag for the no-think leak warning.
        _no_think_leak_warned = False

        stream_succeeded = False
        # Set once the provider sent the [DONE] marker: the generation is then
        # complete, so any tail outcome is connection-reuse housekeeping and
        # must not be charged to the breaker or reported as a failure.
        done_seen = False
        # E3 closure (#518): gen_ai client span for the streaming chat call.
        # Entered manually (not via ``with``) so the large stream-consumption
        # block keeps its existing indentation; exited in the finally below
        # so the span covers the whole stream, error or not. The CONTEXT
        # MANAGER is held in a local for the whole function: exiting the
        # span object instead of the CM, or letting the CM be GC'd early
        # (PR #595 review F-001c), ends the span at enter time — 0ms
        # duration, orphaned child spans, and SDK end-twice warnings.
        # Issue #717 review: the span is created and entered INSIDE the
        # protected try below — every other tracer call site in the repo
        # guarantees tracing can never break the record, and an exception
        # here (before the finally that releases the HALF_OPEN trial) would
        # wedge that trial permanently.
        _genai_stream_cm: Optional[Any] = None
        # Circuit-breaker admission (issue #717): the public seam admits at
        # most ONE concurrent HALF_OPEN trial. The previous inline check
        # rejected only OPEN, so every concurrent stream was admitted at
        # exactly the moment the breaker should have been probing gently.
        try:
            breaker_admission = self._circuit_breaker.acquire()
        except CircuitBreakerError as e:
            self.last_metrics = {
                "provider_url": self.base_url,
                "model": self.model,
                "status": "circuit_open",
            }
            raise LLMError(
                "LLM service is currently unavailable (circuit breaker open)"
            ) from e

        try:
            client = await self._acquire_client()
            _genai_stream_cm = start_span(
                "gen_ai chat stream",
                attributes={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": str(payload.get("model", "")),
                },
            )
            _genai_stream_cm.__enter__()
            # E3 telemetry (issue #518): propagate correlation headers when
            # bound; kwarg omitted when empty (strict test fakes compat).
            _corr = _correlation_headers()
            if _corr:
                stream_ctx = client.stream(
                    "POST", url, json=payload, headers=_corr
                )
            else:
                stream_ctx = client.stream("POST", url, json=payload)
            async with stream_ctx as response:
                response.raise_for_status()

                # Validate content-type for SSE
                content_type = response.headers.get("content-type", "")
                if "text/event-stream" not in content_type:
                    # Non-SSE provider answer (issue #717): the complete JSON
                    # answer is already in THIS response's body — read it and
                    # yield it instead of discarding a finished generation
                    # and re-POSTing a second one at double cost/latency.
                    raw = await response.aread()
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "invalid_response"}
                        raise LLMError("Invalid response: expected a JSON object")
                    choices = data.get("choices") or []
                    if (
                        not choices
                        or not isinstance(choices[0], dict)
                    ):
                        self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "invalid_response"}
                        raise LLMError("Invalid response: no choices in response")
                    body_choice = choices[0]
                    # Sanitize off the event loop (#1209) — same dispatch as
                    # the non-stream path above (including its
                    # non-reclaimable-worker caveat).
                    content = await self._sanitize_off_loop(
                        body_choice.get("message", {}).get("content", ""),
                    )
                    # The answer text is visible output: count it and record
                    # why the generation stopped, exactly as the SSE delta
                    # paths and the old non-stream fallback did (issue #717
                    # review — the estimate/finish_reason were lost here).
                    completion_chars += len(content)
                    _finish_reason = body_choice.get("finish_reason")
                    # Issue #571 kept: provider-exact usage from the first
                    # body feeds the stream summary below (the old
                    # _fallback_metrics block read it off the nested
                    # re-POST's metrics instead).
                    _body_usage = data.get("usage") or {}
                    if _body_usage.get("prompt_tokens") is not None or _body_usage.get(
                        "completion_tokens"
                    ) is not None:
                        _usage = {
                            "prompt_tokens": _body_usage.get("prompt_tokens"),
                            "completion_tokens": _body_usage.get("completion_tokens"),
                        }
                    if content:
                        yield content
                    stream_succeeded = True
                    return

                async def _sse_events() -> AsyncGenerator[str, None]:
                    """Yield one joined ``data`` payload per SSE event.

                    Implements SSE framing (LLM-001, issue #494): the field
                    name is everything before the first colon; at most ONE
                    optional leading space is stripped from the value
                    (``data: {...}`` and ``data:{...}`` are equivalent);
                    consecutive ``data:`` lines of one event accumulate and
                    dispatch — joined with ``\\n`` — on the blank line that
                    ends the event or at stream end; ``\\r`` is stripped so
                    CRLF transports parse identically; comment lines
                    (leading ``:``) and other field names (``event:``,
                    ``id:``, ``retry:``) are ignored.
                    """
                    data_lines: List[str] = []
                    async for raw_line in response.aiter_lines():
                        line = raw_line.rstrip("\r")
                        if not line:
                            # Blank line: end of the current SSE event.
                            if data_lines:
                                yield "\n".join(data_lines)
                                data_lines.clear()
                            continue
                        if line.startswith(":"):
                            # SSE comment / keep-alive — ignore.
                            continue
                        field, _sep, value = line.partition(":")
                        if value.startswith(" "):
                            value = value[1:]
                        if field == "data":
                            data_lines.append(value)
                        elif line.startswith("{"):
                            # Issue #719 (review PRR-012): some servers report a
                            # mid-stream failure as a BARE JSON object on a
                            # non-``data`` line. Framing alone must not decide
                            # whether a failure is visible, so dispatch it as a
                            # one-line event and let the parser classify it.
                            if data_lines:
                                yield "\n".join(data_lines)
                                data_lines.clear()
                            yield line
                    # Stream ended mid-event: dispatch any remaining data.
                    if data_lines:
                        yield "\n".join(data_lines)
                        data_lines.clear()

                try:
                    _events = _sse_events()
                    # Total wall-clock deadline (issue #1247). It bounds only
                    # the awaits on the provider: an asyncio.timeout spanning
                    # this generator's yields would cancel the CONSUMER's task
                    # wherever it is awaiting between chunks. The explicit
                    # check covers events that arrive without suspending.
                    _loop = asyncio.get_running_loop()
                    _budget = settings.stream_total_deadline_seconds
                    _deadline = _loop.time() + _budget
                    while True:
                        _deadline_cm = asyncio.timeout_at(_deadline)
                        try:
                            if _loop.time() >= _deadline:
                                raise TimeoutError
                            async with _deadline_cm:
                                data_str = await _events.__anext__()
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            if _deadline_cm.expired() or _loop.time() >= _deadline:
                                self.last_metrics = {
                                    "provider_url": self.base_url,
                                    "model": self.model,
                                    "status": "deadline_exceeded",
                                }
                                raise LLMError(
                                    "Streaming response exceeded the total deadline "
                                    f"of {_budget}s"
                                ) from None
                            raise
                        # Check for stream end marker
                        if data_str == "[DONE]":
                            done_seen = True
                            # Deliver held text now, not after the tail drain.
                            visible = _think_filter.finish()
                            if visible:
                                completion_chars += len(visible)
                                yield visible
                                _content_emitted = True
                            # The generation is complete; the remaining tail
                            # exists only so httpx can pool the connection.
                            # Outside the total deadline: it has its own bound.
                            await self._drain_stream_tail(_events)
                            break

                        try:
                            data = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(data, dict):
                            # Bare array/scalar payloads carry no choices and
                            # no error; skip instead of crashing on .get
                            # (issue #719).
                            continue

                        # In-band mid-stream failure (issue #719): vLLM and
                        # other OpenAI-compatible servers can report an error
                        # AFTER the 200 inside the SSE body. Treating it as
                        # ignorable would record a breaker success and
                        # last_metrics.status='ok' for a failed generation.
                        error_obj = data.get("error")
                        if error_obj is not None:
                            if isinstance(error_obj, dict):
                                error_msg = str(
                                    error_obj.get("message")
                                    or error_obj.get("code")
                                    or error_obj
                                )
                                error_code = error_obj.get("code")
                            else:
                                error_msg = str(error_obj)
                                error_code = None
                            # OPS-002 (issue #494): charge the breaker for
                            # outage-class failures only. A 400-class in-band
                            # error is an input/config error that would recur
                            # on every retry and must not open the circuit —
                            # the same rule the HTTP status path follows
                            # (review PRR-002).
                            if is_outage_status(error_code):
                                self._circuit_breaker.record_failure(breaker_admission)
                            self.last_metrics = {
                                "provider_url": self.base_url,
                                "model": self.model,
                                "status": "inband_error",
                            }
                            if self.log_provider_error_bodies:
                                logger.debug(
                                    "LLM in-band stream error payload: %s", error_msg
                                )
                            raise LLMError(
                                f"in-band stream error (body_len={len(error_msg)}, "
                                f"body_sha256={hashlib.sha256(error_msg.encode('utf-8', 'replace')).hexdigest()[:10]})"
                            )

                        # Extract content delta from choices
                        choices = data.get("choices", [])

                        # Issue #571: the usage-only final chunk (sent when
                        # stream_options.include_usage is requested) carries
                        # no choices — capture its usage before the skip
                        # below so provider-exact counts are never dropped.
                        chunk_usage = data.get("usage")
                        if isinstance(chunk_usage, dict):
                            _usage = chunk_usage

                        if not choices:
                            continue

                        delta = choices[0].get("delta", {})
                        # Issue #554: provider reasoning deltas ride their
                        # own typed channel. ``reasoning_content`` is the
                        # OpenAI-compatible field used by some models
                        # (gpt-oss-120b, nvidia_nemotron); ``reasoning`` is
                        # Ollama's /v1 field. Read the first non-empty one,
                        # yield it as a ``ReasoningDelta``, and keep it out
                        # of the content pipeline entirely — the answer
                        # channel still carries only ``content`` deltas and
                        # the think-tag filter is unchanged.
                        content = delta.get("content") or ""

                        # finish_reason lives on the choice object, not
                        # the delta — read it BEFORE the empty-content
                        # skip below, otherwise the delta-only final
                        # chunk that carries it is never inspected.
                        chunk_finish_reason = choices[0].get("finish_reason")
                        if chunk_finish_reason:
                            _finish_reason = chunk_finish_reason

                        reasoning_text = delta.get("reasoning_content")
                        if not isinstance(reasoning_text, str) or not reasoning_text:
                            reasoning_text = delta.get("reasoning")
                            if not isinstance(reasoning_text, str) or not reasoning_text:
                                reasoning_text = None
                        if reasoning_text is not None:
                            # Issue #719: a no-think control was requested for
                            # this client, so a reasoning delta means the host
                            # ignored it (reported for recent Qwen GGUF builds
                            # on LM Studio). Surface that once per stream —
                            # None-safe because reconfigure() stores None when
                            # thinking is (re-)enabled.
                            if (
                                requests_no_think(self.chat_template_kwargs)
                                and not _no_think_leak_warned
                            ):
                                _no_think_leak_warned = True
                                logger.warning(
                                    "Model %s produced reasoning content despite "
                                    "the no-think control "
                                    "(chat_template_kwargs %s); "
                                    "the host ignored the control - reasoning is "
                                    "being routed to the reasoning channel. Check "
                                    "the model build/host capability.",
                                    self.model,
                                    self.chat_template_kwargs,
                                )
                            _now = time.perf_counter()
                            if _reasoning_started_at is None:
                                _reasoning_started_at = _now
                            _reasoning_last_at = _now
                            _reasoning_chars += len(reasoning_text)
                            yield ReasoningDelta(text=reasoning_text)

                        if not content:
                            # Pure reasoning chunk (or empty) — nothing to
                            # add to the content pipeline (any reasoning was
                            # yielded on its own channel above).
                            continue

                        if (
                            _think_filter.buffer_length + len(content)
                            > _MAX_THINKING_BUFFER
                        ):
                            logger.error(
                                "Thinking content buffer exceeded %d bytes, possible malformed response",
                                _MAX_THINKING_BUFFER,
                            )
                            raise LLMError(
                                "Thinking content buffer overflow - model response may be malformed"
                            )

                        visible = _think_filter.feed(content)
                        if visible:
                            completion_chars += len(visible)
                            yield visible
                            _content_emitted = True
                    # Stream end: flush text held as a possible marker prefix
                    # (an unterminated reasoning block stays suppressed).
                    visible = _think_filter.finish()
                    if visible:
                        completion_chars += len(visible)
                        yield visible
                        _content_emitted = True
                    # Completion contract (issue #1247): an EOF with neither
                    # [DONE] nor a finish_reason is a truncated generation,
                    # not a success. Not charged to the breaker — an EOF after
                    # well-formed events is not outage evidence.
                    if not done_seen and _finish_reason is None:
                        self.last_metrics = {
                            "provider_url": self.base_url,
                            "model": self.model,
                            "status": "incomplete",
                        }
                        raise LLMError(
                            "Streaming response ended before completion "
                            "(no [DONE] and no finish_reason)"
                        )
                    stream_succeeded = True
                except GeneratorExit:
                    # Generator was closed by consumer - clean exit
                    stream_succeeded = True
                    raise
                except asyncio.CancelledError:
                    # Consumer (or a shutdown) cancelled mid-stream. If the
                    # generation already completed at [DONE] the answer was
                    # delivered in full, so record it as the success it was
                    # rather than leaving status='error' for a turn that
                    # actually finished (issue #719 review PRR-023).
                    if done_seen:
                        stream_succeeded = True
                    raise
        except LLMError:
            # Don't record LLMError as transport failure — it represents an
            # app-level error (malformed body, admission refusal), not a
            # service-unavailability signal.
            raise
        except httpx.TimeoutException as e:
            if done_seen:
                # Defense in depth: _drain_stream_tail already swallows tail
                # transport errors, so this arm is unreachable today. It stays
                # because a future refactor that drains outside that helper
                # must not turn a delivered answer into a charged failure
                # (issue #719 review PRR-001 / F-1).
                # The answer was fully delivered before the tail stalled; the
                # stall is a pooling artifact, not a failed generation.
                logger.debug(
                    "Streaming tail timed out after [DONE]; the completed "
                    "generation is unaffected: %s", e
                )
                stream_succeeded = True
                return
            self._circuit_breaker.record_failure(breaker_admission)
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "timeout"}
            raise LLMError(f"Streaming request timed out after {self.timeout}s") from e
        except httpx.HTTPStatusError as e:
            # Charge the breaker for OUTAGE statuses only (review RP-002,
            # PR #576): ordinary 4xx are input/config errors that would
            # recur on every retry, not provider outages.
            self.last_metrics = {
                "provider_url": self.base_url,
                "model": self.model,
                "status": "http_error",
                "status_code": e.response.status_code,
            }
            if is_outage_status(e.response.status_code):
                self._circuit_breaker.record_failure(breaker_admission)
            # Read response content first to avoid ResponseNotRead error in streaming context
            try:
                response_text = (await e.response.aread()).decode(
                    "utf-8", errors="replace"
                )
            except Exception:
                response_text = "<unable to read response>"
            if self.log_provider_error_bodies:
                logger.debug("LLM provider error body: %s", response_text)
            raise LLMError(
                _summarize_provider_body(e.response.status_code, response_text)
            ) from e
        except httpx.RequestError as e:
            if done_seen:
                # Defense in depth — unreachable while the drain helper owns
                # tail errors; see the TimeoutException arm above
                # (issue #719 review PRR-001 / F-1).
                # The answer was fully delivered before the tail failed; a
                # truncated/reset tail is a pooling artifact, not a failed
                # generation.
                logger.debug(
                    "Streaming tail ended with a transport error after "
                    "[DONE]; the completed generation is unaffected: %s", e
                )
                stream_succeeded = True
                return
            self._circuit_breaker.record_failure(breaker_admission)
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "request_error"}
            raise LLMError(f"Streaming request failed: {str(e)}") from e
        except URLBlocked as e:
            # SSRF request-time re-resolution failure during the streamed
            # POST: an outage-class transport failure — charge the breaker
            # and surface LLMError (issue #717).
            self._circuit_breaker.record_failure(breaker_admission)
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "url_blocked"}
            raise LLMError(f"LLM provider URL blocked: {e}") from e
        except json.JSONDecodeError as e:
            self.last_metrics = {"provider_url": self.base_url, "model": self.model, "status": "invalid_json"}
            raise LLMError(f"Failed to parse response JSON: {str(e)}") from e
        finally:
            self._circuit_breaker.finish(
                breaker_admission, succeeded=True if stream_succeeded else None
            )
            if _genai_stream_cm is not None:
                _genai_stream_cm.__exit__(*sys.exc_info())
            if stream_succeeded:
                self.last_metrics = {
                    "provider_url": self.base_url,
                    "model": self.model,
                    "latency_ms": round((time.perf_counter() - started_at) * 1000, 2),
                    "prompt_tokens_estimate": prompt_tokens,
                    "completion_tokens_estimate": max(1, completion_chars // 4) if completion_chars else 0,
                    # Issue #554: reasoning accounting. The token count is a
                    # chars//4 estimate (the provider's delta stream carries
                    # no usage breakdown); the duration is the wall-clock
                    # span from the first to the last reasoning delta.
                    "reasoning_tokens_estimate": (
                        max(1, _reasoning_chars // 4) if _reasoning_chars else 0
                    ),
                    "reasoning_duration_ms": (
                        round((_reasoning_last_at - _reasoning_started_at) * 1000, 2)
                        if _reasoning_started_at is not None
                        and _reasoning_last_at is not None
                        else 0.0
                    ),
                    "finish_reason": _finish_reason,
                    "status": "ok",
                    "stream": True,
                }
                # Issue #571: provider-exact counts when the usage chunk
                # arrived; estimates remain the only values otherwise.
                if _usage.get("prompt_tokens") is not None:
                    self.last_metrics["prompt_tokens"] = _usage["prompt_tokens"]
                if _usage.get("completion_tokens") is not None:
                    self.last_metrics["completion_tokens"] = _usage["completion_tokens"]
            else:
                # Streaming failed — record a failure metric so the done
                # payload's llm_metrics does not report a stale/ok value for
                # a failed turn (mirrors the non-streaming per-error
                # branches above and in chat_completion). The per-error
                # handlers above now write their specific statuses
                # (timeout/http_error/request_error/circuit_open/
                # url_blocked/invalid_json); preserve those rather than
                # overwriting with the generic "error". A fresh call's entry
                # reset leaves "started", which the summary always replaces
                # (issue #717).
                _existing_status = (self.last_metrics or {}).get("status", "ok")
                if _existing_status in ("ok", "started"):
                    self.last_metrics = {
                        "provider_url": self.base_url,
                        "model": self.model,
                        "latency_ms": round((time.perf_counter() - started_at) * 1000, 2),
                        "prompt_tokens_estimate": prompt_tokens,
                        "completion_tokens_estimate": max(1, completion_chars // 4) if completion_chars else 0,
                        "status": "error",
                        "stream": True,
                    }
            # Last, so a failure here cannot skip the breaker bookkeeping.
            if client is not None:
                self._release_client(client)

        # Log connection pool metrics after streaming completes
        self._log_pool_stats()

    async def close(self):
        """Close the HTTP client (idempotent — safe to call multiple times).

        Shutdown closes every retired pool, including ones still waiting for
        in-flight requests to end.
        """
        await self._drain_retired_clients()
        while self._pending_close:
            pending = self._pending_close.pop()
            try:
                await pending.aclose()
            except Exception as exc:  # noqa: BLE001 — best-effort pool close
                logger.debug("Retired LLM transport close failed: %s", exc)
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class ModelNotConfiguredError(RuntimeError):
    """A chat-model endpoint pair (URL + model) is not configured.

    The system ships no model defaults (issue #570): operators configure
    endpoints via env vars or Settings -> Models. Factories raise this
    instead of constructing a client that would send an empty model name.
    """


def no_think_call_kwargs(client: Any) -> Dict[str, Any]:
    """Per-call ``chat_completion`` overrides for a short machine-shaped call.

    Titles, planners, query rewrites and distillation run on small token
    budgets; a reasoning-on default spends the whole budget reasoning and
    returns empty content (issue #712). This strips the client's
    ``reasoning_effort`` for the call (a Thinking client carries ``"high"``)
    and adds the client's no-think template control when one is known for
    its model. Returns ``{}`` for objects that are not an :class:`LLMClient`
    (callers may hold duck-typed clients without the override parameters).
    """
    if not isinstance(client, LLMClient):
        return {}
    kwargs: Dict[str, Any] = {"reasoning_effort": None}
    no_think = getattr(client, "no_think_template_kwargs", None)
    if isinstance(no_think, dict) and no_think:
        kwargs["chat_template_kwargs"] = dict(no_think)
    return kwargs


def is_unified_topology(cfg: Any = None) -> bool:
    """True when one hybrid model serves both chat modes (LLM_TOPOLOGY=unified).

    Every topology helper takes an optional settings object ``cfg`` (default:
    this module's ``settings``) so callers holding their own reference — the
    settings routes — resolve through the same single implementation.
    """
    return (cfg or settings).llm_topology == "unified"


def thinking_endpoint_configured(cfg: Any = None) -> bool:
    """The Thinking endpoint pair (OLLAMA_CHAT_URL + CHAT_MODEL) is complete."""
    cfg = cfg or settings
    return bool(cfg.ollama_chat_url and cfg.chat_model)


def instant_endpoint(cfg: Any = None) -> "tuple[str, str, str]":
    """``(base_url, model, api_key)`` the Instant lane talks to.

    Split topology: the INSTANT_CHAT_* pair, with the instant key falling back
    to the thinking key (issue #622). Unified topology: the Thinking pair and
    key — the same hybrid model, switched to its no-think mode per request.
    Every Instant-configured gate (409 guard, health, ingestion, settings
    banner, model checker, Draft Room labels) resolves through here so the two
    topologies cannot drift apart.
    """
    cfg = cfg or settings
    if is_unified_topology(cfg):
        return (cfg.ollama_chat_url, cfg.chat_model, cfg.chat_api_key)
    return (
        cfg.instant_chat_url,
        cfg.instant_chat_model,
        cfg.instant_api_key or cfg.chat_api_key,
    )


def instant_endpoint_configured(cfg: Any = None) -> bool:
    """The Instant lane has a complete endpoint pair in the active topology."""
    url, model, _ = instant_endpoint(cfg)
    return bool(url and model)


def thinking_no_think_template_kwargs(cfg: Any = None) -> Optional[Dict[str, Any]]:
    """No-think template control for the Thinking model (per-call use only)."""
    cfg = cfg or settings
    return select_no_think_chat_template_kwargs(
        cfg.chat_model, cfg.thinking_reasoning_control
    )


def instant_no_think_template_kwargs(cfg: Any = None) -> Optional[Dict[str, Any]]:
    """No-think template control for the Instant model.

    Unified topology reuses the Thinking lane's control — it is the same
    model, so one operator setting governs both lanes.
    """
    cfg = cfg or settings
    _, model, _ = instant_endpoint(cfg)
    control = (
        cfg.thinking_reasoning_control
        if is_unified_topology(cfg)
        else cfg.instant_reasoning_control
    )
    return select_no_think_chat_template_kwargs(model, control)


def thinking_client_settings(cfg: Any = None) -> Dict[str, Any]:
    """Settings-derived request policy for the Thinking client.

    Shared by :func:`create_thinking_client` and the settings hot-rebind
    (``LLMClient.reconfigure(**thinking_client_settings())``) so a live
    settings save and a restart produce the same client.

    The Thinking client sends NO template control by default: hybrid
    templates (GigaChat 4, Qwen3.5+, LFM3) default reasoning ON, which is the
    Thinking lane's job. ``no_think_template_kwargs`` is carried for the short
    machine-shaped calls that must switch it off per call.
    """
    cfg = cfg or settings
    effort = cfg.thinking_reasoning_effort
    return {
        "base_url": cfg.ollama_chat_url,
        "model": cfg.chat_model,
        "max_tokens": cfg.thinking_max_tokens,
        "api_key": cfg.chat_api_key or None,
        "reasoning_effort": (effort or None) if isinstance(effort, str) else "high",
        "no_think_template_kwargs": thinking_no_think_template_kwargs(cfg),
        "keep_alive": cfg.ollama_keep_alive,
        "num_ctx": cfg.ollama_num_ctx,
    }


def instant_client_settings(cfg: Any = None) -> Dict[str, Any]:
    """Settings-derived request policy for the Instant client.

    ``chat_template_kwargs`` is the no-think control unless
    ``instant_enable_thinking`` opts out (FU-005, issue #494). LM Studio
    residency contracts (``ttl`` on every payload, ``context_length`` at
    priming; issue #571) apply in split topology only — in unified topology
    the Instant lane shares the Thinking server, whose residency the Thinking
    client already primes, so LM Studio-only fields are not sent to it.
    """
    cfg = cfg or settings
    base_url, model, api_key = instant_endpoint(cfg)
    no_think = instant_no_think_template_kwargs(cfg)
    unified = is_unified_topology(cfg)
    lm_studio_ttl = getattr(cfg, "lm_studio_ttl", None)
    lm_studio_ctx = getattr(cfg, "lm_studio_context_length", None)
    instant_max_tokens = getattr(cfg, "instant_max_tokens", None)
    return {
        "base_url": base_url,
        "model": model,
        "max_tokens": instant_max_tokens if isinstance(instant_max_tokens, int) else None,
        # Pydantic guarantees a real bool here; the identity check keeps
        # partially mocked settings objects (tests) on the default-False branch.
        "chat_template_kwargs": (
            None if cfg.instant_enable_thinking is True else no_think
        ),
        "no_think_template_kwargs": no_think,
        "api_key": api_key or None,
        "ttl": (
            lm_studio_ttl if isinstance(lm_studio_ttl, int) and not unified else None
        ),
        "context_length": (
            lm_studio_ctx if isinstance(lm_studio_ctx, int) and not unified else None
        ),
    }


def create_thinking_client(timeout: Optional[float] = None) -> "LLMClient":
    """Create an LLMClient configured for the Thinking backend.

    Talks to ``settings.ollama_chat_url`` with ``settings.chat_model`` —
    both operator-configured (no shipped default; configure them via
    ``OLLAMA_CHAT_URL``/``CHAT_MODEL`` or Settings -> Models). Carries the
    Ollama /v1-documented reasoning control ``reasoning_effort`` from
    ``settings.thinking_reasoning_effort`` (default ``"high"``, issue #554;
    empty omits the field for providers that reject it). Ollama's
    OpenAI-compatibility doc lists ``reasoning_effort`` (high/medium/low/
    max/none) as the supported ``/v1/chat/completions`` request field
    (``think`` is native ``/api/chat``-only).

    The client also carries ``settings.thinking_max_tokens`` as its default
    generation budget (ENH-015, issue #494). See
    :func:`thinking_client_settings` for the full request policy.

    Read timeout (issue #652): ``timeout`` defaults to
    ``settings.thinking_request_timeout_seconds`` (300.0 unless configured);
    an explicit ``timeout=`` argument still wins. This bounds the longest
    per-read gap on streamed responses, not the total generation; a change
    requires a restart (the timeout is captured at client construction).

    Provider residency contracts (issue #571): the Ollama-native
    ``keep_alive`` (default ``"-1"``) and ``num_ctx`` (default 4096) are
    applied by :meth:`LLMClient.prime_residency` at startup — the
    OpenAI-compatible surface cannot express either.
    """
    if not thinking_endpoint_configured():
        raise ModelNotConfiguredError(
            "Thinking chat model is not configured. Set OLLAMA_CHAT_URL and "
            "CHAT_MODEL (e.g. an Ollama, LM Studio, llama.cpp, or vLLM "
            "endpoint), or configure it in Settings -> Models."
        )
    return LLMClient(
        timeout=(
            timeout
            if timeout is not None
            else settings.thinking_request_timeout_seconds
        ),
        cb_name="llm_thinking",
        **thinking_client_settings(),
    )


def editorial_no_think_template_kwargs() -> Optional[Dict[str, Any]]:
    """No-think control for the editorial desk lane (issue #712).

    With an explicit editorial model (DRAFT_EDITORIAL_CHAT_MODEL) the
    ``editorial_reasoning_control`` setting governs; its default
    ``enable_thinking`` preserves the pre-existing behavior of sending
    ``{"enable_thinking": False}`` directly, because that control is meant for
    editorial models served under an alias the name heuristic cannot see.
    Without one, the editorial stages run on the Thinking model, so the
    Thinking lane's control applies (a GigaChat Thinking model needs
    ``{"reasoning": False}``, not ``enable_thinking``); when ``auto`` finds no
    verified family, the legacy ``{"enable_thinking": False}`` is kept.
    """
    if isinstance(settings.editorial_chat_model, str) and settings.editorial_chat_model:
        return select_no_think_chat_template_kwargs(
            settings.editorial_chat_model, settings.editorial_reasoning_control
        )
    resolved = thinking_no_think_template_kwargs()
    if resolved is None and settings.thinking_reasoning_control == "auto":
        # No verified family for the Thinking model (e.g. served under an
        # alias): keep the pre-existing editorial default rather than send
        # nothing, so issue #712 starvation cannot return on desk stages.
        return {"enable_thinking": False}
    return resolved


def create_editorial_client(timeout: Optional[float] = None) -> "LLMClient":
    """Client for editorial desk stages (copy/standards/fact).

    Some reasoning-strong chat models loop in reasoning on desk-style
    structured-edit prompts; deployments can point these stages at a
    different endpoint (DRAFT_EDITORIAL_CHAT_URL/MODEL) while falling
    back to the thinking backend when unset.

    Carries the same Ollama-native residency contracts as
    :func:`create_thinking_client` (issue #571): the editorial backend is
    an Ollama-mode backend by default, and priming covers it when an
    explicit override is configured (otherwise its URL+model equal the
    thinking client's and the thinking prime pins the same server).

    Read timeout (issue #652): ``timeout`` defaults to
    ``settings.editorial_request_timeout_seconds`` (300.0 unless
    configured); an explicit ``timeout=`` argument still wins.

    No-think control (issue #712): editorial desk stages need short,
    machine-shaped answers, and a reasoning-on template default burns the
    whole budget reasoning and can return empty content. The control comes
    from :func:`editorial_no_think_template_kwargs`;
    ``editorial_enable_thinking=True`` opts out (provider default governs),
    mirroring the instant lane.
    """
    with settings_publication_lock:
        editorial_url = settings.editorial_chat_url
        base_url = editorial_url or settings.ollama_chat_url
        model = settings.editorial_chat_model or settings.chat_model
        api_key = settings.editorial_api_key if editorial_url else settings.chat_api_key
        no_think = editorial_no_think_template_kwargs()
        enable_thinking = settings.editorial_enable_thinking
        default_timeout = settings.editorial_request_timeout_seconds
        keep_alive = settings.ollama_keep_alive
        num_ctx = settings.ollama_num_ctx
    if not base_url or not model:
        raise ModelNotConfiguredError(
            "Editorial chat model is not configured. Set "
            "DRAFT_EDITORIAL_CHAT_URL/MODEL, or the thinking pair "
            "(OLLAMA_CHAT_URL + CHAT_MODEL) it falls back to, or configure "
            "them in Settings -> Models."
        )
    return LLMClient(
        timeout=timeout if timeout is not None else default_timeout,
        base_url=base_url,
        model=model,
        cb_name="llm_editorial",
        chat_template_kwargs=None if enable_thinking is True else no_think,
        no_think_template_kwargs=no_think,
        keep_alive=keep_alive,
        num_ctx=num_ctx,
        api_key=api_key or None,
    )


def create_instant_client(timeout: Optional[float] = None) -> "LLMClient":
    """Create the Instant client.

    Split topology (default): talks to ``settings.instant_chat_url`` with
    ``settings.instant_chat_model`` (operator-configured; no shipped
    default — configure via ``INSTANT_CHAT_URL``/``INSTANT_CHAT_MODEL`` or
    Settings -> Models). Unified topology (``LLM_TOPOLOGY=unified``): talks
    to the Thinking pair — the same hybrid model — with its reasoning
    switched off per request. See :func:`instant_endpoint` and
    :func:`instant_client_settings`.

    ``settings.instant_enable_thinking`` (FU-005, issue #494; default False)
    selects the posture: True sends no control at all and the provider/model
    chat-template default governs; False sends the no-think control chosen
    by :func:`select_no_think_chat_template_kwargs` from the lane's
    reasoning-control setting and model id (issue #554) — unrecognized
    families under ``auto`` log a warning and send nothing, failing open.
    The client also carries ``settings.instant_max_tokens`` as its default
    generation budget (ENH-015, issue #494).

    Read timeout (issue #652): ``timeout`` defaults to
    ``settings.instant_request_timeout_seconds`` (120.0 unless configured);
    an explicit ``timeout=`` argument still wins.

    Provider residency contracts (issue #571, split topology only): every
    chat payload carries LM Studio's per-request idle ``ttl`` (default
    86400s), and ``context_length`` (default 4096) is requested from LM
    Studio's native model-load endpoint by :meth:`LLMClient.prime_residency`
    at startup. Note LM Studio's JIT Auto-Evict unloads this model when a
    DIFFERENT model is requested on the same server.
    """
    if not instant_endpoint_configured():
        if is_unified_topology():
            raise ModelNotConfiguredError(
                "Instant chat is served by the unified model, which is not "
                "configured. Set OLLAMA_CHAT_URL and CHAT_MODEL, or configure "
                "them in Settings -> Models."
            )
        raise ModelNotConfiguredError(
            "Instant chat model is not configured. Set INSTANT_CHAT_URL and "
            "INSTANT_CHAT_MODEL (e.g. an LM Studio or llama-server endpoint), "
            "or configure it in Settings -> Models."
        )
    return LLMClient(
        timeout=(
            timeout
            if timeout is not None
            else settings.instant_request_timeout_seconds
        ),
        cb_name="llm_instant",
        **instant_client_settings(),
    )
