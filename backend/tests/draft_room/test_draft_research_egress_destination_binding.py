"""Pin Draft Room embedding egress to the destination it authorized."""

import asyncio
import os
import sys
from datetime import datetime, timezone
from unittest.mock import patch

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TEST_DIR)
sys.path.insert(0, os.path.join(_TEST_DIR, ".."))

from test_rag_engine import FakeMemoryStore, FakeVectorStore

from app.config import settings
from app.services.draft_pipeline import (
    CODE_RETRIEVAL_UNAVAILABLE,
    CompileFailure,
    PipelineDeps,
    run_compile,
)
from app.services.draft_provider_policy import (
    ProviderPolicyError,
    assert_provider_allowed,
)
from app.services.egress_guard import (
    reset_egress_authorizer,
    set_egress_authorizer,
)
from app.services.embeddings import (
    EmbeddingIdentity,
    EmbeddingService,
    _EmbeddingRequestConfig,
    _pinned_request_config,
)
from app.services.rag_engine import RAGEngine
from draft_room import (
    test_draft_research_egress_allowlist as egress_tests,  # noqa: E402
)
from draft_room.test_draft_pipeline import (  # noqa: E402
    FakeClock,
    FakeModel,
    PipelineTestBase,
    happy_responses,
)

AUX_ORIGIN = egress_tests.AUX_ORIGIN
CHAT_ORIGIN = egress_tests.CHAT_ORIGIN
LIVE_EMBED_ORIGIN = "http://127.0.0.1:11502"
LIVE_EMBED_URL = LIVE_EMBED_ORIGIN + "/api/embeddings"
DENIED_EMBED_URL = "http://127.0.0.1:11504/api/embeddings"


class ActivatingAuxSpy:
    """Turn on the serving identity between the gate and the embedding call."""

    def __init__(self, serving_state):
        self.base_url = AUX_ORIGIN
        self.serving_state = serving_state
        self.calls = []

    async def chat_completion(self, messages, **kwargs):
        self.calls.append(messages)
        self.serving_state["active"] = True
        return "rewritten query"


