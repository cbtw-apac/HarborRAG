"""A real store that refuses HarborRAG's login answers 503 and is named, never the login or host."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_app.operations.errors import error_body

if TYPE_CHECKING:
    import sqlalchemy as sa

pytestmark = [pytest.mark.integration, pytest.mark.acl, pytest.mark.asyncio]

REFUSED_LOGIN = "acme-refused"
REFUSED_PASSWORD = "refused-canary-0001"


def _assert_named(refused: BaseException, dependency: str, *, hidden: tuple[str, ...]) -> None:
    """Assert the answer is a 503 naming ``dependency`` and holds none of ``hidden``."""
    body = error_body(refused)

    assert (body.status, body.code) == (503, "dependency_unavailable")
    assert body.details == {"dependency": dependency}
    assert not [value for value in hidden if value in body.message]


async def test_falkordb_refusing_the_login_is_named_graph(acl_falkordb_url: str) -> None:
    """FalkorDB answers a refused login through the Redis client, and still reads as ``graph``.

    Mutant killed: the dependency read from the traceback, whose innermost frames are Redis's.
    """
    url = urlsplit(acl_falkordb_url)
    client = FalkorDBClient(
        host=url.hostname or "",
        port=url.port or 6379,
        username=REFUSED_LOGIN,
        password=REFUSED_PASSWORD,
        graph_name="harborrag",
        ssl=False,
        max_connections=1,
        connect_timeout_seconds=5,
        operation_timeout_seconds=5,
    )

    with pytest.raises(Exception) as refused:
        await client.connect()

    _assert_named(
        refused.value, "graph", hidden=(REFUSED_LOGIN, REFUSED_PASSWORD, url.hostname or "?")
    )


@pytest.mark.xdist_group("acl_postgres")
async def test_postgres_refusing_the_login_is_named_postgres(acl_postgres_url: sa.URL) -> None:
    """A refused PostgreSQL password reads as ``postgres``, without the login or the host.

    Mutant killed: only lost connections named, which answers ``500 internal_error``.
    """
    refused_url = acl_postgres_url.set(password=REFUSED_PASSWORD)
    engine = create_control_plane_engine(
        refused_url.render_as_string(hide_password=False), poolclass=NullPool
    )

    with pytest.raises(Exception) as refused:
        async with engine.connect():
            pass
    await engine.dispose()

    _assert_named(
        refused.value,
        "postgres",
        hidden=(refused_url.username or "?", REFUSED_PASSWORD, refused_url.host or "?"),
    )
