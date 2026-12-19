"""Optional per-invocation authorization for outbound service requests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token

_EgressAuthorizer = Callable[[str], Awaitable[None]]
_egress_authorizer: ContextVar[_EgressAuthorizer | None] = ContextVar(
    "egress_authorizer", default=None
)


def set_egress_authorizer(authorizer: _EgressAuthorizer) -> Token:
    """Install an async URL authorizer for the current invocation context."""
    return _egress_authorizer.set(authorizer)


def reset_egress_authorizer(token: Token) -> None:
    """Restore the authorizer context to its previous value."""
    _egress_authorizer.reset(token)


async def authorize_request_url(url: str) -> None:
    """Authorize ``url`` when the current invocation installed a guard."""
    authorizer = _egress_authorizer.get()
    if authorizer is not None:
        await authorizer(url)
