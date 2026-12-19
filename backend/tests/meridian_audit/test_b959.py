"""Issue #1398 admission regressions."""

import asyncio
import contextvars
import inspect
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _b959_lease_cases import (
    _case_ac03_cancelled_holder,
    _case_ac04_waiter_expiry,
    _case_ac05_cancelled_renewer,
    _case_ac05_normal_release,
)

from app.config import settings
from app.services import admission
from app.services.admission import AdmissionClass, AdmissionRejected
from app.services.rag_engine import RAGEngine


class _VectorStore:
    table = object()

    async def search(self, *args, **kwargs):
        return []

    async def get_chunks_by_uid(self, *args, **kwargs):
        return []

    def get_fts_exceptions(self):
        return 0


class _BlockingMemory:
    def __init__(self, started, release):
        self.started = started
        self.release = release

    def detect_memory_intent(self, text):
        return None

    def search_memories(self, *args, **kwargs):
        self.started.set()
        self.release.wait(timeout=4)
        return []


class _BlockingKMS:
    def __init__(self, started, release):
        self.started = started
        self.release = release

    def retrieve(self, *args, **kwargs):
        self.started.set()
        self.release.wait(timeout=4)
        return []


class _RejectAfterOverlapStarts:
    def __init__(self, memory_started, kms_started):
        self.memory_started = memory_started
        self.kms_started = kms_started

    @asynccontextmanager
    async def admit(self, admission_class, **kwargs):
        if admission_class is AdmissionClass.EMBEDDING:
            async with asyncio.timeout(3):
                while not (self.memory_started.is_set() and self.kms_started.is_set()):
                    await asyncio.sleep(0.01)
            raise AdmissionRejected("queue_full")
        yield


async def test_b959_ac01(monkeypatch):
    """Both actual overlap tasks are cancelled before the rejection is yielded."""
    release = threading.Event()
    memory_started = threading.Event()
    kms_started = threading.Event()
    engine = RAGEngine(
        embedding_service=SimpleNamespace(),
        vector_store=_VectorStore(),
        memory_store=_BlockingMemory(memory_started, release),
        llm_client=SimpleNamespace(),
        kms_retrieval=_BlockingKMS(kms_started, release),
    )
    engine._get_indexed_file_ids = lambda vault_id=None: None
    controller = _RejectAfterOverlapStarts(memory_started, kms_started)
    monkeypatch.setattr(
        "app.services.rag_engine.get_admission_controller", lambda: controller
    )
    monkeypatch.setattr(settings, "memory_retrieval_enabled", True)
    monkeypatch.setattr(settings, "retrieval_kms_overlap", True)
    monkeypatch.setattr(settings, "kms_enabled", True)
    monkeypatch.setattr(settings, "query_transformation_enabled", False)

    created = {}
    original_create_task = asyncio.create_task

    def observe_task(coro, *args, **kwargs):
        task = original_create_task(coro, *args, **kwargs)
        name = getattr(getattr(coro, "cr_code", None), "co_name", "")
        if name in ("_memory_retrieve", "_kms_retrieve"):
            created[name] = task
        return task

    monkeypatch.setattr(asyncio, "create_task", observe_task)
    stream = engine.query("a query", [], vault_id=1, stream=True)
    rejection = None
    states = {}
    try:
        async with asyncio.timeout(5):
            async for chunk in stream:
                if chunk.get("code") == "ADMISSION_REJECTED":
                    rejection = chunk
                    states = {
                        name: (task.cancelled(), task.cancelling())
                        for name, task in created.items()
                    }
                    break
    finally:
        release.set()
        await stream.aclose()
        for task in created.values():
            if not task.done():
                task.cancel()
        if created:
            await asyncio.gather(*created.values(), return_exceptions=True)

    assert memory_started.is_set() and kms_started.is_set()
    assert rejection is not None
    assert set(states) == {"_memory_retrieve", "_kms_retrieve"}
    assert all(cancelled or cancelling for cancelled, cancelling in states.values()), (
        states
    )


class _AdmissionWitness:
    def __init__(self):
        self.active = contextvars.ContextVar("test_b959_embedding_depth", default=0)

    @asynccontextmanager
    async def admit(self, admission_class, **kwargs):
        token = None
        if admission_class is AdmissionClass.EMBEDDING:
            token = self.active.set(self.active.get() + 1)
        try:
            yield
        finally:
            if token is not None:
                self.active.reset(token)


class _WitnessEmbedding:
    def __init__(self, witness):
        self.witness = witness
        self.observations = []

    async def embed_single(self, text):
        self.observations.append(("single", text, self.witness.active.get()))
        return [1.0, 0.0]

    async def embed_passage(self, text):
        self.observations.append(("passage", text, self.witness.active.get()))
        return [1.0, 0.0]

    async def embed_batch(self, texts):
        self.observations.append(("batch", tuple(texts), self.witness.active.get()))
        return [[1.0, 0.0] for _ in texts]

    async def effective_embedding_model(self):
        return "test-model"


