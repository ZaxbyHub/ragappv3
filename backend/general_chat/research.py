"""Narrow Donsetch MCP client used by General Chat's public research path.

The client exposes only typed search and fetch operations. It never accepts a
conversation, attachment, model URL, or tool name from the caller.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urldefrag, urlsplit
from weakref import WeakValueDictionary

import httpx

_MCP_PROTOCOL_VERSION = "2025-11-25"
_MAX_MCP_RESPONSE_BYTES = 2 * 1024 * 1024
_MCP_CALL_TIMEOUT_SECONDS = 20
_CONFIG_RECHECK_INTERVAL_SECONDS = 1
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_MAX_FETCH_CHARS = 8_000
_ANSWER_PASSAGE_CHARS = 4_000
_MAX_SEARCH_RESULTS = 7
_MAX_PASSAGE_CHUNK_CHARS = 900
# The dedicated worker has one event loop. Overlapping jobs and the Settings
# probe must share its two read slots. A weak value releases the loop after
# the last user leaves, including when a worker or a test loop is replaced.
_FETCH_SLOTS: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakValueDictionary()


def _worker_fetch_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _FETCH_SLOTS.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(2)
        _FETCH_SLOTS[loop] = slots
    return slots


_QUERY_TOKEN_RE = re.compile(r"[^\W_]+(?:['’](?!s\b)[^\W_]+)*", re.UNICODE)
_QUERY_STOP_WORDS = frozenset(
    """
    a about after all also an and any are as at be because been before being
    between both but by can could did do does during each for from had has have
    evidence how if in into is it its may might more most of on or other our over
    please primary source official
    should some such than that the their them there these they this those
    through to under using was we were what when where which who why will with
    would you your i s
    """.split()
)
_GENERIC_PERSONAL_PATH_SEGMENTS = frozenset(
    "activity member members profile profiles share status statuses user users".split()
)
_TEXT_URL_RE = re.compile(r"https?://[^\s<>\])}]+", re.IGNORECASE)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", re.IGNORECASE)


class DonsetchError(RuntimeError):
    """A safe, bounded failure from the Donsetch MCP service."""


class DonsetchConfigurationChanged(DonsetchError):
    """The embedded private endpoint or its credential rotated mid-request."""


@dataclass(frozen=True)
class SearchCandidate:
    """A public URL discovered by a pinned Donsetch search call."""

    title: str
    url: str
    snippet: str = ""
    published_at: str = ""
    updated_at: str = ""
    publisher: str = ""
    location: str = ""


@dataclass(frozen=True)
class FetchedPage:
    """A passage returned by a pinned Donsetch fetch call."""

    title: str
    url: str
    text: str
    published_at: str = ""
    updated_at: str = ""
    event_date: str = ""
    publisher: str = ""
    location: str = ""
    retrieved_at: str = ""
    content_digest: str = ""
    source_group: str = ""


def _metadata_text(metadata: dict[str, Any], *keys: str) -> str:
    nested = metadata.get("metadata")
    layers = [metadata]
    if isinstance(nested, dict):
        layers.append(nested)
    for layer in layers:
        for key in keys:
            value = layer.get(key)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:160]
    return ""


def _metadata_date(metadata: dict[str, Any], *keys: str) -> str:
    raw = _metadata_text(metadata, *keys)
    if not raw:
        return ""
    value = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        match = re.match(r"^(\d{4}-\d{2}-\d{2})\b", raw)
        if not match:
            return ""
        try:
            return datetime.fromisoformat(match.group(1)).date().isoformat()
        except ValueError:
            return ""
    if parsed.tzinfo is not None:
        try:
            return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, ValueError):
            return ""
    return parsed.isoformat(timespec="seconds")


def _content_digest(text: str) -> str:
    normalized = " ".join(text.casefold().split())
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()


def _observation(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if len(value) == 10:
            parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError):
        return None


def _after_cutoff(value: str, cutoff: datetime) -> bool:
    if not value:
        return False
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if observed.tzinfo is None:
            # Day-only metadata has no timezone. Do not manufacture one.
            return observed.date() > cutoff.date()
        return observed > cutoff
    except (ValueError, OverflowError):
        return False


def _refine(topic: str, qualifier: str) -> str:
    return f"{topic[:255 - len(qualifier)].rstrip()} {qualifier}"


def _dated_query(topic: str, cutoff: datetime | None, days: int) -> str:
    day = (cutoff or datetime.now(timezone.utc)).date()
    start = date.fromordinal(max(1, day.toordinal() - days))
    return _refine(topic, f"official updates {start.isoformat()} to {day.isoformat()}")


def _page_in_interval(page: FetchedPage, start: datetime, end: datetime) -> bool:
    """An event date outranks article dates, including a recent revision."""
    return _date_in_interval(page.event_date, start, end) if page.event_date else any(
        _date_in_interval(value, start, end) for value in (page.published_at, page.updated_at)
    )


def _date_in_interval(value: str, start: datetime, end: datetime) -> bool:
    if not value:
        return False
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return False
    if observed.tzinfo is None:
        # A calendar date carries no offset. Each end of the user's window
        # keeps its own date, even when the UTC offset changed at DST.
        return start.date() <= observed.date() <= end.date()
    return start <= observed <= end


def _has_recent_publication(pages: list[tuple[SearchCandidate, FetchedPage]], as_of: str | None) -> bool:
    end = _observation(as_of) or datetime.now(timezone.utc)
    start_day = date.fromordinal(max(1, end.date().toordinal() - 7))
    start = datetime.combine(start_day, datetime.min.time(), tzinfo=end.tzinfo)
    return any(_page_in_interval(page, start, end) for _, page in pages)


def _has_window_evidence(
    pages: list[tuple[SearchCandidate, FetchedPage]], since: str, as_of: str | None
) -> bool:
    start = _observation(since)
    end = _observation(as_of) or datetime.now(timezone.utc)
    if start is None or start > end:
        return False
    # A current article is useful background. Only an identified event
    # inside the interval can establish when the reported change happened.
    return any(_date_in_interval(page.event_date, start, end) for _, page in pages)


def _window_query(topic: str, since: str, as_of: str | None) -> str:
    end = _observation(as_of) or datetime.now(timezone.utc)
    start = _observation(since) or end
    return _refine(topic, f"events from {start.date().isoformat()} through {end.date().isoformat()}")

def _mcp_endpoint(value: str) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise DonsetchError("Donsetch URL must be an exact absolute HTTP URL")
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise DonsetchError("Donsetch URL must be an absolute HTTP URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise DonsetchError("Donsetch URL cannot contain credentials or query data")
    except (ValueError, TypeError):
        raise DonsetchError("Donsetch URL must be a valid absolute HTTP URL") from None
    return value


def _validate_bearer_token(value: str | None, *, max_bytes: int = 2048) -> str:
    """Validate a bounded header token without including it in any error."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not value.isascii() or value != value.strip():
        raise DonsetchError("Donsetch API key is invalid")
    encoded = value.encode("ascii")
    if len(encoded) > max_bytes or any(ord(char) < 0x21 or ord(char) > 0x7E for char in value):
        raise DonsetchError("Donsetch API key is invalid")
    if any(char in value for char in '\"\\'):
        raise DonsetchError("Donsetch API key is invalid")
    return value


