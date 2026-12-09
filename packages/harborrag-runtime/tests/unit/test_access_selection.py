"""Which database login each access service reads and writes through."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from harborrag_runtime.application.composition.selection import (
    select_access_admin_service,
    select_access_resources,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CONTROL_DSN = "postgresql+asyncpg://owner:control-secret@db.internal:5432/harborrag"
ACCESS_DSN = "postgresql+asyncpg://harborrag_search:access-secret@db.internal:5432/harborrag"


def _url(engine: AsyncEngine) -> str:
    """Render an engine's URL with its password, to compare two logins."""
    return engine.url.render_as_string(hide_password=False)


@pytest.mark.asyncio
async def test_admin_store_writes_through_control_db_and_search_reads_through_access_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin store runs on the owner login and the search reader on the access login.

    Mutants killed: the admin store built on ``access_db_url``, which is read-only and
    cannot write; and the search reader built on ``control_db_url``, which gives the
    search path the owner login. The admin reader shares the owner login by ruling
    PR6-R3, so it is pinned to ``control_db_url`` too.
    """
    monkeypatch.setenv("HARBORRAG_ENV", "dev")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", CONTROL_DSN)
    monkeypatch.setenv("HARBORRAG_ACCESS_DB_URL", ACCESS_DSN)

    search = select_access_resources()
    admin = select_access_admin_service(forget_key=lambda key_id: None)
    try:
        assert _url(admin.engine) == CONTROL_DSN
        assert admin.service._store.sessions.kw["bind"] is admin.engine
        assert admin.service._reader._engine is admin.engine
        assert _url(search.engine) == ACCESS_DSN
        assert search.service._reader._engine is search.engine
    finally:
        await admin.aclose()
        await search.aclose()
