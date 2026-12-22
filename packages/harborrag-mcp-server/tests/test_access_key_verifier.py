"""The HarborRAG key verifier, wired as the launched server wires it, and the composite verifier.

Every key is synthetic; a test never prints one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.grants import CallerAccess
from harborrag_mcp_server.server.api_keys import (
    create_access_key_verifier,
    create_composite_verifier,
    create_counting_verifier,
)
from harborrag_mcp_server.server.callers import KeyAccessToken, caller_of_token
from harborrag_runtime.composition.access import open_access_resources
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.observability.mcp_telemetry import McpTelemetry

pytestmark = pytest.mark.unit

_STORE_SECRET = "hunter2-canary"
"""A password the error of a broken store carries; no log may repeat it."""


class _BrokenAccess:
    """An access service whose lookups fail with an error that quotes a database URL."""

    async def context_for_key(self, raw_key: str) -> CallerAccess:
        """Fail the way a driver bug would, with the URL in the message."""
        del raw_key
        raise RuntimeError(f"postgresql://reader:{_STORE_SECRET}@db.internal/x")


@pytest.mark.acl
@pytest.mark.asyncio
async def test_the_wired_verifier_opens_an_unavailable_session_without_access_tables(
    tmp_path: Path,
) -> None:
    """Through the runtime's access composition, a store without access tables is an outage.

    A well-formed key opens a session whose calls answer unavailable, and a malformed one
    is refused without a lookup.

    Kills: a missing access table read as an unknown key (401), and a token that carries a
    caller when no permission could be read.
    """
    settings = RuntimeSettings(control_db_url=f"sqlite+aiosqlite:///{tmp_path}/empty.db")
    resources = open_access_resources(settings)
    verifier = create_access_key_verifier(resources.service)
    try:
        token = await verifier.verify_token(generate_key(settings.env).raw_key)
        malformed = await verifier.verify_token("not-a-harborrag-key")
    finally:
        await resources.aclose()

    assert isinstance(token, KeyAccessToken)
    with pytest.raises(HarborAuthorizationUnavailableError):
        caller_of_token(token)
    assert malformed is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_an_unexpected_verifier_failure_denies_and_logs_only_its_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lookup that fails unexpectedly denies the bearer and logs the error class only.

    The counting wrapper, which the server puts around every verifier, does both.

    Kills: an unexpected error escaping as a 500, and its message, which can hold a
    database password, written to the log.
    """
    keys = create_access_key_verifier(_BrokenAccess())  # type: ignore[arg-type]  # a stand-in
    verifier = create_counting_verifier(keys, McpTelemetry())

    with caplog.at_level("ERROR", logger="harborrag.mcp.server.api_keys"):
        denied = await verifier.verify_token(generate_key("dev").raw_key)

    assert denied is None
    assert "RuntimeError" in caplog.text
    assert _STORE_SECRET not in caplog.text


@pytest.mark.asyncio
async def test_composite_verifier_accepts_whichever_verifier_knows_the_token() -> None:
    """The composite answers with the first verifier that accepts a bearer, or refuses it."""
    owner = StaticTokenVerifier(
        tokens={"owner-token": {"client_id": "o", "role": "owner", "scopes": ["mcp:read"]}}
    )
    reader = StaticTokenVerifier(
        tokens={"reader-token": {"client_id": "r", "role": "reader", "scopes": ["mcp:read"]}}
    )
    composite = create_composite_verifier([owner, reader])

    owner_token = await composite.verify_token("owner-token")
    reader_token = await composite.verify_token("reader-token")

    assert owner_token is not None
    assert owner_token.claims["role"] == "owner"
    assert reader_token is not None
    assert reader_token.claims["role"] == "reader"
    assert await composite.verify_token("nope") is None
    with pytest.raises(ValueError, match="at least one verifier"):
        create_composite_verifier([])