def _public_http_url(value: str) -> str | None:
    """Reject malformed or obviously local source URLs before fetching/citing."""

    if not isinstance(value, str):
        return None
    try:
        source = value.strip()
        if len(source) > 2_000:
            return None
        parsed = urlsplit(source)
        host = parsed.hostname
        if parsed.scheme not in {"http", "https"} or not host:
            return None
        if not host.isascii() or "%" in host:
            return None
        if parsed.port is not None and parsed.port not in {80, 443}:
            return None
        if parsed.username or parsed.password:
            return None
        lowered_host = host.rstrip(".").lower()
        if lowered_host in {"localhost", "localhost.localdomain"} or lowered_host.endswith(
            (".localhost", ".local", ".internal", ".intranet")
        ):
            return None
        try:
            address = ipaddress.ip_address(lowered_host)
        except ValueError:
            address = None
            numeric_form = re.fullmatch(
                r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*",
                lowered_host,
            )
            if numeric_form:
                return None
        if address is not None:
            if not address.is_global:
                return None
            if isinstance(address, ipaddress.IPv6Address):
                embedded = address.ipv4_mapped or address.sixtofour
                if embedded is None and address.teredo is not None:
                    embedded = address.teredo[1]
                if embedded is None and address.packed[:12] == b"\0" * 12:
                    embedded_value = int(address) & 0xFFFF_FFFF
                    if embedded_value not in {0, 1}:
                        embedded = ipaddress.IPv4Address(embedded_value)
                if embedded is None and address in _NAT64_PREFIX:
                    embedded = ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF)
                if embedded is not None and not embedded.is_global:
                    return None
        clean, _fragment = urldefrag(source)
        return clean
    except (ValueError, TypeError):
        return None


