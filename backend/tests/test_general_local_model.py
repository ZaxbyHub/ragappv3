"""Private inference uses the administrator's endpoint, never public resolution."""

import asyncio
import socket

import httpx
import pytest

from general_chat.local_model import LocalModelTransport


@pytest.mark.asyncio
@pytest.mark.parametrize("addresses", [
    [], ["203.0.113.10"], ["10.1.2.3", "2001:db8::1"], ["169.254.1.3"], ["::ffff:203.0.113.5"],
])
async def test_unapproved_resolution_never_reaches_a_transport(monkeypatch, addresses):
    sent = []

    async def resolve(*args, **kwargs):
        return [(0, 0, 0, "", (ip, 8080)) for ip in addresses]

    async def send(*args):
        sent.append(True)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=LocalModelTransport(trust_env=False)) as client:
        with pytest.raises(httpx.ConnectError, match="approved local"):
            await client.post("http://assistant.test:8080/v1", content=b"synthetic")
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["10.1.2.3", "127.0.0.1", "100.96.0.1", "fd00::74"])
async def test_model_request_is_pinned_without_losing_tls_identity(monkeypatch, ip):
    connected = []

    async def resolve(host, port, *, type):
        assert type == socket.SOCK_STREAM
        return [(0, 0, 0, "", (ip, port))]

    async def send(self, request):
        connected.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=LocalModelTransport(trust_env=False)) as client:
        response = await client.post("https://assistant.test:8443/v1", content=b"synthetic")
    assert connected == [(ip, "assistant.test:8443", "assistant.test")]
    assert response.request.url.host == "assistant.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadError, httpx.WriteError])
async def test_local_model_uses_checked_second_address_only_before_sending(monkeypatch, failure):
    connections = []
    resolutions = []
    budgets = []

    async def resolve(host, port, *, type):
        resolutions.append(host)
        return [(0, 0, 0, "", (ip, port)) for ip in ("::1", "::1", "127.0.0.1")]

    async def send(self, request):
        connections.append(request.url.host)
        budgets.append(request.extensions["timeout"]["connect"])
        assert request.headers["host"] == "localhost:8443"
        assert request.extensions["sni_hostname"] == "localhost"
        if len(connections) == 1:
            raise failure("unavailable", request=request)
        assert await request.aread() == b"synthetic"
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=LocalModelTransport(trust_env=False), timeout=8) as client:
        if failure is httpx.ConnectError:
            response = await client.post("https://localhost:8443/v1", content=b"synthetic")
            assert connections == ["::1", "127.0.0.1"]
            assert 0 < budgets[1] <= budgets[0] <= 8
            assert response.request.url.host == "localhost"
        else:
            with pytest.raises(failure):
                await client.post("https://localhost:8443/v1", content=b"synthetic")
            assert connections == ["::1"]
    assert resolutions == ["localhost"]


@pytest.mark.asyncio
async def test_multi_address_model_reaches_a_later_verified_listener(monkeypatch):
    addresses = [f"10.0.0.{index}" for index in range(1, 6)]
    connections = []

    async def resolve(host, port, *, type):
        return [(0, 0, 0, "", (ip, port)) for ip in addresses]

    async def send(self, request):
        connections.append(request.url.host)
        if request.url.host != addresses[-1]:
            raise httpx.ConnectError("no listener", request=request)
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=LocalModelTransport(trust_env=False), timeout=8) as client:
        response = await client.get("https://models.test/v1")
    assert response.content == b"ok"
    assert connections == addresses
