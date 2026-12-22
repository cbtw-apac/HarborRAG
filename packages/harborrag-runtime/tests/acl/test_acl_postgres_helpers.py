"""The PostgreSQL test helpers keep the passwords they generate out of errors and logs."""

from __future__ import annotations

import logging
import secrets
import traceback
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_runtime.testing.acl_postgres import enable_search_login

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

SQLALCHEMY_LOGGER = "sqlalchemy.engine"
SEARCH_LOGIN = "harborrag_search"
SENTINEL_PASSWORD = "sentinel-login-password-0123456789"
"""Stands in for the generated password, so a test can look for it."""


@pytest.mark.contract
async def test_refused_login_change_names_no_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that refuses the change gets an error naming the role, not the statement.

    SQLite refuses the statements as PostgreSQL refuses a missing role, with the statement in
    the driver's message. Mutant killed: the driver's error re-raised, which hands callers
    the statement and the driver's message instead of the role.
    """
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _size: SENTINEL_PASSWORD)

    with pytest.raises(RuntimeError) as raised:
        await enable_search_login(f"sqlite+aiosqlite:///{tmp_path / 'refusing.db'}")

    printed = "".join(traceback.format_exception(raised.value))
    assert str(raised.value) == f"could not let {SEARCH_LOGIN} log in: OperationalError"
    assert SENTINEL_PASSWORD not in printed


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_new_login_password_never_reaches_the_sqlalchemy_log(
    acl_postgres_url: sa.URL, caplog: pytest.LogCaptureFixture
) -> None:
    """With SQLAlchemy logging every statement, parameter and row, no record has the password.

    The login works afterwards, so the password did reach the server.

    Mutants killed: the password written into the statement text, as an ``ALTER ROLE``
    literal; and the engine that runs the change showing its bound parameters.
    """
    caplog.set_level(logging.DEBUG, logger=SQLALCHEMY_LOGGER)

    login_url = sa.make_url(
        await enable_search_login(acl_postgres_url.render_as_string(hide_password=False))
    )
    logged = [record.getMessage() for record in caplog.records]
    caplog.set_level(logging.WARNING, logger=SQLALCHEMY_LOGGER)
    engine = create_async_engine(login_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            current_user = await connection.scalar(sa.text("SELECT current_user"))
    finally:
        await engine.dispose()

    assert login_url.password
    assert any("ALTER ROLE" in message for message in logged)
    assert not [message for message in logged if login_url.password in message]
    assert current_user == SEARCH_LOGIN