def _tool_text(result: dict[str, Any]) -> str:
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        for key in ("text", "markdown", "content"):
            value = structured.get(key)
            if isinstance(value, str):
                return value

    blocks = result.get("content")
    if isinstance(blocks, list):
        return "\n\n".join(
            block["text"]
            for block in blocks
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    return ""


def _split_meta(text: str) -> tuple[dict[str, Any], str]:
    first, separator, rest = text.partition("\n")
    if first.startswith("[meta] ") and separator:
        try:
            meta = json.loads(first[7:])
        except (ValueError, RecursionError):
            return {}, text
        if isinstance(meta, dict):
            return meta, rest.lstrip()
    return {}, text


def _result_failed(result: dict[str, Any], meta: dict[str, Any]) -> bool:
    if result.get("isError") is True:
        return True
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        if structured.get("ok") is False or structured.get("content_ok") is False:
            return True
        if structured.get("thin") is True:
            return True
    if meta.get("ok") is False or meta.get("content_ok") is False:
        return True
    return meta.get("thin") is True


def _candidate_records(value: Any) -> list[SearchCandidate]:
    found: list[SearchCandidate] = []
    if isinstance(value, list):
        for item in value:
            found.extend(_candidate_records(item))
    elif isinstance(value, dict):
        raw_url = value.get("url") or value.get("uri") or value.get("canonical_url")
        if isinstance(raw_url, str):
            url = _public_http_url(raw_url)
            if url:
                title = value.get("title") or value.get("name") or urlsplit(url).hostname
                snippet = value.get("snippet") or value.get("summary") or value.get("text") or ""
                found.append(
                    SearchCandidate(
                        title=str(title)[:240],
                        url=url,
                        snippet=str(snippet)[:1_000],
                        published_at=_metadata_date(
                            value, "published_at", "published", "datePublished", "published_date"
                        ),
                        updated_at=_metadata_date(
                            value, "updated_at", "updated", "dateModified", "modified_date"
                        ),
                        publisher=_metadata_text(
                            value, "publisher", "site_name", "source_name", "author"
                        ),
                        location=_metadata_text(value, "location", "place", "region"),
                    )
                )
        for key in ("results", "sources", "pages", "items", "candidates"):
            nested = value.get(key)
            if isinstance(nested, (dict, list)):
                found.extend(_candidate_records(nested))
    return found


def _search_candidates(result: dict[str, Any], text: str, meta: dict[str, Any]) -> list[SearchCandidate]:
    candidates: list[SearchCandidate] = []
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        candidates.extend(_candidate_records(structured))
    candidates.extend(_candidate_records(meta))

    for line in text.splitlines():
        markdown_links = list(_MARKDOWN_LINK_RE.finditer(line))
        for match in markdown_links:
            url = _public_http_url(match.group(2))
            if url:
                snippet = line[match.end() :].strip(" :-–—")[:1_000]
                candidates.append(
                    SearchCandidate(match.group(1).strip()[:240], url, snippet)
                )
        if markdown_links:
            continue
        for match in _TEXT_URL_RE.finditer(line):
            url = _public_http_url(match.group(0).rstrip(".,;:"))
            if url:
                title = line[: match.start()].strip(" -*0123456789.:")
                candidates.append(
                    SearchCandidate(title[:240] or urlsplit(url).hostname or url, url)
                )

    deduplicated: list[SearchCandidate] = []
    seen: set[str] = set()
    for candidate in candidates:
        canonical = candidate.url.rstrip("/").casefold()
        if canonical not in seen:
            seen.add(canonical)
            deduplicated.append(candidate)
    return deduplicated


def query_terms(text: str) -> set[str]:
    return {
        token
        for token in _QUERY_TOKEN_RE.findall(text.casefold().replace("’", "'"))
        if token not in _QUERY_STOP_WORDS
    }


def _candidate_rank_data(
    candidate: SearchCandidate, terms_by_query: list[set[str]]
) -> tuple[float, list[set[str]]]:
    title_terms = query_terms(candidate.title)
    snippet_terms = query_terms(candidate.snippet)
    path_terms = query_terms(urlsplit(candidate.url).path)
    source_terms = title_terms | snippet_terms | path_terms
    matched_by_query = [terms & source_terms for terms in terms_by_query]
    scores: list[float] = []
    for terms, matched in zip(terms_by_query, matched_by_query, strict=True):
        if not terms:
            continue
        title_coverage = len(terms & title_terms) / len(terms)
        snippet_coverage = len(terms & snippet_terms) / len(terms)
        path_coverage = len(terms & path_terms) / len(terms)
        source_coverage = len(matched) / len(terms)
        scores.append(
            0.55 * source_coverage
            + 0.25 * title_coverage
            + 0.15 * snippet_coverage
            + 0.05 * path_coverage
        )

    score = sum(scores) / len(scores) if scores else 0.0
    path_segments = {
        segment.casefold() for segment in urlsplit(candidate.url).path.split("/")
    }
    query_term_union = set().union(*terms_by_query) if terms_by_query else set()
    if (path_segments & _GENERIC_PERSONAL_PATH_SEGMENTS) - query_term_union:
        score = max(0.0, score - 0.32)
    return score, matched_by_query


def _select_candidates(
    candidates: Iterable[SearchCandidate], queries: list[str], limit: int
) -> list[SearchCandidate]:
    """Choose relevant search results while spreading coverage across query facets."""

    available = list(candidates)
    if limit <= 0 or not available:
        return []
    terms_by_query = [terms for query in queries if (terms := query_terms(query))]
    if not terms_by_query:
        return available[:limit]

    ranked = [
        (candidate, *_candidate_rank_data(candidate, terms_by_query)) for candidate in available
    ]
    relevant = [item for item in ranked if item[1] > 0]
    if not relevant:
        return available[:limit]

    selected: list[SearchCandidate] = []
    covered_by_query = [set() for _ in terms_by_query]
    selected_hosts: set[str] = set()
    while relevant and len(selected) < limit:
        best_index = 0
        best_score = -1.0
        for index, (candidate, base_score, matched_by_query) in enumerate(relevant):
            marginal_coverage = sum(
                len(matched - covered) / len(terms)
                for terms, matched, covered in zip(
                    terms_by_query, matched_by_query, covered_by_query, strict=True
                )
            ) / len(terms_by_query)
            host = (urlsplit(candidate.url).hostname or "").casefold()
            host_novelty = 0.05 if host and host not in selected_hosts else 0.0
            score = 0.65 * marginal_coverage + 0.35 * base_score + host_novelty
            if score > best_score:
                best_index = index
                best_score = score

        candidate, _base_score, matched_by_query = relevant.pop(best_index)
        selected.append(candidate)
        host = (urlsplit(candidate.url).hostname or "").casefold()
        if host:
            selected_hosts.add(host)
        for covered, matched in zip(covered_by_query, matched_by_query, strict=True):
            covered.update(matched)
    return selected


def _event_messages(body: bytes) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    normalized = body.decode("utf-8", errors="replace").replace("\r\n", "\n")
    for event in normalized.split("\n\n"):
        data_lines = [
            line[5:].lstrip()
            for line in event.splitlines()
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        data = "\n".join(data_lines)
        if data == "[DONE]":
            continue
        try:
            message = json.loads(data)
        except json.JSONDecodeError as exc:
            raise DonsetchError("Donsetch returned an invalid MCP event") from exc
        if isinstance(message, dict):
            messages.append(message)
    return messages


class DonsetchMCPClient:
    """Stateful Streamable HTTP client with a strict two-tool surface."""

    _ALLOWED_TOOLS = frozenset({"web_search", "web_fetch"})

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        config_guard: Callable[[], Awaitable[None]] | None = None,
        call_timeout_seconds: float | None = None,
    ) -> None:
        self.endpoint = _mcp_endpoint(base_url)
        self.api_key = _validate_bearer_token(api_key)
        self._config_guard = config_guard
        self._call_timeout_seconds = (
            _MCP_CALL_TIMEOUT_SECONDS if call_timeout_seconds is None else call_timeout_seconds
        )
        self._http: httpx.AsyncClient | None = None
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._request_id = 0
        self._intents: frozenset[str] | None = None

    async def __aenter__(self) -> DonsetchMCPClient:
        self._http = httpx.AsyncClient(
            trust_env=False,
            timeout=httpx.Timeout(25.0, connect=5.0),
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            follow_redirects=False,
        )
        try:
            await self._initialize()
        except BaseException:
            try:
                await self._delete_session()
            finally:
                await self._http.aclose()
                self._http = None
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self._http is not None:
            try:
                await self._delete_session()
            finally:
                await self._http.aclose()
                self._http = None

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self._session_id:
            headers["MCP-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def _guarded_request(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        """Keep each MCP exchange bound to the live embedded config revision."""
        if self._config_guard is None:
            return await operation()
        await self._config_guard()
        task = asyncio.create_task(operation())
        try:
            while not task.done():
                done, _pending = await asyncio.wait(
                    {task}, timeout=_CONFIG_RECHECK_INTERVAL_SECONDS
                )
                if not done:
                    await self._config_guard()
            result = await task
            # A short request can finish between polls after a settings change.
            await self._config_guard()
            return result
        except BaseException:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _post(
        self, message: dict[str, Any], *, notification: bool = False
    ) -> dict[str, Any] | None:
        return await self._guarded_request(
            lambda: self._post_request(message, notification=notification)
        )

    async def _post_request(
        self, message: dict[str, Any], *, notification: bool = False
    ) -> dict[str, Any] | None:
        if self._http is None:
            raise DonsetchError("Donsetch client is not connected")
        try:
            async with asyncio.timeout(self._call_timeout_seconds):
                async with self._http.stream(
                    "POST", self.endpoint, headers=self._headers(), json=message
                ) as response:
                    if notification and response.status_code in {202, 204}:
                        return None
                    if response.status_code < 200 or response.status_code >= 300:
                        raise DonsetchError(
                            f"Donsetch MCP request failed with HTTP {response.status_code}"
                        )
                    session_id = response.headers.get("MCP-Session-Id")
                    if session_id:
                        self._session_id = session_id
                    if "text/event-stream" in response.headers.get("Content-Type", "").lower():
                        buffer = bytearray()
                        size = 0
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > _MAX_MCP_RESPONSE_BYTES:
                                raise DonsetchError(
                                    "Donsetch MCP response exceeded its size limit"
                                )
                            buffer.extend(chunk)
                            pending = bytes(buffer).replace(b"\r\n", b"\n")
                            while b"\n\n" in pending:
                                event, _, rest = pending.partition(b"\n\n")
                                buffer = bytearray(rest)
                                for item in _event_messages(event + b"\n\n"):
                                    if item.get("id") == message.get("id"):
                                        return item
                                pending = bytes(buffer)
                        for item in _event_messages(bytes(buffer)):
                            if item.get("id") == message.get("id"):
                                return item
                        return None
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > _MAX_MCP_RESPONSE_BYTES:
                            raise DonsetchError("Donsetch MCP response exceeded its size limit")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    if not body:
                        return None
                    try:
                        decoded = json.loads(body)
                    except json.JSONDecodeError as exc:
                        raise DonsetchError("Donsetch returned invalid MCP JSON") from exc
                    return decoded if isinstance(decoded, dict) else None
        except TimeoutError:
            raise DonsetchError("Donsetch MCP request timed out") from None
        except httpx.HTTPError:
            raise DonsetchError("Donsetch MCP request was unavailable") from None

    async def _delete_session(self) -> None:
        if self._http is None or self._session_id is None:
            return

        async def delete() -> None:
            if self._http is None:
                return
            async with self._http.stream(
                "DELETE", self.endpoint, headers=self._headers()
            ):
                return

        try:
            async with asyncio.timeout(2):
                await self._guarded_request(delete)
        except (DonsetchError, TimeoutError, httpx.HTTPError):
            pass
        finally:
            self._session_id = None

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        response = await self._post(message)
        if response is None or response.get("id") != request_id:
            raise DonsetchError("Donsetch returned no matching MCP response")
        error = response.get("error")
        if isinstance(error, dict):
            raise DonsetchError("Donsetch MCP protocol error")
        result = response.get("result")
        if not isinstance(result, dict):
            raise DonsetchError("Donsetch returned an invalid MCP result")
        return result

    async def _initialize(self) -> None:
        init = await self._rpc(
            "initialize",
            {
                "protocolVersion": _MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ragapp-general-chat", "version": "1.0"},
            },
        )
        negotiated = init.get("protocolVersion")
        if not isinstance(negotiated, str) or not negotiated:
            raise DonsetchError("Donsetch did not negotiate an MCP protocol version")
        self._protocol_version = negotiated
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        await self._post(notification, notification=True)

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in self._ALLOWED_TOOLS:
            raise DonsetchError("This Donsetch tool is not enabled")
        result = await self._rpc(
            "tools/call", {"name": name, "arguments": arguments}
        )
        if result.get("isError") is True:
            raise DonsetchError(f"Donsetch {name} call failed")
        return result

    async def check_tools(self) -> bool:
        """Return whether the server publishes the two pinned read-only tools."""
        result = await self._rpc("tools/list")
        tools = result.get("tools")
        self._intents = None
        if not isinstance(tools, list):
            return False
        names = {
            item.get("name")
            for item in tools
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        if not self._ALLOWED_TOOLS <= names:
            return False
        # Inspect only the enum on the known argument. Descriptions and extra
        # tools are untrusted and never become prompts or callable operations.
        search = next(t for t in tools if isinstance(t, dict) and t.get("name") == "web_search")
        values: Any = search
        for key in ("inputSchema", "properties", "intent", "enum"):
            values = values.get(key) if isinstance(values, dict) else None
        self._intents = frozenset(
            value for value in (values if isinstance(values, list) else [])
            if isinstance(value, str) and value in {"news", "docs", "documentation", "web"}
        )
        return True

    def _search_intent(self, query: str) -> str:
        available = self._intents or frozenset()
        if re.search(r"\b(?:api|sdk|reference|docs?|documentation|release notes?)\b", query, re.I):
            for intent in ("documentation", "docs"):
                if intent in available:
                    return intent
        if "news" in available and re.search(
            r"\b(?:news|latest|today|breaking|recent|current events|official updates|independent reporting)\b",
            query, re.I,
        ):
            return "news"
        return "web"

    async def search(self, query: str) -> list[SearchCandidate]:
        """Search public web results using one bounded, typed call."""

        query = " ".join(query.split())[:256]
        if not query:
            return []
        if self._http is not None and self._intents is None and not await self.check_tools():
            raise DonsetchError("Required public research tools are unavailable")
        result = await self._call(
            "web_search",
            {
                "query": query,
                "intent": self._search_intent(query),
                "max_results": _MAX_SEARCH_RESULTS,
                "deadline_ms": 20_000,
            },
        )
        text = _tool_text(result)
        meta, markdown = _split_meta(text)
        if _result_failed(result, meta):
            raise DonsetchError("Donsetch search did not return usable evidence")
        return _search_candidates(result, markdown, meta)[:_MAX_SEARCH_RESULTS]

    async def fetch(self, url: str, *, focus: str = "") -> FetchedPage | None:
        """Fetch one validated public URL and return only read passage text."""

        safe_url = _public_http_url(url)
        if safe_url is None:
            return None
        args: dict[str, Any] = {
            "url": safe_url,
            "max_chars": _MAX_FETCH_CHARS,
            "deadline_ms": 20_000,
        }
        if focus:
            args["focus"] = " ".join(focus.split())[:256]
        async with _worker_fetch_slots():
            result = await self._call("web_fetch", args)
        text = _tool_text(result)
        meta, markdown = _split_meta(text)
        if _result_failed(result, meta) or not markdown.strip():
            return None
        structured = result.get("structuredContent")
        structured = structured if isinstance(structured, dict) else {}
        # Never silently fall back to the requested address when a returned
        # destination is out of policy. A final URL takes precedence over a
        # copy of the original URL in either representation.
        final_url = safe_url
        for field in ("url", "final_url"):
            for record in (meta, structured):
                value = record.get(field)
                if value is None or value == "":
                    continue
                destination = _public_http_url(value) if isinstance(value, str) else None
                if destination is None:
                    return None
                final_url = destination
        title = structured.get("title") or meta.get("title") or urlsplit(final_url).hostname or final_url
        passage = structured.get("markdown") or structured.get("text")
        if isinstance(passage, str):
            markdown = passage
        if not markdown.strip():
            return None
        source_metadata = {**meta, **structured}
        passage = markdown[:_MAX_FETCH_CHARS]
        digest = _content_digest(passage)
        return FetchedPage(
            str(title)[:240],
            final_url,
            passage,
            published_at=_metadata_date(
                source_metadata, "published_at", "published", "datePublished", "published_date"
            ),
            updated_at=_metadata_date(
                source_metadata, "updated_at", "updated", "dateModified", "modified_date"
            ),
            event_date=_metadata_date(
                source_metadata, "event_date", "event_at", "eventDate", "occurred_at"
            ),
            publisher=_metadata_text(
                source_metadata, "publisher", "site_name", "source_name", "author"
            ) or (urlsplit(final_url).hostname or ""),
            location=_metadata_text(source_metadata, "location", "place", "region"),
            retrieved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            content_digest=digest,
            source_group=digest[:20],
        )


def _passage_chunks(text: str) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0

    def add_piece(piece: str) -> None:
        nonlocal current, current_size
        if current and current_size + 2 + len(piece) > _MAX_PASSAGE_CHUNK_CHARS:
            chunks.append("\n\n".join(current))
            current = []
            current_size = 0
        current.append(piece)
        current_size += (2 if len(current) > 1 else 0) + len(piece)

    for paragraph in re.split(r"\n\s*\n", text.strip()):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= _MAX_PASSAGE_CHUNK_CHARS:
            add_piece(paragraph)
            continue

        for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
            remaining = sentence.strip()
            while remaining:
                if len(remaining) > _MAX_PASSAGE_CHUNK_CHARS:
                    split_at = remaining.rfind(" ", 0, _MAX_PASSAGE_CHUNK_CHARS + 1)
                    split_at = split_at if split_at > 0 else _MAX_PASSAGE_CHUNK_CHARS
                    bounded_piece = remaining[:split_at].strip()
                    remaining = remaining[split_at:].strip()
                else:
                    bounded_piece = remaining
                    remaining = ""
                if bounded_piece:
                    add_piece(bounded_piece)
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _select_relevant_passage(
    text: str, queries: list[str], *, max_chars: int = _ANSWER_PASSAGE_CHARS
) -> str:
    """Keep short pages intact and select relevant blocks with neighboring context."""

    terms_by_query = [terms for query in queries if (terms := query_terms(query))]
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars or not terms_by_query:
        return text[:max_chars]

    chunks = _passage_chunks(text)
    ranked: list[tuple[int, float, list[set[str]]]] = []
    for index, chunk in enumerate(chunks):
        chunk_terms = query_terms(chunk)
        matched_by_query = [terms & chunk_terms for terms in terms_by_query]
        coverages = [
            len(matched) / len(terms)
            for terms, matched in zip(terms_by_query, matched_by_query, strict=True)
        ]
        if any(matched_by_query):
            relevance = 0.6 * (sum(coverages) / len(coverages)) + 0.4 * max(coverages)
            ranked.append((index, relevance, matched_by_query))
    if not ranked:
        return text[:max_chars]

    selected: set[int] = set()
    covered_by_query = [set() for _ in terms_by_query]

    def selected_size(indices: set[int]) -> int:
        ordered = sorted(indices)
        size = sum(len(chunks[index]) for index in ordered)
        for previous, current in zip(ordered, ordered[1:]):
            size += 2 if current == previous + 1 else 9
        return size

    while ranked and selected_size(selected) < max_chars:
        best_index = 0
        best_score = -1.0
        for index, (_chunk_index, relevance, matched_by_query) in enumerate(ranked):
            marginal_coverage = sum(
                len(matched - covered) / len(terms)
                for terms, matched, covered in zip(
                    terms_by_query, matched_by_query, covered_by_query, strict=True
                )
            ) / len(terms_by_query)
            score = 0.7 * marginal_coverage + 0.3 * relevance
            if score > best_score:
                best_index = index
                best_score = score

        chunk_index, _relevance, matched_by_query = ranked.pop(best_index)
        context_indices = set(selected)
        for index in (chunk_index, chunk_index + 1, chunk_index - 1):
            if 0 <= index < len(chunks) and selected_size(
                context_indices | {index}
            ) <= max_chars:
                context_indices.add(index)
        if chunk_index not in context_indices:
            continue
        selected = context_indices
        for covered, matched in zip(covered_by_query, matched_by_query, strict=True):
            covered.update(matched)

    passages: list[str] = []
    selected_size = 0
    previous_index: int | None = None
    for index in sorted(selected):
        chunk = chunks[index]
        separator = (
            "\n\n"
            if previous_index is None or index == previous_index + 1
            else "\n\n[...]\n\n"
        )
        separator_size = len(separator) if passages else 0
        remaining = max_chars - selected_size - separator_size
        if remaining <= 0:
            break
        passages.append(f"{separator}{chunk[:remaining]}" if passages else chunk[:remaining])
        selected_size += separator_size + min(len(chunk), remaining)
        previous_index = index
    return "\n\n".join(passages) if passages else text[:max_chars]


async def _fetch_candidates(
    client: DonsetchMCPClient,
    candidates: list[SearchCandidate],
    *,
    queries: list[str],
    limit: int,
) -> tuple[list[tuple[SearchCandidate, FetchedPage]], bool]:
    semaphore = asyncio.Semaphore(2)
    focus = "; ".join(queries[:3])

    async def fetch_one(
        candidate: SearchCandidate,
    ) -> tuple[SearchCandidate, FetchedPage | None]:
        async with semaphore:
            page = await client.fetch(candidate.url, focus=focus)
            if page is not None:
                passage = _select_relevant_passage(page.text, queries)
                digest = _content_digest(passage)
                page = replace(
                    page,
                    text=passage,
                    published_at=page.published_at or candidate.published_at,
                    updated_at=page.updated_at or candidate.updated_at,
                    publisher=page.publisher or candidate.publisher or (urlsplit(page.url).hostname or ""),
                    location=page.location or candidate.location,
                    content_digest=digest,
                    source_group=digest[:20],
                )
            return candidate, page

    tasks = [asyncio.create_task(fetch_one(candidate)) for candidate in candidates[:limit]]
    pages: list[tuple[SearchCandidate, FetchedPage]] = []
    failed = False
    try:
        for task in asyncio.as_completed(tasks):
            try:
                candidate, page = await task
            except DonsetchConfigurationChanged:
                raise
            except DonsetchError:
                failed = True
                continue
            if page is None or not page.text.strip():
                failed = True
            else:
                pages.append((candidate, page))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    candidate_order = {
        candidate.url.rstrip("/").casefold(): index for index, candidate in enumerate(candidates)
    }
    pages.sort(
        key=lambda item: candidate_order.get(item[0].url.rstrip("/").casefold(), len(candidates))
    )
    return pages, failed


def _deep_followup_queries(
    queries: list[str], pages: list[tuple[SearchCandidate, FetchedPage]]
) -> list[str]:
    """Derive follow-ups from the approved scope and public evidence state."""

    followups = [f"{query} official primary source" for query in queries[:2]]
    public_text = "\n".join(page.text[:8_000] for _candidate, page in pages).casefold()
    has_conflict = any(
        marker in public_text
        for marker in (
            "contradict",
            "conflict",
            "inconsistent",
            "disagree",
            "whereas",
            "in contrast",
            "however",
            "unclear",
            "uncertain",
        )
    )
    if has_conflict:
        followups.extend(f"{query} conflicting evidence" for query in queries[:2])
    deduplicated: list[str] = []
    seen: set[str] = set()
    for query in followups:
        query = " ".join(query.split())[:256]
        key = query.casefold()
        if query and key not in seen:
            seen.add(key)
            deduplicated.append(query)
    return deduplicated[:4]


async def run_public_research(
    *,
    donsetch_url: str,
    queries: list[str],
    deep: bool,
    api_key: str | None = None,
    config_guard: Callable[[], Awaitable[None]] | None = None,
    freshness_required: bool = False,
    as_of: str | None = None,
    since: str | None = None,
    allow_scheduled: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Run public search with only query strings and Donsetch evidence.

    The public worker has no arguments for thread history, attachments, or
    inference settings. In deep mode it searches primary sources and, when the
    public evidence signals disagreement, searches contradictory evidence.
    """

    normalized = [" ".join(query.split())[:256] for query in queries if query.strip()]
    search_budget, read_budget = (16, 32) if deep else (6, 12)
    if len(normalized) > search_budget:
        raise DonsetchError(f"Research accepts at most {search_budget} queries")
    if not normalized:
        yield {"type": "warning", "text": "No safe research query was available."}
        return

    server_now = datetime.now(timezone.utc)
    requested_until = _observation(as_of)
    if as_of is not None and requested_until is None:
        raise DonsetchError("Research observation date is invalid")
    cutoff = min(requested_until, server_now) if requested_until is not None else server_now
    evidence_until = cutoff.isoformat(timespec="seconds")

    if since is not None:
        requested_start = _observation(since)
        if requested_start is None:
            raise DonsetchError("Research start date is invalid")
        if requested_start > cutoff:
            raise DonsetchError("Research start date is after its observation cutoff")

    planned: list[str] = []
    for query in normalized:
        if query.casefold() not in {q.casefold() for q in planned}:
            planned.append(query)
    pages: list[tuple[SearchCandidate, FetchedPage]] = []
    searched: set[str] = set()
    attempted: set[str] = set()
    seen_final: set[str] = set()
    failed = excluded = False
    # A dated hit for one topic cannot settle an independent question.
    origins: dict[str, set[str]] = {}
    covered: set[str] = set()
    followup_topics: dict[str, str] = {}

    def source_event(page: FetchedPage) -> dict[str, Any]:
        digest = page.content_digest or _content_digest(page.text)
        return {
            "type": "source", "id": len(pages), "title": page.title,
            "url": page.url, "passage": page.text,
            "publisher": page.publisher or (urlsplit(page.url).hostname or ""),
            "location": page.location, "published_at": page.published_at,
            "updated_at": page.updated_at, "event_date": page.event_date,
            "retrieved_at": page.retrieved_at, "content_digest": digest,
            "source_group": page.source_group or digest[:20], "_page": page,
        }

    async def round_trip(client: DonsetchMCPClient, terms: list[str], reads: int) -> AsyncIterator[dict[str, Any]]:
        nonlocal failed, excluded
        limit = min(reads, read_budget - len(attempted))
        if not terms or limit <= 0:
            return
        candidates: dict[str, SearchCandidate] = {}
        focus = []
        for term in terms:
            if len(searched) >= search_budget:
                break
            query = " ".join(term.split())[:256]
            if not query or query.casefold() in searched:
                continue
            # Reserve before dispatch. Failed requests consume the same budget.
            searched.add(query.casefold())
            focus.append(query)
            yield {"type": "query", "text": query}
            try:
                hits = await client.search(query)
            except DonsetchConfigurationChanged:
                raise
            except DonsetchError:
                failed = True
                continue
            for candidate in hits:
                key = candidate.url.rstrip("/").casefold()
                if key not in attempted and key not in seen_final:
                    origins.setdefault(key, set()).add(followup_topics.get(query, query))
                    candidates.setdefault(key, candidate)
        if not candidates:
            return
        selected = _select_candidates(candidates.values(), focus, limit)[:limit]
        attempted.update(item.url.rstrip("/").casefold() for item in selected)
        fetched, read_failed = await _fetch_candidates(client, selected, queries=focus, limit=limit)
        failed |= read_failed
        for candidate, page in fetched:
            key = page.url.rstrip("/").casefold()
            if key in seen_final:
                continue
            seen_final.add(key)
            # Do not give the writer a later revision of a page and ask it
            # to guess which of its claims were knowable at the cutoff.
            if cutoff and any(_after_cutoff(value, cutoff) for value in (page.published_at, page.updated_at)):
                excluded = True
                continue
            if _after_cutoff(page.event_date, cutoff) and (since is not None or not allow_scheduled):
                # A future event is not evidence of an outcome in an earlier window.
                excluded = True
                continue
            pages.append((candidate, page))
            if since and _has_window_evidence([(candidate, page)], since, evidence_until):
                matches = origins.get(candidate.url.rstrip("/").casefold(), set())
                if len(matches) <= 1:
                    covered.update(matches)
                else:
                    support = query_terms(page.title + " " + page.text[:4000])
                    covered.update(term for term in matches if query_terms(term) <= support)
            yield source_event(page)

    try:
        async with DonsetchMCPClient(
            donsetch_url, api_key=api_key, config_guard=config_guard
        ) as client:
            initial = planned[:8] if deep else planned[:1]
            if since is not None and not deep:
                # Leave half of the bounded search calls available for checking
                # each selected topic against the requested date interval.
                initial = planned[: max(1, search_budget // 2)]
            targeted_reserve = (
                min(len(initial), search_budget - len(initial)) if since is not None else 0
            )
            initial_reads = 18 if deep else min(read_budget, max(5, 2 * len(initial)))
            if since is not None:
                initial_reads = min(initial_reads, read_budget - targeted_reserve)
            async for event in round_trip(client, initial, initial_reads):
                yield event
            if since is not None:
                for term in initial:
                    if term not in covered:
                        targeted = _window_query(term, since, evidence_until)
                        followup_topics.setdefault(targeted, term)
            if since is not None:
                if deep:
                    # Preserve the approved Deep terms ahead of generated work.
                    followups = [*planned[len(initial) :], *followup_topics]
                    followups.extend(_deep_followup_queries(initial, pages))
                else:
                    # Search every distinct topic before repeating one. When
                    # the broad pass came up short, target the date interval
                    # directly on the outstanding topics, then retry missing
                    # first-pass topics with any budget that remains.
                    retries = list(followup_topics)
                    followups = []
                    for topic in planned[len(initial) :]:
                        term = _window_query(topic, since, evidence_until) if retries else topic
                        # A suffix must never displace a distinguishing part
                        # of a topic that has not yet been searched.
                        if (not term.startswith(topic) or term in followup_topics
                                or term.casefold() in searched or term in planned):
                            term = topic
                        followup_topics[term] = topic
                        followups.append(term)
                    followups.extend(retries)
                async for event in round_trip(client, followups, read_budget):
                    yield event
            elif deep:
                # Always give owner-approved terms priority over automatic refinements.
                followups = [*planned[8:], *_deep_followup_queries(initial, pages)]
                async for event in round_trip(client, followups, read_budget):
                    yield event
            else:
                # Choose all follow-up facets once. The first five reads can
                # trigger one bounded retry, never a new decision per failure.
                stale = freshness_required and not _has_recent_publication(pages, evidence_until)
                followups = planned[1:] if stale else planned[1:2]
                if stale and len(followups) < 2:
                    followups.append(_dated_query(initial[0], cutoff, 7))
                if stale and len(followups) < 2:
                    followups.append(_refine(initial[0], "independent reporting"))
                async for event in round_trip(client, followups, read_budget if stale else 3):
                    yield event
    except DonsetchConfigurationChanged:
        raise
    except DonsetchError:
        failed = True

    if not pages and failed:
        yield {"type": "warning", "code": "unavailable", "text": "Donsetch public research is unavailable."}
    elif not pages:
        yield {"type": "warning", "text": (
            "The available pages were outside the requested interval or after its cutoff."
            if excluded else "No usable public source passages were returned."
        )}
    elif since is not None and not _has_window_evidence(pages, since, evidence_until):
        yield {"type": "warning", "text": "I found useful background but could not confirm an event inside the requested window."}
    elif since is not None and any(term not in covered for term in planned):
        yield {"type": "warning", "text": "Only some requested topics had dated evidence in this interval."}
    elif since is None and freshness_required and not _has_recent_publication(pages, evidence_until):
        yield {"type": "warning", "text": "I found background but could not confirm a recent update."}
    elif failed:
        yield {"type": "warning", "text": "Some public searches or reads failed; the evidence may have gaps."}
