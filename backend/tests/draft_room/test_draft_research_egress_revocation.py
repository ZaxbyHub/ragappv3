"""Mid-compile Draft Room retrieval egress-policy revocation (issue #1443)."""

import os
import sys
from datetime import datetime, timezone
from unittest.mock import patch

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TEST_DIR)
sys.path.insert(0, os.path.join(_TEST_DIR, ".."))

from test_rag_engine import FakeMemoryStore  # noqa: E402

from app.config import settings  # noqa: E402
from app.services import draft_research  # noqa: E402
from app.services.draft_pipeline import CompileFailure, run_compile  # noqa: E402
from app.services.draft_provider_policy import ProviderPolicyError  # noqa: E402
from app.services.rag_engine import RAGEngine  # noqa: E402
from draft_room import (
    test_draft_research_egress_allowlist as egress_tests,  # noqa: E402
)
from draft_room.test_draft_pipeline import (  # noqa: E402
    FakeClock,
    FakeModel,
    PipelineDeps,
    PipelineTestBase,
    happy_responses,
    sha256_text,
)
from draft_room.test_draft_research_egress_allowlist import (  # noqa: E402
    AUX_ORIGIN,
    CHAT_ORIGIN,
    EMBED_ORIGIN,
    RERANK_ORIGIN,
    AuxLLMSpy,
    EmbeddingSpy,
    EngineVectorStore,
    NoEvidenceAdapter,
    RerankerSpy,
)


class RevokingEmbeddingSpy(EmbeddingSpy):
    """Revoke embedding access as the first allowed request enters the spy."""

    def __init__(self, embeddings_url: str) -> None:
        super().__init__(embeddings_url)
        self.revoke_after_first_call = False
        self.calls_after_revocation: list[str] = []

    def _record(self, text: str) -> None:
        if EMBED_ORIGIN not in settings.draft_allowed_model_origins:
            self.calls_after_revocation.append(text)
        self.embed_calls.append(text)
        if self.revoke_after_first_call:
            self.revoke_after_first_call = False
            settings.draft_allowed_model_origins = [CHAT_ORIGIN, AUX_ORIGIN]

    async def embed_single(self, text: str):
        self._record(text)
        return [0.1, 0.2]

    async def embed_passage(self, text: str):
        self._record(text)
        return [0.1, 0.2]


class DeniedRerankerSpy(RerankerSpy):
    """Deny inside rerank exactly as the per-batch authorize does.

    Simulates a mid-operation allowlist revocation that ONLY the rerank's own
    request-time authorize observes: the settings allowlist itself stays
    intact, so no later retrieval gate can produce this denial — propagation
    through ``_execute_retrieval``'s outer handler is the only path that can
    settle the compile with the policy code.
    """

    async def rerank(self, *, query, chunks, top_n=None):
        raise ProviderPolicyError(
            "simulated mid-operation revocation at the rerank POST",
            code="provider_origin_not_allowed",
        )


class SplitOutcomeEmbeddingSpy(EmbeddingSpy):
    """Transformed-variant embeds deny policy; the original fails permanently.

    The step-back variant's text is the aux spy's reply (it carries the
    marker below); the original variant's manuscript-derived text never
    does. EVERY attempt fails the original NON-transiently while the
    transformed variant denies, so the facet-level retry
    (draft_research._retrieve_facet catches bare ``Exception``) repeats the
    same shape and can never rescue the denial into position 0 — the gather
    scan is the only path that can surface it.
    """

    STEP_BACK_MARKER = "rewritten"

    def __init__(self, embeddings_url: str) -> None:
        super().__init__(embeddings_url)

    async def embed_single(self, text: str):
        self.embed_calls.append(text)
        if self.STEP_BACK_MARKER in text:
            raise ProviderPolicyError(
                "simulated mid-operation revocation on the rewrite variant",
                code="provider_origin_not_allowed",
            )
        raise ValueError("simulated permanent original-variant embed failure")

    async def embed_passage(self, text: str):
        self.embed_calls.append(text)
        if self.STEP_BACK_MARKER in text:
            raise ProviderPolicyError(
                "simulated mid-operation revocation on the rewrite variant",
                code="provider_origin_not_allowed",
            )
        raise ValueError("simulated permanent original-variant embed failure")


