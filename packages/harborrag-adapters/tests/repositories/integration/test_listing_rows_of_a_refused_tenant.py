"""A stored row in a tenant no tenant record accepts does not break a cross-tenant listing.

Older CLIs accepted ``--tenant '*'``, so a database can hold project and job rows in tenant
``*``, which the domain records now refuse. A listing over every tenant skips such a row
and logs its table and row ID, so the other tenants' rows still list.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.jobs import SqlJobRepository
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schemas import JobRow, ProjectRow
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project

pytestmark = [pytest.mark.contract, pytest.mark.acl]

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
LEGACY_TENANT = "*"
"""The tenant older CLIs wrote rows into, which no tenant record accepts now."""
LEGACY_NAME = "legacy-project-name"
"""The legacy row's name, which the warning must leave out."""
LOGGERS = (
    "harborrag.adapters.control_plane.projects",
    "harborrag.adapters.control_plane.activity",
)
"""The loggers of the project and the job repository."""


async def _seed_projects(sessions: SessionFactory) -> SqlProjectRepository:
    """Store one project in ``acme`` and one, written directly, in tenant ``*``."""
    repository = SqlProjectRepository(sessions)
    await repository.create(Project(id="good", tenant_id="acme", name="Good", collection="good"))
    async with sessions.begin() as session:
        await session.execute(
            sa.insert(ProjectRow).values(
                id="legacy",
                tenant_id=LEGACY_TENANT,
                name=LEGACY_NAME,
                collection="legacy",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    return repository


async def _seed_jobs(sessions: SessionFactory) -> SqlJobRepository:
    """Store one running job in ``acme`` and one, written directly, in tenant ``*``."""
    repository = SqlJobRepository(sessions)
    await repository.save(
        Job(
            id="job-good",
            source_id="c1",
            project_id="good",
            job_type="delete_project",
            tenant_id="acme",
            status="running",
        )
    )
    async with sessions.begin() as session:
        await session.execute(
            sa.insert(JobRow).values(
                id="job-legacy",
                tenant_id=LEGACY_TENANT,
                source_id="c1",
                project_id="legacy",
                job_type="delete_project",
                status="running",
                last_error=LEGACY_NAME,
                enqueued_at=NOW,
            )
        )
    return repository


@pytest.mark.asyncio
async def test_project_listing_skips_a_row_in_a_refused_tenant(
    sessions: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Listing every tenant's projects returns acme's and logs the ``*`` row by its ID only.

    Mutants killed: the listing maps every row, so the one ``*`` row raises and no tenant's
    projects list; the warning logging the row's name.
    """
    repository = await _seed_projects(sessions)

    with caplog.at_level("WARNING", logger=LOGGERS[0]):
        projects = await repository.list(tenant_ids=None)

    assert [project.id for project in projects] == ["good"]
    assert "table=projects row_id=legacy" in caplog.text
    assert LEGACY_NAME not in caplog.text


@pytest.mark.asyncio
async def test_job_listing_skips_a_row_in_a_refused_tenant(
    sessions: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Listing every tenant's running jobs returns acme's and logs the ``*`` row by its ID only.

    Mutants killed: the listing maps every row, so the one ``*`` row raises and no tenant's
    jobs list; the warning logging the row's last error.
    """
    repository = await _seed_jobs(sessions)

    with caplog.at_level("WARNING", logger=LOGGERS[1]):
        jobs = await repository.list("running", tenant_ids=None)

    assert [job.id for job in jobs] == ["job-good"]
    assert "table=jobs row_id=job-legacy" in caplog.text
    assert LEGACY_NAME not in caplog.text


@pytest.mark.asyncio
async def test_a_project_in_a_refused_tenant_counts_as_stored(sessions: SessionFactory) -> None:
    """An empty table holds no project; one with only the ``*`` project holds one.

    Mutant killed: the check reading the listing, which skips the ``*`` row, so an install
    whose only projects are in ``*`` counts as empty.
    """
    empty = await SqlProjectRepository(sessions).has_any()
    repository = await _seed_projects(sessions)
    await repository.delete("good", tenant_ids=None)

    assert not empty
    assert await repository.list(tenant_ids=None) == []
    assert await repository.has_any()
