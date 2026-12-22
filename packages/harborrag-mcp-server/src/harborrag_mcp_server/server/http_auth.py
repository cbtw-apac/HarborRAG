"""Bearer-token authentication for the MCP HTTP side routes.

Administering the server and reading data are separate permissions. Only the static
owner token carries ``ADMIN_SCOPE``, and it reads no data. Reader keys never carry that
scope, and what a key may read comes from its caller, never from token claims.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from harborrag_core.contracts.errors import KeyChecksBusyError
from harborrag_engine.security.access_service import INVALID_KEY_MESSAGE
from harborrag_mcp_server.server.http_responses import error_response
from harborrag_runtime.observability.mcp_telemetry import AuthFailureReason, shared_mcp_telemetry

if TYPE_CHECKING:
    from fastmcp.server.auth import AccessToken, TokenVerifier
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("harborrag.mcp.server.http")

READ_SCOPE = "mcp:read"
ADMIN_SCOPE = "mcp:admin"
_UNAUTHORIZED = 401
_UNAUTHORIZED_BODY = json.dumps(
    {"error": "invalid_token", "error_description": INVALID_KEY_MESSAGE}, separators=(",", ":")
).encode()
_UNAUTHORIZED_HEADERS = [
    (b"content-type", b"application/json"),
    (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode()),
    (b"www-authenticate", f'Bearer error="invalid_token", scope="{READ_SCOPE}"'.encode()),
]

type OwnerHandler = Callable[[Request, str], Awaitable[Response]]


class Unauthorized(Exception):
    """A request lacks the credential or the grant an MCP route requires.

    Args:
        message: What to tell the caller.
        status_code: The HTTP status to answer with, 401 or 403.
        reason: The refusal to count. None when the token verifier already counted it.
    """

    def __init__(
        self, message: str, *, status_code: int, reason: AuthFailureReason | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.reason = reason


OWNER_ROLES: frozenset[str] = frozenset({"owner"})
READER_ROLES: frozenset[str] = frozenset({"reader", "owner"})


async def authenticated_principal(
    request: Request, token_verifier: TokenVerifier, *, roles: frozenset[str]
) -> str:
    """Authenticate the bearer and require one of ``roles``; record the token on the request.

    A reader key (``role: reader``, no admin scope) may list and run tools for the
    tenants its caller reaches. Everything that changes the server stays owner-only.
    The verified token is kept as ``request.state.access_token``, with its role, scopes
    and credential ID beside it.

    A missing and a rejected token get the same message, so a caller cannot tell
    them apart. A verifier that raises is treated as a rejected token, and only the
    exception type is logged. A verifier is free to put the presented token into its
    message or traceback, so logging either would leak the credential. A key that could not
    be checked under load is not rejected: its error propagates, and the request gets 503.

    Args:
        request: The request to authenticate. Its state receives the token.
        token_verifier: Checks the presented bearer token.
        roles: The roles allowed on this route.

    Returns:
        The authenticated principal's ID.

    Raises:
        Unauthorized: The token is missing, rejected or lacks an allowed role.
        KeyChecksBusyError: Too many key checks are waiting to check this one.
    """
    token = bearer_token(request.headers.get("authorization", ""))
    if token is None:
        raise Unauthorized(
            INVALID_KEY_MESSAGE, status_code=401, reason=AuthFailureReason.MISSING_BEARER
        )
    try:
        access = await token_verifier.verify_token(token)
    except KeyChecksBusyError:
        raise
    except Exception as exc:  # noqa: BLE001 - a verifier's message or traceback may hold the token
        logger.warning("Bearer token verification raised %s", type(exc).__name__)
        access = None
    if access is None:
        raise Unauthorized(INVALID_KEY_MESSAGE, status_code=401)
    claims = access.claims or {}
    role = claims.get("role")
    if role not in roles:
        if role == "reader":
            raise Unauthorized(
                "owner role required: a reader key can list and run tools, not change "
                "this server's configuration",
                status_code=403,
                reason=AuthFailureReason.ROLE_DENIED,
            )
        raise Unauthorized(
            "owner role required", status_code=403, reason=AuthFailureReason.ROLE_DENIED
        )
    request.state.access_token = access
    request.state.token_role = role
    request.state.token_scopes = frozenset(access.scopes or ())
    request.state.credential_id = credential_id(access)
    subject = claims.get("sub")
    principal_id = subject if isinstance(subject, str) and subject.strip() else access.client_id
    return principal_id or "authenticated-owner"


def bearer_token(authorization: str) -> str | None:
    """Return the token of a ``Bearer`` authorization header, or None when there is none.

    Args:
        authorization: The ``Authorization`` header's value, empty when absent.

    Returns:
        The stripped token, or None for another scheme or an empty token.
    """
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token.strip():
        return None
    return token.strip()


class McpAuthRefusalCounter:
    """ASGI middleware that answers every 401 on the MCP endpoint the same way.

    FastMCP answers a missing bearer token and a rejected one with different 401s,
    before any HarborRAG code runs. This replaces each with one response, so a caller
    cannot tell a missing key from an invalid, expired or revoked one, and drops the
    original body. A tokenless request is counted as ``missing_token``. The token
    verifier counts rejected tokens, and the side routes count their own refusals.

    Args:
        app: The application to wrap.
        path: The MCP endpoint's path, such as ``/mcp``.
    """

    def __init__(self, app: ASGIApp, *, path: str) -> None:
        self._app = app
        self._path = path.rstrip("/") or "/"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, replacing a 401 answer to an MCP request with the one 401."""
        if scope["type"] != "http" or scope["path"].rstrip("/") != self._path:
            await self._app(scope, receive, send)
            return
        tokenless = _is_tokenless(scope)
        replaced = False

        async def normalizing_send(message: Message) -> None:
            nonlocal replaced
            if replaced:
                return
            if message["type"] == "http.response.start" and message["status"] == _UNAUTHORIZED:
                replaced = True
                if tokenless:
                    shared_mcp_telemetry().record_auth_failure(AuthFailureReason.MISSING_BEARER)
                await _send_unauthorized(send)
                return
            await send(message)

        await self._app(scope, receive, normalizing_send)