class TestDraftResearchEgressRevocation(PipelineTestBase):
    """Exercise revocation after the entry gate and before the next retrieval."""

    def setUp(self):
        super().setUp()
        for name, value in (
            ("draft_room_enabled", True),
            ("chat_model", "offline-check-chat-model"),
            ("instant_chat_url", "http://127.0.0.1:11434"),
            ("query_transformation_enabled", False),
            ("kms_enabled", True),
        ):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_midjob_revocation_fails_compile_closed(self):
        manuscript = (
            "The internal review window for charter amendments is thirty days. "
            "The charter was adopted in 2019 after public consultation."
        )
        self.conn.execute(
            "UPDATE draft_inputs SET parsed_text = ?, parsed_text_sha256 = ?, "
            "parsed_char_count = ? WHERE id = ?",
            (
                manuscript,
                sha256_text(manuscript),
                len(manuscript),
                self.input_id,
            ),
        )
        self.conn.commit()

        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = RevokingEmbeddingSpy(EMBED_ORIGIN)
        engine = RAGEngine(
            embedding_service=embed_spy,
            vector_store=EngineVectorStore([]),
            llm_client=aux_spy,
            wiki_retrieval=NoEvidenceAdapter(),
            kms_retrieval=NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = False
        allowlist_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN],
        )
        allowlist_patch.start()
        self.addCleanup(allowlist_patch.stop)
        embed_spy.revoke_after_first_call = True
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

        propagated: list[ProviderPolicyError] = []
        original_retrieve_facet = draft_research._retrieve_facet

        async def record_policy_propagation(*args, **kwargs):
            try:
                return await original_retrieve_facet(*args, **kwargs)
            except ProviderPolicyError as exc:
                propagated.append(exc)
                raise

        with patch.object(draft_research, "_retrieve_facet", record_policy_propagation):
            with self.assertRaises(CompileFailure) as caught:
                await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)

        self.assertEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertEqual(len(propagated), 1)
        self.assertEqual(propagated[0].code, "provider_origin_not_allowed")
        self.assertGreaterEqual(len(embed_spy.embed_calls), 1)
        self.assertEqual(settings.draft_allowed_model_origins, [CHAT_ORIGIN, AUX_ORIGIN])
        self.assertEqual(embed_spy.calls_after_revocation, [])

    async def _seed_manuscript(self) -> None:
        manuscript = (
            "The internal review window for charter amendments is thirty days. "
            "The charter was adopted in 2019 after public consultation."
        )
        self.conn.execute(
            "UPDATE draft_inputs SET parsed_text = ?, parsed_text_sha256 = ?, "
            "parsed_char_count = ? WHERE id = ?",
            (
                manuscript,
                sha256_text(manuscript),
                len(manuscript),
                self.input_id,
            ),
        )
        self.conn.commit()

    async def test_reranker_midjob_revocation_fails_compile_closed(self):
        """A rerank denial AFTER the seam gate must settle the policy code.

        The retrieval seam's gate authorizes the reranker origin at entry;
        the rerank's own request-time authorize then denies mid-rerank (the
        spy raises exactly what reranking.py's per-batch authorize raises on
        a mid-operation revocation, while the settings allowlist stays
        intact so no later gate can produce this denial). RED before the
        outer handler fix: the rerank block's re-raise was swallowed by
        ``except Exception`` in ``_execute_retrieval``, the search degraded
        to partial results, and the compile SUCCEEDED without the policy
        code. GREEN after the fix: the compile fails closed with
        ``provider_origin_not_allowed`` and the denied reranker records no
        calls.
        """
        await self._seed_manuscript()
        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = EmbeddingSpy(EMBED_ORIGIN)
        reranker_spy = DeniedRerankerSpy(RERANK_ORIGIN)
        engine = RAGEngine(
            embedding_service=embed_spy,
            vector_store=EngineVectorStore(
                [egress_tests.TestResearchEgressAllowlist._doc_chunk(self)]
            ),
            llm_client=aux_spy,
            reranking_service=reranker_spy,
            wiki_retrieval=NoEvidenceAdapter(),
            kms_retrieval=NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = True
        allowlist_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN, RERANK_ORIGIN],
        )
        allowlist_patch.start()
        self.addCleanup(allowlist_patch.stop)
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

        with self.assertRaises(CompileFailure) as caught:
            await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)

        self.assertEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertEqual(
            reranker_spy.calls,
            [],
            "the denied reranker must record zero rerank calls",
        )
        self.assertGreaterEqual(len(embed_spy.embed_calls), 1)

    async def test_gather_policy_denial_survives_original_variant_failure(self):
        """A policy denial must not be masked by a coincident original failure.

        Query transformation produces ``[original, step_back, ...]`` variants;
        the original variant's embed fails NON-transiently and a transformed
        variant's embed raises the policy denial in the same gather. RED
        before the gather-scan fix: the result loop raised
        ``RAGEngineError`` on the original variant before inspecting the
        denial, so the compile settled a non-policy code (non-transient, so
        no retry can rescue it). GREEN after the fix: the compile settles
        ``provider_origin_not_allowed``.
        """
        await self._seed_manuscript()
        transform_patch = patch.object(settings, "query_transformation_enabled", True)
        transform_patch.start()
        self.addCleanup(transform_patch.stop)

        aux_spy = AuxLLMSpy(AUX_ORIGIN)
        embed_spy = SplitOutcomeEmbeddingSpy(EMBED_ORIGIN)
        engine = RAGEngine(
            embedding_service=embed_spy,
            vector_store=EngineVectorStore([]),
            llm_client=aux_spy,
            wiki_retrieval=NoEvidenceAdapter(),
            kms_retrieval=NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = False
        allowlist_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN],
        )
        allowlist_patch.start()
        self.addCleanup(allowlist_patch.stop)
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

        with self.assertRaises(CompileFailure) as caught:
            await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)

        self.assertEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertGreaterEqual(
            len(embed_spy.embed_calls),
            2,
            "the gather must have attempted the original and a transformed variant",
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
