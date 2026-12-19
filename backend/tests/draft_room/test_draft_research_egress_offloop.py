"""Issue #1443: retrieval egress policy checks run off the event loop."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _TEST_DIR)
sys.path.insert(0, os.path.join(_TEST_DIR, ".."))

from test_rag_engine import FakeMemoryStore  # noqa: E402

from app.config import settings  # noqa: E402
from app.services import draft_pipeline  # noqa: E402
from app.services.draft_pipeline import (  # noqa: E402
    CompileFailure,
    PipelineDeps,
    _build_context,
    _CompileRun,
    run_compile,
)
from app.services.draft_prompts import FactClaim  # noqa: E402
from app.services.draft_provider_policy import assert_provider_allowed  # noqa: E402
from app.services.draft_store import DraftStore  # noqa: E402
from app.services.rag_engine import RAGEngine  # noqa: E402
from draft_room.test_draft_pipeline import (  # noqa: E402
    FakeClock,
    FakeModel,
    PipelineTestBase,
    happy_responses,
)
from draft_room.test_draft_research_egress_allowlist import (  # noqa: E402
    AUX_ORIGIN,
    CHAT_ORIGIN,
    AuxLLMSpy,
    EmbeddingSpy,
    EngineVectorStore,
    NoEvidenceAdapter,
)

PROVIDER_URL = "https://provider.example.test"
PUBLIC_IP = "93.184.216.34"


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class TestDraftResearchEgressOffloop(PipelineTestBase):
    """Both retrieval-stage gate call sites keep DNS off the event loop."""

    def setUp(self):
        super().setUp()
        self.dns_threads: list[bool] = []
        self.policy_threads: list[bool] = []

        def fake_getaddrinfo(host, port, *args, **kwargs):
            self.dns_threads.append(_on_loop())
            resolved_port = port if isinstance(port, int) else 443
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    (PUBLIC_IP, resolved_port),
                )
            ]

        def recording_policy(url, *, sensitive):
            self.policy_threads.append(_on_loop())
            return assert_provider_allowed(url, sensitive=sensitive)

        policy_patch = patch.object(
            draft_pipeline, "assert_provider_allowed", recording_policy
        )
        dns_patch = patch.object(socket, "getaddrinfo", fake_getaddrinfo)
        policy_patch.start()
        self.addCleanup(policy_patch.stop)
        dns_patch.start()
        self.addCleanup(dns_patch.stop)
        settings_patches = [
            patch.object(
                settings,
                "draft_allowed_model_origins",
                [CHAT_ORIGIN, AUX_ORIGIN, PROVIDER_URL],
            ),
            patch.object(settings, "draft_sensitive_allowed_model_origins", []),
            patch.object(settings, "draft_room_enabled", True),
            patch.object(settings, "chat_model", "offline-check-chat-model"),
            patch.object(settings, "query_transformation_enabled", False),
            patch.object(settings, "instant_chat_url", PROVIDER_URL),
            patch.object(settings, "kms_enabled", True),
        ]
        for patcher in settings_patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _engine(self):
        engine = RAGEngine(
            embedding_service=EmbeddingSpy(PROVIDER_URL),
            vector_store=EngineVectorStore([]),
            llm_client=AuxLLMSpy(PROVIDER_URL),
            wiki_retrieval=NoEvidenceAdapter(),
            kms_retrieval=NoEvidenceAdapter(),
        )
        engine.memory_store = FakeMemoryStore()
        engine._get_indexed_file_ids = lambda vault_id: None
        engine.reranking_enabled = False
        return engine

    def _assert_gate_offloop(self):
        self.assertTrue(self.dns_threads, "the allowlisted hostname never reached DNS")
        self.assertFalse(
            any(self.dns_threads), f"getaddrinfo ran on event loop: {self.dns_threads}"
        )
        self.assertTrue(self.policy_threads, "assert_provider_allowed was not observed")
        self.assertFalse(
            any(self.policy_threads),
            f"assert_provider_allowed ran on event loop: {self.policy_threads}",
        )

    async def test_research_stage_entry_gate_resolves_dns_off_loop(self):
        engine = self._engine()
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc)),
        )

        async def stop_after_stage_gate(**kwargs):
            raise CompileFailure("probe_complete", retryable=False)

        with patch.object(
            draft_pipeline, "_load_research_runner", return_value=stop_after_stage_gate
        ):
            with self.assertRaises(CompileFailure) as caught:
                await run_compile(job_id=self.job_id, pool=self.pool, deps=deps)
        self.assertEqual(caught.exception.code, "probe_complete")
        self._assert_gate_offloop()

    async def test_claim_audit_gate_resolves_dns_off_loop(self):
        # The audit check targets one origin; reduce the list so the literal
        # loopback chat/aux endpoints from the base fixture do not resolve.
        allowlist_patch = patch.object(settings, "draft_allowed_model_origins", [PROVIDER_URL])
        allowlist_patch.start()
        self.addCleanup(allowlist_patch.stop)
        engine = self._engine()
        clock = FakeClock(datetime(2026, 8, 1, tzinfo=timezone.utc))
        deps = PipelineDeps(
            retrieve_sources=engine.retrieve_sources,
            complete=FakeModel(happy_responses()),
            now=clock,
        )

        def build_context():
            with self.pool.connection() as conn:
                row = conn.execute(
                    "SELECT draft_id, created_by FROM draft_jobs WHERE id = ?",
                    (self.job_id,),
                ).fetchone()
                job = DraftStore(conn).get_job(
                    draft_id=int(row[0]), owner_id=int(row[1]), job_id=self.job_id
                )
                return _build_context(conn, job, clock.start)

        run = _CompileRun(pool=self.pool, deps=deps, ctx=build_context())
        claim = FactClaim(
            claim_id="c1",
            claim_type="factual",
            proposition="The review window is 30 days",
            status="supported",
            evidence_labels=["S1"],
        )
        await run._claim_retrieval_audit(claim)

        self.assertTrue(
            self.policy_threads, "assert_provider_allowed was not observed"
        )
        self.assertFalse(
            any(self.policy_threads),
            f"assert_provider_allowed ran on event loop: {self.policy_threads}",
        )


if __name__ == "__main__":
    unittest.main()
