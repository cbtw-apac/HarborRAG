"""The reader application judges the control database login it really has, on PostgreSQL.

Only the retrieval connect is a stand-in: the settings provider, both login checks and the
migrated database are the real ones. Outside dev the permission lookups use the search login.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_runtime.composition.readers import ReaderApplication, open_reader_application
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.testing.acl_postgres import enable_login

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.xdist_group("acl_postgres"),
]

MCP_LOGIN = "harborrag_mcp"
MCP_READER_ROLE = "harborrag_mcp_read"
_CONNECT_RETRIEVAL = "harborrag_runtime.retrieval.composition.connect_retrieval_service"


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the retrieval connect with a stand-in that records whether it was reached."""
    stand_in = AsyncMock(return_value=AsyncMock())
    monkeypatch.setattr(_CONNECT_RETRIEVAL, stand_in)
    return stand_in


async def _owner_execute(owner_url: sa.URL, *statements: str) -> None:
    """Run and commit the statements as the database owner."""
    engine = create_async_engine(owner_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            for statement in statements:
                await connection.execute(sa.text(statement))
    finally:
        await engine.dispose()


async def _login_url(owner_url: sa.URL, role: str) -> str:
    """Let ``role`` log in with a fresh password and return its URL."""
    return await enable_login(owner_url.render_as_string(hide_password=False), role)


@pytest_asyncio.fixture
async def custom_reader(acl_postgres_url: sa.URL) -> AsyncIterator[str]:
    """Yield a login of the operator's own that reads through the MCP reader role."""
    login = f"custom_reader_{uuid4().hex[:12]}"
    await _owner_execute(acl_postgres_url, f"CREATE ROLE {login} NOLOGIN IN ROLE {MCP_READER_ROLE}")
    yield login
    await _owner_execute(acl_postgres_url, f"DROP OWNED BY {login}", f"DROP ROLE {login}")


def _application(env: str, control_url: str, search_url: sa.URL) -> ReaderApplication:
    """Build the reader application on ``control_url``, with the search login for permissions."""
    return open_reader_application(
        RuntimeSettings(
            env=env,  # type: ignore[arg-type]  # one of the setting's own values
            control_db_url=SecretStr(control_url),
            access_db_url=SecretStr(search_url.render_as_string(hide_password=False)),
        )
    )


@pytest.mark.parametrize("env", ["staging", "prod"])
async def test_an_owner_login_is_refused_outside_dev(
    env: str, acl_postgres_url: sa.URL, search_login_url: sa.URL, connect: AsyncMock
) -> None:
    """The database owner stops the start before retrieval connects, and the error names it.

    Kills: a check that answers only for ``harborrag_mcp``, so an owner URL left in the
    environment is served without a word.
    """
    owner_url = acl_postgres_url.render_as_string(hide_password=False)
    application = _application(env, owner_url, search_login_url)

    try:
        with pytest.raises(HarborConfigurationError) as refused:
            await application.start()
    finally:
        await application.aclose()

    assert str(refused.value).startswith(f"Postgres login {acl_postgres_url.username} reaches ")
    assert "point HARBORRAG_CONTROL_DB_URL at the harborrag_mcp login" in str(refused.value)
    assert "write acl_api_keys" in str(refused.value)
    assert str(acl_postgres_url.password) not in str(refused.value)
    connect.assert_not_awaited()


async def test_a_custom_login_that_can_write_is_refused_outside_dev(
    acl_postgres_url: sa.URL, search_login_url: sa.URL, custom_reader: str, connect: AsyncMock
) -> None:
    """A login of the operator's own passes while it only reads, and is refused once it writes.

    Kills: every login but ``harborrag_mcp`` refused by its name, which breaks a deployment
    with a read-only login of its own, and a write privilege missed on such a login.
    """
    control_url = await _login_url(acl_postgres_url, custom_reader)
    reading = _application("prod", control_url, search_login_url)
    try:
        await reading.start()
    finally:
        await reading.aclose()
    connect.assert_awaited_once()

    await _owner_execute(acl_postgres_url, f"GRANT INSERT ON acl_api_keys TO {custom_reader}")
    writing = _application("prod", control_url, search_login_url)
    try:
        with pytest.raises(HarborConfigurationError) as refused:
            await writing.start()
    finally:
        await writing.aclose()

    assert str(refused.value).startswith(f"Postgres login {custom_reader} reaches 1 tables")
    assert str(refused.value).endswith(": write acl_api_keys")
    connect.assert_awaited_once()


async def test_the_shipped_reader_login_starts_outside_dev(
    acl_postgres_url: sa.URL, search_login_url: sa.URL, connect: AsyncMock
) -> None:
    """The login every shipped launcher uses passes the check in prod.

    Kills: a check so strict that the shipped login or its migrated grants are refused.
    """
    control_url = await _login_url(acl_postgres_url, MCP_LOGIN)
    application = _application("prod", control_url, search_login_url)

    try:
        await application.start()
    finally:
        await application.aclose()

    connect.assert_awaited_once()


async def test_an_owner_login_is_served_with_a_warning_in_dev(
    acl_postgres_url: sa.URL,
    search_login_url: sa.URL,
    connect: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A developer's own control database, read as its owner, still serves in dev.

    Kills: the refusal applied in dev too, which stops a checkout server that reads a
    developer's own database.
    """
    owner_url = acl_postgres_url.render_as_string(hide_password=False)
    application = _application("dev", owner_url, search_login_url)

    try:
        with caplog.at_level(logging.WARNING):
            await application.start()
    finally:
        await application.aclose()

    connect.assert_awaited_once()
    assert "reader.control_login_over_privileged" in caplog.text
