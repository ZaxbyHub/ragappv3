"""Bounded multimodal enrichment client/service for typed artifacts (issue #461).

Provides:

- :class:`MultimodalProviderClient`: a narrow OpenAI-compatible multimodal client
  (separate from the string-only :class:`app.services.llm_client.LLMClient`) with
  ``follow_redirects=False``, ``SSRFSafeTransport``, and an exact-origin policy check
  immediately before every call.
- :class:`ArtifactEnrichmentService`: orchestrates atom-scoped enrichment — validates
  typed asset membership/root containment, enforces byte/pixel caps, builds bounded
  injection-hardened context, calls the provider, validates the untrusted response into
  a versioned derived record, persists the derived row + atom stage state, records a safe
  audit event, and returns the deterministic proxy record for vector write.

Effective authorization (checked before enqueue AND immediately before every call):
``global multimodal_enrichment_enabled AND vault opt-in AND exact-origin allowlisted AND
SSRF-safe``. Provider output is untrusted; raw evidence is never rewritten.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
from pathlib import Path
from typing import Any, Optional

import httpx

from app.config import settings
from app.services import enrichment_state as st
from app.services.artifact_store import compute_asset_rel_path, resolve_confined
from app.services.model_provider_policy import (
    ProviderPolicyError,
    assert_model_provider_allowed,
    model_provider_snapshot,
)
from app.services.multimodal_prompts import (
    ACCEPTED_RASTER_MIMES,
    DerivedError,
    build_artifact_context,
    build_image_content_part,
    build_messages,
    build_user_prompt_text,
    parse_derived_response,
)
from app.services.security_audit import record_security_event
from app.services.ssrf_transport import SSRFSafeTransport
from app.services.telemetry import correlation_headers as _correlation_headers

logger = logging.getLogger(__name__)

# Stable, bounded, content-free error codes (never raw provider errors/content).
ERR_POLICY = "provider_policy_denied"
ERR_NETWORK = "provider_network_failure"
ERR_TIMEOUT = "provider_timeout"
ERR_PROVIDER_HTTP = "provider_http_error"
ERR_RATE = "provider_rate_limited"
ERR_SCHEMA = "provider_invalid_schema"
ERR_INVALID_ASSET = "invalid_asset"
ERR_ASSET_NO_BYTES = "asset_bytes_unavailable"
ERR_ASSET_OVERSIZE = "asset_oversize_pixels"

# Cap for the persisted/embedded proxy text. Must stay at or below the embedding
# service's per-text maximum (embeddings.MAX_TEXT_LENGTH=8192) so embed_batch never
# raises on a schema-compliant provider response after the stage is committed
# (F-1). Kept as a module constant so the service and its tests share one value.
_EMBED_TEXT_CAP = 8000


def _parse_bounded_bbox(bbox_json: Optional[str]) -> Optional[dict[str, Any]]:
    """Parse a stored ``bbox_json`` into a bounded canonical ``{x0,y0,x1,y1}``.

    Only finite numbers, nonnegative width/height (x1>=x0, y1>=y0), absolute coords
    <= 1e6, and EXACTLY the canonical keys are accepted (P4 contract, issue #462).
    Malformed / NaN / inf / negative / oversized / extra-key inputs => None.
    """
    if not bbox_json:
        return None
    try:
        raw = json.loads(bbox_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    if set(raw.keys()) != {"x0", "y0", "x1", "y1"}:
        return None
    parts: dict[str, float] = {}
    for key in ("x0", "y0", "x1", "y1"):
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        fv = float(val)
        if not math.isfinite(fv):
            return None
        parts[key] = fv
    if parts["x1"] < parts["x0"] or parts["y1"] < parts["y0"]:
        return None
    if any(abs(v) > 1e6 for v in parts.values()):
        return None
    return parts


class MultimodalProviderError(Exception):
    """Classified provider error with a stable code and retryability."""

    def __init__(self, code: str, *, retryable: bool, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class MultimodalProviderClient:
    """Narrow OpenAI-compatible multimodal chat client (dedicated transport)."""

    def __init__(
        self,
        *,
        base_url: str = "",
        model: str = "",
        timeout: Optional[float] = None,
        concurrency: Optional[int] = None,
        purpose: str = "enrich",
    ) -> None:
        self.base_url = base_url or settings.multimodal_chat_url
        self.model = model or settings.multimodal_model
        self.logical_mode = settings.multimodal_mode or "thinking"
        self.timeout = timeout if timeout is not None else settings.multimodal_timeout_seconds
        # None default so settings.multimodal_concurrency is actually honored when
        # the client is constructed without an explicit value (lifespan does this).
        self.concurrency = concurrency if concurrency is not None else settings.multimodal_concurrency
        # "enrich" = offline artifact enrichment (#461); "query" = query-time
        # retrieval-first VLM (#462). Selects the master switch checked in
        # _assert_policy (they share the same origin allowlist + SSRF gate).
        self.purpose = purpose
        self._client: Optional[httpx.AsyncClient] = None
        self._semaphore = asyncio.Semaphore(self.concurrency)
        # Transport rebuild on a live timeout/concurrency change (issue
        # #1249). reconfigure() runs on the settings threadpool, so it only
        # bumps _config_gen; the pool swap itself happens on the event loop
        # that serves requests (_acquire_client), which therefore never races
        # a request's lease and needs no cross-loop handoff (unlike
        # LLMClient._retire_client, issue #1246, whose reconfigure swaps the
        # pool from the caller's thread). A stale pool stays referenced as
        # _client until that swap or close(), so it is never dropped unclosed.
        self._config_gen = 0
        self._client_gen = 0
        # Requests in flight per pool; a retired pool is closed when its last
        # request ends. Event-loop-only state.
        self._inflight: dict[httpx.AsyncClient, int] = {}
        self._pending_close: set[httpx.AsyncClient] = set()
        # Strong references so a close task is not garbage-collected mid-run.
        self._close_tasks: set[asyncio.Task] = set()
        # Set by close(), cleared by an explicit start(): a request arriving
        # while (or after) close() runs must not build a pool nobody closes.
        self._closed = False

    def reconfigure(
        self,
        *,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        concurrency: Optional[int] = None,
        logical_mode: Optional[str] = None,
    ) -> None:
        """Hot-update the client in place; ``None`` leaves a field unchanged.

        URL, model and mode are read per request. A timeout or concurrency
        change marks the transport stale, so the next request rebuilds it with
        the new timeout and pool limits; a concurrency change also installs a
        new semaphore (requests already inside release the old one). Requests
        already WAITING on the old semaphore stay gated by it until they get
        in; they then run on the rebuilt pool, whose httpx limits carry the
        new concurrency, so the transient overshoot is bounded.
        """
        if base_url is not None:
            self.base_url = base_url
        if model is not None:
            self.model = model
        if logical_mode is not None:
            self.logical_mode = logical_mode
        stale = False
        if timeout is not None and timeout != self.timeout:
            self.timeout = timeout
            stale = True
        if concurrency is not None and concurrency != self.concurrency:
            self.concurrency = concurrency
            self._semaphore = asyncio.Semaphore(concurrency)
            stale = True
        if stale:
            # Bumped last: a pool built concurrently from the old values is
            # recorded under the old generation and rebuilt again.
            self._config_gen += 1

    def _assert_policy(self) -> None:
        """Re-verify the authorizing gates immediately before a provider call.

        Enforces the purpose-specific global kill switch (enrichment xor query-time
        vision) and the exact-origin allowlist + SSRF gate (sensitive tier). Checking
        the global switch here closes the race where a mid-run revocation would
        otherwise let an already-authorized asset egress after the operator disabled
        the feature — the documented invariant is that revocation stops further
        outbound calls.
        """
        # Global kill switch: re-read live settings so a flip lands even for assets
        # that cleared the service-level gate before the revocation.
        if self.purpose == "query":
            if not settings.multimodal_query_vision_enabled:
                raise MultimodalProviderError(
                    ERR_POLICY, retryable=False, message="query vision disabled"
                )
        elif not settings.multimodal_enrichment_enabled:
            raise MultimodalProviderError(
                ERR_POLICY, retryable=False, message="multimodal enrichment disabled"
            )
        allow = list(settings.multimodal_allowed_model_origins or [])
        try:
            assert_model_provider_allowed(
                self.base_url,
                sensitive=True,
                ordinary_allowlist=allow,
                sensitive_allowlist=allow,
            )
        except ProviderPolicyError as exc:
            raise MultimodalProviderError(ERR_POLICY, retryable=False, message=str(exc)) from exc

    async def start(self) -> None:
        self._closed = False
        if self._client is not None:
            return
        self._build_client()

    def _build_client(self) -> httpx.AsyncClient:
        # Generation first, values after: see reconfigure().
        self._client_gen = self._config_gen
        limits = httpx.Limits(max_connections=self.concurrency, max_keepalive_connections=self.concurrency)
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=False,
            transport=SSRFSafeTransport(transport=httpx.AsyncHTTPTransport(limits=limits)),
        )
        return self._client

    def _acquire_client(self) -> httpx.AsyncClient:
        """Return the live pool with one request lease taken on it.

        Rebuilds a pool made stale by :meth:`reconfigure` first. Synchronous
        (no await), so a retire decision always sees every lease. Pair every
        call with :meth:`_release_client` in a ``finally``.
        """
        if self._closed:
            raise MultimodalProviderError(
                ERR_NETWORK, retryable=True, message="multimodal client closed"
            )
        client = self._client
        if client is not None and self._client_gen != self._config_gen:
            self._client = None
            self._retire_client(client)
            client = None
        if client is None:
            client = self._build_client()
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

    def _retire_client(self, client: httpx.AsyncClient) -> None:
        """Close a stale pool now, or when its last request ends (event loop only)."""
        if self._inflight.get(client):
            self._pending_close.add(client)
        else:
            self._spawn_close(client)

    def _spawn_close(self, client: httpx.AsyncClient) -> None:
        task = asyncio.get_running_loop().create_task(_close_quietly(client))
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)

    async def close(self) -> None:
        """Close every pool (idempotent), including retired ones still in use.

        The client stays closed (requests raise a retryable
        ``MultimodalProviderError``) until an explicit :meth:`start`; each
        pool is detached before its close is awaited, so a request racing
        this method can neither reuse a closing pool nor leave a new one
        behind.
        """
        self._closed = True
        client, self._client = self._client, None
        while self._pending_close:
            await _close_quietly(self._pending_close.pop())
        if self._close_tasks:
            await asyncio.gather(*list(self._close_tasks), return_exceptions=True)
        if client is not None:
            await client.aclose()

    async def chat_multimodal(self, messages: list[dict[str, Any]], max_tokens: int = 1024) -> str:
        """Send a multimodal chat payload; enforce policy immediately before the call.

        Raises :class:`MultimodalProviderError` with retryable classification.
        """
        self._assert_policy()
        url = self.base_url.rstrip("/") + "/v1/chat/completions"
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "max_tokens": max_tokens,
            "temperature": 0.0,
        }
        # Structured JSON enrichment under a fixed budget: switch a hybrid
        # model's reasoning off when its family documents the control.
        from app.services.llm_client import family_no_think_template_kwargs

        no_think = family_no_think_template_kwargs(self.model)
        if no_think:
            payload["chat_template_kwargs"] = no_think
        # Enforce the per-request asset-count cap (multimodal_max_assets_per_batch).
        asset_parts = _count_image_parts(messages)
        if asset_parts > settings.multimodal_max_assets_per_batch:
            raise MultimodalProviderError(
                ERR_ASSET_OVERSIZE, retryable=False, message="too many assets per batch"
            )
        # Enforce the total payload byte cap (multimodal_max_total_payload_bytes).
        payload_bytes = json.dumps(payload).encode("utf-8")
        if len(payload_bytes) > settings.multimodal_max_total_payload_bytes:
            raise MultimodalProviderError(
                ERR_ASSET_OVERSIZE, retryable=False, message="payload exceeds total byte cap"
            )
        async with self._semaphore:
            client = self._acquire_client()
            try:
                _corr = _correlation_headers()
                if _corr:
                    resp = await client.post(
                        url, json=payload, headers=_corr
                    )
                else:
                    resp = await client.post(url, json=payload)
            except httpx.TimeoutException as exc:
                raise MultimodalProviderError(ERR_TIMEOUT, retryable=True) from exc
            except httpx.RequestError as exc:
                raise MultimodalProviderError(ERR_NETWORK, retryable=True) from exc
            finally:
                self._release_client(client)

        # Provider must not return 30x (follow_redirects=False): accept a direct
        # response only, so the payload can never hop to an un-allowlisted origin.
        if 300 <= resp.status_code < 400:
            raise MultimodalProviderError(ERR_PROVIDER_HTTP, retryable=False)
        if resp.status_code == 429 or resp.status_code >= 500:
            raise MultimodalProviderError(ERR_RATE if resp.status_code == 429 else ERR_PROVIDER_HTTP, retryable=True)
        if resp.status_code >= 400:
            raise MultimodalProviderError(ERR_PROVIDER_HTTP, retryable=False)

        try:
            body = resp.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise MultimodalProviderError(ERR_SCHEMA, retryable=False) from exc
        if not isinstance(content, str):
            raise MultimodalProviderError(ERR_SCHEMA, retryable=False)
        return content


async def _close_quietly(client: httpx.AsyncClient) -> None:
    """Best-effort close of a retired pool; a failure is logged, never raised."""
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001 — best-effort pool close
        logger.debug("Retired multimodal transport close failed: %s", type(exc).__name__)


def build_proxy_text(*, raw_evidence: str, kind: str, description: str, retrieval_aids: list[str]) -> str:
    """Deterministic proxy text: raw typed evidence + validated derived fields.

    Field order is fixed and documented (raw kind label, raw evidence, description,
    aids) so the proxy is stable and reconstructible.
    """
    parts: list[str] = []
    if kind:
        parts.append(f"[{kind}]")
    if raw_evidence and raw_evidence.strip():
        parts.append(raw_evidence.strip())
    if description and description.strip():
        parts.append(description.strip())
    for aid in retrieval_aids:
        if aid.strip():
            parts.append(aid.strip())
    return "\n".join(parts)


class ArtifactEnrichmentService:
    """Atom-scoped multimodal enrichment orchestration."""

    def __init__(
        self,
        *,
        pool=None,
        client: Optional[MultimodalProviderClient] = None,
    ) -> None:
        self.pool = pool
        self._client = client

    @property
    def client(self) -> MultimodalProviderClient:
        if self._client is None:
            self._client = MultimodalProviderClient()
        return self._client

    def _authorized(self, *, vault_id: int, file_id: int) -> tuple[bool, str]:
        """Return (authorized, reason) combining global + vault + allowlist + SSRF."""
        if not settings.multimodal_enrichment_enabled:
            return False, "global_disabled"
        if not _vault_multimodal_enabled(self.pool, vault_id):
            return False, "vault_not_opted_in"
        allow = list(settings.multimodal_allowed_model_origins or [])
        if not allow or not settings.multimodal_chat_url:
            return False, "no_allowlisted_origin"
        try:
            self.client._assert_policy()
        except MultimodalProviderError:
            return False, "policy_denied"
        return True, ""

    async def enrich_atoms(
        self,
        *,
        vault_id: int,
        file_id: int,
        generation_hash: str,
        document_title: str,
    ) -> dict[str, Any]:
        """Enrich all actionable atoms for a file/generation; return outcomes.

        Never holds a DB connection across a provider/filesystem call (short pooled
        claims only, matching the #460/no-connection-over-long-ops contract).

        Returns ``{"proxy_records": [...], "retryable": N, "in_progress": N}`` where
        ``proxy_records`` are to be written through the LanceDB path
        (add-then-delete) by the caller and ``retryable`` counts atoms whose
        provider outcome was transient (issue #513 W17: the worker schedules a
        bounded file-level retry instead of leaving the atom stranded until a
        restart). ``in_progress`` counts atoms currently owned by another
        worker; those claims are intentionally not included in ``retryable`` so
        this worker does not schedule a duplicate provider attempt. On
        permanent/policy failures the atom stage is marked accordingly and the
        base/raw proxy remains untouched.
        """
        proxy_records: list[dict[str, Any]] = []
        retryable_count = 0
        in_progress_count = 0

        # Read the ordered atom list (short claim) for neighbor context.
        atoms = await asyncio.to_thread(self._load_ordered_atoms, file_id, generation_hash)
        if not atoms:
            return {
                "proxy_records": proxy_records,
                "retryable": retryable_count,
                "in_progress": in_progress_count,
            }
        # Only atoms whose stage is actionable are enriched. This skips
        # already-succeeded atoms (fingerprint/status-based skip), so a
        # retry or re-run does not re-transmit unchanged atoms to the
        # external provider.
        actionable = await asyncio.to_thread(self._actionable_atom_pks, file_id, generation_hash)
        candidates = [a for a in atoms if a["atom_pk"] in actionable]

        tasks = [
            self._enrich_atom(
                atom=atom, vault_id=vault_id, file_id=file_id,
                generation_hash=generation_hash,
                neighbors=self._neighbors(atoms, atom),
                document_title=document_title,
            )
            for atom in candidates
            if str(atom.get("kind", "")).lower()
            in ("image", "chart", "table", "equation")
        ]
        if not tasks:
            return {
                "proxy_records": proxy_records,
                "retryable": retryable_count,
                "in_progress": in_progress_count,
            }
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, dict) and result.get("proxy_record"):
                proxy_records.append(result["proxy_record"])
            elif isinstance(result, dict) and result.get("outcome") == "retryable":
                retryable_count += 1
            elif isinstance(result, dict) and result.get("outcome") == "in_progress":
                in_progress_count += 1
            elif isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                # Issue #1249: gather(return_exceptions=True) hands back an
                # escaped task exception instead of raising it. Log it and
                # count the atom retryable so the worker schedules its bounded
                # in-run retry instead of waiting for a restart. A cancelled
                # task is left uncounted (unchanged): cancellation is a
                # shutdown/supersession signal, not a provider outcome, and
                # re-raising here would discard the proxy records of atoms
                # this run already committed SUCCEEDED.
                logger.warning(
                    "Multimodal enrichment task raised file=%s: %s",
                    file_id,
                    type(result).__name__,
                )
                retryable_count += 1
        return {
            "proxy_records": proxy_records,
            "retryable": retryable_count,
            "in_progress": in_progress_count,
        }

    def _actionable_atom_pks(self, file_id: int, generation_hash: str) -> set[int]:
        """Return atom PKs whose enrich stage is pending / retryable / re-runnable."""
        if self.pool is None:
            return set()
        with self.pool.connection() as conn:
            rows = st.list_enrichable_atoms(
                conn, file_id=file_id, generation_hash=generation_hash,
                stage=st.ENRICH_STAGE,
            )
        return {int(r["atom_pk"]) for r in rows}

    def _load_ordered_atoms(self, file_id: int, generation_hash: str) -> list[dict]:
        if self.pool is None:
            return []
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id AS atom_pk, atom_id, ordinal, kind, raw_text, page_number, "
                "bbox_json, caption, asset_id, section_path_json "
                "FROM document_atoms WHERE file_id = ? AND generation_hash = ? "
                "ORDER BY ordinal",
                (file_id, generation_hash),
            ).fetchall()
            return [dict(r) for r in rows]

    def _neighbors(self, atoms: list[dict], atom: dict, window: int = 2) -> tuple[list[dict], list[dict]]:
        idx = next((i for i, a in enumerate(atoms) if a["atom_pk"] == atom["atom_pk"]), 0)
        pre = atoms[max(0, idx - window): idx]
        post = atoms[idx + 1: idx + 1 + window]
        return pre, post

    async def _enrich_atom(
        self,
        *,
        atom: dict,
        vault_id: int,
        file_id: int,
        generation_hash: str,
        neighbors: tuple[list[dict], list[dict]],
        document_title: str,
    ) -> dict[str, Any]:
        atom_pk: int = atom["atom_pk"]
        atom_id: str = atom["atom_id"]
        kind = str(atom.get("kind", "")).lower()
        snapshot: dict[str, str] = {}

        authorized, reason = await asyncio.to_thread(
            self._authorized, vault_id=vault_id, file_id=file_id
        )
        if not authorized:
            status = (
                st.SKIPPED_POLICY
                if reason
                in ("global_disabled", "vault_not_opted_in", "no_allowlisted_origin", "policy_denied")
                else st.SKIPPED_NOT_APPLICABLE
            )
            await asyncio.to_thread(
                self._skip, atom_pk, file_id, generation_hash, status, "policy_denied"
            )
            # Audit the DENIAL too (no outbound call was made; outcome records why).
            await asyncio.to_thread(
                self._audit,
                vault_id, file_id, atom_id, atom.get("asset_id"),
                "attempted_external_transmission", {}, f"denied:{reason}",
            )
            return {}

        # Compute fingerprint (before claim; no provider call).
        input_fingerprint = st.compute_input_fingerprint(
            generation_hash=generation_hash,
            asset_sha=atom.get("asset_id"),
            neighbor_hashes=self._neighbor_hashes(neighbors),
            atom_schema_version=1,
            impl_version=settings.multimodal_impl_version,
            prompt_version=settings.multimodal_prompt_version,
            model=settings.multimodal_model,
            logical_mode=settings.multimodal_mode,
            response_schema_version=settings.multimodal_schema_version,
            max_pixels=settings.multimodal_max_pixels,
            max_asset_bytes=settings.multimodal_max_asset_bytes,
        )

        # Claim atom stage running (short claim; release before provider call).
        async with self.pool.connection_async() as conn:
            claimed = st.claim_atom_stage(
                conn, file_id=file_id, generation_hash=generation_hash, atom_pk=atom_pk,
                stage=st.ENRICH_STAGE, input_fingerprint=input_fingerprint,
                implementation_version=settings.multimodal_impl_version,
                model_id=settings.multimodal_model or None,
                prompt_id=settings.multimodal_prompt_version,
                config_id=settings.multimodal_schema_version,
            )
            conn.commit()
        if not claimed:
            # Another worker already owns this exact generation/fingerprint.
            # Do not replace its running claim or transmit the same atom twice.
            return {"atom_id": atom_id, "outcome": "in_progress"}

        try:
            raw_evidence = atom.get("raw_text") or ""
            caption = atom.get("caption")
            pre, post = neighbors
            context = build_artifact_context(
                title=document_title,
                section_path=tuple(),
                kind=kind,
                caption=caption,
                preceding_prose=tuple(p.get("raw_text", "") for p in pre if p.get("raw_text")),
                following_prose=tuple(p.get("raw_text", "") for p in post if p.get("raw_text")),
                raw_evidence=raw_evidence,
                page_number=atom.get("page_number"),
            )
            user_text = build_user_prompt_text(context)

            # Asset: validate/contain + load bytes; build separate image content part.
            image_part = await self._load_image_part(atom, vault_id, file_id, generation_hash)
            messages = build_messages(user_text, image_part)

            # Policy re-checked inside chat_multimodal immediately before the call.
            output = await self.client.chat_multimodal(messages, max_tokens=1024)
            snapshot = self._snapshot()
            derived = parse_derived_response(output, settings.multimodal_schema_version)
            description = derived["description"]
            aids = derived["retrieval_aids"]
        except MultimodalProviderError as exc:
            await asyncio.to_thread(
                self._fail,
                atom_pk,
                file_id,
                generation_hash,
                input_fingerprint,
                exc.code,
                exc.retryable,
            )
            await asyncio.to_thread(
                self._audit,
                vault_id,
                file_id,
                atom_id,
                atom.get("asset_id"),
                "attempted_external_transmission",
                snapshot,
                "failed",
            )
            return {
                "atom_id": atom_id,
                "outcome": "retryable" if exc.retryable else "failed",
                "code": exc.code,
            }
        except DerivedError:
            await asyncio.to_thread(
                self._fail, atom_pk, file_id, generation_hash, input_fingerprint, ERR_SCHEMA, False
            )
            await asyncio.to_thread(
                self._audit,
                vault_id,
                file_id,
                atom_id,
                atom.get("asset_id"),
                "attempted_external_transmission",
                snapshot,
                "failed",
            )
            return {"atom_id": atom_id, "outcome": "failed", "code": ERR_SCHEMA}
        except Exception as exc:  # noqa: BLE001 — bounded classification
            logger.warning("Multimodal enrichment unexpected error atom=%s: %s", atom_id, type(exc).__name__)
            await asyncio.to_thread(
                self._fail, atom_pk, file_id, generation_hash, input_fingerprint, ERR_NETWORK, True
            )
            return {"atom_id": atom_id, "outcome": "retryable", "code": ERR_NETWORK}

        # Persist derived + succeed (short claim). Reject stale fingerprint.
        try:
            async with self.pool.connection_async() as conn:
                ok = st.complete_atom_stage(
                    conn, file_id=file_id, generation_hash=generation_hash, atom_pk=atom_pk,
                    stage=st.ENRICH_STAGE, input_fingerprint=input_fingerprint,
                    status=st.SUCCEEDED, attempts=1,
                )
                if ok:
                    st.upsert_derived(
                        conn, file_id=file_id, generation_hash=generation_hash, atom_id=atom_id,
                        input_fingerprint=input_fingerprint, description=description,
                        retrieval_aids=aids, prompt_version=settings.multimodal_prompt_version,
                        schema_version=settings.multimodal_schema_version,
                        impl_version=settings.multimodal_impl_version,
                        provider_snapshot=snapshot,
                    )
                conn.commit()
        except Exception as exc:  # noqa: BLE001 — settle the claimed stage
            # Issue #1249: a persist failure (e.g. "database is locked") after
            # the claim must not strand the stage in RUNNING until the next
            # startup. The pool rolls back the dirty connection on release,
            # so _fail's own fresh connection does not wait on this one. If
            # _fail itself raises (the database is still unwritable), the
            # stage stays RUNNING: enrich_atoms counts the escaped exception
            # retryable and startup recovery reclaims the stage; no further
            # retry is attempted here.
            logger.warning(
                "Multimodal enrichment persist failed atom=%s: %s", atom_id, type(exc).__name__
            )
            await asyncio.to_thread(
                self._fail, atom_pk, file_id, generation_hash, input_fingerprint, ERR_NETWORK, True
            )
            # The provider call already happened: audit it like the other
            # post-transmission failure branches.
            await asyncio.to_thread(
                self._audit,
                vault_id,
                file_id,
                atom_id,
                atom.get("asset_id"),
                "attempted_external_transmission",
                snapshot,
                "failed",
            )
            return {"atom_id": atom_id, "outcome": "retryable", "code": ERR_NETWORK}

        if not ok:
            # Stale completion (issue #513 W18 / RC-11b): a newer generation
            # claimed the atom stage while this response was paused at its
            # await. Publishing ANYTHING — derived row or proxy vector — would
            # write an obsolete generation's output, so return no proxy
            # record. The stage row belongs to the newer fingerprint and is
            # left untouched for the run that owns it.
            logger.info(
                "Stale enrichment completion suppressed for atom=%s (superseded "
                "generation fingerprint); no derived row or proxy published",
                atom_id,
            )
            return {"atom_id": atom_id, "outcome": "stale"}

        await asyncio.to_thread(
            self._audit,
            vault_id,
            file_id,
            atom_id,
            atom.get("asset_id"),
            "attempted_external_transmission",
            snapshot,
            "succeeded",
        )
        raw_proxy = build_proxy_text(raw_evidence=raw_evidence, kind=kind, description=description, retrieval_aids=aids)
        # Bound the proxy text so it can never exceed the embedding service's
        # per-text cap (embeddings.MAX_TEXT_LENGTH=8192): a schema-compliant
        # provider response (20000 chars allowed) could otherwise raise
        # EmbeddingError inside _write_atom_proxies AFTER this stage is already
        # committed SUCCEEDED, leaving a permanently unrecoverable proxy-less atom
        # (F-1). Truncate to the embedding limit so the durable proxy always fits.
        proxy = raw_proxy[: _EMBED_TEXT_CAP]
        proxy_record = {
            "atom_id": atom_id,
            "atom_kind": kind,
            "asset_id": atom.get("asset_id"),
            "file_id": file_id,
            "vault_id": vault_id,
            "generation_hash": generation_hash,
            "proxy_text": proxy,
            "description": description,
            "retrieval_aids": aids,
            "status": st.SUCCEEDED,
            "fingerprint": input_fingerprint,
            # Persistent artifact presentation metadata (issue #462) so retrieval
            # can carry page_number/bbox through to the source DTO. bbox is
            # bounded/validated; never raw provider or file-path content.
            "page_number": atom.get("page_number"),
            "bbox": _parse_bounded_bbox(atom.get("bbox_json")),
        }
        return {"proxy_record": proxy_record, "atom_id": atom_id}

    async def _load_image_part(self, atom: dict, vault_id: int, file_id: int, generation_hash: str) -> dict[str, Any]:
        asset_id = atom.get("asset_id")
        if not asset_id:
            raise MultimodalProviderError(ERR_ASSET_NO_BYTES, retryable=False)
        rel = compute_asset_rel_path(file_id, generation_hash, asset_id)
        path = resolve_confined(rel, vault_id)
        if path is None or not Path(path).exists():
            raise MultimodalProviderError(ERR_INVALID_ASSET, retryable=False)
        data = await asyncio.to_thread(_read_bounded, path, settings.multimodal_max_asset_bytes)
        if data is None:
            raise MultimodalProviderError(ERR_ASSET_NO_BYTES, retryable=False)
        # MIME is derived from the image header (authoritative, and independent of
        # the asset path which carries no file extension — asset_id is an opaque
        # SHA-256 hexdigest). Non-raster is rejected before any outbound call.
        mime = _image_mime_from_peek(data)
        if mime not in ACCEPTED_RASTER_MIMES:
            raise MultimodalProviderError(ERR_INVALID_ASSET, retryable=False)
        # Enforce the decoded pixel cap (multimodal_max_pixels) so a small,
        # highly compressed file with a huge pixel surface cannot force excessive
        # provider-side decode. Dimensions are read from the header only (lazy).
        peek = _peek_image(data)
        if peek is None:
            raise MultimodalProviderError(ERR_INVALID_ASSET, retryable=False)
        dims = peek[0]
        _check_pixel_cap(dims, settings.multimodal_max_pixels)
        return build_image_content_part(mime, data, atom.get("caption"))

    def _neighbor_hashes(self, neighbors: tuple[list[dict], list[dict]]) -> tuple[str, ...]:
        h = []
        for group in neighbors:
            for a in group:
                ident = a.get("atom_id") or a.get("atom_pk")
                if ident is not None:
                    h.append(str(ident))
        return tuple(sorted(h))

    def _snapshot(self) -> dict[str, str]:
        return model_provider_snapshot(self.client)

    def _skip(self, atom_pk, file_id, generation_hash, status, reason_code) -> None:
        if self.pool is None:
            return
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO ingestion_stage_states "
                "(file_id, atom_id, generation_hash, stage, status, error_code, attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, 0)",
                (file_id, atom_pk, generation_hash, st.ENRICH_STAGE, status, reason_code),
            )
            conn.commit()

    def _fail(self, atom_pk, file_id, generation_hash, input_fingerprint, code, retryable) -> None:
        if self.pool is None:
            return
        status = st.FAILED_RETRYABLE if retryable else st.FAILED_PERMANENT
        with self.pool.connection() as conn:
            st.complete_atom_stage(
                conn, file_id=file_id, generation_hash=generation_hash, atom_pk=atom_pk,
                stage=st.ENRICH_STAGE, input_fingerprint=input_fingerprint,
                status=status, error_code=code, error_message=None, attempts=1,
            )
            conn.commit()

    def _audit(self, vault_id, file_id, atom_id, asset_id, event_type, snapshot, outcome) -> None:
        metadata = {
            "vault_id": vault_id,
            "file_id": file_id,
            "atom_id": atom_id,
            "asset_id": asset_id,
            "purpose": "artifact_enrichment",
            "prompt_version": settings.multimodal_prompt_version,
            "provider_snapshot": snapshot,
            "outcome": outcome,
        }
        if self.pool is None:
            return
        try:
            with self.pool.connection() as conn:
                record_security_event(conn, event_type=event_type, metadata=metadata)
        except Exception as exc:  # noqa: BLE001 — audit must never break enrichment
            logger.warning("Could not record multimodal audit event: %s", type(exc).__name__)


def _vault_multimodal_enabled(pool, vault_id: int) -> bool:
    if pool is None or vault_id is None:
        return False
    try:
        with pool.connection() as conn:
            row = conn.execute(
                "SELECT multimodal_provider_enabled FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
    except Exception:  # noqa: BLE001
        return False
    if row is None:
        return False
    raw = row["multimodal_provider_enabled"]
    # Multimodal enrichment sends vault artifacts to an external provider, so it
    # requires an EXPLICIT per-vault opt-in. The column is SQLite INTEGER (1/0) —
    # normalize via bool() so a stored 1 is accepted and NULL/0 are fail-closed.
    return bool(raw)


def _check_pixel_cap(dims: tuple[int, int], max_pixels: int) -> None:
    """Raise ERR_ASSET_OVERSIZE if an image's pixel surface exceeds the cap."""
    if dims[0] * dims[1] > max_pixels:
        raise MultimodalProviderError(ERR_ASSET_OVERSIZE, retryable=False)


def _count_image_parts(messages: list[dict[str, Any]]) -> int:
    """Count image content parts across the message list (per-request assets)."""
    n = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    n += 1
    return n


def _read_bounded(path: Path, cap: int) -> Optional[bytes]:
    """Read up to ``cap`` bytes; return None if the file exceeds the cap."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > cap:
        return None
    try:
        with open(path, "rb") as fh:
            return fh.read(cap)
    except OSError:
        return None


def _peek_image(data: bytes) -> Optional[tuple[tuple[int, int], str]]:
    """Return ((width, height), pil_format) by decoding only the image header (lazy).

    Pillow's ``Image.open`` reads the header without fully decoding pixel data,
    so this is cheap and does not allocate a large decompressed surface. Returns
    None if the bytes are not a decodable raster or PIL is unavailable. The PIL
    format (e.g. ``JPEG``, ``MPO``) is returned so the raster MIME can be derived
    authoritatively from the bytes rather than from an asset path that carries no
    extension.
    """
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - PIL is a hard dep but guard anyway
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            return img.size, str(img.format or "").upper()
    except Exception:  # noqa: BLE001 - truncated/corrupt/unsupported
        return None


# Map Pillow's format identifiers to accepted raster MIME types. MPO (multi-picture
# JPEG) is treated as JPEG: it is a JPEG container and is a standalone-image output
# of the #460 image path. Unmapped formats yield "" so the caller rejects them before
# any outbound call (ERR_INVALID_ASSET).
_PIL_FORMAT_TO_MIME: dict[str, str] = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "JPG": "image/jpeg",
    "MPO": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
}


def _image_mime_from_peek(data: bytes) -> str:
    peek = _peek_image(data)
    if peek is None:
        return ""
    return _PIL_FORMAT_TO_MIME.get(peek[1], "")
