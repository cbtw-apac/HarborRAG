"""``count_hidden_rows`` counts, per table, the stored rows that no listing shows.

A listing skips a row in tenant ``*`` and a row that fails its record's validation, and says
so only in the log. The count is what lets an operator's tool name the table.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.hidden_rows import count_hidden_rows
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schemas import ProjectRow, SourceRow
from harborrag_adapters.repositories.database.control_plane.schemas_settings import (
    SettingRevisionRow,
)
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_adapters.repositories.database.ingestion_control.schema import INGESTION_TASKS
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.connection import ConnectionBuilder, ConnectionStatus
from harborrag_core.domain.hidden_rows import HiddenRows
from harborrag_core.domain.project import Project
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.context import AccessContext

pytestmark = [pytest.mark.contract, pytest.mark.acl, pytest.mark.asyncio]

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
PLATFORM = StorageOperationContext.platform("op")
TENANT = "acme"
WILDCARD = "*"


async def _seed_readable(sessions: SessionFactory) -> None:
    """Store one project and one connection that ``acme`` can read."""
    await SqlProjectRepository(sessions).create(
        Project(id="demo", tenant_id=TENANT, name="Demo", collection="demo")
    )
    await SqlConnectionRepository(sessions).put(
        ConnectionBuilder.for_new(tenant_id=TENANT, project_id="demo", connection_id="good")
        .source_type("jira")
        .credentials({"api_token": {"secret_ref": "secret://db/a"}})
        .secret_refs(["secret://db/a"])
        .build()
    )


async def _insert_connection(
    sessions: SessionFactory,
    connection_id: str,
    *,
    tenant_id: str,
    credentials: dict[str, str],
    status: ConnectionStatus = "active",
) -> None:
    """Write a connection row directly, past the checks a repository write makes."""
    async with sessions.begin() as session:
        await session.execute(
            sa.insert(SourceRow).values(
                id=f"pk-{connection_id}",
                tenant_id=tenant_id,
                project_id="demo",
                connection_id=connection_id,
                source_key=f"demo/{connection_id}",
                source_type="jira",
                name=connection_id,
                credentials=credentials,
                config_json={},
                tuning={},
                secret_refs=[],
                status=status,
                version=1,
                created_by="system",
                updated_by="system",
                created_at=NOW,
                updated_at=NOW,
            )
        )


async def test_no_table_is_named_while_every_row_can_be_listed(sessions: SessionFactory) -> None:
    """Rows a listing shows are not counted.

    Mutant killed: every row of a table counted, which would warn on each healthy install.
    """
    await _seed_readable(sessions)

    assert await count_hidden_rows(sessions, PLATFORM) == ()


async def test_a_row_that_fails_validation_is_counted_in_its_table(
    sessions: SessionFactory,
) -> None:
    """A connection of ``acme`` that holds a plain secret is counted; its good one is not.

    Mutants killed: only tenant ``*`` looked for, which leaves the row's own tenant without
    a trace of it; the row counted as a wildcard row, which sends the operator to the
    wrong instructions.
    """
    await _seed_readable(sessions)
    await _insert_connection(
        sessions, "bad", tenant_id=TENANT, credentials={"token": "demo-token-000"}
    )

    hidden = await count_hidden_rows(sessions, PLATFORM)

    assert hidden == (HiddenRows(table="sources", wildcard=0, invalid=1),)


async def test_a_deleted_connection_that_fails_validation_is_not_counted(
    sessions: SessionFactory,
) -> None:
    """A connection deleted without a purge keeps its row, which no listing reads or logs.

    Mutant killed: the row counted anyway, which warns on every run about a connection that
    is gone and sends the operator to a log line nothing writes.
    """
    await _seed_readable(sessions)
    await _insert_connection(
        sessions,
        "gone",
        tenant_id=TENANT,
        credentials={"token": "demo-token-000"},
        status="deleted",
    )

    assert await count_hidden_rows(sessions, PLATFORM) == ()


async def test_wildcard_rows_are_counted_once_in_each_table(sessions: SessionFactory) -> None:
    """Every table that holds a ``*`` row is named, and the row is not also counted as invalid.

    A ``*`` row fails its record's validation too. Mutants killed: that failure counted a
    second time; a table left out of the read, one per table.
    """
    async with sessions.begin() as session:
        await session.execute(
            sa.insert(ProjectRow).values(
                id="demo",
                tenant_id=WILDCARD,
                name="Legacy",
                collection="legacy",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await session.execute(
            sa.insert(SettingRevisionRow).values(
                tenant_id=WILDCARD,
                revision=1,
                source="api",
                created_by="op",
                created_at=NOW,
                changes_json=[],
            )
        )
        await session.execute(
            INGESTION_TASKS.insert().values(
                task_id="task-1",
                tenant_id=WILDCARD,
                source_scope_id="scope-1",
                status="FAILED",
                submitted_at=NOW,
                request={},
                summary={},
            )
        )
    await _insert_connection(sessions, "legacy", tenant_id=WILDCARD, credentials={})

    hidden = await count_hidden_rows(sessions, PLATFORM)

    assert hidden == tuple(
        HiddenRows(table=table, wildcard=1, invalid=0)
        for table in ("projects", "sources", "setting_revisions", "ingestion_tasks")
    )


async def test_hidden_rows_need_a_platform_context(sessions: SessionFactory) -> None:
    """A tenant's own context may not count rows of every tenant."""
    tenant = StorageOperationContext.for_access(
        AccessContext(principal_id="op", tenant_id=TENANT)  # type: ignore[arg-type]  # a plain string stands in for TenantId
    )

    with pytest.raises(HarborInvariantError):
        await count_hidden_rows(sessions, tenant)


async def test_an_unreadable_table_is_an_error_and_not_an_empty_answer(
    sessions: SessionFactory,
) -> None:
    """A failed read raises, as an empty answer would read as a clean database."""
    async with sessions.begin() as session:
        await session.execute(sa.text("DROP TABLE setting_revisions"))

    with pytest.raises(HarborUnavailableError):
        await count_hidden_rows(sessions, PLATFORM)
