"""Project work for every tenant goes on beside a stored row in tenant ``*``.

Older CLIs accepted ``--tenant '*'``, so a database can hold a project or a running job in
tenant ``*``, which the domain records now refuse. The tests run the project service over a
migrated SQLite database whose foreign keys are on.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.jobs import SqlJobRepository
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schemas import JobRow, ProjectRow
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.testing.control_plane_fakes import FakeSettingsRepository
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.application.control_plane.connections import ConnectionService
from harborrag_runtime.application.control_plane.projects import (
    ProjectIdTakenError,
    ProjectService,
)
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.connectors.importing import IMPORT_MARKER_KEY, import_connectors_once
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.testing.connection_fakes import (
    Removal,
    Runs,
    Submitter,
    fake_control_plane,
)

pytestmark = [pytest.mark.contract, pytest.mark.acl, pytest.mark.asyncio]

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
LEGACY_TENANT = "*"
"""The tenant older CLIs wrote rows into, which no tenant record accepts now."""
LEGACY_PROJECT = "legacy"


@dataclass(frozen=True)
class _SqlWorld:
    """The project service over SQLite, with one project and one running job in tenant ``*``.

    Attributes:
        projects: The service under test.
        control_plane: The SQL repositories the service reads and writes.
    """

    projects: ProjectService
    control_plane: ControlPlaneRepositories


async def _seed_legacy_rows(sessions: SessionFactory) -> None:
    """Write a project and a running project-removal job in tenant ``*``, as older CLIs did."""
    async with sessions.begin() as session:
        await session.execute(
            sa.insert(ProjectRow).values(
                id=LEGACY_PROJECT,
                tenant_id=LEGACY_TENANT,
                name="Legacy",
                collection=LEGACY_PROJECT,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await session.execute(
            sa.insert(JobRow).values(
                id="job-legacy",
                tenant_id=LEGACY_TENANT,
                source_id=LEGACY_PROJECT,
                project_id=LEGACY_PROJECT,
                job_type="delete_project",
                status="running",
                enqueued_at=NOW,
            )
        )


@pytest_asyncio.fixture
async def sql_world(tmp_path: Path) -> AsyncIterator[_SqlWorld]:
    """Yield the project service over a migrated SQLite file holding the legacy rows."""
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
    sessions = create_session_factory(engine)
    control_plane = replace(
        fake_control_plane([], FakeSecrets()),
        projects=SqlProjectRepository(sessions),
        connections=SqlConnectionRepository(sessions),
        jobs=SqlJobRepository(sessions),
    )
    await _seed_legacy_rows(sessions)
    runs = Runs()

    async def provide_runs() -> Runs:
        return runs

    connections = ConnectionService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        ingestions=Submitter(runs),
        removal=lambda: Removal(),
        destination_policy=DestinationPolicy(),
        instance_id="test",
        settings=RuntimeSettings(),
    )
    projects = ProjectService(
        control_plane=lambda: control_plane, runs=provide_runs, connections=connections
    )
    try:
        yield _SqlWorld(projects, control_plane)
    finally:
        await connections.aclose()
        await engine.dispose()


async def test_removal_recovery_finishes_another_tenants_removal(sql_world: _SqlWorld) -> None:
    """Resuming removals finishes acme's interrupted project removal and skips the ``*`` job.

    Mutant killed: the job listing maps every row, so the ``*`` job raises on every
    recovery pass and no tenant's interrupted removal is ever finished.
    """
    control_plane = sql_world.control_plane
    await control_plane.projects.create(
        Project(id="demo", tenant_id="acme", name="Demo", collection="demo")
    )
    await control_plane.jobs.save(
        Job(
            id="job-acme",
            source_id="demo",
            project_id="demo",
            job_type="delete_project",
            tenant_id="acme",
            status="running",
        )
    )

    resumed = await sql_world.projects.resume_deletions()

    job = await control_plane.jobs.get("job-acme", tenant_ids=frozenset({"acme"}))
    assert resumed == 1
    assert await control_plane.projects.get("demo", tenant_ids=frozenset({"acme"})) is None
    assert job is not None and job.status == "succeeded"


async def test_a_project_id_a_star_row_holds_is_taken(sql_world: _SqlWorld) -> None:
    """Creating a project whose ID a ``*`` row holds answers that the ID is taken.

    Mutant killed: the unscoped lookup in ``put`` left to raise on the row, which answers an
    internal error instead of ``already_exists``.
    """
    with pytest.raises(ProjectIdTakenError) as refused:
        await sql_world.projects.put(
            tenant_id="acme", project_id=LEGACY_PROJECT, name="Mine", description=None, actor="u"
        )

    assert str(refused.value) == f"project id {LEGACY_PROJECT!r} is already used"


async def test_connector_file_is_not_imported_beside_a_star_project(
    sql_world: _SqlWorld, tmp_path: Path
) -> None:
    """An install whose only project is in ``*`` imports nothing and records nothing.

    Mutant killed: the install counted as empty because the listings skip the ``*`` row, so
    the first start after the upgrade writes the file's connections into a used database.
    """
    path = tmp_path / "connectors.yaml"
    path.write_text(
        "version: 1\nconnectors:\n  docs:\n    provider: local\n"
        "    environment:\n      source_path: LOCAL_SOURCE_PATH\n",
        encoding="utf-8",
    )
    control_plane = sql_world.control_plane
    settings = FakeSettingsRepository(WorkspaceSettings(tenant_id="DEFAULT"))

    plan = await import_connectors_once(
        path,
        tenant_id="DEFAULT",
        projects=control_plane.projects,
        connections=control_plane.connections,
        settings=settings,
        environ={"LOCAL_SOURCE_PATH": str(tmp_path)},
    )

    assert plan is None
    assert IMPORT_MARKER_KEY not in (await settings.get()).data
    assert await control_plane.connections.list(tenant_ids=None) == ([], None)
