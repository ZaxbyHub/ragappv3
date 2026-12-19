"""Bind Draft Room auxiliary and reranker egress to checked origins."""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TEST_DIR)
sys.path.insert(0, os.path.join(_TEST_DIR, ".."))

from test_rag_engine import FakeMemoryStore  # noqa: E402

from app.config import settings  # noqa: E402
from app.services import reranking as reranking_module  # noqa: E402
from app.services.draft_pipeline import CompileFailure, PipelineDeps, run_compile
from app.services.draft_provider_policy import (  # noqa: E402
    ProviderPolicyError,
    assert_provider_allowed,
)
from app.services.egress_guard import (  # noqa: E402
    reset_egress_authorizer,
    set_egress_authorizer,
)
from app.services.llm_client import LLMClient  # noqa: E402
from app.services.rag_engine import RAGEngine  # noqa: E402
from app.services.reranking import RerankingService  # noqa: E402
from draft_room import (
    test_draft_research_egress_allowlist as egress_tests,  # noqa: E402
)
from draft_room.test_draft_pipeline import (  # noqa: E402
    FakeClock,
    FakeModel,
    PipelineTestBase,
    happy_responses,
)

CHAT_ORIGIN = egress_tests.CHAT_ORIGIN
AUX_ORIGIN = egress_tests.AUX_ORIGIN
EMBED_ORIGIN = egress_tests.EMBED_ORIGIN
AUX_NEXT_ORIGIN = "http://127.0.0.1:11505"
RERANK_ORIGIN = egress_tests.RERANK_ORIGIN
RERANK_NEXT_ORIGIN = "http://127.0.0.1:11506"


class HotRebindingLLMClient(LLMClient):
    """Real HTTP client that hot-updates its live URL before chat POST."""

    def __init__(self, base_url: str, moved_url: str):
        super().__init__(base_url=base_url, model="offline-aux")
        self.moved_url = moved_url

    async def chat_completion(self, messages, **kwargs):
        self.reconfigure(base_url=self.moved_url)
        return await super().chat_completion(messages, **kwargs)


class RerankerChangingAuxSpy:
    """Change the live reranker URL after gate entry, before reranking."""

    def __init__(self):
        self.base_url = AUX_ORIGIN
        self.calls = []

    async def chat_completion(self, messages, **kwargs):
        self.calls.append(messages)
        settings.reranker_url = RERANK_NEXT_ORIGIN
        return "rewritten query"


