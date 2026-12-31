"""Contract tests for the explicit admin-only public Donsetch probe."""

import asyncio

from fastapi import Request
from fastapi.routing import APIRoute

from app.api.routes import general_access


def test_public_probe_is_a_post_protected_by_admin_and_csrf_dependencies():
    route = next(
        route
        for route in general_access.router.routes
        if isinstance(route, APIRoute) and route.path == "/general-chat/probe-donsetch"
    )

    assert route.methods == {"POST"}
    dependencies = {
        dependency.call.__name__ for dependency in route.dependant.dependencies
    }
    assert "require_admin_role" in dependencies
    assert "csrf_protect" in dependencies


def test_public_probe_route_runs_the_public_worker_operation(monkeypatch):
    calls = []

    async def fake_probe(*, public):
        calls.append(public)
        return {"ok": True}

    monkeypatch.setattr(general_access, "_probe_donsetch", fake_probe)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/general-chat/probe-donsetch",
            "headers": [],
        }
    )

    result = asyncio.run(
        general_access.probe_donsetch(
            request, _admin={"role": "admin"}, _csrf_token="valid"
        )
    )

    assert result == {"ok": True}
    assert calls == [True]
