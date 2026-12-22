"""The 2.1.0 upgrade guide's SQL finds and removes the rows of tenant ``*`` on PostgreSQL.

The guide says that its statements run before and after the upgrade, so each test runs the
statements read from the guide on a 2.0.1 database and on the same database migrated to head.
"""

from __future__ import annotations

import asyncio
import re
import textwrap
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import asyncpg
import pytest
import sqlalchemy as sa
from alembic import command

from harborrag_adapters.repositories.database.control_plane.migrations import _build_config

from .sync_database import SyncDatabase
from .test_access_backfill_migration import _insert

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.xdist_group("acl_postgres"),
]

GUIDE = Path(__file__).resolve().parents[4] / "docs/users/upgrading/2.1.0.md"
SECTION = re.compile(r"^## 10\. Remove rows in the wildcard tenant\n(.*?)^## ", re.DOTALL | re.M)
SQL_BLOCK = re.compile(r"^( *)```sql\n(.*?)^\1```", re.DOTALL | re.M)
RELEASE_2_0_1 = "0051"
"""The last revision of 2.0.1."""
WILDCARD = "*"
"""The tenant 2.0.x let a caller write rows into, which 2.1.0 refuses."""
SEEDED = {"activity": 1, "documents": 1, "jobs": 1, "projects": 1, "sources": 1}
"""Rows of tenant ``*`` per table before the cleanup."""


def _guide_statements() -> tuple[str, str]:
    """Return the guide's find query and its removal block."""
    section = SECTION.search(GUIDE.read_text(encoding="utf-8"))
    assert section is not None
    blocks = [textwrap.dedent(body) for _, body in SQL_BLOCK.findall(section[1])]
    find = next(block for block in blocks if block.startswith("WITH counts"))
    remove = next(block for block in blocks if block.startswith("BEGIN;"))
    return find, remove


def _on_connection[T](url: sa.URL, work: Callable[[asyncpg.Connection], Awaitable[T]]) -> T:
    """Run ``work`` on its own connection, which takes a whole script as psql does."""

    async def run() -> T:
        connection = await asyncpg.connect(
            url.set(drivername="postgresql").render_as_string(hide_password=False)
        )
        try:
            return await work(connection)
        finally:
            await connection.close()

    return asyncio.run(run())


def _seed(database: SyncDatabase, tenant_id: str, prefix: str) -> None:
    """Store a project, a connection, a document, a job and an activity entry of one tenant."""
    project, source = f"{prefix}-project", f"{prefix}-source"
    _insert(database, "projects", [{"id": project, "tenant_id": tenant_id}])
    _insert(
        database,
        "sources",
        [{"id": source, "tenant_id": tenant_id, "project_id": project, "source_key": source}],
    )
    _insert(
        database,
        "documents",
        [{"document_id": f"{prefix}-doc", "tenant_id": tenant_id, "connection_id": source}],
    )
    _insert(database, "jobs", [{"id": f"{prefix}-job", "tenant_id": tenant_id, "dry_run": False}])
    _insert(database, "activity", [{"id": f"{prefix}-activity", "tenant_id": tenant_id}])


@pytest.fixture(params=[RELEASE_2_0_1, "head"])
def seeded_url(request: pytest.FixtureRequest, empty_database_url: sa.URL) -> Iterator[sa.URL]:
    """Yield a 2.0.1 database with rows in ``*`` and in ``acme``, migrated to the parameter."""
    database = SyncDatabase(empty_database_url)
    config = _build_config(database.dsn)
    try:
        command.upgrade(config, RELEASE_2_0_1)
        _seed(database, WILDCARD, "wild")
        _seed(database, "acme", "acme")
        command.upgrade(config, request.param)
        yield empty_database_url
    finally:
        database.close()


def test_guide_removes_every_wildcard_row_and_no_other(seeded_url: sa.URL) -> None:
    """The find query lists the ``*`` rows; the block removes all but the activity entry.

    Mutant killed: the block deletes from ``mcp_api_keys``, whose trigger refuses every
    change after ``0055``, so on an upgraded database it stops and removes nothing.
    """
    find, remove = _guide_statements()

    async def clean(connection: asyncpg.Connection) -> list[dict[str, int]]:
        found = [dict(await connection.fetch(find))]
        await connection.execute(remove)
        found.append(dict(await connection.fetch(find)))
        found.append(dict(await connection.fetch(find.replace("'*'", "'acme'"))))
        return found

    before, after, other_tenant = _on_connection(seeded_url, clean)

    assert before == SEEDED
    assert after == {"activity": 1}
    assert other_tenant == SEEDED