def _is_tokenless(scope: Scope) -> bool:
    """Whether the HTTP request in ``scope`` carries no bearer token."""
    authorization = next(
        (value.decode("latin-1") for key, value in scope["headers"] if key == b"authorization"),
        "",
    )
    return bearer_token(authorization) is None


async def _send_unauthorized(send: Send) -> None:
    """Send the one 401 every refused MCP request gets."""
    await send(
        {"type": "http.response.start", "status": _UNAUTHORIZED, "headers": _UNAUTHORIZED_HEADERS}
    )
    await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY, "more_body": False})


def credential_id(access: AccessToken) -> str:
    """Return the ID of the credential a token came from, which keys its request budget.

    A key's token is told apart by its ``subject``, the digest of the whole presented key.
    Its client ID names only the public key ID, which anyone can send with an invented
    secret while the permission store cannot check it, and so spend the real key's budget.
    Any other token is told apart by its client ID.
    """
    claims = access.claims or {}
    if access.subject and "key_id" in claims:
        return access.subject
    if access.client_id:
        return access.client_id
    subject = claims.get("sub")
    return subject if isinstance(subject, str) and subject.strip() else "authenticated-unknown"


def authorize_administration(request: Request) -> None:
    """Require the admin scope that only the static owner token carries.

    Reader keys carry ``mcp:read`` alone and are already refused by ``owner_only``, so
    this check also keeps a token that reaches the playground from administering.

    Args:
        request: A request ``authenticated_principal`` has authenticated.

    Raises:
        Unauthorized: The token lacks the admin scope.
    """
    scopes: frozenset[str] = getattr(request.state, "token_scopes", frozenset())
    if ADMIN_SCOPE in scopes:
        return
    raise Unauthorized(
        "token is not authorized to administer this server",
        status_code=403,
        reason=AuthFailureReason.ROLE_DENIED,
    )


def owner_only(
    token_verifier: TokenVerifier,
) -> Callable[[OwnerHandler], Callable[[Request], Awaitable[Response]]]:
    """Authenticate the owner once and translate rejections into JSON responses."""
    return authenticated(token_verifier, roles=OWNER_ROLES)


def reader_or_owner(
    token_verifier: TokenVerifier,
) -> Callable[[OwnerHandler], Callable[[Request], Awaitable[Response]]]:
    """Guard a playground route for reader keys and the owner token alike."""
    return authenticated(token_verifier, roles=READER_ROLES)


def authenticated(
    token_verifier: TokenVerifier, *, roles: frozenset[str]
) -> Callable[[OwnerHandler], Callable[[Request], Awaitable[Response]]]:
    """Build a decorator that authenticates a route and answers rejections as JSON."""

    def decorate(handler: OwnerHandler) -> Callable[[Request], Awaitable[Response]]:
        async def guarded(request: Request) -> Response:
            try:
                principal_id = await authenticated_principal(request, token_verifier, roles=roles)
            except Unauthorized as exc:
                _count_refusal(exc)
                return error_response(
                    exc.message,
                    status_code=exc.status_code,
                    headers=({"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None),
                )
            try:
                return await handler(request, principal_id)
            except Unauthorized as exc:
                _count_refusal(exc)
                return error_response(exc.message, status_code=exc.status_code)

        return guarded

    return decorate


def _count_refusal(refusal: Unauthorized) -> None:
    """Count a refusal the token verifier has not already counted."""
    if refusal.reason is not None:
        shared_mcp_telemetry().record_auth_failure(refusal.reason)
