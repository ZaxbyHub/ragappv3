"""Barrier acceptance checks for breaker admission and reconfiguration races."""

import asyncio
import unittest
from unittest.mock import patch

import httpx

from app.services.circuit_breaker import (
    CircuitBreakerError,
    CircuitBreakerState,
    ModelCheckerBreakerRegistry,
)
from app.services.llm_client import LLMClient
from app.services.model_checker import ModelChecker


class TestBreakerSynchronization(unittest.IsolatedAsyncioTestCase):
    async def test_ac1_shared_host_model_checker_admits_one_probe(self):
        """A host has one active dialect request; competing checks defer."""
        request_entered = asyncio.Event()
        release_request = asyncio.Event()
        requests = []

        class HeldTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request):
                requests.append(request)
                request_entered.set()
                await release_request.wait()
                return httpx.Response(
                    200,
                    json={
                        "models": [{"name": "shared-model"}],
                        "data": [{"id": "shared-model"}],
                    },
                    request=request,
                )

        transport_client = httpx.AsyncClient(transport=HeldTransport())
        self.addAsyncCleanup(transport_client.aclose)
        checkers = [ModelChecker(timeout=1.0, fallback_timeout=1.0) for _ in range(3)]
        registry = ModelCheckerBreakerRegistry()
        host_breaker = registry.breaker_for("http://localhost:11434")
        host_breaker._state = CircuitBreakerState.HALF_OPEN
        registry_patch = patch("app.services.model_checker.model_checker_cb", registry)
        registry_patch.start()
        self.addCleanup(registry_patch.stop)

        async def probe(checker):
            return await checker._check_model_availability(
                transport_client, "http://localhost:11434", "shared-model"
            )

        trial = asyncio.create_task(probe(checkers[0]))
        try:
            await asyncio.wait_for(request_entered.wait(), timeout=1.0)
            contenders = [
                asyncio.create_task(probe(checker)) for checker in checkers[1:]
            ]
            competing_results = await asyncio.wait_for(
                asyncio.gather(*contenders), timeout=1.0
            )
        finally:
            release_request.set()

        genuine_result = await asyncio.wait_for(trial, timeout=1.0)
        self.assertEqual(len(requests), 1, "only the HALF_OPEN trial reaches HTTP")
        self.assertEqual(len(competing_results), 2)
        for result in competing_results:
            self.assertFalse(result["available"])
            self.assertEqual(result.get("status"), "deferred")
            self.assertFalse(result.get("error"))
        self.assertTrue(genuine_result["available"])

    async def test_ac2_reconfigure_preserves_half_open_trial_ownership(self):
        """Reconfigure cannot admit a second call while a trial still runs."""
        assert_url_patch = patch("app.services.llm_client.assert_url_safe")
        assert_url_patch.start()
        self.addCleanup(assert_url_patch.stop)
        client = LLMClient(
            base_url="http://localhost:9999",
            model="before-reconfigure",
        )

        breaker = client._circuit_breaker
        breaker.reset()
        breaker._state = CircuitBreakerState.HALF_OPEN
        trial_entered = asyncio.Event()
        release_trial = asyncio.Event()

        async def held_trial():
            trial_entered.set()
            await release_trial.wait()
            return "trial-ok"

        trial = asyncio.create_task(breaker.call(held_trial))
        try:
            await asyncio.wait_for(trial_entered.wait(), timeout=1.0)
            await asyncio.wait_for(
                asyncio.to_thread(client.reconfigure, model="after-reconfigure"),
                timeout=1.0,
            )

            async def contender():
                return await breaker.call(lambda: asyncio.sleep(0, result="contender-ok"))

            with self.assertRaises(CircuitBreakerError):
                await contender()
        finally:
            release_trial.set()

        self.assertEqual(await asyncio.wait_for(trial, timeout=1.0), "trial-ok")
        self.assertEqual(breaker._state, CircuitBreakerState.CLOSED)
        self.assertEqual(
            await asyncio.wait_for(
                breaker.call(lambda: asyncio.sleep(0, result="new-admission-ok")),
                timeout=1.0,
            ),
            "new-admission-ok",
        )