@pytest.mark.parametrize(
    "site",
    [
        "search",
        "evaluation",
        "agentic_retrieval",
        "mcp_engine",
        "mcp_fallback",
        "image",
        "memory_passage",
        "memory_query",
        "memory_search_route",
        "chat_memory",
        "context_distiller",
    ],
)
async def test_b959_ac02(site, monkeypatch):
    """Each census provider call runs while EMBEDDING is held."""
    from app.api.routes import eval as eval_routes
    from app.api.routes import memories, search
    from app.services import (
        agentic_tools,
        context_distiller,
        image_search,
        mcp_server,
        memory_store,
    )
    from app.services.image_processor import ImageProcessingResult

    witness = _AdmissionWitness()
    embedder = _WitnessEmbedding(witness)
    monkeypatch.setattr(admission, "get_admission_controller", lambda: witness)
    modules = (
        eval_routes,
        memories,
        search,
        agentic_tools,
        context_distiller,
        image_search,
        mcp_server,
        memory_store,
    )
    for module in modules:
        if hasattr(module, "get_admission_controller"):
            monkeypatch.setattr(module, "get_admission_controller", lambda: witness)

    if site == "search":
        endpoint = inspect.unwrap(search.search)
        await endpoint(
            request=SimpleNamespace(),
            body=search.SearchRequest(query="test"),
            user={"role": "admin"},
            db=None,
            embedding_service=embedder,
            vector_store=_VectorStore(),
            evaluate=AsyncMock(return_value=True),
        )
    elif site == "evaluation":
        result = await eval_routes._calculate_answer_similarity(
            "answer", "truth", embedder
        )
        assert result == pytest.approx(1.0)
    elif site == "agentic_retrieval":
        fake_engine = SimpleNamespace(
            embedding_service=embedder,
            _execute_retrieval=AsyncMock(
                side_effect=RuntimeError("stop after embedding")
            ),
        )
        await agentic_tools.RetrievalTool(engine=fake_engine).execute("test")
    elif site in ("mcp_engine", "mcp_fallback"):
        fake_engine = SimpleNamespace(
            embedding_service=embedder,
            _execute_retrieval=AsyncMock(
                side_effect=RuntimeError("stop after embedding")
            ),
        )
        state = SimpleNamespace(
            rag_engine=fake_engine if site == "mcp_engine" else None
        )
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        if site == "mcp_fallback":
            monkeypatch.setattr(
                mcp_server,
                "_resolve_embedding_service",
                AsyncMock(return_value=embedder),
            )
        await mcp_server._run_retrieval(request, _VectorStore(), "test", 1)
    elif site == "image":
        image = ImageProcessingResult(
            extracted_text="hello", metadata={}, success=True, error=None
        )
        assert await image_search.embed_image_content(image, "image.png", embedder) == [
            1.0,
            0.0,
        ]
    elif site == "memory_passage":
        store = memory_store.MemoryStore(pool=object(), embedding_service=embedder)
        assert (await store._embed_text_with_outcome("test"))[1] == "ok"
    elif site == "memory_query":
        store = memory_store.MemoryStore(pool=object(), embedding_service=embedder)
        assert await store.embed_query("test") == [1.0, 0.0]
    elif site == "memory_search_route":

        class SearchMemory:
            embedding_service = embedder
            embed_query = staticmethod(embedder.embed_single)

            @staticmethod
            def search_memories(*args, **kwargs):
                return []

        assert await memories._perform_memory_search(SearchMemory(), "test", 5) == []
    elif site == "chat_memory":

        class ChatWitness(_AdmissionWitness):
            @asynccontextmanager
            async def admit(self, admission_class, **kwargs):
                coro = asyncio.current_task().get_coro()
                if (
                    admission_class is AdmissionClass.EMBEDDING
                    and coro.cr_code.co_name != "_memory_retrieve"
                ):
                    async with asyncio.timeout(3):
                        while not embedder.observations:
                            await asyncio.sleep(0.01)
                    raise AdmissionRejected("queue_full")
                async with super().admit(admission_class, **kwargs):
                    yield

        witness = ChatWitness()
        embedder.witness = witness
        release = threading.Event()
        started = threading.Event()
        memory = _BlockingMemory(started, release)
        memory.embedding_service = embedder
        memory.embed_query = embedder.embed_single
        engine = RAGEngine(
            embedding_service=embedder,
            vector_store=_VectorStore(),
            memory_store=memory,
            llm_client=SimpleNamespace(),
        )
        engine._get_indexed_file_ids = lambda vault_id=None: None
        monkeypatch.setattr(
            "app.services.rag_engine.get_admission_controller", lambda: witness
        )
        monkeypatch.setattr(settings, "memory_retrieval_enabled", True)
        monkeypatch.setattr(settings, "query_transformation_enabled", False)
        monkeypatch.setattr(settings, "retrieval_kms_overlap", False)
        stream = engine.query("test", [], stream=True)
        rejection = None
        try:
            async with asyncio.timeout(5):
                async for chunk in stream:
                    if chunk.get("code") == "ADMISSION_REJECTED":
                        rejection = chunk
                        break
        finally:
            release.set()
            await stream.aclose()
        assert rejection is not None
    else:
        distiller = context_distiller.ContextDistiller(embedder)
        source = SimpleNamespace(
            text="A sufficiently long sentence for the context distillation case."
        )
        monkeypatch.setattr(context_distiller, "_greedy_dedup", lambda *args: [])
        await distiller.distill("test", [source])

    expected_calls = 2 if site == "evaluation" else 1
    assert len(embedder.observations) == expected_calls, embedder.observations
    assert all(depth > 0 for _, _, depth in embedder.observations), (
        embedder.observations
    )


async def test_b959_ac03():
    await _case_ac03_cancelled_holder()


async def test_b959_ac04():
    await _case_ac04_waiter_expiry()


@pytest.mark.parametrize("case", ["cancelled", "normal"])
async def test_b959_ac05(case):
    if case == "cancelled":
        await _case_ac05_cancelled_renewer()
    else:
        await _case_ac05_normal_release()