class TestDraftResearchEgressAuxRerankBinding(PipelineTestBase):
    """Mid-retrieval endpoint changes are denied before their HTTP POST."""

    def setUp(self):
        super().setUp()
        for name, value in (
            ("draft_room_enabled", True),
            ("chat_model", "offline-check-chat-model"),
            ("query_transformation_enabled", True),
            ("stepback_enabled", True),
            ("hyde_enabled", False),
            ("kms_enabled", True),
            ("ollama_chat_url", CHAT_ORIGIN),
            ("instant_chat_url", AUX_ORIGIN),
            ("ollama_embedding_url", EMBED_ORIGIN),
            ("draft_evidence_min_score", 0.0),
            ("draft_evidence_min_fts_score", 0.0),
            ("allow_local_services", True),
        ):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self, *, aux_client, reranker=None):
        first_chunk = egress_tests.TestResearchEgressAllowlist._doc_chunk(self)
        second_chunk = dict(
            first_chunk,
            text=egress_tests.tdp.EVIDENCE_PASSAGE + " Additional independent clause.",
            metadata={
                **first_chunk["metadata"],
                "raw_text": egress_tests.tdp.EVIDENCE_PASSAGE
                + " Additional independent clause.",
                "chunk_uid": "chunk-4242-2",
                "chunk_index": 2,
            },
        )
        engine = RAGEngine(
            embedding_service=egress_tests.EmbeddingSpy(EMBED_ORIGIN),
            vector_store=egress_tests.EngineVectorStore([first_chunk, second_chunk]),
            llm_client=aux_client,
            reranking_service=reranker,
            wiki_retrieval=egress_tests.NoEvidenceAdapter(),
            kms_retrieval=egress_tests.NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = reranker is not None
        return engine

    def _deps(self, engine):
        return PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

    async def test_aux_destination_change_after_gate_is_denied(self):
        client = HotRebindingLLMClient(AUX_ORIGIN, AUX_NEXT_ORIGIN)
        self.addAsyncCleanup(client.close)
        engine = self._engine(aux_client=client)
        ordinary_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN],
        )
        ordinary_patch.start()
        self.addCleanup(ordinary_patch.stop)
        posts: list[str] = []
        client._client = httpx.AsyncClient(follow_redirects=False)
        self.addAsyncCleanup(client._client.aclose)
        original_post = client._client.post

        async def recording_post(url, **kwargs):
            posts.append(str(url))
            return await original_post(url, **kwargs)

        client._client.post = recording_post
        failure = None
        try:
            await run_compile(
                job_id=self.job_id, pool=self.pool, deps=self._deps(engine)
            )
        except CompileFailure as exc:
            failure = exc
        except ProviderPolicyError as exc:
            self.fail(f"policy denial escaped compile settlement: {exc.code}")

        self.assertIsNotNone(failure)
        self.assertEqual(failure.code, "provider_origin_not_allowed")
        self.assertEqual(posts, [])
        self.assertEqual(client.base_url, AUX_NEXT_ORIGIN)

    async def test_reranker_destination_change_after_gate_is_denied(self):
        reranker_url_patch = patch.object(settings, "reranker_url", RERANK_ORIGIN)
        reranker_url_patch.start()
        self.addCleanup(reranker_url_patch.stop)
        reranker = RerankingService()
        self.addAsyncCleanup(reranker.close)
        aux_spy = RerankerChangingAuxSpy()
        engine = self._engine(aux_client=aux_spy, reranker=reranker)
        ordinary_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, EMBED_ORIGIN, RERANK_ORIGIN],
        )
        ordinary_patch.start()
        self.addCleanup(ordinary_patch.stop)
        requests: list[str] = []

        class RecordingPostClient:
            async def post(self, url, json=None, **kwargs):
                requests.append(str(url))
                return httpx.Response(
                    200,
                    json=[{"index": 0, "score": 1.2}, {"index": 1, "score": 0.8}],
                    request=httpx.Request("POST", str(url)),
                )

        original_reranker_client = reranker._http_client
        reranker._http_client = RecordingPostClient()
        self.addCleanup(setattr, reranker, "_http_client", original_reranker_client)
        failure = None
        try:
            await run_compile(
                job_id=self.job_id, pool=self.pool, deps=self._deps(engine)
            )
        except CompileFailure as exc:
            failure = exc
        except ProviderPolicyError as exc:
            self.fail(f"policy denial escaped compile settlement: {exc.code}")

        self.assertTrue(aux_spy.calls, "auxiliary query rewrite did not run")
        self.assertIsNotNone(failure)
        self.assertEqual(failure.code, "provider_origin_not_allowed")
        self.assertEqual(requests, [])
        self.assertEqual(settings.reranker_url, RERANK_NEXT_ORIGIN)


class TestRerankBatchRevocation(unittest.IsolatedAsyncioTestCase):
    """A policy revocation stops later rerank batches before their POST."""

    async def test_rerank_batch_revocation_stops_later_batches(self):
        remote_origin = "https://93.184.216.34"
        allow_patch = patch.object(
            settings, "draft_allowed_model_origins", [remote_origin]
        )
        allow_patch.start()
        self.addCleanup(allow_patch.stop)
        batch_patch = patch.object(settings, "reranker_max_batch", 1)
        batch_patch.start()
        self.addCleanup(batch_patch.stop)

        authorizer_calls: list[str] = []
        post_calls: list[tuple[str, list[str]]] = []

        async def authorize(url: str) -> None:
            authorizer_calls.append(url)
            await asyncio.to_thread(assert_provider_allowed, url, sensitive=False)

        token = set_egress_authorizer(authorize)
        reranker = RerankingService(reranker_url=remote_origin, top_n=2)
        self.addAsyncCleanup(reranker.close)

        async def record_post(url: str, payload: dict):
            post_calls.append((url, list(payload["texts"])))
            if len(post_calls) == 1:
                settings.draft_allowed_model_origins = []
            return [
                {"index": index, "score": 1.0 - index / 10}
                for index in range(len(payload["texts"]))
            ]

        reranker._post_rerank_batch = record_post
        chunks = [
            {"text": "first candidate passage"},
            {"text": "second candidate passage"},
        ]
        try:
            with self.assertRaises(ProviderPolicyError) as caught:
                await reranker.rerank(
                    "manuscript-derived query", chunks, top_n=2
                )
        finally:
            reset_egress_authorizer(token)

        self.assertEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(len(authorizer_calls), 3)  # 1 pre-SSRF + 2 per-batch
        self.assertEqual(
            authorizer_calls,
            [f"{remote_origin}/rerank"] * 3,  # 1 pre-SSRF + 2 per-batch
        )
        self.assertEqual(post_calls[0][1], ["first candidate passage"])


