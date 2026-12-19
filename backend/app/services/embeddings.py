"""
Dual-provider embedding client service supporting Ollama and OpenAI-compatible APIs.
"""

import asyncio
import contextvars
import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx

try:
    import redis
except ImportError:  # pragma: no cover
    redis = None  # type: ignore[assignment]

from app.config import settings
from app.services.circuit_breaker import (
    CircuitBreakerError,
    embeddings_cb,
)
from app.services.circuit_breaker import (
    is_outage_status as _is_outage_status,
)
from app.services.redis_io import redis_call
from app.services.ssrf import assert_url_safe
from app.services.telemetry import (
    correlation_headers as _correlation_headers,
)
from app.services.telemetry import get_telemetry as _get_telemetry
from app.services.telemetry import start_span
from app.utils.secrets import redact_url

logger = logging.getLogger(__name__)


def _telemetry():
    return _get_telemetry()


class LRUCache:
    """Simple LRU cache with size limit and hit/miss statistics."""

    def __init__(self, maxsize: int = 1000):
        self.maxsize = maxsize
        self._cache: OrderedDict[str, List[float]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def get(self, key: str) -> Optional[List[float]]:
        """Get value from cache, moving to end if found (LRU)."""
        if key in self._cache:
            self._cache.move_to_end(key)
            self._hits += 1
            return self._cache[key]
        self._misses += 1
        return None

    def set(self, key: str, value: List[float]) -> None:
        """Set value in cache, evicting oldest if at capacity."""
        if self.maxsize <= 0:
            return
        if key in self._cache:
            self._cache.move_to_end(key)
        self._cache[key] = value
        if len(self._cache) > self.maxsize:
            self._cache.popitem(last=False)

    @property
    def hits(self) -> int:
        return self._hits

    @property
    def misses(self) -> int:
        return self._misses

    @property
    def size(self) -> int:
        return len(self._cache)

    def get_stats(self) -> dict:
        """Return cache statistics."""
        total = self._hits + self._misses
        hit_rate = (self._hits / total * 100) if total > 0 else 0
        return {
            "hits": self._hits,
            "misses": self._misses,
            "size": self.size,
            "maxsize": self.maxsize,
            "hit_rate": round(hit_rate, 2),
        }

    def clear(self) -> None:
        """Clear cache and reset statistics."""
        self._cache.clear()
        self._hits = 0
        self._misses = 0


class EmbeddingProgressLost(Exception):
    """The embedding stage lost its job-progress fence mid-batch (issue #1020).

    Raised by :meth:`EmbeddingService.embed_batch` after the batch gather when
    the caller-supplied ``progress_cb`` recorded a lost fence (its fenced
    watermark stamp matched zero rows — the lease no longer belongs to this
    attempt). This is control flow, not an embedding failure: no vector writes
    should follow it, and the reindex per-file loop converts it to the
    lease-stop path. Never raised when no ``progress_cb`` was supplied.
    """


class EmbeddingError(Exception):
    """Exception raised for embedding service errors."""

    pass


class EmbeddingDimensionMismatchError(EmbeddingError):
    """Raised when embedding dimensions don't match the expected schema."""

    def __init__(self, expected: int, got: int):
        self.expected = expected
        self.got = got
        super().__init__(
            f"Embedding dimension mismatch: expected {expected}, got {got}"
        )





def _httpcore_live_pool_counts(
    client: httpx.AsyncClient,
) -> tuple[Optional[int], Optional[int]]:
    """Best-effort live connection counts from the httpcore pool.

    Returns ``(total_connections, keepalive_connections)`` where the
    keepalive count is the number of connections in httpcore's IDLE state.
    Returns ``(None, None)`` when the pool state cannot be introspected —
    never fabricated zeros (OBS-001, issue #494). A defensive copy of this
    helper lives in ``llm_client.py``; keep the two in sync.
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


@dataclass(frozen=True)
class _EmbeddingRequestConfig:
    """Frozen per-request embedding configuration (EMBED-002, issue #511).

    Captured once at the start of an embed call (single or batch) so a
    concurrent settings change (Settings UI write) cannot mix provider
    dialects within one in-flight request: payload building, the request
    URL, response parsing, cache-key fingerprints, and last_metrics all
    read this snapshot instead of live settings.
    """

    url: str
    mode: str  # "ollama" | "openai" | "tei"
    ollama_style: Optional[str]  # "modern" | "legacy" | None (non-ollama)
    model: str
    doc_prefix: str
    query_prefix: str


_pinned_request_config: contextvars.ContextVar[
    Optional[_EmbeddingRequestConfig]
] = contextvars.ContextVar("embedding_pinned_request_config", default=None)


# Qwen3 auto-prefixes applied when the model includes "qwen" and the user
# hasn't supplied explicit prefixes in settings (single source for the
# EmbeddingService properties and serving-identity capture, issue #696).
_QWEN_DOC_PREFIX = (
    "Instruct: Represent this technical documentation passage for retrieval.\n"
    "Document: "
)
_QWEN_QUERY_PREFIX = (
    "Instruct: Retrieve relevant technical documentation passages.\n"
    "Query: "
)


def resolve_effective_prefixes(
    model: str, doc_prefix: Optional[str], query_prefix: Optional[str]
) -> tuple[str, str]:
    """Resolve the effective (doc, query) prefixes for an embedding model.

    Applies the same Qwen3 auto-prefix rule as
    :attr:`EmbeddingService.embedding_doc_prefix` /
    :attr:`EmbeddingService.embedding_query_prefix`, keyed on ``model``
    rather than live settings so a config captured under an older model
    resolves exactly as that generation embedded (issue #696). Falsy values
    normalize to empty strings.
    """
    model_name = str(model or "")
    doc = str(doc_prefix or "")
    query = str(query_prefix or "")
    if "qwen" in model_name.lower():
        if not doc:
            doc = _QWEN_DOC_PREFIX
        if not query:
            query = _QWEN_QUERY_PREFIX
    return doc, query


@dataclass(frozen=True)
class EmbeddingIdentity:
    """Full embedding configuration of one index generation (issue #696).

    Captured when an embedding identity changes so the app can keep
    embedding queries against the generation it is still serving while a
    staged rebuild builds the next one. Prefixes are the RESOLVED effective
    values (Qwen auto-prefix rule applied against ``model``), not raw
    settings.
    """

    model: str
    url: str
    doc_prefix: str
    query_prefix: str


class EmbeddingService:
    """Service for generating text embeddings via Ollama or OpenAI-compatible APIs."""

    # Hard caps for input validation
    MAX_BATCH_SIZE = 512  # Maximum number of texts per batch call
    MAX_TEXT_LENGTH = (
        8192  # Hard per-text cap for embedder input; unrelated to chunk_size_chars (default 2000)
    )
    MIN_SPLIT_CHARS = 200  # Minimum text length to attempt single-text splitting

    # Qwen3 auto-prefix resolution lives in ``resolve_effective_prefixes``
    # (module level) so the EmbeddingService properties and serving-identity
    # capture share one implementation (issue #696).
    _global_batch_semaphore: asyncio.Semaphore | None = None
    _global_batch_semaphore_limit: int | None = None
    _global_batch_semaphore_loop: asyncio.AbstractEventLoop | None = None

    @staticmethod
    def validate_base_url(base_url: Optional[str]) -> None:
        """Run the startup checks on an embedding base URL.

        Raises ``EmbeddingError`` for an empty or non-http(s) URL and
        ``URLBlocked`` when the SSRF guard rejects it (malformed, unresolvable
        or private host). Shared by the constructor and the /api/healthz
        re-evaluation of a startup-degraded endpoint (issue #1245).
        """
        if not base_url:
            raise EmbeddingError("Embedding service is not configured")
        if not base_url.startswith(("http://", "https://")):
            raise EmbeddingError("Invalid embedding URL configuration")
        assert_url_safe(base_url)

    def __init__(self, *, validate_url: bool = True):
        """Initialize the embedding service with HTTP client and provider detection.

        URL, model name, and prefixes are read live from ``settings`` on each
        call so admins can change them via the Settings UI without restarting.
        The initial URL is validated here to fail fast at startup when the
        service is unconfigured; subsequent reads tolerate an empty URL (the
        operation will fail at request time with a clear error).

        ``validate_url=False`` skips that startup check. Only the lifespan's
        degrade path uses it (issue #1245): the service is still built so the
        app can boot, and every request re-validates the live URL in
        ``_resolved_url_and_mode`` / ``SSRFSafeTransport``.
        """
        # Validate base_url at startup so misconfiguration is loud
        if validate_url:
            self.validate_base_url(settings.ollama_embedding_url)

        self.timeout = 60.0

        # Persistent HTTP client — created once, reused for all embedding calls.
        # URL is passed per-request from `embeddings_url`, so this pool survives
        # endpoint changes.
        # follow_redirects=False so a 30x from the embedding host cannot bypass
        # the SSRF guard by redirecting to a private/internal address.
        # SSRFSafeTransport re-validates the resolved IP at request time to close
        # the DNS-rebinding TOCTOU gap the startup-only guard leaves open.
        # httpx ignores the `limits=` kwarg on AsyncClient whenever a custom
        # `transport=` is supplied, so `limits` must be forwarded into the
        # wrapped transport explicitly or connection-pool sizing silently
        # reverts to httpx's defaults.
        from app.services.ssrf_transport import SSRFSafeTransport

        # Pool limits stored at client creation so _log_pool_stats reports
        # the CONFIGURED caps instead of guessing (OBS-001, issue #494).
        self._pool_limits = httpx.Limits(
            max_connections=20, max_keepalive_connections=10
        )

        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=False,
            transport=SSRFSafeTransport(
                transport=httpx.AsyncHTTPTransport(limits=self._pool_limits)
            ),
        )

        # LRU cache. Cache keys include the live model/url/prefix fingerprints,
        # so a settings change naturally invalidates cached entries.
        self._embed_cache = LRUCache(maxsize=1000)

        # Serving-generation override provider (issue #696): an async callable
        # returning the EmbeddingIdentity of the generation the vector store is
        # still serving while a staged rebuild builds the next one, or None
        # when live settings are authoritative. Consulted by embed_single /
        # embed_passage only — embed_batch builds the NEW generation and must
        # never be pinned. Wired in lifespan to VectorStore.serving_embedding_identity.
        self._serving_identity_provider: Optional[
            Callable[[], "Awaitable[Optional[EmbeddingIdentity]]"]
        ] = None

        # Last embedding-API call metrics (analogous to LLMClient.last_metrics).
        # Populated on every provider-path call (success or failure); None until
        # the first call. Exposed for operators/diagnostics (E3-6).
        self.last_metrics: Optional[Dict[str, Any]] = None

        # Redis L2 cache — shared across processes/workers.
        # Graceful fallback: if Redis is unavailable, embeddings still work via L1 LRU + provider.
        self._redis_client = None
        self._redis_available = False
        self._redis_hits = 0
        self._redis_misses = 0
        if settings.redis_url and redis is not None:
            try:
                # Socket timeouts derived from redis_io_timeout_seconds so a
                # stalled cache call's redis_io worker thread frees itself at
                # the wrapper's deadline instead of blocking forever
                # (#687, T1-02-S2-02).
                _timeout = float(getattr(settings, "redis_io_timeout_seconds", 1.0))
                self._redis_client = redis.from_url(
                    settings.redis_url,
                    socket_timeout=_timeout,
                    socket_connect_timeout=_timeout,
                )
                # Verify connectivity with a quiet ping
                self._redis_client.ping()
                self._redis_available = True
                logger.info(
                    "Embedding Redis L2 cache connected: %s",
                    redact_url(settings.redis_url),
                )
            except Exception as e:
                logger.warning("Embedding Redis L2 cache unavailable (will use LRU fallback): %s", e)
                self._redis_client = None
                self._redis_available = False

        # TTL for Redis cache entries (default 7 days)
        self._cache_ttl = getattr(settings, 'embedding_cache_ttl_seconds', 604800)

        # Memoized (base_url, resolved_tuple) so provider-mode detection runs
        # once per configured URL instead of on every one of the ~19 property
        # reads per embedding call.
        self._resolved_cache: Optional[tuple] = None

    def _get_global_batch_semaphore(self) -> asyncio.Semaphore:
        """Return the process-wide embedding batch semaphore for the current loop."""
        limit = getattr(settings, "embedding_global_concurrent_batches", None)
        if not isinstance(limit, int):
            limit = settings.embedding_concurrent_batches
        loop = asyncio.get_running_loop()
        if (
            self.__class__._global_batch_semaphore is None
            or self.__class__._global_batch_semaphore_limit != limit
            or self.__class__._global_batch_semaphore_loop is not loop
        ):
            self.__class__._global_batch_semaphore = asyncio.Semaphore(limit)
            self.__class__._global_batch_semaphore_limit = limit
            self.__class__._global_batch_semaphore_loop = loop
        return self.__class__._global_batch_semaphore

    @property
    def embedding_model(self) -> str:
        """Live read of the configured embedding model name."""
        return settings.embedding_model

    @property
    def embedding_doc_prefix(self) -> str:
        """Live read of the document prefix; auto-applies Qwen3 default when unset."""
        return resolve_effective_prefixes(
            settings.embedding_model, settings.embedding_doc_prefix, None
        )[0]

    @property
    def embedding_query_prefix(self) -> str:
        """Live read of the query prefix; auto-applies Qwen3 default when unset."""
        return resolve_effective_prefixes(
            settings.embedding_model, None, settings.embedding_query_prefix
        )[1]

    @property
    def provider_mode(self) -> str:
        """Live read of the provider mode derived from the configured URL."""
        return self._resolved_url_and_mode()[0]

    @property
    def embeddings_url(self) -> str:
        """Live read of the resolved embeddings endpoint URL."""
        return self._resolved_url_and_mode()[1]

    async def effective_egress_urls(self) -> list[str]:
        """Deduplicated endpoint URLs embed_single/embed_passage can target now.

        Live resolution plus, when a serving-generation identity is active, the
        identity's resolved URL (issue #696 machinery) — the request-equivalent
        destinations a caller-side origin gate must authorize.
        """
        urls: list[str] = []
        try:
            urls.append(self._resolved_url_and_mode()[1])
        except EmbeddingError:
            pass

        identity = await self._serving_identity_or_none()
        if identity is not None:
            try:
                urls.append(self._resolved_url_and_mode(identity.url)[1])
            except EmbeddingError:
                pass

        return list(dict.fromkeys(urls))

    def _resolved_url_and_mode(self, base_url: Optional[str] = None) -> tuple:
        """Resolve provider mode and embeddings URL from the settings.

        Reads ``settings.ollama_embedding_url`` at call time so endpoint
        changes take effect without re-instantiating the service. When
        ``base_url`` is provided (a serving-identity override, issue #696),
        that URL is resolved instead — the mode cache is keyed by URL, so
        live and overridden URLs never poison each other's resolution.
        """
        if base_url is None:
            base_url = settings.ollama_embedding_url
        if not base_url:
            raise EmbeddingError("Embedding service is not configured")
        if not base_url.startswith(("http://", "https://")):
            raise EmbeddingError("Invalid embedding URL configuration")
        cached = self._resolved_cache
        if cached is not None and cached[0] == base_url:
            return cached[1]
        resolved = self._detect_provider_mode(base_url)
        self._resolved_cache = (base_url, resolved)
        return resolved

    @staticmethod
    def _ollama_endpoint_style(url: str) -> Optional[str]:
        """Classify an Ollama-mode endpoint's request dialect.

        Modern Ollama exposes ``POST /api/embed`` accepting
        ``{"model", "input"}`` bodies (scalar or list); legacy Ollama exposes
        ``POST /api/embeddings`` accepting only per-item
        ``{"model", "prompt"}`` bodies. Bare/default Ollama URLs resolve to
        the modern dialect (issue #571): ``/api/embeddings`` is documented as
        superseded, and a bare host has no reason to keep defaulting to the
        legacy route. Returns ``None`` for URLs that are not Ollama-mode
        endpoints (OpenAI/TEI paths).

        Args:
            url: The resolved embeddings endpoint URL.

        Returns:
            "modern", "legacy", or None for non-Ollama endpoints.
        """
        path = urlparse(url).path
        if "/api/embeddings" in path:
            return "legacy"
        if path.rstrip("/").endswith("/api/embed"):
            return "modern"
        if "/v1/embeddings" in path or path.rstrip("/").endswith("/embed"):
            # Explicit OpenAI / native TEI paths are not Ollama endpoints.
            return None
        # No explicit path (bare host) — the resolver appends the modern
        # /api/embed route for those (issue #571).
        return "modern"

    def _request_config(self) -> _EmbeddingRequestConfig:
        """Capture the live embedding configuration as a frozen snapshot.

        Reads every request-relevant setting exactly once (URL, provider
        mode, Ollama dialect, model, prefixes) so the caller completes under
        the configuration that issued the request even when an admin flips
        settings mid-flight (EMBED-002, issue #511).
        """
        mode, url = self._resolved_url_and_mode()
        return _EmbeddingRequestConfig(
            url=url,
            mode=mode,
            ollama_style=self._ollama_endpoint_style(url) if mode == "ollama" else None,
            model=self.embedding_model,
            doc_prefix=self.embedding_doc_prefix,
            query_prefix=self.embedding_query_prefix,
        )

    def _request_config_for_identity(
        self, identity: EmbeddingIdentity
    ) -> _EmbeddingRequestConfig:
        """Frozen request configuration for a serving-generation identity.

        Mirrors :meth:`_request_config` but sources model/URL/prefixes from
        the captured ``EmbeddingIdentity`` (issue #696) so queries embedded
        while a staged rebuild is open land in the OLD generation's embedding
        space — same provider-resolution machinery, same cache-key
        fingerprinting, different identity.
        """
        mode, url = self._resolved_url_and_mode(identity.url)
        return _EmbeddingRequestConfig(
            url=url,
            mode=mode,
            ollama_style=self._ollama_endpoint_style(url) if mode == "ollama" else None,
            model=identity.model,
            doc_prefix=identity.doc_prefix,
            query_prefix=identity.query_prefix,
        )

    def set_serving_identity_provider(
        self,
        provider: Optional[Callable[[], Awaitable[Optional[EmbeddingIdentity]]]],
    ) -> None:
        """Install (or clear, with ``None``) the serving-identity provider.

        The provider is consulted by :meth:`embed_single` and
        :meth:`embed_passage` only; ``embed_batch`` (which builds the new
        generation during a rebuild) and :meth:`embed_probe` (which probes
        the CURRENT endpoint) are deliberately unpinned (issue #696).
        """
        self._serving_identity_provider = provider

    async def capture_request_config(self) -> Optional[_EmbeddingRequestConfig]:
        """Capture the request configuration embed_single would use now."""
        try:
            identity = await self._serving_identity_or_none()
            if identity is not None:
                return self._request_config_for_identity(identity)
            return self._request_config()
        except EmbeddingError:
            return None

    async def _serving_identity_or_none(self) -> Optional[EmbeddingIdentity]:
        """Current serving identity, or None — never raises.

        An unset provider, a None return (no rebuild open / no draining
        snapshot), or any provider failure falls back to live settings
        rather than failing the query.
        """
        provider = self._serving_identity_provider
        if provider is None:
            return None
        try:
            return await provider()
        except Exception as exc:  # noqa: BLE001 - the pin must never fail a query
            logger.warning(
                "Serving-identity provider failed; embedding under live settings: %s",
                exc,
            )
            return None

    async def effective_embedding_model(self) -> str:
        """The model id whose space the NEXT single-text embed lands in.

        Mirrors the serving-identity funnel exactly (issue #696): while a
        staged rebuild is open and a verified pin exists, single-text
        embeds run under the PINNED model — so anything labelling stored
        vectors (e.g. memory embeddings) must label them with this id, not
        live settings, or the label contradicts the vector space. Live
        settings otherwise.

        Prefer :meth:`embed_passage_with_label` when the label and the
        embed must observe the SAME pin value (one read feeds both).
        """
        identity = await self._serving_identity_or_none()
        if identity is not None and identity.model:
            return identity.model
        return str(settings.embedding_model or "")

    async def embed_passage_with_label(self, text: str) -> "tuple[List[float], str]":
        """Embed a passage and report the model whose space it occupies.

        The serving pin is read ONCE and feeds both the embed and the
        returned label, so a cutover landing between the two reads cannot
        produce an old-space vector labelled with the new model (issue #696
        feedback round, M-UNC-001). Falls back to live settings when no pin
        is served; never raises on the pin path (see
        :meth:`_serving_identity_or_none`).
        """
        identity = await self._serving_identity_or_none()
        if identity is not None:
            vector = await self._embed_with_prefix(
                text,
                identity.doc_prefix,
                config=self._request_config_for_identity(identity),
            )
            return vector, identity.model
        # No-pin path: freeze the config FIRST and label from the SAME
        # snapshot the embed uses, so a settings save landing during the
        # provider round-trip cannot mislabel the row (issue #696 feedback
        # round 2, F3).
        config = self._request_config()
        vector = await self._embed_with_prefix(
            text, config.doc_prefix, config=config
        )
        return vector, config.model

    def _detect_provider_mode(self, base_url: str) -> tuple:
        """
        Detect which embedding provider mode to use based on URL path.

        Detection strategy:
        - If URL path includes '/api/embeddings' -> legacy Ollama mode
        - If URL path ends with '/api/embed' -> modern Ollama mode
        - If URL path includes '/v1/embeddings' -> OpenAI mode
        - If URL path ends with '/embed' -> native TEI mode
        - If no explicit embeddings path:
          - Port 1234 -> OpenAI mode (LM Studio default)
          - Port 8080 -> native TEI mode (Text Embeddings Inference default)
          - Otherwise -> Ollama mode (modern /api/embed dialect, issue #571)

        Native TEI servers (HuggingFace Text Embeddings Inference) always expose
        the route ``POST /embed`` with an ``{"inputs": ...}`` payload, but only
        some deployments additionally expose the OpenAI-compatible
        ``/v1/embeddings`` route. A bare ``host:8080`` URL is therefore resolved
        to the native ``/embed`` route so it works against any TEI build, while
        an explicit ``/v1/embeddings`` path still selects OpenAI mode.

        Both Ollama generations keep the same "ollama" provider mode; the
        modern-vs-legacy endpoint style is derived separately via
        :meth:`_ollama_endpoint_style` because their request/response dialects
        differ (EMBED-001, issue #511): modern ``/api/embed`` accepts
        ``{"model", "input"}`` bodies, legacy ``/api/embeddings`` only
        per-item ``{"model", "prompt"}`` bodies.

        Args:
            base_url: The configured embedding URL

        Returns:
            Tuple of (provider_mode, embeddings_url)
        """
        parsed = urlparse(base_url)
        path = parsed.path

        # Check for explicit paths
        if "/api/embeddings" in path:
            # Already has legacy Ollama path, use as-is
            return ("ollama", base_url)
        elif path.rstrip("/").endswith("/api/embed"):
            # Modern Ollama /api/embed route, use as-is
            return ("ollama", base_url)
        elif "/v1/embeddings" in path:
            # Already has OpenAI path, use as-is
            return ("openai", base_url)
        elif path.rstrip("/").endswith("/embed"):
            # Already has native TEI path, use as-is
            return ("tei", base_url)

        # No explicit path - determine by port
        port = parsed.port
        if port == 1234:
            # LM Studio default port - use OpenAI mode
            base_url = base_url.rstrip("/") + "/v1/embeddings"
            return ("openai", base_url)
        elif port == 8080:
            # TEI default port - use native TEI mode (POST /embed)
            base_url = base_url.rstrip("/") + "/embed"
            return ("tei", base_url)
        else:
            # Default to Ollama mode (modern dialect — issue #571 flipped the
            # bare-host fallback from the superseded /api/embeddings route to
            # /api/embed; explicit legacy URLs still work as-is).
            base_url = base_url.rstrip("/") + "/api/embed"
            return ("ollama", base_url)

    def _build_payload(self, text: str, config: Optional[_EmbeddingRequestConfig] = None) -> dict:
        """
        Build the API request payload based on provider mode.

        Args:
            text: The text to embed
            config: Frozen request configuration. When omitted, a snapshot is
                captured from the live settings (single-request callers).

        Returns:
            Dictionary payload for the API request
        """
        if config is None:
            config = self._request_config()
        if config.mode == "openai":
            return {"model": config.model, "input": text}
        elif config.mode == "tei":
            # Native TEI serves a single model, so no model field is sent.
            return {"inputs": text}
        elif config.ollama_style == "modern":
            # Modern /api/embed speaks the "input" dialect.
            return {"model": config.model, "input": text}
        else:  # legacy ollama mode
            return {"model": config.model, "prompt": text}

    def _extract_embedding(
        self, data, config: Optional[_EmbeddingRequestConfig] = None
    ) -> List[float]:
        """
        Extract embedding vector from API response based on provider mode.

        Args:
            data: Parsed JSON response from the API. A mapping for OpenAI/Ollama
                modes, or a list-of-lists for native TEI mode.
            config: Frozen request configuration. When omitted, a snapshot is
                captured from the live settings (single-request callers).

        Returns:
            List of float values representing the embedding vector

        Raises:
            EmbeddingError: If embedding cannot be extracted
        """
        if config is None:
            config = self._request_config()
        if config.mode == "openai":
            # OpenAI format: data[0].embedding
            if "data" not in data:
                logger.error(
                    "Embedding API response missing 'data' field in OpenAI mode"
                )
                raise EmbeddingError("Embedding API response is invalid")
            if not isinstance(data["data"], list) or len(data["data"]) == 0:
                logger.error(
                    "Embedding API response 'data' field is empty or invalid in OpenAI mode"
                )
                raise EmbeddingError("Embedding API response is invalid")
            embedding = data["data"][0].get("embedding")
            if embedding is None:
                logger.error(
                    "Embedding API response missing 'data[0].embedding' field in OpenAI mode"
                )
                raise EmbeddingError("Embedding API response is invalid")
        elif config.mode == "tei":
            # Native TEI returns a raw JSON array of embedding arrays, e.g.
            # [[...]]. Some TEI-compatible servers wrap it as
            # {"embeddings": [[...]]}; accept both shapes.
            rows = data.get("embeddings") if isinstance(data, dict) else data
            if not isinstance(rows, list) or len(rows) == 0:
                logger.error(
                    "Embedding API response in TEI mode is not a non-empty list "
                    "or {'embeddings': [...]} object, got %s",
                    type(data).__name__,
                )
                raise EmbeddingError("Embedding API response is invalid")
            embedding = rows[0]
            if not isinstance(embedding, list):
                logger.error(
                    "Embedding API response first element is not a list in TEI mode"
                )
                raise EmbeddingError("Embedding API response is invalid")
        elif config.ollama_style == "modern":
            # Modern /api/embed returns {"embeddings": [[...]]} for scalar
            # inputs; accept the legacy {"embedding": [...]} shape too.
            rows = data.get("embeddings")
            if isinstance(rows, list) and rows and isinstance(rows[0], list):
                embedding = rows[0]
            else:
                embedding = data.get("embedding")
                if embedding is None:
                    logger.error(
                        "Embedding API response missing 'embedding' field in Ollama mode"
                    )
                    raise EmbeddingError("Embedding API response is invalid")
        else:  # legacy ollama mode
            # Ollama format: embedding
            embedding = data.get("embedding")
            if embedding is None:
                logger.error(
                    "Embedding API response missing 'embedding' field in Ollama mode"
                )
                raise EmbeddingError("Embedding API response is invalid")

        return embedding

    async def _embed_with_prefix(
        self,
        text: str,
        prefix: str,
        config: Optional[_EmbeddingRequestConfig] = None,
    ) -> List[float]:
        """
        Shared embedding logic with prefix application.

        This is a private helper method that implements the common logic for
        both embed_single (query embeddings) and embed_passage (document embeddings).
        It validates input, applies the provided prefix, checks cache, calls the
        embedding API, extracts the embedding, and stores it in cache.

        The provider configuration is frozen into `config` at the start of the
        call (EMBED-002): nothing after the first settings read re-reads live
        settings, so the payload, request URL, response parsing, cache key, and
        metrics all describe the configuration that issued the request.

        Args:
            text: The text to embed (plain text, without prefix applied).
            prefix: The prefix to prepend to the text (query or document prefix).
            config: Frozen request configuration; captured from live settings
                when omitted.

        Returns:
            List of float values representing the embedding vector.

        Raises:
            EmbeddingError: If the API request fails or returns non-200 status.
        """
        # EMBED-002: freeze the provider configuration for this request.
        if config is None:
            config = self._request_config()

        # Validate text input
        if text is None:
            raise EmbeddingError("Text cannot be None")
        if not text.strip():
            raise EmbeddingError("Text cannot be empty or whitespace only")

        # Apply prefix to text
        text_to_embed = prefix + text if prefix else text

        # Build cache key with model + url + prefix fingerprints (from the
        # frozen snapshot so the key describes the issuing configuration).
        model_fingerprint = hashlib.md5(config.model.encode("utf-8")).hexdigest()[:8]
        url_fingerprint = hashlib.md5(config.url.encode("utf-8")).hexdigest()[:8]
        prefix_fingerprint = hashlib.md5((prefix or "").encode("utf-8")).hexdigest()[:8]
        cache_key = f"{model_fingerprint}_{url_fingerprint}_{prefix_fingerprint}_{hashlib.md5(text_to_embed.encode('utf-8')).hexdigest()}"

        # L1: check in-process LRU first (fastest path)
        cached = self._embed_cache.get(cache_key)
        if cached is not None:
            _telemetry().record_embedding_cache(True)
            return cached

        # L2: check Redis shared cache. redis_call runs the sync client call in
        # a worker thread under a bounded timeout so a slow Redis degrades to
        # a cache miss instead of stalling the event loop (FULL-ENH-04).
        redis_key = f"emb:{cache_key}"
        if self._redis_client is not None:
            try:
                raw = await redis_call(self._redis_client.get, redis_key)
                if raw is not None:
                    embedding = json.loads(raw)
                    self._redis_hits += 1
                    _telemetry().record_embedding_cache(True)
                    # Backfill L1 so hot path stays fast
                    self._embed_cache.set(cache_key, embedding)
                    return embedding
            except Exception as e:
                logger.warning("Redis L2 cache get failed (will fall through to provider): %s", e)

        # Provider path (cache miss on L1 and L2)
        self._redis_misses += 1

        _embed_started = time.perf_counter()
        try:
            # OPS-002 (issue #494): classify the response status INSIDE the
            # breaker-wrapped operation. The breaker only records failures
            # on exceptions; previously the POST returned a 503 response
            # normally (recording a SUCCESS) and the status raise happened
            # outside the wrap, so outage responses never tripped it.
            async def _checked_post() -> httpx.Response:
                # E3 telemetry (issue #518): correlation headers only when a
                # turn identity is bound — kwarg omitted when empty so strict
                # test fakes with fixed signatures keep working.
                _corr = _correlation_headers()
                if _corr:
                    response = await self._client.post(
                        config.url,
                        json=self._build_payload(text_to_embed, config),
                        headers=_corr,
                    )
                else:
                    response = await self._client.post(
                        config.url,
                        json=self._build_payload(text_to_embed, config),
                    )
                if response.status_code != 200 and _is_outage_status(
                    response.status_code
                ):
                    logger.warning(
                        f"Embedding API returned status {response.status_code} for {config.mode} mode (body_len={len(response.text)})"
                    )
                    logger.debug(f"Embedding API error body: {response.text[:2000]}")
                    raise EmbeddingError(
                        f"Embedding API returned status {response.status_code}"
                    )
                return response

            # E3 closure (#518): gen_ai client span for the embeddings call.
            with start_span(
                "gen_ai embeddings",
                attributes={
                    "gen_ai.operation.name": "embeddings",
                    "gen_ai.request.model": str(getattr(config, "model", "")),
                },
            ):
                response = await embeddings_cb(_checked_post)()

            if response.status_code != 200:
                # Other non-200 statuses (input/config 4xx errors) are
                # raised OUTSIDE the breaker: they are caller errors that
                # would recur on every retry, not provider outages.
                logger.warning(
                    f"Embedding API returned status {response.status_code} for {config.mode} mode (body_len={len(response.text)})"
                )
                logger.debug(f"Embedding API error body: {response.text[:2000]}")
                raise EmbeddingError(
                    f"Embedding API returned status {response.status_code}"
                )

            try:
                data = response.json()
            except ValueError as e:
                logger.warning(
                    f"Invalid JSON response from embedding API for {config.mode} mode: {e} (body_len={len(response.text)})"
                )
                logger.debug(f"Embedding API error body: {response.text[:2000]}")
                raise EmbeddingError("Invalid response from embedding service")

            embedding = self._extract_embedding(data, config)

            self.last_metrics = {
                "provider_url": config.url,
                "mode": config.mode,
                "latency_ms": round((time.perf_counter() - _embed_started) * 1000, 2),
                "status": "ok",
            }

            # Store in both L1 (in-process LRU) and L2 (Redis shared cache)
            self._embed_cache.set(cache_key, embedding)

            # L2: write to Redis (fire-and-forget; Redis failure must not raise)
            if self._redis_client is not None:
                try:
                    redis_key = f"emb:{cache_key}"
                    await redis_call(
                        self._redis_client.setex,
                        redis_key,
                        self._cache_ttl,
                        json.dumps(embedding),
                    )
                except Exception as e:
                    logger.warning("Redis L2 cache set failed (entry still in L1): %s", e)

            return embedding

        except CircuitBreakerError as e:
            logger.warning(
                "Embedding request failed (mode=%s): circuit breaker open: %s",
                config.mode,
                e,
            )
            self.last_metrics = {
                "provider_url": config.url,
                "mode": config.mode,
                "latency_ms": round((time.perf_counter() - _embed_started) * 1000, 2),
                "status": "circuit_open",
            }
            raise EmbeddingError(f"Embedding service circuit breaker is open: {e}") from e
        except httpx.TimeoutException as e:
            logger.warning(
                "Embedding request timed out (mode=%s): %s", config.mode, e
            )
            self.last_metrics = {
                "provider_url": config.url,
                "mode": config.mode,
                "latency_ms": round((time.perf_counter() - _embed_started) * 1000, 2),
                "status": "timeout",
            }
            raise EmbeddingError("Embedding request timed out") from e
        except httpx.HTTPError as e:
            logger.warning(
                "Embedding HTTP error (mode=%s): %s", config.mode, e
            )
            self.last_metrics = {
                "provider_url": config.url,
                "mode": config.mode,
                "latency_ms": round((time.perf_counter() - _embed_started) * 1000, 2),
                "status": "http_error",
            }
            raise EmbeddingError("Embedding HTTP error occurred") from e

    async def embed_single(self, text: str) -> List[float]:
        """
        Generate embedding for a single text.

        Applies the query prefix (if configured) to the input text before embedding.
        The query prefix is used for retrieval queries and must remain constant for
        a given index to ensure consistent embedding space.

        Results are cached using an LRU cache to avoid redundant API calls for
        repeated text inputs.

        Args:
            text: The text to embed.

        Returns:
            List of float values representing the embedding vector.

        Raises:
            EmbeddingError: If the API request fails or returns non-200 status.
        """
        pinned = _pinned_request_config.get()
        if pinned is not None:
            from app.services.egress_guard import authorize_request_url

            await authorize_request_url(pinned.url)
            return await self._embed_with_prefix(
                text, pinned.query_prefix, config=pinned
            )

        identity = await self._serving_identity_or_none()
        if identity is not None:
            # Serving the previous generation while a staged rebuild builds
            # the next one (issue #696): embed under the captured identity so
            # the query lands in the old generation's embedding space.
            return await self._embed_with_prefix(
                text,
                identity.query_prefix,
                config=self._request_config_for_identity(identity),
            )
        return await self._embed_with_prefix(text, self.embedding_query_prefix)

    async def embed_passage(self, text: str) -> List[float]:
        """
        Generate embedding for a passage/document.

        Applies the document prefix (if configured) to the input text before embedding.
        The document prefix is used for indexing documents and must remain constant for
        a given index to ensure consistent embedding space.

        While a staged rebuild is open, the serving-identity provider pins this
        call to the OLD generation's configuration (issue #696).

        Results are cached using an LRU cache to avoid redundant API calls.

        Args:
            text: The text to embed as a passage/document.

        Returns:
            List of float values representing the embedding vector.

        Raises:
            EmbeddingError: If the API request fails or returns non-200 status.
        """
        pinned = _pinned_request_config.get()
        if pinned is not None:
            from app.services.egress_guard import authorize_request_url

            await authorize_request_url(pinned.url)
            return await self._embed_with_prefix(
                text, pinned.doc_prefix, config=pinned
            )

        # Delegate to the labelled variant so the funnel logic lives in ONE
        # place (embed_passage_with_label); the label is discarded here.
        return (await self.embed_passage_with_label(text))[0]

    def _build_batch_payload(
        self, texts: List[str], config: Optional[_EmbeddingRequestConfig] = None
    ) -> dict:
        """Build a LIST-input payload per provider dialect (issue #1009).

        The legacy ``prompt``-only Ollama dialect has no list form and is NOT
        handled here — callers must fall back to a single large text for it
        (``embed_probe`` documents that fallback in its error text).
        """
        if config is None:
            config = self._request_config()
        if config.mode == "openai":
            return {"model": config.model, "input": texts}
        if config.mode == "tei":
            return {"inputs": texts}
        if config.ollama_style == "modern":
            return {"model": config.model, "input": texts}
        raise ValueError(
            "legacy ollama dialect does not support list payloads"
        )

    @staticmethod
    def _int_probe_setting(name: str, default: int) -> int:
        """Read an int setting with a MagicMock-safe numeric fallback.

        The frozen #494 harness patches a MagicMock over this module's
        ``settings``; a plain ``getattr`` would return a Mock (MagicMock
        synthesizes unknown attributes), so only a real non-bool int counts.
        """
        value = getattr(settings, name, default)
        if isinstance(value, bool) or not isinstance(value, int):
            return default
        return value

    def _build_probe_inputs(self) -> List[str]:
        """Deterministic synthetic probe inputs (issue #1009).

        Never document text: a fixed filler pattern of the configured
        chunk-sized length, repeated for the configured batch count — the
        LIST input shape ingest traffic uses, so capacity-class provider
        failures surface in deep health.
        """
        count = max(1, self._int_probe_setting("embedding_probe_batch_count", 4))
        chars = max(
            8, self._int_probe_setting("embedding_probe_batch_chars", 512)
        )
        unit = "probe "
        filler = (unit * (chars // len(unit) + 1))[:chars]
        return [filler for _ in range(count)]

    def _validate_probe_response(self, data, config) -> None:
        """Validate a probe response in EVERY dialect (issue #1009).

        Count parity is deliberately NOT required — a provider may answer a
        batch with a single representative embedding; the probe's contract
        is that the payload SHAPE was accepted and at least one usable
        embedding row came back (an empty container is NOT embedding-like:
        the replaced ``_extract_embedding`` oracle rejected empties, and a
        200-with-empty-payload must not vouch for capacity — PR #1018
        review F-005).
        """
        if config.mode == "tei":
            # Native TEI answers a bare list-of-lists; some TEI deployments
            # wrap the same matrix as {"embeddings": [[...]]} — the ingest
            # path accepts that wrapper, so the probe must too (PR #1018
            # review C-26: rejecting it produces a false unhealthy).
            tei_matrix = data
            if isinstance(data, dict) and isinstance(
                data.get("embeddings"), list
            ):
                tei_matrix = data["embeddings"]
            if not (
                isinstance(tei_matrix, list)
                and tei_matrix
                and all(
                    isinstance(row, list) and row for row in tei_matrix
                )
            ):
                raise EmbeddingError(
                    "Invalid response from embedding service"
                )
            return
        if config.mode == "openai":
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("data"), list)
                or not data["data"]
            ):
                raise EmbeddingError(
                    "Invalid response from embedding service"
                )
            return
        # Modern ollama {"embeddings": [[...]]} plus the compatibility
        # {"embedding": [...]} shape; legacy prompt dialect answers the
        # scalar shape too. Native TEI deployments may also wrap the matrix
        # as {"embeddings": [[...]]} (the ingest path accepts the same
        # wrapper), so it is honored here as well. Empty containers are
        # rejected in every arm (F-005): a 200-with-empty-payload must not
        # vouch for capacity.
        if isinstance(data, dict):
            # "embeddings" is a matrix (list of vectors); "embedding" is a
            # single flat compatibility vector. Both must be non-empty.
            matrix = data.get("embeddings")
            if isinstance(matrix, list):
                if not matrix or not all(
                    isinstance(row, list) and row for row in matrix
                ):
                    raise EmbeddingError(
                        "Invalid response from embedding service"
                    )
                return
            vector = data.get("embedding")
            if isinstance(vector, list):
                if not vector:
                    raise EmbeddingError(
                        "Invalid response from embedding service"
                    )
                return
            raise EmbeddingError("Invalid response from embedding service")
        if isinstance(data, list):
            if not data or not all(
                isinstance(row, list) and row for row in data
            ):
                raise EmbeddingError(
                    "Invalid response from embedding service"
                )
            return
        raise EmbeddingError("Invalid response from embedding service")

    async def embed_probe(self, timeout: float) -> None:
        """Issue a cache-bypassing capacity-shaped probe for deep-health checks.

        Runs the probe through the breaker-wrapped checked POST with a
        per-request ``timeout`` — httpx per-request timeouts override the
        persistent client's default without mutating the shared client or
        any service state (OPS-004, issue #494) — and skips both cache
        layers entirely: the L1 LRU and Redis caches are neither consulted
        nor populated, so the probe observes the live provider instead of a
        stale healthy past (OPS-003, issue #494). ``last_metrics`` is left
        untouched so health probes do not pollute operational metrics.

        Issue #1009: the payload is INGEST-SHAPED — a list of
        ``embedding_probe_batch_count`` synthetic chunk-sized inputs — so a
        provider with capacity for one short text but not an ingest batch
        answers the probe with a capacity-class failure instead of a 200
        that vouches for throughput it cannot deliver. The legacy
        scalar-only ``prompt`` Ollama dialect cannot carry a list: the probe
        falls back to ONE text of the configured size and, when that leg
        fails, names the fallback in the error.

        Args:
            timeout: Per-request timeout in seconds for the probe POST.

        Raises:
            EmbeddingError: If the provider returns a non-200 status, the
                breaker is open, or the response body is invalid. Transport
                exceptions (e.g. ``httpx.TimeoutException``) propagate
                unchanged for the caller to classify.
        """
        config = self._request_config()
        legacy_dialect = (
            config.mode != "openai"
            and config.mode != "tei"
            and config.ollama_style != "modern"
        )
        if legacy_dialect:
            probe_inputs = self._build_probe_inputs()
            fallback_note = (
                "legacy ollama dialect supports scalar inputs only; probe "
                f"sent a single {len(probe_inputs[0])}-char text"
            )
        else:
            probe_inputs = self._build_probe_inputs()
            fallback_note = ""

        def _probe_payload() -> dict:
            if legacy_dialect:
                return self._build_payload(probe_inputs[0], config)
            return self._build_batch_payload(probe_inputs, config)

        async def _checked_probe_post() -> httpx.Response:
            _corr = _correlation_headers()
            if _corr:
                response = await self._client.post(
                    config.url,
                    json=_probe_payload(),
                    timeout=timeout,
                    headers=_corr,
                )
            else:
                response = await self._client.post(
                    config.url,
                    json=_probe_payload(),
                    timeout=timeout,
                )
            if response.status_code != 200 and _is_outage_status(
                response.status_code
            ):
                logger.warning(
                    f"Embedding API returned status {response.status_code} for {config.mode} mode (body_len={len(response.text)})"
                )
                logger.debug(f"Embedding API error body: {response.text[:2000]}")
                detail = (
                    f" ({fallback_note})" if fallback_note else ""
                )
                raise EmbeddingError(
                    f"Embedding API returned status "
                    f"{response.status_code}{detail}"
                )
            return response

        try:
            response = await embeddings_cb(_checked_probe_post)()
        except CircuitBreakerError as e:
            logger.warning(
                "Embedding probe failed (mode=%s): circuit breaker open: %s",
                config.mode,
                e,
            )
            raise EmbeddingError(
                f"Embedding service circuit breaker is open: {e}"
            ) from e

        if response.status_code != 200:
            logger.warning(
                f"Embedding API returned status {response.status_code} for {config.mode} mode (body_len={len(response.text)})"
            )
            logger.debug(f"Embedding API error body: {response.text[:2000]}")
            detail = (
                f" ({fallback_note})" if fallback_note else ""
            )
            raise EmbeddingError(
                f"Embedding API returned status {response.status_code}{detail}"
            )

        try:
            data = response.json()
        except ValueError as e:
            logger.warning(
                f"Invalid JSON response from embedding API for {config.mode} mode: {e} (body_len={len(response.text)})"
            )
            logger.debug(f"Embedding API error body: {response.text[:2000]}")
            raise EmbeddingError("Invalid response from embedding service")

        # Validate the response shape in every dialect (raises
        # EmbeddingError when malformed); count parity is not required.
        self._validate_probe_response(data, config)

    async def validate_embedding_dimension(self, expected_dim: int) -> bool:
        """
        Validate that the embedding dimension matches the expected value.

        Args:
            expected_dim: The expected dimension of the embedding vector.
                Must be a positive integer.

        Returns:
            True if the dimension matches.

        Raises:
            EmbeddingError: If expected_dim is invalid or if the dimension
                does not match the expected value.
        """
        # Validate expected_dim input
        if not isinstance(expected_dim, int) or expected_dim <= 0:
            raise EmbeddingError(
                f"expected_dim must be a positive integer, got {expected_dim}"
            )

        embedding = await self.embed_single("dimension_check")
        actual_dim = len(embedding)
        if actual_dim != expected_dim:
            raise EmbeddingError(
                f"Embedding dimension mismatch: expected {expected_dim}, got {actual_dim}"
            )
        return True

    async def embed_batch(
        self,
        texts: List[str],
        batch_size: int | None = None,
        fail_fast: bool = True,
        *,
        progress_cb: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> List[List[float]] | tuple[List[Optional[List[float]]], List[int]]:
        """
        Generate embeddings for a batch of texts using true API batching.

        Sends multiple texts per API request for efficient GPU utilization.
        Batches are bounded BOTH by item count (``batch_size``) and by a total
        character budget (``settings.embedding_batch_max_chars``): a batch is
        closed before adding a text that would push its total character cost
        past the budget, and an oversized single text ships alone as its own
        batch (issue #513 W23). Processes batches concurrently using
        asyncio.gather, limited by embedding_concurrent_batches setting.

        Applies the document prefix (if configured) to each input text before embedding.
        The document prefix is used for document embeddings and must remain constant for
        a given index to ensure consistent embedding space.

        Args:
            texts: List of texts to embed.
            batch_size: Maximum number of texts per API request (default: 512).
            fail_fast: If True (default), raise on the first invalid text
                       (None/whitespace/oversized) and on any batch failure.
                       If False, return (embeddings, failed_batch_indices)
                       with None placeholders at invalid-text positions and
                       at failed-batch positions (issue #698: a single
                       oversized text degrades per-item instead of raising).

        Returns:
            When fail_fast=True: List of embedding vectors.
            When fail_fast=False: Tuple of (embeddings, failed_batch_indices) where invalid texts and failed batch positions contain None; len(embeddings) == len(texts) always.

        Raises:
            EmbeddingError: If any text is invalid or any batch fails and fail_fast=True.
        """
        if not texts:
            return [] if fail_fast else ([], [])

        # EMBED-002: freeze the provider configuration once for the whole
        # batch call so every per-batch request, payload, and parse runs under
        # the configuration that issued the call.
        config = self._request_config()

        # Input validation guards (issue #698): classify invalid texts up
        # front. fail_fast=True raises on the first one (existing contract,
        # message shapes unchanged); fail_fast=False degrades per-text — an
        # invalid text never reaches the provider, receives a None
        # placeholder at its ORIGINAL position, and is reported in one
        # WARNING. Downstream ingest callers already skip per-text failures
        # via the None placeholders ([W10] contract), so a single oversized
        # chunk no longer fails the whole document.
        prefix_len = len(config.doc_prefix) if config.doc_prefix else 0
        effective_max = self.MAX_TEXT_LENGTH - prefix_len

        invalid_reasons: dict[int, str] = {}
        for idx, text in enumerate(texts):
            if text is None:
                invalid_reasons[idx] = f"Text at index {idx} is None"
            elif not text.strip():
                invalid_reasons[idx] = (
                    f"Text at index {idx} is empty or whitespace only"
                )
            elif len(text) > effective_max:
                invalid_reasons[idx] = (
                    f"Text at index {idx} exceeds maximum length "
                    f"({effective_max} characters after prefix accounting)"
                )

        if invalid_reasons and fail_fast:
            first = min(invalid_reasons)
            raise EmbeddingError(invalid_reasons[first])
        if invalid_reasons:
            logger.warning(
                "embed_batch(fail_fast=False): skipping %d invalid text(s) "
                "at position(s) %s; reasons: %s",
                len(invalid_reasons),
                sorted(invalid_reasons),
                "; ".join(invalid_reasons[i] for i in sorted(invalid_reasons)),
            )

        invalid_set = set(invalid_reasons)
        valid_positions = [i for i in range(len(texts)) if i not in invalid_set]
        valid_texts = [texts[i] for i in valid_positions]

        # Use configured batch size if not specified
        if batch_size is None:
            batch_size = settings.embedding_batch_size

        # Clamp batch_size to valid range
        batch_size = max(1, min(batch_size, self.MAX_BATCH_SIZE))

        # Apply document prefix to the VALID texts only (invalid ones never
        # reach the provider — issue #698); with fail_fast=True no invalid
        # texts can be present here (they raised above).
        texts_to_embed = []
        for text in valid_texts:
            if config.doc_prefix:
                texts_to_embed.append(config.doc_prefix + text)
            else:
                texts_to_embed.append(text)

        # Process batches concurrently using both per-call and process-wide caps.
        all_embeddings: List[List[float]] = []
        sem = asyncio.Semaphore(settings.embedding_concurrent_batches)

        class _BatchProgressLost(Exception):
            """Internal: this batch was skipped because the fence was lost."""

        def _progress_lost() -> bool:
            return progress_cb is not None and bool(
                getattr(progress_cb, "lost", False)
            )

        async def _process_batch(batch_texts: List[str]) -> List[List[float]]:
            # Issue #1020 (batch-level stop): a queued wrapper whose fenced
            # watermark refresh recorded a lost lease fence must not dispatch
            # to the provider. The check runs before the semaphores AND after
            # acquiring them — a wrapper can acquire long after the loss was
            # recorded by an earlier batch. Batches already inside a provider
            # call when the loss fires still complete (disclosed).
            if _progress_lost():
                raise _BatchProgressLost()
            dispatched = False
            try:
                if config.mode == "ollama" and config.ollama_style == "legacy":
                    # Legacy fan-out: the per-call semaphore bounds the
                    # fan-out as one unit; each per-item request acquires the
                    # process-wide batch admission semaphore inside
                    # _embed_legacy_batch. The parent must NOT hold a global
                    # slot here — the items take their own, and
                    # asyncio.Semaphore is not reentrant.
                    async with sem:
                        if _progress_lost():
                            raise _BatchProgressLost()
                        dispatched = True
                        return await self._embed_batch_api(batch_texts, config)
                async with sem:
                    async with self._get_global_batch_semaphore():
                        if _progress_lost():
                            raise _BatchProgressLost()
                        dispatched = True
                        return await self._embed_batch_api(batch_texts, config)
            finally:
                # Per-batch progress: refresh the caller's watermark after
                # every dispatched batch (success OR provider failure — a
                # failing batch still advanced the work). The callback is
                # contractually non-raising; the belt guards against a
                # misbehaving double corrupting failed-batch semantics.
                if dispatched and progress_cb is not None:
                    try:
                        await progress_cb()
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 — callback contract
                        logger.debug(
                            "progress callback raised (contract violation); "
                            "ignored to protect failed-batch semantics "
                            "(issue #1020)",
                            exc_info=True,
                        )

        # Token-cost-bounded batching (issue #513 W23 / RC-21e): in addition
        # to the per-batch count limit, a batch is closed BEFORE adding a
        # text whose character cost (len of text) would push the batch's
        # total past ``settings.embedding_batch_max_chars``. An oversized
        # single text (cost alone over the budget) ships alone as its own
        # batch. Text order and exactly-one-embedding-per-text are preserved
        # by construction: the batches partition ``texts_to_embed`` in order.
        max_batch_chars = settings.embedding_batch_max_chars
        batches: List[tuple] = []  # (start offset into texts_to_embed, batch texts)
        current_batch: List[str] = []
        current_chars = 0
        for offset, text in enumerate(texts_to_embed):
            text_cost = len(text)
            if current_batch and (
                len(current_batch) >= batch_size
                or current_chars + text_cost > max_batch_chars
            ):
                batches.append((offset - len(current_batch), current_batch))
                current_batch = []
                current_chars = 0
            current_batch.append(text)
            current_chars += text_cost
        if current_batch:
            batches.append((len(texts_to_embed) - len(current_batch), current_batch))

        batch_tasks = [_process_batch(batch) for _start, batch in batches]

        batch_results = await asyncio.gather(*batch_tasks, return_exceptions=True)

        if progress_cb is not None and _progress_lost():
            # Issue #1020: the attempt lost its progress fence mid-batch —
            # control flow, not an embedding failure. Raise before any result
            # processing so no vector writes follow a lost lease.
            raise EmbeddingProgressLost(
                "embedding stage lost its progress fence mid-batch "
                "(issue #1020); no batch results are returned"
            )

        if fail_fast:
            for result in batch_results:
                if isinstance(result, Exception):
                    raise EmbeddingError(f"Embedding batch failed: {result}")
                all_embeddings.extend(result)
            return all_embeddings
        else:
            failed_indices: List[int] = []
            valid_with_nones: List[Optional[List[float]]] = []
            for batch_idx, result in enumerate(batch_results):
                if isinstance(result, Exception):
                    failed_indices.append(batch_idx)
                    # Add None placeholders for each text in this failed batch
                    # (placeholders track the ACTUAL char-bounded batch size —
                    # batches are no longer uniform batch_size slices).
                    for _ in batches[batch_idx][1]:
                        valid_with_nones.append(None)
                    logger.warning(f"Batch {batch_idx} failed (skipping): {result}")
                else:
                    valid_with_nones.extend(result)
            # Splice the valid-subsequence results back to ORIGINAL positions,
            # placing None at each invalid text's position (issue #698). The
            # count contract len(embeddings) == len(texts) holds for empty,
            # all-invalid, and mixed inputs; failed_indices reference the
            # valid-subsequence batches (provider failures only — invalid
            # texts are reported through their None placeholders).
            embeddings_with_nones: List[Optional[List[float]]] = []
            valid_iter = iter(valid_with_nones)
            for i in range(len(texts)):
                if i in invalid_set:
                    embeddings_with_nones.append(None)
                else:
                    embeddings_with_nones.append(next(valid_iter))
            return embeddings_with_nones, failed_indices

    async def _embed_batch_api(
        self, texts: List[str], config: Optional[_EmbeddingRequestConfig] = None
    ) -> List[List[float]]:
        """
        Send a batch of texts to the embedding API in a single request.

        Implements adaptive batching: automatically retries with smaller sub-batches
        when llama.cpp token overflow errors occur.

        On the legacy Ollama dialect there is no native batch route: the texts
        are fanned out as one ``{"model", "prompt"}`` request per item (see
        :meth:`_embed_legacy_batch`), preserving input order and per-item
        retry semantics (EMBED-001, issue #511).

        Args:
            texts: List of texts to embed (already prefixed).
            config: Frozen request configuration; captured from live settings
                when omitted (single-request callers).

        Returns:
            List of embedding vectors in the same order as input texts.

        Raises:
            EmbeddingError: If the API request fails after all retries.
        """
        max_retries = settings.embedding_batch_max_retries
        min_sub_size = settings.embedding_batch_min_sub_size
        if config is None:
            config = self._request_config()

        if config.mode == "ollama" and config.ollama_style == "legacy":
            return await self._embed_legacy_batch(texts, config, max_retries, min_sub_size)

        return await self._embed_batch_with_retry(
            self._client, texts, max_retries, min_sub_size, config=config
        )

    async def _embed_legacy_batch(
        self,
        texts: List[str],
        config: _EmbeddingRequestConfig,
        max_retries: int,
        min_sub_size: int,
    ) -> List[List[float]]:
        """
        Fan a batch out over the legacy Ollama ``/api/embeddings`` route.

        The legacy endpoint accepts exactly one ``{"model", "prompt"}`` body
        per request, so one request is issued per text and gathered
        concurrently; results are concatenated in input order. Each item is a
        single-item ``_embed_batch_with_retry`` call, so it keeps the existing
        single-item timeout/backoff (and token-overflow split) retry
        semantics. The per-call semaphore bounds the fan-out as one unit and
        each item request acquires the process-wide batch admission semaphore
        on its own (it is an HTTP request).

        A failed item raises, which embed_batch's existing batch-failure
        handling turns into fail_fast=true errors or recorded batch indices —
        identical to today's batch semantics.

        Args:
            texts: List of texts to embed (already prefixed).
            config: Frozen request configuration for the whole fan-out.
            max_retries: Maximum retry attempts per item.
            min_sub_size: Minimum sub-batch size for overflow splits.

        Returns:
            List of embedding vectors in the same order as input texts.

        Raises:
            EmbeddingError: If any item fails after all retries.
        """
        if not texts:
            return []

        async def _embed_one(text: str) -> List[float]:
            async with self._get_global_batch_semaphore():
                single = await self._embed_batch_with_retry(
                    self._client, [text], max_retries, min_sub_size, config=config
                )
                return single[0]

        gathered = await asyncio.gather(*(_embed_one(text) for text in texts))
        return list(gathered)

    def _log_pool_stats(self, client: httpx.AsyncClient) -> None:
        """Log connection pool and cache statistics for monitoring.

        Reports the CONFIGURED limits from the ``httpx.Limits`` stored at
        client creation plus live counts read from httpcore's pool state
        when introspectable. The urllib3-era ``_num_connections`` /
        ``_num_keepalive`` attributes do not exist under httpx's asyncio
        transport, so the previous implementation fabricated ``0/20
        connections, 0/10 keepalive`` even while connections were alive
        (OBS-001, issue #494); when the live state cannot be read, the log
        says so instead of inventing zeros.
        """
        try:
            max_connections = self._pool_limits.max_connections
            max_keepalive = self._pool_limits.max_keepalive_connections
            connections, keepalive = _httpcore_live_pool_counts(client)

            cache_stats = self._embed_cache.get_stats()
            cache_part = (
                f"cache: {cache_stats['hits']} hits, {cache_stats['misses']} misses, "
                f"{cache_stats['hit_rate']}% hit rate, "
                f"{cache_stats['size']}/{cache_stats['maxsize']} entries"
            )
            if connections is None:
                logger.info(
                    f"Embedding service pool: live counts unavailable "
                    f"(configured {max_connections} max connections, "
                    f"{max_keepalive} max keepalive), {cache_part}"
                )
            else:
                logger.info(
                    f"Embedding service pool: {connections}/{max_connections} connections, "
                    f"{keepalive}/{max_keepalive} keepalive, {cache_part}"
                )
        except Exception:
            pass  # Silently ignore any errors accessing internal pool state

    def get_cache_stats(self) -> dict:
        """
        Get embedding cache statistics.

        Returns:
            Dictionary with cache statistics including L1 LRU hits/misses/size
            and L2 Redis availability/hits/misses.
        """
        l1_stats = self._embed_cache.get_stats()
        return {
            "l1": l1_stats,
            "l2": {
                "available": self._redis_available,
                "hits": self._redis_hits,
                "misses": self._redis_misses,
            },
        }

    async def _embed_batch_with_retry(
        self,
        client: httpx.AsyncClient,
        texts: List[str],
        max_retries: int,
        min_sub_size: int,
        retry_count: int = 0,
        config: Optional[_EmbeddingRequestConfig] = None,
    ) -> List[List[float]]:
        """
        Internal method that handles the retry logic for adaptive batching.

        Args:
            client: HTTP client for making requests
            texts: List of texts to embed
            max_retries: Maximum number of retry attempts
            min_sub_size: Minimum sub-batch size before giving up
            retry_count: Current retry attempt count
            config: Frozen request configuration; captured from live settings
                when omitted (single-request callers). Every retry reuses the
                same snapshot the original call was issued under (EMBED-002).

        Returns:
            List of embedding vectors

        Raises:
            EmbeddingError: If all retries fail
        """
        # Empty-input guard
        if not texts:
            return []

        if config is None:
            config = self._request_config()

        try:
            # Build payload with array of inputs
            if config.mode == "openai":
                payload = {"model": config.model, "input": texts}
            elif config.mode == "tei":
                # Native TEI accepts a list under "inputs" and returns a raw
                # array of embedding arrays in the same order.
                payload = {"inputs": texts}
            elif config.ollama_style == "modern":
                # Modern /api/embed accepts a list under "input" and returns
                # {"embeddings": [[...]]} in the same order.
                payload = {"model": config.model, "input": texts}
            else:
                # Legacy ollama mode: single-prompt bodies only. The per-item
                # fan-out in _embed_legacy_batch guarantees exactly one text
                # here (the overflow/timeout retry helpers preserve that
                # invariant when splitting single items).
                if len(texts) != 1:
                    raise EmbeddingError(
                        "Legacy Ollama /api/embeddings accepts one prompt per request"
                    )
                payload = {"model": config.model, "prompt": texts[0]}

            # OPS-002 (issue #494): classify the response status INSIDE the
            # breaker-wrapped operation so outage responses (5xx + 429) trip
            # the breaker. A 500 whose body is a token-overflow error is NOT
            # an outage — it is a recoverable batch-size failure the caller
            # splits and retries below — so it returns normally and leaves
            # the breaker uncharged (preserves the pre-existing HTTP 500
            # special case).
            async def _checked_post() -> httpx.Response:
                response = await client.post(config.url, json=payload)
                if response.status_code != 200 and _is_outage_status(
                    response.status_code
                ):
                    if response.status_code == 500 and self._is_token_overflow_error(
                        response.text.lower()
                    ):
                        return response
                    logger.warning(
                        f"Embedding API returned status {response.status_code} for {config.mode} mode (body_len={len(response.text)})"
                    )
                    logger.debug(f"Embedding API error body: {response.text[:2000]}")
                    raise EmbeddingError(
                        f"Embedding API returned status {response.status_code}"
                    )
                return response

            try:
                response = await embeddings_cb(_checked_post)()
            except CircuitBreakerError as e:
                raise EmbeddingError(f"Embedding service circuit breaker is open: {e}")

            # Check for token overflow error in HTTP 500 responses
            if response.status_code == 500:
                error_text = response.text.lower()
                if self._is_token_overflow_error(error_text):
                    logger.warning(
                        f"Token overflow error for {config.mode} mode (body_len={len(response.text)})"
                    )
                    logger.debug(f"Embedding API error body: {response.text[:2000]}")
                    # Handle overflow using the shared helper
                    return await self._handle_overflow_retry(
                        client, texts, max_retries, min_sub_size, retry_count, config
                    )

            if response.status_code != 200:
                logger.warning(
                    f"Embedding API returned status {response.status_code} for {config.mode} mode (body_len={len(response.text)})"
                )
                logger.debug(f"Embedding API error body: {response.text[:2000]}")
                raise EmbeddingError(
                    f"Embedding API returned status {response.status_code}"
                )

            data = response.json()

            # Extract embeddings from response
            if config.mode == "openai":
                # OpenAI format: data[].embedding
                embeddings = [item["embedding"] for item in data["data"]]
            elif config.mode == "tei":
                # Native TEI returns a raw JSON array of embedding arrays. Some
                # TEI-compatible servers wrap it as {"embeddings": [[...]]};
                # accept both shapes.
                embeddings = (
                    data.get("embeddings") if isinstance(data, dict) else data
                )
                if not isinstance(embeddings, list):
                    logger.error(
                        f"Unexpected response format for {config.mode} mode: "
                        f"expected a list or {{'embeddings': [...]}}, got "
                        f"{type(data).__name__}"
                    )
                    raise EmbeddingError("Unexpected response from embedding service")
            else:
                # Ollama format may vary - try common formats
                if "embeddings" in data:
                    embeddings = data["embeddings"]
                elif "embedding" in data:
                    # Single embedding returned - shouldn't happen with batch
                    embeddings = [data["embedding"]]
                else:
                    logger.error(
                        f"Unexpected response format for {config.mode} mode: {data.keys()}"
                    )
                    raise EmbeddingError("Unexpected response from embedding service")

            # Validate embedding structure
            if not isinstance(embeddings, list):
                logger.error("Embedding API response 'embeddings' is not a list")
                raise EmbeddingError("Embedding API response is invalid")
            for i, emb in enumerate(embeddings):
                if not isinstance(emb, list):
                    logger.error(f"Embedding at index {i} is not a list")
                    raise EmbeddingError("Embedding API response is invalid")
                for j, val in enumerate(emb):
                    if not isinstance(val, (int, float)):
                        logger.error(f"Embedding value at [{i}][{j}] is not a number")
                        raise EmbeddingError("Embedding API response is invalid")

            # Validate embedding count matches input count
            if len(embeddings) != len(texts):
                logger.error(
                    f"Embedding count mismatch for {config.mode} mode: expected {len(texts)}, got {len(embeddings)}"
                )
                raise EmbeddingError(
                    f"Embedding count mismatch: expected {len(texts)}, got {len(embeddings)}"
                )

            # Log connection pool metrics
            self._log_pool_stats(client)

            return embeddings

        except httpx.TimeoutException as e:
            logger.warning(
                f"Embedding batch request timed out for {config.mode} mode: {e}"
            )
            # For multi-item batches: split and retry each half so the server
            # gets smaller workloads — same recovery strategy as token overflow.
            if len(texts) > 1 and retry_count < max_retries:
                logger.info(
                    f"Timeout with {len(texts)} items — splitting batch and retrying "
                    f"(attempt {retry_count + 1}/{max_retries})"
                )
                return await self._handle_overflow_retry(
                    client, texts, max_retries, min_sub_size, retry_count, config
                )
            # For single-item batches: simple backoff retry
            if retry_count < max_retries:
                backoff_delay = min(0.5 * (2**retry_count), 2.0)
                logger.info(
                    f"Retrying single-item timeout (attempt {retry_count + 1}/{max_retries}) after {backoff_delay}s"
                )
                await asyncio.sleep(backoff_delay)
                return await self._embed_batch_with_retry(
                    client, texts, max_retries, min_sub_size, retry_count + 1, config
                )
            raise EmbeddingError(
                f"Embedding request timed out after {max_retries} retries"
            )
        except httpx.HTTPError as e:
            # Check if this is a token overflow error
            error_msg = str(e)
            response_text = ""

            # Try to get response text from the exception if available
            try:
                resp = getattr(e, "response", None)
                if resp is not None:
                    response_text = resp.text.lower()
            except (AttributeError, ValueError):
                # Response object may not have text attribute
                pass

            if self._is_token_overflow_error(
                error_msg
            ) or self._is_token_overflow_error(response_text):
                logger.warning(
                    f"Token overflow error for {config.mode} mode (body_len={len(response_text)})"
                )
                logger.debug(f"Embedding API error body: {response_text[:2000]}")
                # Handle overflow using the shared helper
                return await self._handle_overflow_retry(
                    client, texts, max_retries, min_sub_size, retry_count, config
                )
            else:
                # Not a token overflow error, re-raise
                logger.error(
                    f"Embedding batch HTTP error for {config.mode} mode: {e}"
                )
                raise EmbeddingError("Embedding batch HTTP error occurred")

    def _split_text_at_midpoint(self, text: str) -> tuple:
        """
        Split a single text into two parts at a boundary-aware midpoint.

        Prefers splitting at newline or space characters near the midpoint
        to produce more natural splits. Falls back to strict midpoint if
        boundary-aware split would result in empty sides.

        Args:
            text: The text to split

        Returns:
            Tuple of (left_text, right_text), both non-empty for splittable text
        """
        if len(text) <= 1:
            return (text, "")

        midpoint = len(text) // 2

        # Try to find a better boundary near the midpoint
        # Look for newline first, then space
        search_start = max(0, midpoint - 50)
        search_end = min(len(text), midpoint + 50)

        # Search for newline near midpoint (forward)
        for i in range(midpoint, search_end):
            if text[i] == "\n":
                left, right = text[: i + 1], text[i + 1 :]
                # Ensure both sides are non-empty for splittable text
                if left and right:
                    return (left, right)

        # Search for newline near midpoint (backward)
        for i in range(midpoint - 1, search_start - 1, -1):
            if text[i] == "\n":
                left, right = text[: i + 1], text[i + 1 :]
                if left and right:
                    return (left, right)

        # Search for space near midpoint (forward)
        for i in range(midpoint, search_end):
            if text[i] == " ":
                left, right = text[:i], text[i:]
                if left and right:
                    return (left, right)

        # Search for space near midpoint (backward)
        for i in range(midpoint - 1, search_start - 1, -1):
            if text[i] == " ":
                left, right = text[:i], text[i:]
                if left and right:
                    return (left, right)

        # Fall back to strict midpoint (guaranteed non-empty for len > 1)
        left, right = text[:midpoint], text[midpoint:]
        # Double-check: if either is empty, adjust to ensure both non-empty
        if not left:
            left = text[:1]
            right = text[1:]
        elif not right:
            right = text[-1:]
            left = text[:-1]

        return (left, right)

    def _mean_pool_embeddings(
        self, emb1: List[float], emb2: List[float]
    ) -> List[float]:
        """
        Mean-pool two embedding vectors into one.

        Args:
            emb1: First embedding vector
            emb2: Second embedding vector

        Returns:
            Mean-pooled embedding vector
        """
        if len(emb1) != len(emb2):
            raise EmbeddingError(
                f"Cannot mean-pool embeddings of different dimensions: {len(emb1)} vs {len(emb2)}"
            )

        return [(a + b) / 2.0 for a, b in zip(emb1, emb2)]

    async def _handle_overflow_retry(
        self,
        client: httpx.AsyncClient,
        texts: List[str],
        max_retries: int,
        min_sub_size: int,
        retry_count: int,
        config: Optional[_EmbeddingRequestConfig] = None,
    ) -> List[List[float]]:
        """
        Helper method to handle overflow retry logic with bounded retries and minimum split size.

        For single-item overflow, attempts to split the text and mean-pool the results.
        For multi-item overflow, splits the batch and processes each half.

        Args:
            client: HTTP client for making requests
            texts: List of texts to embed
            max_retries: Maximum number of retry attempts
            min_sub_size: Minimum sub-batch size before giving up
            retry_count: Current retry attempt count
            config: Frozen request configuration; captured from live settings
                when omitted. Retries keep the configuration the original call
                was issued under (EMBED-002).

        Returns:
            List of embedding vectors

        Raises:
            EmbeddingError: If bounded retries exhausted or split size too small
        """
        if config is None:
            config = self._request_config()

        # Check if we've exhausted retries
        if retry_count > max_retries:
            logger.error(
                f"Max retries ({max_retries}) exhausted for embedding batch in {config.mode} mode"
            )
            raise EmbeddingError(
                f"Max retries ({max_retries}) exhausted for embedding batch"
            )

        # Handle single-item overflow with text splitting
        if len(texts) == 1:
            single_text = texts[0]

            # Check if text is too short to split - raise actionable error
            if len(single_text) < self.MIN_SPLIT_CHARS:
                logger.warning(
                    f"Single input ({len(single_text)} chars) is below minimum split threshold ({self.MIN_SPLIT_CHARS}) in {config.mode} mode"
                )
                raise EmbeddingError(
                    f"Single input ({len(single_text)} chars) exceeds token limit and is too short to split. "
                    f"Ensure chunk_size_chars is below server batch size limit (minimum {self.MIN_SPLIT_CHARS} chars required for recovery)."
                )

            # Split text at boundary-aware midpoint and recurse
            left_text, right_text = self._split_text_at_midpoint(single_text)

            # Guard: if either side is empty after split, raise actionable error
            if not left_text or not right_text:
                logger.error(
                    f"Text split produced empty side (left={len(left_text)}, right={len(right_text)}) for text of length {len(single_text)}"
                )
                raise EmbeddingError(
                    "Cannot split text for embedding recovery: split produced empty segment. "
                    "Ensure chunk_size_chars is within server limits."
                )

            logger.info(
                f"Splitting single input ({len(single_text)} chars) into parts ({len(left_text)} + {len(right_text)} chars), retry {retry_count}"
            )
            logger.info("Embedding batch size adapted: attempt %d", retry_count + 1)

            # Small bounded async backoff
            backoff_delay = min(0.5 * (2**retry_count), 1.0)
            await asyncio.sleep(backoff_delay)

            # Recurse on each part with incremented retry count
            left_embeddings = await self._embed_batch_with_retry(
                client,
                [left_text],
                max_retries,
                min_sub_size,
                retry_count=retry_count + 1,
                config=config,
            )
            right_embeddings = await self._embed_batch_with_retry(
                client,
                [right_text],
                max_retries,
                min_sub_size,
                retry_count=retry_count + 1,
                config=config,
            )

            # Mean-pool the two embeddings into one
            logger.debug("Using mean-pooling for overflow recovery")
            pooled = self._mean_pool_embeddings(left_embeddings[0], right_embeddings[0])

            # Return single embedding to preserve one-embedding-per-input contract
            return [pooled]

        # Multi-item batch overflow - use existing split behavior
        # Check if we've reached minimum split size
        if len(texts) <= min_sub_size:
            logger.warning(
                f"Cannot split batch further in {config.mode} mode: {len(texts)} items below minimum split size ({min_sub_size})"
            )
            raise EmbeddingError(
                f"Cannot split batch further: {len(texts)} items below minimum split size"
            )

        # Split at midpoint and recurse with backoff
        midpoint = len(texts) // 2
        left_texts = texts[:midpoint]
        right_texts = texts[midpoint:]

        # Small bounded async backoff (exponential, capped at 1s)
        backoff_delay = min(0.5 * (2**retry_count), 1.0)
        await asyncio.sleep(backoff_delay)

        # Process left and right sub-batches concurrently, then concatenate in order
        left_task = self._embed_batch_with_retry(
            client, left_texts, max_retries, min_sub_size, retry_count=retry_count + 1, config=config
        )
        right_task = self._embed_batch_with_retry(
            client, right_texts, max_retries, min_sub_size, retry_count=retry_count + 1, config=config
        )

        try:
            left_result, right_result = await asyncio.gather(left_task, right_task)
            return left_result + right_result  # left+right concatenation preserves order
        except Exception:
            # Fallback: sequential if gather fails
            logger.warning("Parallel overflow retry failed, falling back to sequential")
            left_embeddings = await self._embed_batch_with_retry(
                client, left_texts, max_retries, min_sub_size, retry_count=retry_count + 1, config=config
            )
            right_embeddings = await self._embed_batch_with_retry(
                client, right_texts, max_retries, min_sub_size, retry_count=retry_count + 1, config=config
            )
            return left_embeddings + right_embeddings

    def _is_token_overflow_error(self, error_msg: str) -> bool:
        """
        Detect if an error message indicates a token overflow from llama.cpp.

        Args:
            error_msg: The error message string

        Returns:
            True if this is a token overflow error, False otherwise
        """
        error_lower = error_msg.lower()

        # Check for common llama.cpp token overflow patterns
        # Pattern 1: "input (X tokens) is too large" - typical llama.cpp error
        if "input (" in error_lower and "tokens) is too large" in error_lower:
            return True

        # Pattern 2: "too large to process" with "current batch size" - OpenAI mode error
        if (
            "too large to process" in error_lower
            and "current batch size" in error_lower
        ):
            return True

        # Pattern 3: "token limit exceeded"
        if "token limit exceeded" in error_lower:
            return True

        # Pattern 4: "batch size too small"
        if "batch size too small" in error_lower:
            return True

        return False

    async def close(self) -> None:
        """Close the persistent HTTP client and release connection pool resources.

        Idempotent — safe to call multiple times or if __init__ failed before
        client creation.
        """
        client = getattr(self, "_client", None)
        if client is not None and not client.is_closed:
            await client.aclose()
