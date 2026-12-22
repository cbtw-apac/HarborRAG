"""Bearer verification for the MCP server: HarborRAG keys, counted refusals, composites.

Every key is checked by the access service; nothing here stores or compares a key
itself. A verifier answers ``None`` for every refused bearer, so FastMCP sends one 401,
and it never logs or keeps the presented key. A key that could not be checked under load is
not refused: ``KeyChecksBusyError`` leaves every verifier here, and the request gets a 503.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    KeyChecksBusyError,
)
from harborrag_core.security.api_keys import parse_key
from harborrag_mcp_server.server.http_auth import READ_SCOPE
from harborrag_runtime.observability.mcp_telemetry import AuthFailureReason, McpTelemetry

if TYPE_CHECKING:
    from fastmcp.server.auth import TokenVerifier

    from harborrag_engine.security import AccessService

logger = logging.getLogger("harborrag.mcp.server.api_keys")


def create_access_key_verifier(access: AccessService) -> TokenVerifier:
    """Verify each bearer as a HarborRAG key and carry the key's caller on the token.

    ``access`` checks the key against the permission store and caches its caller for
    at most 60 seconds. Every bad key gets ``None``, so FastMCP answers the same 401.
    When the store cannot be read, a well-formed key still opens the session, with a
    token whose calls answer unavailable. A key that was not checked because too many
    unknown ones wait raises ``KeyChecksBusyError``, so its request is answered 503 and
    opens no session: a flood of invented keys would leave none for real ones. A malformed
    bearer never reaches the store.
    Any other failure is raised, for ``create_counting_verifier`` to refuse and count as
    the server's fault rather than the key's. Each token binds its MCP session to a digest
    of the presented key, the same in an outage.

    Args:
        access: Resolves keys to callers.

    Returns:
        The token verifier.
    """
    from fastmcp.server.auth import AccessToken

    from harborrag_mcp_server.server.callers import KeyAccessToken, session_binder
    from harborrag_mcp_server.server.key_checks import KeyVerifier

    bind = session_binder()

    class AccessKeyVerifier(KeyVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            try:
                return KeyAccessToken.for_caller(
                    await access.context_for_key(token), session_binding=bind(token)
                )
            except KeyChecksBusyError:
                raise
            except HarborAuthError:
                return None
            except HarborAuthorizationUnavailableError as exc:
                parsed = parse_key(token)
                if parsed is None:
                    return None
                logger.warning(
                    "MCP permission lookup for key %s failed: %s",
                    parsed.key_id,
                    type(exc.__cause__ or exc).__name__,
                )
                return KeyAccessToken.permissions_unavailable(
                    parsed.key_id, session_binding=bind(token)
                )

    return AccessKeyVerifier(required_scopes=[READ_SCOPE])


def create_counting_verifier(verifier: TokenVerifier, telemetry: McpTelemetry) -> TokenVerifier:
    """Refuse and count every bearer token that ``verifier`` refuses or fails to check.

    A verifier that raises is counted as a verifier error, its error is logged by type
    only, and the bearer is refused, so a fault in the check gives a 401 and never a
    session or a 500. ``KeyChecksBusyError`` is the exception: a key that could not be
    checked under load is neither refused nor a fault, so the error is raised on for the
    503 and nothing is counted.

    Give it to the transport only: its middleware checks the bearer of every request, the
    side routes' included, so a side route that counted as well would count twice. Wrap the
    outermost verifier only. Inside a composite, a token one verifier refuses can still be
    accepted by the next.
    """
    from fastmcp.server.auth import AccessToken

    from harborrag_mcp_server.server.key_checks import KeyVerifier

    class CountingVerifier(KeyVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            try:
                access = await verifier.verify_token(token)
            except KeyChecksBusyError:
                raise
            except Exception as exc:  # noqa: BLE001 - the auth boundary never leaks a 500
                logger.error("MCP key verification failed: %s", type(exc).__name__)
                telemetry.record_auth_failure(AuthFailureReason.VERIFIER_ERROR)
                return None
            if access is None:
                telemetry.record_auth_failure(AuthFailureReason.REJECTED_BEARER)
            return access

    return CountingVerifier(required_scopes=verifier.required_scopes)


def create_composite_verifier(verifiers: Sequence[TokenVerifier]) -> TokenVerifier:
    """Accept a bearer that any one of ``verifiers`` accepts; the first match wins.

    ``local`` always pairs the owner token with HarborRAG keys; ``api_key`` pairs it only
    when ``HARBORRAG_MCP_BEARER_TOKEN`` is set. The status UI then keeps its configuration
    editor while every tool call presents a key. Each verifier applies its own claims, and
    nothing is merged.
    """
    from fastmcp.server.auth import AccessToken

    from harborrag_mcp_server.server.key_checks import KeyVerifier

    if not verifiers:
        raise ValueError("composite verifier needs at least one verifier")

    class CompositeVerifier(KeyVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            for verifier in verifiers:
                access = await verifier.verify_token(token)
                if access is not None:
                    return access
            return None

    return CompositeVerifier(required_scopes=[READ_SCOPE])
