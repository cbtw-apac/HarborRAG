"""Answer a request whose key could not be checked under load with a 503 to retry.

Such a key is neither accepted nor refused. A 401 would tell a client with a valid key to
drop it, and accepting it would let a flood of invented keys open sessions.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastmcp.server.auth import TokenVerifier
from starlette.middleware import Middleware

from harborrag_core.contracts.errors import KeyChecksBusyError
from harborrag_mcp_server.server.access_refusals import refusal_status, refusal_text
from harborrag_mcp_server.server.http_responses import error_response

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("harborrag.mcp.server.key_checks")

_RETRY_AFTER_SECONDS = 1


class BusyKeyChecks:
    """ASGI middleware that answers ``KeyChecksBusyError`` with 503 and ``Retry-After``.

    It wraps the bearer check, which runs before any route, so ``/mcp`` and the side routes
    answer alike.

    Args:
        app: The application to wrap, its bearer check included.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, and answer 503 when its key could not be checked."""
        try:
            await self._app(scope, receive, send)
        except KeyChecksBusyError as exc:
            logger.warning("MCP request refused: too many key checks are waiting")
            response = error_response(
                refusal_text(exc),
                status_code=refusal_status(exc),
                headers={"Retry-After": str(_RETRY_AFTER_SECONDS)},
            )
            await response(scope, receive, send)


class KeyVerifier(TokenVerifier):
    """A token verifier whose server answers a key check shed under load with 503."""

    def get_middleware(self) -> list[Middleware]:
        """Return FastMCP's authentication middleware, wrapped in ``BusyKeyChecks``."""
        return [Middleware(BusyKeyChecks), *super().get_middleware()]
