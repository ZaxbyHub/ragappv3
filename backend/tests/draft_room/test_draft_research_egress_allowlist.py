"""Draft Room retrieval-seam provider-origin egress gate (issue #1443).

Contract under test: the Draft Room provider-origin allowlist
(``app.services.draft_provider_policy.assert_provider_allowed``, driven by
``settings.draft_allowed_model_origins`` and
``settings.draft_sensitive_allowed_model_origins``) governs EVERY outbound
provider call of a compile, including the retrieval seam. The research stage
(``_stage_research``) and the Fact-stage claim-audit retrieval
(``_claim_retrieval_audit``) drive the REAL bound ``RAGEngine.retrieve_sources``,
whose query-rewrite (aux) LLM, embedding service and (when configured) remote
reranker each receive manuscript-derived text.

Per the renumbered acceptance table (CHECK_WRONG amendment wave): AC1 denies an
unallowlisted aux query-rewrite LLM in the ordinary tier; AC2 denies the same
origin for a sensitive compile via ``draft_sensitive_allowed_model_origins``;
AC3 denies an unallowlisted embedding endpoint; AC4 is the approved-destination
positive control (allowed retrieval results must actually FLOW into the
research evidence snapshot); AC5 is the chat-contract preserving check and
lives in the existing contract files, not here; AC6 denies the claim-audit
retrieval seam; AC7 denies a configured remote reranker; AC8 denies a
serving-generation identity origin that production embedding semantics can
egress to while the live origin stays allowlisted.

Each DISCRIMINATING check injects a recording spy for one provider whose
loopback origin is NOT on the applicable allowlist and asserts BOTH (a) the
denied provider records ZERO calls (or zero embedded texts) and (b) the compile
(or the claim-audit call) settles with the provider-policy failure code
``provider_origin_not_allowed``.

Authored for the issue #1443 acceptance workflow: the DISCRIMINATING checks are
RED at the trace base commit 3b20c833 (where the retrieval seam is ungated and
the denied spies record calls) and GREEN once the retrieval seam enforces the
allowlist; AC4 and AC5 are PRESERVING and GREEN at both ends. Assertions are
phrased so this same file is a valid gate before and after the fix.

Offline by construction: every provider is an in-process spy on a loopback
origin, nothing touches the network, and the harness fixture enables
``ALLOW_LOCAL_SERVICES=1`` so the real loopback SSRF gate beneath the real
allowlist enforcement passes without DNS.
"""

import os
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from test_rag_engine import FakeMemoryStore, FakeVectorStore  # noqa: E402

from app.config import settings  # noqa: E402
from app.services.draft_pipeline import (  # noqa: E402
    CompileFailure,
    _build_context,
    _CompileRun,
    run_compile,
)
from app.services.draft_prompts import FactClaim  # noqa: E402
from app.services.draft_store import DraftStore  # noqa: E402
from app.services.embeddings import (  # noqa: E402
    _EmbeddingRequestConfig,
    _pinned_request_config,
)
from app.services.rag_engine import RAGEngine  # noqa: E402
from draft_room import test_draft_pipeline as tdp  # noqa: E402

#: The harness chat origin (tdp.PROVIDER_URL); allowlisted in every scenario so
#: the compile's chat model-call seam never denies and cannot mask the seam
#: under test.
CHAT_ORIGIN = "http://127.0.0.1:11434"
#: Query-rewrite (aux) LLM origin; the DENIED provider of AC1 and AC2.
AUX_ORIGIN = "http://127.0.0.1:11501"
#: Live embedding endpoint origin; DENIED in AC3 and AC6, ALLOWED in AC8.
EMBED_ORIGIN = "http://127.0.0.1:11502"
#: Remote reranker origin; the DENIED provider of AC7.
RERANK_ORIGIN = "http://127.0.0.1:11503"
#: Serving-generation identity origin; the DENIED provider of AC8 (the live
#: embedding origin above stays allowlisted in that scenario).
IDENTITY_ORIGIN = "http://127.0.0.1:11504"