class TestRerankUrlSnapshot(unittest.IsolatedAsyncioTestCase):
    """The SSRF check, authorizations and POST must share one URL snapshot.

    A live settings update DURING the awaited authorize must not split the
    destination the policy judged from the destination the request hits
    (#1443): reranking.py snapshots reranker_url once so the awaited policy
    checks and the POST all observe the same URL.
    """

    async def test_ssrf_check_and_post_share_one_url_snapshot(self):
        url_patch = patch.object(settings, "reranker_url", RERANK_ORIGIN)
        url_patch.start()
        self.addCleanup(url_patch.stop)
        local_patch = patch.object(settings, "allow_local_services", True)
        local_patch.start()
        self.addCleanup(local_patch.stop)
        reranker = RerankingService()
        self.addAsyncCleanup(reranker.close)

        ssrf_checked: list[str] = []
        real_assert_url_safe = reranking_module.assert_url_safe

        def recording_assert_url_safe(url: str):
            ssrf_checked.append(str(url))
            return real_assert_url_safe(url)

        ssrf_patch = patch.object(
            reranking_module, "assert_url_safe", recording_assert_url_safe
        )
        ssrf_patch.start()
        self.addCleanup(ssrf_patch.stop)

        post_calls: list[str] = []

        async def record_post(url: str, payload: dict):
            post_calls.append(str(url))
            return [
                {"index": index, "score": 1.0 - index / 10}
                for index in range(len(payload["texts"]))
            ]

        reranker._post_rerank_batch = record_post

        async def authorize_and_move(url: str) -> None:
            # Mutates the LIVE setting inside the awaited authorize — the
            # exact window where a re-read of reranker_url would split the
            # SSRF-validated URL from the POST target.
            settings.reranker_url = RERANK_NEXT_ORIGIN

        token = set_egress_authorizer(authorize_and_move)
        chunks = [
            {"text": "first candidate passage"},
            {"text": "second candidate passage"},
        ]
        try:
            await reranker.rerank("manuscript-derived query", chunks, top_n=2)
        finally:
            reset_egress_authorizer(token)

        self.assertEqual(
            ssrf_checked,
            [RERANK_ORIGIN],
            "the SSRF check must judge the same snapshot the authorize judged; "
            f"checked: {ssrf_checked!r}",
        )
        self.assertEqual(
            post_calls,
            [f"{RERANK_ORIGIN}/rerank"],
            f"the POST must hit the snapshotted URL; posted: {post_calls!r}",
        )


class TestAuxPostDenialMetrics(unittest.IsolatedAsyncioTestCase):
    """A policy denial at the aux POST must leave terminal client metrics.

    Every sibling error handler records a terminal status (circuit_open,
    timeout); the ProviderPolicyError handler must do the same instead of
    leaving last_metrics reporting an in-flight request (#1443).
    """

    async def test_policy_denial_sets_terminal_metrics(self):
        local_patch = patch.object(settings, "allow_local_services", True)
        local_patch.start()
        self.addCleanup(local_patch.stop)
        client = LLMClient(base_url=AUX_ORIGIN, model="offline-aux")
        self.addAsyncCleanup(client.close)

        async def deny(url: str) -> None:
            raise ProviderPolicyError(
                "denied by the test authorizer",
                code="provider_origin_not_allowed",
            )

        token = set_egress_authorizer(deny)
        try:
            with self.assertRaises(ProviderPolicyError) as caught:
                await client.chat_completion(
                    [{"role": "user", "content": "manuscript-derived query"}]
                )
        finally:
            reset_egress_authorizer(token)

        self.assertEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertEqual(
            client.last_metrics.get("status"),
            "provider_policy_denied",
            f"the denial must record terminal metrics; got {client.last_metrics!r}",
        )


if __name__ == "__main__":
    unittest.main()
