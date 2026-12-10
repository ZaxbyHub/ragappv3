"""Issue #735: preserve the evaluator's unexpected-output disposition."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.retrieval_evaluator import RetrievalEvaluator


@pytest.mark.asyncio
async def test_unparseable_reply_is_confident_with_diagnostic(caplog):
    completion = AsyncMock(return_value="Unrecognized verdict")
    evaluator = RetrievalEvaluator(SimpleNamespace(chat_completion=completion))

    assert await evaluator.evaluate("q", [{"text": "one retrieved chunk"}]) == "CONFIDENT"
    completion.assert_awaited_once()
    assert "unexpected response" in caplog.text