class TestDraftResearchEgressDestinationBinding(PipelineTestBase):
    """The actual request must retain the destination resolved at gate time."""

    def setUp(self):
        super().setUp()
        for name, value in (
            ("draft_room_enabled", True),
            ("chat_model", "offline-check-chat-model"),
            ("instant_chat_url", AUX_ORIGIN),
            ("query_transformation_enabled", True),
            ("draft_evidence_min_score", 0.0),
            ("draft_evidence_min_fts_score", 0.0),
            ("kms_enabled", True),
            ("ollama_embedding_url", LIVE_EMBED_URL),
            ("allow_local_services", True),
        ):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_embedding_uses_destination_captured_before_identity_activation(self):
        service = EmbeddingService(validate_url=False)
        self.addAsyncCleanup(service._client.aclose)
        request_records: list[tuple[str, object]] = []

        serving_state = {"active": False}

        async def record_post(url, *, json, **kwargs):
            request_records.append((str(url), json))

            class Response:
                status_code = 200
                text = ""

                @staticmethod
                def json():
                    return {"embedding": [0.1, 0.2]}

            return Response()

        service._client.post = record_post
        identity = EmbeddingIdentity(
            model="offline-identity-model",
            url=DENIED_EMBED_URL,
            doc_prefix="",
            query_prefix="",
        )

        async def serving_identity():
            return identity if serving_state["active"] else None

        service.set_serving_identity_provider(serving_identity)
        self.assertIsNone(await service._serving_identity_or_none())
        captured = await service.capture_request_config()
        self.assertIsNotNone(captured)
        self.assertEqual(captured.url, LIVE_EMBED_URL)
        self.assertEqual(captured.mode, "ollama")

        aux_spy = ActivatingAuxSpy(serving_state)
        engine = RAGEngine(
            embedding_service=service,
            vector_store=egress_tests.EngineVectorStore(
                [egress_tests.TestResearchEgressAllowlist._doc_chunk(self)]
            ),
            llm_client=aux_spy,
            wiki_retrieval=egress_tests.NoEvidenceAdapter(),
            kms_retrieval=egress_tests.NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = False
        ordinary_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, LIVE_EMBED_ORIGIN],
        )
        ordinary_patch.start()
        self.addCleanup(ordinary_patch.stop)
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(
                happy_responses(outline=[RuntimeError("stop after research retrieval")])
            ),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

        failure = None
        try:
            await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)
        except CompileFailure as exc:
            failure = exc

        self.assertTrue(aux_spy.calls, "query-rewrite did not activate the identity")
        self.assertTrue(request_records, "the embedding HTTP boundary was not reached")
        self.assertTrue(serving_state["active"], "serving identity never activated")
        self.assertTrue(
            all(url == LIVE_EMBED_URL for url, _payload in request_records),
            f"requests must use the gate-authorized destination: {request_records!r}",
        )
        self.assertFalse(
            any(url == DENIED_EMBED_URL for url, _payload in request_records),
            f"denied serving identity received request text: {request_records!r}",
        )
        rows = self.conn.execute(
            "SELECT label, source_kind, passage FROM draft_evidence "
            "WHERE job_id = ? ORDER BY id",
            (self.job_id,),
        ).fetchall()
        flowed = [
            row
            for row in rows
            if row["source_kind"] == "document"
            and row["passage"] == egress_tests.tdp.EVIDENCE_PASSAGE
        ]
        self.assertTrue(
            flowed,
            "authorized retrieval must flow into the research evidence snapshot; "
            f"snapshot rows: {[tuple(row) for row in rows]!r}",
        )
        self.assertIsNotNone(
            failure,
            "the outline sentinel must stop the compile after research retrieval",
        )
        self.assertNotEqual(
            failure.code,
            "provider_origin_not_allowed",
            f"the authorized destination should remain usable: {failure!r}",
        )
        self.assertEqual(
            failure.code,
            "provider_unavailable",
            f"the outline sentinel must settle provider_unavailable deterministically: {failure!r}",
        )
        # Same-task isolation check: the gate's finally must reset the
        # embedding pin, so a later non-draft embed in this context is never
        # pinned to the draft's captured destination (#1443).
        self.assertIsNone(
            _pinned_request_config.get(),
            "the retrieval gate must reset the embedding pin after retrieval",
        )

    async def test_capture_failure_fails_compile_closed(self):
        invalid_url = ""
        for patcher in (
            patch.object(settings, "ollama_embedding_url", invalid_url),
            patch.object(
                settings,
                "draft_allowed_model_origins",
                [CHAT_ORIGIN, AUX_ORIGIN, LIVE_EMBED_ORIGIN],
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        service = EmbeddingService(validate_url=False)
        self.addAsyncCleanup(service._client.aclose)
        self.assertTrue(hasattr(service, "capture_request_config"))
        request_records: list[tuple[str, object]] = []

        async def record_post(url, *, json, **kwargs):
            request_records.append((str(url), json))

            class Response:
                status_code = 200
                text = ""

                @staticmethod
                def json():
                    return {"embedding": [0.1, 0.2]}

            return Response()

        service._client.post = record_post
        embed_attempts: list[str] = []
        original_embed = service._embed_with_prefix

        async def record_embed_attempt(text, *args, **kwargs):
            embed_attempts.append(text)
            return await original_embed(text, *args, **kwargs)

        service._embed_with_prefix = record_embed_attempt
        original_capture = service.capture_request_config
        captured_configs: list[object] = []

        async def capture_then_change_destination():
            config = await original_capture()
            # Record instead of asserting here: an AssertionError raised
            # inside this capture callback would be swallowed by the
            # pipeline's capture-side fail-closed handler, not fail the test.
            captured_configs.append(config)
            settings.ollama_embedding_url = DENIED_EMBED_URL
            return config

        service.capture_request_config = capture_then_change_destination
        engine = RAGEngine(
            embedding_service=service,
            vector_store=egress_tests.EngineVectorStore(
                [egress_tests.TestResearchEgressAllowlist._doc_chunk(self)]
            ),
            llm_client=egress_tests.AuxLLMSpy(AUX_ORIGIN),
            wiki_retrieval=egress_tests.NoEvidenceAdapter(),
            kms_retrieval=egress_tests.NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = False
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

        with self.assertRaises(CompileFailure) as caught:
            await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)

        self.assertEqual(caught.exception.code, CODE_RETRIEVAL_UNAVAILABLE)
        self.assertNotEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertEqual(request_records, [])
        self.assertEqual(embed_attempts, [])
        self.assertEqual(settings.ollama_embedding_url, DENIED_EMBED_URL)
        self.assertEqual(len(captured_configs), 1)
        self.assertIsNone(
            captured_configs[0],
            "the unconfigured embedder must capture no destination config",
        )

    async def test_midfacet_capture_failure_preserves_code(self):
        allowlist_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, LIVE_EMBED_ORIGIN],
        )
        allowlist_patch.start()
        self.addCleanup(allowlist_patch.stop)
        # Patch the production service's capture method but install that exact
        # service on the live engine used by the compile harness.
        service = EmbeddingService(validate_url=False)
        self.addAsyncCleanup(service._client.aclose)
        http_requests: list[str] = []

        async def record_post(url, *, json, **kwargs):
            http_requests.append(str(url))

            class Response:
                status_code = 200
                text = ""

                @staticmethod
                def json():
                    return {"embedding": [0.1, 0.2]}

            return Response()

        service._client.post = record_post
        embed_attempts: list[str] = []
        original_embed = service._embed_with_prefix

        async def record_embed_attempt(text, *args, **kwargs):
            embed_attempts.append(text)
            return await original_embed(text, *args, **kwargs)

        service._embed_with_prefix = record_embed_attempt
        original_capture = service.capture_request_config
        capture_count = 0

        async def capture_then_fail_after_stage_entry():
            nonlocal capture_count
            capture_count += 1
            if capture_count == 1:
                return await original_capture()
            return None

        service.capture_request_config = capture_then_fail_after_stage_entry
        engine = RAGEngine(
            embedding_service=service,
            vector_store=FakeVectorStore(
                [egress_tests.TestResearchEgressAllowlist._doc_chunk(self)]
            ),
            llm_client=egress_tests.AuxLLMSpy(AUX_ORIGIN),
            wiki_retrieval=egress_tests.NoEvidenceAdapter(),
            kms_retrieval=egress_tests.NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = False

        with self.assertRaises(CompileFailure) as caught:
            await run_compile(
                job_id=self.job_id,
                pool=self.pool,
                deps=PipelineDeps(
                    retrieve_sources=engine.retrieve_sources,
                    complete=FakeModel(happy_responses()),
                    now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
                ),
            )

        self.assertGreaterEqual(capture_count, 2)
        self.assertEqual(caught.exception.code, CODE_RETRIEVAL_UNAVAILABLE)
        self.assertNotEqual(caught.exception.code, "provider_origin_not_allowed")
        self.assertEqual(http_requests, [])
        self.assertEqual(embed_attempts, [])
        stage_names = [stage.stage for stage in self._stages()]
        self.assertIn("research", stage_names)

    async def test_pinned_embed_post_denied_after_revocation(self):
        """A revoked pinned destination must be denied at the embed POST itself.

        The REAL EmbeddingService pinned branches authorize ``pinned.url``
        before every embed (embeddings.py embed_single/embed_passage). This
        check pins the service to a destination the allowlist does not
        contain and asserts the denial fires with zero HTTP POSTs — removing
        the per-POST authorize from either pinned branch makes this RED (the
        embed would POST to the revoked destination).
        """
        service = EmbeddingService(validate_url=False)
        self.addAsyncCleanup(service._client.aclose)
        request_records: list[tuple[str, object]] = []

        async def record_post(url, *, json, **kwargs):
            request_records.append((str(url), json))

            class Response:
                status_code = 200
                text = ""

                @staticmethod
                def json():
                    return {"embedding": [0.1, 0.2]}

            return Response()

        service._client.post = record_post
        denied_config = _EmbeddingRequestConfig(
            url=DENIED_EMBED_URL,
            mode="ollama",
            ollama_style=None,
            model="offline-identity-model",
            doc_prefix="",
            query_prefix="",
        )
        allowlist_patch = patch.object(
            settings,
            "draft_allowed_model_origins",
            [CHAT_ORIGIN, AUX_ORIGIN, LIVE_EMBED_ORIGIN],
        )
        allowlist_patch.start()
        self.addCleanup(allowlist_patch.stop)

        # Production installs the request-time authorizer for the whole
        # gated retrieval; mirror that here, or authorize_request_url is a
        # no-op and the pinned branch would never deny.
        async def authorize(url: str) -> None:
            await asyncio.to_thread(
                assert_provider_allowed, url, sensitive=False
            )

        authorizer_token = set_egress_authorizer(authorize)
        try:
            for embed_call in (service.embed_single, service.embed_passage):
                pin_token = _pinned_request_config.set(denied_config)
                try:
                    with self.assertRaises(ProviderPolicyError) as caught:
                        await embed_call("manuscript-derived query text")
                finally:
                    _pinned_request_config.reset(pin_token)
                self.assertEqual(
                    caught.exception.code,
                    "provider_origin_not_allowed",
                )
        finally:
            reset_egress_authorizer(authorizer_token)
        self.assertEqual(
            request_records,
            [],
            "the revoked pinned destination must record zero HTTP POSTs; "
            f"recorded: {request_records!r}",
        )

if __name__ == "__main__":
    import unittest

    unittest.main()
