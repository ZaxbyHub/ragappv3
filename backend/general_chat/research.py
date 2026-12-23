"""Narrow Donsetch MCP client used by General Chat's public research path.

The client exposes only typed search and fetch operations. It never accepts a
conversation, attachment, model URL, or tool name from the caller.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urldefrag, urlsplit

import httpx

_MCP_PROTOCOL_VERSION = "2025-11-25"
_MAX_MCP_RESPONSE_BYTES = 2 * 1024 * 1024
_MCP_CALL_TIMEOUT_SECONDS = 20
_CONFIG_RECHECK_INTERVAL_SECONDS = 1
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_MAX_FETCH_CHARS = 8_000
_MAX_SEARCH_RESULTS = 7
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


@dataclass(frozen=True)
class FetchedPage:
    """A passage returned by a pinned Donsetch fetch call."""

    title: str
    url: str
    text: str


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
        except json.JSONDecodeError:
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
        if not isinstance(tools, list):
            return False
        names = {
            item.get("name")
            for item in tools
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        return self._ALLOWED_TOOLS <= names

    async def search(self, query: str) -> list[SearchCandidate]:
        """Search public web results using one bounded, typed call."""

        query = " ".join(query.split())[:256]
        if not query:
            return []
        result = await self._call(
            "web_search",
            {
                "query": query,
                "intent": "web",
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
        result = await self._call("web_fetch", args)
        text = _tool_text(result)
        meta, markdown = _split_meta(text)
        if _result_failed(result, meta) or not markdown.strip():
            return None
        final_url = meta.get("url") or meta.get("final_url") or safe_url
        final_url = _public_http_url(str(final_url))
        if final_url is None:
            return None
        title = meta.get("title") or urlsplit(final_url).hostname or final_url
        if isinstance(result.get("structuredContent"), dict):
            structured = result["structuredContent"]
            title = structured.get("title") or title
            final_url = _public_http_url(
                str(structured.get("url") or structured.get("final_url") or final_url)
            ) or final_url
            passage = structured.get("markdown") or structured.get("text")
            if isinstance(passage, str):
                markdown = passage
        return FetchedPage(str(title)[:240], final_url, markdown[:_MAX_FETCH_CHARS])


async def _fetch_candidates(
    client: DonsetchMCPClient,
    candidates: list[SearchCandidate],
    *,
    focus: str,
    limit: int,
) -> tuple[list[tuple[SearchCandidate, FetchedPage]], bool]:
    semaphore = asyncio.Semaphore(3)

    async def fetch_one(
        candidate: SearchCandidate,
    ) -> tuple[SearchCandidate, FetchedPage | None]:
        async with semaphore:
            return candidate, await client.fetch(candidate.url, focus=focus)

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
) -> AsyncIterator[dict[str, Any]]:
    """Run public search with only query strings and Donsetch evidence.

    The public worker has no arguments for thread history, attachments, or
    inference settings. In deep mode it searches primary sources and, when the
    public evidence signals disagreement, searches contradictory evidence.
    """

    initial_queries = [" ".join(query.split())[:256] for query in queries if query.strip()]
    initial_queries = initial_queries[:8] if deep else initial_queries[:1]
    if not initial_queries:
        yield {"type": "warning", "text": "No safe research query was available."}
        return

    read_limit = 24 if deep else 5
    initial_read_limit = min(18, read_limit) if deep else read_limit
    source_id = 0
    pages: list[tuple[SearchCandidate, FetchedPage]] = []
    failed = False
    try:
        async with DonsetchMCPClient(
            donsetch_url, api_key=api_key, config_guard=config_guard
        ) as client:
            candidates_by_url: dict[str, SearchCandidate] = {}
            for query in initial_queries:
                yield {"type": "query", "text": query}
                try:
                    candidates = await client.search(query)
                except DonsetchConfigurationChanged:
                    raise
                except DonsetchError:
                    failed = True
                    continue
                for candidate in candidates:
                    key = candidate.url.rstrip("/").casefold()
                    candidates_by_url.setdefault(key, candidate)

            initial_candidates = list(candidates_by_url.values())[:initial_read_limit]
            if initial_candidates:
                fetched, fetch_failed = await _fetch_candidates(
                    client,
                    initial_candidates,
                    focus="; ".join(initial_queries[:3]),
                    limit=initial_read_limit,
                )
                failed = failed or fetch_failed
                for candidate, page in fetched:
                    pages.append((candidate, page))
                    source_id += 1
                    yield {
                        "type": "source",
                        "id": source_id,
                        "title": page.title,
                        "url": page.url,
                        "passage": page.text,
                    }

            if deep:
                followups = _deep_followup_queries(initial_queries, pages)
                remaining_reads = read_limit - len(pages)
                followup_candidates: dict[str, SearchCandidate] = {}
                for query in followups:
                    if remaining_reads <= 0:
                        break
                    yield {"type": "query", "text": query}
                    try:
                        candidates = await client.search(query)
                    except DonsetchConfigurationChanged:
                        raise
                    except DonsetchError:
                        failed = True
                        continue
                    for candidate in candidates:
                        key = candidate.url.rstrip("/").casefold()
                        if key not in candidates_by_url:
                            followup_candidates.setdefault(key, candidate)
                if followup_candidates and remaining_reads > 0:
                    fetched, fetch_failed = await _fetch_candidates(
                        client,
                        list(followup_candidates.values())[:remaining_reads],
                        focus="; ".join(followups[:3]),
                        limit=remaining_reads,
                    )
                    failed = failed or fetch_failed
                    for candidate, page in fetched:
                        pages.append((candidate, page))
                        source_id += 1
                        yield {
                            "type": "source",
                            "id": source_id,
                            "title": page.title,
                            "url": page.url,
                            "passage": page.text,
                        }
    except DonsetchConfigurationChanged:
        raise
    except DonsetchError:
        failed = True
        yield {"type": "warning", "text": "Donsetch public research is unavailable."}

    if not pages:
        yield {"type": "warning", "text": "No usable public source passages were returned."}
    elif failed:
        yield {
            "type": "warning",
            "text": "Some public searches or reads failed; the evidence may have gaps.",
        }