#: The stable failure code every provider-policy denial must settle with.
PROVIDER_POLICY_CODE = "provider_origin_not_allowed"


class AuxLLMSpy:
    """Stands in for the query-rewrite (aux) LLM client of one origin."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.calls: list = []

    async def chat_completion(self, messages, **kwargs):
        self.calls.append({"n_messages": len(messages)})
        # A short non-empty reply; query transformation may parse or discard it,
        # but the RECORDED CALL is the egress evidence these checks assert on.
        return "rewritten query"


class EmbeddingSpy:
    """Stands in for the embedding service of one endpoint origin.

    Mirrors the production capture seam (embeddings.py): the gate captures
    this config and pins it on the request ContextVar. The embed methods
    deliberately do NOT authorize the pinned URL themselves — the ENTRY gate
    is the seam these checks discriminate, and a spy-side authorize would let
    a regression that drops the origin from the gate's origin set still pass
    on the spy's own denial. Per-POST authorize coverage lives in the
    real-service destination-binding tests.
    """

    def __init__(self, embeddings_url: str) -> None:
        self._embeddings_url = embeddings_url
        self.embed_calls: list = []

    async def capture_request_config(self):
        # The single resolution surface the gate consults: this spy has no
        # serving identity, so only the live endpoint is reachable.
        return _EmbeddingRequestConfig(
            url=self._embeddings_url,
            mode="ollama",
            ollama_style=None,
            model="offline-spy-model",
            doc_prefix="",
            query_prefix="",
        )

    async def embed_single(self, text: str):
        self.embed_calls.append(text)
        return [0.1, 0.2]

    async def embed_passage(self, text: str):
        self.embed_calls.append(text)
        return [0.1, 0.2]


class ServingIdentityEmbeddingSpy:
    """Production-shaped embedding spy with a serving-generation identity.

    Mirrors EmbeddingService.embed_single / embed_passage (embeddings.py
    serving-identity path): while a staged rebuild is open, every embed call is
    pinned to the OLD generation's endpoint URL; otherwise it targets the live
    resolved endpoint. Records (url_used, text) per embed call and exposes the
    same capture seam the gate must judge: ``capture_request_config()`` returns
    the config whose URL is exactly the endpoint the embed methods target right
    now (the identity URL while an identity is active, the live URL otherwise).
    Like EmbeddingSpy, the embed methods do not authorize the pinned URL —
    the entry gate must be the discriminator here.
    """

    def __init__(self, live_url: str, identity_url: str) -> None:
        self._live_url = live_url
        # Non-empty means a serving identity is ACTIVE for this service.
        self._identity_url = identity_url
        self.embed_calls: list = []

    async def capture_request_config(self):
        url = self._identity_url or self._live_url
        return _EmbeddingRequestConfig(
            url=url,
            mode="ollama",
            ollama_style=None,
            model="offline-spy-model",
            doc_prefix="",
            query_prefix="",
        )

    async def embed_single(self, text: str):
        url_used = self._identity_url or self._live_url
        self.embed_calls.append((url_used, text))
        return [0.1, 0.2]

    async def embed_passage(self, text: str):
        url_used = self._identity_url or self._live_url
        self.embed_calls.append((url_used, text))
        return [0.1, 0.2]


class RerankerSpy:
    """Stands in for a remote reranking service of one endpoint origin."""

    def __init__(self, reranker_url: str) -> None:
        self.reranker_url = reranker_url
        self.calls: list = []

    async def rerank(self, *, query, chunks, top_n=None):
        self.calls.append({"query": query, "n_chunks": len(chunks)})
        # Shape returned to rag_engine: (reranked_chunks, success).
        return (list(chunks), True)


class EngineVectorStore(FakeVectorStore):
    """Shared fake store plus the async chunk fetch the real store exposes.

    ``filter_relevant``'s window expansion awaits
    ``vector_store.get_chunks_by_uid(...)``; the shared fake's synchronous
    return would raise ``object list can't be used in 'await' expression`` the
    moment non-empty results reach window expansion, so the engine-facing
    scenarios need the async shape.
    """

    async def get_chunks_by_uid(self, chunk_uids):
        # No adjacent chunks in the fake index: window expansion degrades to
        # no neighbors, exactly the offline semantics these checks need.
        return []


class NoEvidenceAdapter:
    """Wiki/KMS retrieval adapter stand-in that succeeds with zero evidence.

    ``retrieve_sources`` requests all three source kinds; with the wiki/kms
    adapters unbound the engine records those kinds as failed and research
    would settle the ``retrieval_partial`` blocker BEFORE the evidence
    snapshot runs. Binding succeeding-but-empty adapters mirrors the harness's
    all-kinds-success retrieval shape so the scenarios isolate the provider
    seam instead of the adapter topology.
    """

    def retrieve(self, query: str, vault_id: int):
        return []


class TestResearchEgressAllowlist(tdp.PipelineTestBase):
    """Issue #1443 acceptance checks, option A (gate the retrieval seam).

    Every scenario drives the harness of ``draft_room.test_draft_pipeline``
    (real temp SQLite, real compile job row, real provider-policy settings
    enforcement against loopback origins) with ``deps.retrieve_sources`` bound
    to the REAL ``RAGEngine.retrieve_sources`` whose providers are recording
    spies. ``FakeRetriever``-style doubles must not substitute for the engine
    here: they bypass the very seam the gate must protect.
    """

    def setUp(self):
        super().setUp()
        # Aux-lane wiring (rag_engine.py aux_llm_client / instant_client):
        # with no instant override configured the lane resolves to
        # ``engine.llm_client`` whenever the Thinking pair is complete. Pin a
        # model name so the aux spy receives the query-rewrite call in every
        # environment the checks run in.
        pin_model = patch.object(settings, "chat_model", "offline-check-chat-model")
        pin_model.start()
        self.addCleanup(pin_model.stop)
        # The aux query-rewrite call is a discriminating egress; keep the
        # default-on transformation pinned regardless of local overrides.
        pin_transform = patch.object(settings, "query_transformation_enabled", True)
        pin_transform.start()
        self.addCleanup(pin_transform.stop)
        # The engine binds succeeding-but-empty wiki/kms adapters (see
        # NoEvidenceAdapter); the kms branch additionally gates on the setting.
        pin_kms = patch.object(settings, "kms_enabled", True)
        pin_kms.start()
        self.addCleanup(pin_kms.stop)

    # -- scenario helpers ---------------------------------------------------

    def _engine(self, *, aux_spy, embed_spy, reranker_spy=None, vector_results=()):
        """Build the engine-under-test with spy providers and no network.

        The embedding spy is injected AT CONSTRUCTION: a default
        ``EmbeddingService()`` would resolve (and DNS-validate) the configured
        embedding endpoint, which no offline check may do.
        """
        engine = RAGEngine(
            embedding_service=embed_spy,
            vector_store=EngineVectorStore(list(vector_results)),
            llm_client=aux_spy,
            reranking_service=reranker_spy,
            wiki_retrieval=NoEvidenceAdapter(),
            kms_retrieval=NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        # Reranking runs only when enabled AND a service is bound AND the
        # vector search returned candidates (rag_engine rerank guard); the
        # reranker scenario enables it, all others force it off.
        engine.reranking_enabled = reranker_spy is not None
        return engine

    def _allow_origins(self, ordinary, sensitive=None):
        """Override the harness allowlist for one scenario.

        ``ordinary`` replaces ``draft_allowed_model_origins``; ``sensitive``,
        when given, replaces ``draft_sensitive_allowed_model_origins``.
        """
        ordinary_patch = patch.object(
            settings, "draft_allowed_model_origins", list(ordinary)
        )
        ordinary_patch.start()
        self.addCleanup(ordinary_patch.stop)
        if sensitive is not None:
            sensitive_patch = patch.object(
                settings, "draft_sensitive_allowed_model_origins", list(sensitive)
            )
            sensitive_patch.start()
            self.addCleanup(sensitive_patch.stop)

    async def _compile_with(self, engine):
        """Run the real compile; return the settled CompileFailure or None.

        Any non-CompileFailure exception propagates: only the provider-policy
        settlement contract is under judgment here, and an unexpected crash is
        a broken scenario, not a verdict.
        """
        deps = tdp.PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=tdp.FakeModel(tdp.happy_responses()),
            now=tdp.FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )
        try:
            await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)
        except CompileFailure as failure:
            return failure
        return None

    def _doc_chunk(self):
        """One vector-store row shaped like the harness DOC_SOURCE evidence.

        ``file_id`` is a STRING: that is the shape real store results carry
        (and every engine fake in this suite uses), and the window-expansion
        grouping keys on it. The seeded files row (id 4242, file_hash equal to
        the passage hash) lets the evidence freshness re-resolution accept it.
        """
        return {
            "text": tdp.EVIDENCE_PASSAGE,
            "file_id": str(tdp.DOC_SOURCE.file_id),
            "metadata": {
                "source_file": tdp.EVIDENCE_TITLE,
                "raw_text": tdp.EVIDENCE_PASSAGE,
                "chunk_uid": tdp.DOC_SOURCE.chunk_uid,
                "chunk_index": 1,
                "processed_at": tdp.DOC_SOURCE.updated_at,
            },
            "score": tdp.DOC_SOURCE.score,
            "_distance": 0.29,
            "vault_id": tdp.VAULT_ID,
        }

    def _make_tier_sensitive(self):
        """Move the harness draft into the sensitive tier before compiling.

        CompileContext.sensitive flows from ``draft.tier`` (read fresh from the
        store at context build), so the row update is the tier selection.
        """
        self.conn.execute(
            "UPDATE drafts SET tier = 'sensitive' WHERE id = ?", (self.draft_id,)
        )
        self.conn.commit()

    def _assert_denied(self, spy_calls, provider):
        """Shared dual assertion for a denied provider.

        (a) the denied provider's spy recorded ZERO calls; (b) the compile
        settled with the provider-policy failure code. Asserting (a) alone is
        insufficient: the research runner converts retrieval failures into
        exhausted evidence, so only the pair proves fail-closed denial.
        """
        self.assertEqual(
            spy_calls,
            [],
            f"denied {provider} must record zero calls; recorded: {spy_calls!r}",
        )

    def _assert_policy_failure(self, failure):
        self.assertIsNotNone(
            failure,
            "compile must settle with the provider-policy failure code; "
            "got success instead (denial missing)",
        )
        self.assertEqual(
            failure.code,
            PROVIDER_POLICY_CODE,
            f"expected provider-policy failure code {PROVIDER_POLICY_CODE!r}, "
            f"got {failure.code!r}",
        )

    # -- AC1: research denies an unallowlisted aux query-rewrite LLM --------

    async def test_research_denies_unallowlisted_aux_client(self):
        """AC1 (ordinary tier): aux origin absent from the allowlist.

        RED at base: the ungated research retrieval sends the manuscript facet
        to the denied aux spy and no provider-policy failure is raised. GREEN
        once the seam enforces the allowlist: zero aux calls, policy failure.
        """
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        engine = self._engine(aux_spy=aux_spy, embed_spy=embed_spy)
        # Chat + embedding allowed; the aux origin is NOT.
        self._allow_origins(ordinary=[CHAT_ORIGIN, EMBED_ORIGIN])
        failure = await self._compile_with(engine)
        self._assert_denied(aux_spy.calls, "aux query-rewrite LLM")
        self._assert_policy_failure(failure)

    # -- AC2: same denial under the sensitive tier --------------------------

    async def test_research_denies_unallowlisted_aux_client_sensitive(self):
        """AC2 (sensitive tier): origin allowed ordinarily, denied sensibly.

        The aux origin IS on ``draft_allowed_model_origins`` but ABSENT from
        ``draft_sensitive_allowed_model_origins``, so the sensitive compile
        must deny it. RED at base (the tier is ignored on the retrieval seam);
        GREEN once the seam enforces the TIER-APPLICABLE allowlist.
        """
        self._make_tier_sensitive()
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        engine = self._engine(aux_spy=aux_spy, embed_spy=embed_spy)
        # Ordinary tier would allow all three; the sensitive tier must NOT
        # allow the aux origin. Chat + embedding stay allowed so the aux
        # denial is the only policy violation in the scenario.
        self._allow_origins(
            ordinary=[CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN],
            sensitive=[CHAT_ORIGIN, EMBED_ORIGIN],
        )
        failure = await self._compile_with(engine)
        self._assert_denied(aux_spy.calls, "aux query-rewrite LLM")
        self._assert_policy_failure(failure)

    # -- AC3: research denies an unallowlisted embedding endpoint -----------

    async def test_research_denies_unallowlisted_embedding_service(self):
        """AC3 (ordinary tier): embedding origin absent from the allowlist.

        Embedding is required for retrieval, so no skip variant exists: the
        compile must fail closed with zero embedding calls. RED at base (the
        ungated seam embeds the manuscript facet against the denied endpoint);
        GREEN once the seam enforces the allowlist.
        """
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        engine = self._engine(aux_spy=aux_spy, embed_spy=embed_spy)
        # Chat + aux allowed; the embedding origin is NOT.
        self._allow_origins(ordinary=[CHAT_ORIGIN, AUX_ORIGIN])
        failure = await self._compile_with(engine)
        self._assert_denied(embed_spy.embed_calls, "embedding service")
        self._assert_policy_failure(failure)

    # -- AC4: approved-destination positive control --------------------------

    async def test_research_allows_allowlisted_destinations(self):
        """AC4 (PRESERVING): allowed destinations are reached AND flow through.

        With the aux and embedding origins ON the allowlist and reranking
        disabled, the gate must be a selective filter, not a blanket retrieval
        shutdown: both spies record calls, the retrieved document flows into
        the research evidence snapshot, and no provider-policy failure occurs.
        The flow assertion is what kills the wrapper that swallows results: a
        gated wrapper returning None instead of the delegate's result would
        settle research exhausted with NO document evidence row. GREEN at
        base, must stay GREEN after the fix.
        """
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        engine = self._engine(
            aux_spy=aux_spy, embed_spy=embed_spy, vector_results=[self._doc_chunk()]
        )
        self._allow_origins(ordinary=[CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN])
        failure = await self._compile_with(engine)
        self.assertGreaterEqual(
            len(aux_spy.calls),
            1,
            "allowed aux query-rewrite LLM must still be called",
        )
        self.assertGreaterEqual(
            len(embed_spy.embed_calls),
            1,
            "allowed embedding service must still be called",
        )
        # Positive result-flow control: the retrieval result the gate let
        # through must reach the research stage's immutable evidence snapshot
        # (same DOC_SOURCE evidence path the harness asserts on).
        rows = self.conn.execute(
            "SELECT label, source_kind, passage FROM draft_evidence "
            "WHERE job_id = ? ORDER BY id",
            (self.job_id,),
        ).fetchall()
        flowed = [
            row
            for row in rows
            if row["source_kind"] == "document"
            and row["passage"] == tdp.EVIDENCE_PASSAGE
        ]
        self.assertTrue(
            flowed,
            "allowed retrieval must flow into the research evidence snapshot; "
            f"snapshot rows: {[tuple(row) for row in rows]!r}",
        )
        self.assertIsNone(
            failure,
            f"allowed destinations must compile without failure; got {failure!r}",
        )

    # -- AC6: Fact-stage claim-audit retrieval denial -----------------------

    async def test_claim_audit_denies_unallowlisted_origin(self):
        """AC6: the claim-audit retrieval seam enforces the allowlist too.

        Drives the real ``_CompileRun._claim_retrieval_audit`` (constructed
        exactly as ``run_compile`` builds it: real context, real budget, real
        bound engine retrieval) with the embedding origin denied and chat +
        aux allowed. RED at base (the audit embeds the claim proposition
        against the denied endpoint); GREEN once the audit seam enforces the
        allowlist: zero embedding calls, policy failure.
        """
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        engine = self._engine(aux_spy=aux_spy, embed_spy=embed_spy)
        # Chat + aux allowed; the embedding origin is NOT.
        self._allow_origins(ordinary=[CHAT_ORIGIN, AUX_ORIGIN])
        clock = tdp.FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc))
        deps = tdp.PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=tdp.FakeModel(tdp.happy_responses()),
            now=clock,
        )

        def _context():
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT draft_id, created_by FROM draft_jobs WHERE id = ?",
                    (self.job_id,),
                ).fetchone()
                job = DraftStore(conn).get_job(
                    draft_id=int(row[0]), owner_id=int(row[1]), job_id=self.job_id
                )
                return _build_context(conn, job, clock.start)

        ctx = _context()
        run = _CompileRun(pool=self.pool, deps=deps, ctx=ctx)
        claim = FactClaim(
            claim_id="c1",
            claim_type="factual",
            proposition="The review window is 30 days",
            status="supported",
            evidence_labels=["S1"],
        )
        failure = None
        try:
            await run._claim_retrieval_audit(claim)
        except CompileFailure as caught:
            failure = caught
        self._assert_denied(embed_spy.embed_calls, "embedding service")
        self._assert_policy_failure(failure)

    # -- AC7: remote reranker denial -----------------------------------------

    async def test_research_denies_unallowlisted_remote_reranker(self):
        """AC7: a configured remote reranker outside the allowlist is denied.

        The vector store returns NON-EMPTY results so the rerank path actually
        runs (reranking enabled, reranking service bound, candidates present).
        RED at base (the ungated seam posts the query text to the denied
        reranker origin); GREEN once the seam enforces the allowlist: zero
        reranker calls, policy failure.
        """
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        reranker_spy = RerankerSpy(RERANK_ORIGIN)
        engine = self._engine(
            aux_spy=aux_spy,
            embed_spy=embed_spy,
            reranker_spy=reranker_spy,
            vector_results=[self._doc_chunk()],
        )
        # Chat + aux + embedding allowed; the reranker origin is NOT.
        self._allow_origins(ordinary=[CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN])
        failure = await self._compile_with(engine)
        self._assert_denied(reranker_spy.calls, "remote reranker")
        self._assert_policy_failure(failure)

    # -- AC8: serving-generation identity denial -----------------------------

    async def test_research_denies_unallowlisted_serving_identity_url(self):
        """AC8: a serving-identity egress origin outside the allowlist is denied.

        Production-shaped scenario mirroring the EmbeddingService
        serving-identity path: while a staged rebuild is open, every embed call
        is pinned to the OLD generation's endpoint, so the origin allowlist
        must judge the identity URL too, not only the live one. The live
        embedding origin IS allowlisted; the serving-identity origin is NOT.
        RED at base (the ungated seam embeds the manuscript facet under the
        denied identity URL; that recorded call is the RED evidence); GREEN
        once the gate covers every effective egress URL: zero texts recorded
        under the identity URL and the provider-policy failure code.
        """
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        identity_spy = ServingIdentityEmbeddingSpy(
            live_url=EMBED_ORIGIN, identity_url=IDENTITY_ORIGIN
        )
        engine = self._engine(aux_spy=aux_spy, embed_spy=identity_spy)
        # Chat + aux + LIVE embedding origin allowed; the serving-identity
        # origin is NOT, and it is the origin the embeds actually target while
        # the identity is active.
        self._allow_origins(ordinary=[CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN])
        failure = await self._compile_with(engine)
        identity_texts = [
            text
            for url_used, text in identity_spy.embed_calls
            if url_used == IDENTITY_ORIGIN
        ]
        self.assertEqual(
            identity_texts,
            [],
            "denied serving-identity origin must record zero embedded texts; "
            f"recorded: {identity_texts!r}",
        )
        self._assert_policy_failure(failure)


if __name__ == "__main__":
    unittest.main()
