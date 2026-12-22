"""The caller behind an MCP request, resolved only from the HarborRAG key it presented.

Every caller comes from ``AccessService.context_for_key``; nothing here rebuilds one from
token claims or tool arguments. The raw key is never kept on a token or logged.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from fastmcp.server.auth import AccessToken
from pydantic import PrivateAttr, SecretStr

from harborrag_core.contracts.errors import HarborAuthError, HarborAuthorizationUnavailableError
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.security.access_service import INVALID_KEY_MESSAGE
from harborrag_mcp_server.server.http_auth import READ_SCOPE

if TYPE_CHECKING:
    from harborrag_engine.security import AccessService

type CallerSource = Callable[[], Awaitable[CallerAccess]]
"""Resolves the caller of the current call: from the request on HTTP, from a key on stdio."""

PERMISSIONS_UNAVAILABLE_MESSAGE = "permission store unavailable"
_READER_ROLE = "reader"
_BINDING_SECRET_BYTES = 32


class KeyAccessToken(AccessToken):
    """The FastMCP token of a verified HarborRAG key, carrying the key's caller.

    The caller is a private attribute, so it never appears in a dump or ``repr``.
    ``client_id`` names the key. ``subject`` is the session binding of the presented key,
    which also keys the request limiter, and ``claims["sub"]`` names the principal. A token
    made while the permission store could not be read carries no caller.

    MCP binds each session to the token's ``client_id``, issuer and ``subject``. The
    binding is a keyed digest of the whole presented key, so it is the same whether or
    not the store answered. A session therefore lives through an outage and its calls
    answer unavailable, while the key's ID with another secret cannot join it, even
    when the store cannot check the secret. A blank binding is refused, because the
    session would then be bound on the key ID alone.
    """

    _caller: CallerAccess | None = PrivateAttr(default=None)

    @classmethod
    def for_caller(cls, access: CallerAccess, *, session_binding: str) -> KeyAccessToken:
        """Make the token of a key whose caller was resolved.

        Args:
            access: The caller, groups and grants ``context_for_key`` returned.
            session_binding: The keyed digest of the presented key; never blank.

        Returns:
            A reader token that expires with the key and holds ``access``.
        """
        principal_id = access.caller.principal_id
        token = cls(
            token="",
            client_id=f"key:{access.key_id}",
            subject=_required_binding(session_binding),
            scopes=[READ_SCOPE],
            expires_at=int(access.key_expires_at.timestamp()),
            claims={"sub": principal_id, "role": _READER_ROLE, "key_id": access.key_id},
        )
        token._caller = access
        return token

    @classmethod
    def permissions_unavailable(cls, key_id: str, *, session_binding: str) -> KeyAccessToken:
        """Make the token of a well-formed key whose permissions could not be read.

        The session may open, and every call made with the token answers unavailable.
        It keeps the reader role, so a side route does not report the outage as a role
        refusal.

        Args:
            key_id: The public ID of the presented key.
            session_binding: The keyed digest of the presented key; never blank.

        Returns:
            A reader token with no caller.
        """
        return cls(
            token="",
            client_id=f"key:{key_id}",
            subject=_required_binding(session_binding),
            scopes=[READ_SCOPE],
            claims={"role": _READER_ROLE, "key_id": key_id},
        )


def _required_binding(session_binding: str) -> str:
    """Return ``session_binding``, refusing a blank one as a programming error."""
    if not session_binding.strip():
        raise HarborInvariantError("a key token needs a session binding")
    return session_binding


def session_binder() -> Callable[[str], str]:
    """Return a function that digests a presented key into its MCP session binding.

    The digest is an HMAC-SHA256 under a random secret held only in memory, so it reveals
    nothing about the key and matches no stored key hash. Sessions live in one process
    and so does the secret.

    Returns:
        The digest function, the same for one key on every request.
    """
    secret = secrets.token_bytes(_BINDING_SECRET_BYTES)

    def bind(raw_key: str) -> str:
        return hmac.new(secret, raw_key.encode("utf-8"), hashlib.sha256).hexdigest()

    return bind


def caller_of_token(token: AccessToken | None) -> CallerAccess:
    """Return the caller a verified key token carries.

    Args:
        token: The request's access token, if any.

    Returns:
        The caller of the key the token was made for.

    Raises:
        HarborAuthError: There is no token, or it is not a key token, such as the owner
            token (``forbidden`` is unset).
        HarborAuthorizationUnavailableError: The key's permissions could not be read.
    """
    if not isinstance(token, KeyAccessToken):
        raise HarborAuthError(INVALID_KEY_MESSAGE)
    if token._caller is None:
        raise HarborAuthorizationUnavailableError(PERMISSIONS_UNAVAILABLE_MESSAGE)
    return token._caller


async def request_caller() -> CallerAccess:
    """Return the caller of the current HTTP request; a ``CallerSource`` for HTTP.

    Returns:
        The caller of the key the request presented.

    Raises:
        HarborAuthError: The request has no key token.
        HarborAuthorizationUnavailableError: The key's permissions could not be read.
    """
    from fastmcp.server.dependencies import get_access_token

    return caller_of_token(get_access_token())


def key_caller(access: AccessService, raw_key: SecretStr) -> CallerSource:
    """Build the caller source of a key the process holds, such as the stdio key.

    The key is resolved on every call, so a revocation applies within the cache time.

    Args:
        access: Resolves the key against the permission store.
        raw_key: The key, kept secret.

    Returns:
        A source that resolves ``raw_key`` each time it is awaited.
    """

    async def caller() -> CallerAccess:
        return await access.context_for_key(raw_key.get_secret_value())

    return caller
