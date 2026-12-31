"""The only HTTP transport for General Chat inference, including helper models."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx

_PRIVATE_NETWORKS = tuple(map(ipaddress.ip_network, (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "::1/128", "fc00::/7",
)))


def _local_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address
    return any(address in network for network in _PRIVATE_NETWORKS)


class LocalModelTransport(httpx.AsyncHTTPTransport):
    """Pin the connection to a checked address, retaining the configured TLS name.

    Called only for administrator-selected model origins. A local DNS answer
    cannot authorize a second lookup, an HTTP redirect or a proxy fallback.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        denied = "General Chat requires an approved local model endpoint"
        if url.scheme not in ("http", "https") or not url.host or url.userinfo or "%" in url.host:
            raise httpx.ConnectError(denied, request=request)
        try:
            async with asyncio.timeout(4):
                answers = await asyncio.get_running_loop().getaddrinfo(
                    url.host, url.port or (443 if url.scheme == "https" else 80),
                    type=socket.SOCK_STREAM,
                )
        except (OSError, TimeoutError, UnicodeError) as exc:
            raise httpx.ConnectError(denied, request=request) from exc
        candidates = [row[4][0] for row in answers]
        if not candidates or not all(_local_address(addr) for addr in candidates):
            raise httpx.ConnectError(denied, request=request)
        # A local name can resolve to both loopbacks while the model listens
        # on only one. Use the same checked DNS answer and one connect budget.
        # Never resend a request after a write, response or stream failure.
        addresses = list(dict.fromkeys(candidates))
        timeout = request.extensions.get("timeout") or {}
        budget = timeout.get("connect")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget if budget is not None else None
        for index, address in enumerate(addresses):
            extensions = {**request.extensions, "sni_hostname": url.raw_host.decode("ascii")}
            if deadline is not None:
                extensions["timeout"] = {**timeout, "connect": max(0, deadline - loop.time())}
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=address),
                headers=request.headers,
                stream=request.stream,
                extensions=extensions,
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if index + 1 == len(addresses) or (deadline is not None and loop.time() >= deadline):
                    raise
        raise httpx.ConnectError(denied, request=request)
