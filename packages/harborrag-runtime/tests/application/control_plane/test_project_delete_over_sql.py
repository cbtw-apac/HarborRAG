"""Project deletes over a migrated SQLite database whose foreign keys are on.

The job's payload and times are the stored ones here, so these tests show that a job still
finds its own project row after both went through the database.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.jobs import SqlJobRepository
from harborrag_adapters.repositories.database.control_plane.leases import SqlLeaseRepository
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_core.contracts.errors import UnknownReferenceError
from harborrag_core.domain.job import Job
from harborrag_core.domain.project_removal import project_delete_job
from harborrag_core.schemas.ids import (
    GroupId,
    ProjectId,
    TenantId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_admin import (
    AuditActor,
    KeyIssue,
    NewGrant,
    NewGroup,
    NewUser,
    TenantBootstrap,
)
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.testing.connection_fakes import fake_control_plane

from .project_delete_fixtures import ProjectWorld, project_world

pytestmark = [pytest.mark.contract, pytest.mark.acl, pytest.mark.asyncio]

TENANT = TenantId(TENANT_A)
OPERATOR = AuditActor.system("test-operator")
HANG_GUARD_SECONDS = 15.0


@dataclass(frozen=True)
class _SqlWorld:
    """The services over SQLite, with the access store that names their grants.

    Attributes:
        services: The project and connection services.
        access: The access store on the same database, whose tenant has one admin.
        admins: The admin's group, which a test grants more to.
    """

    services: ProjectWorld
    access: SqlAccessAdminStore
    admins: GroupId


async def _bootstrap(access: SqlAccessAdminStore) -> GroupId:
    """Create the tenant with its first admin, and return the admin's group."""
    now, user, group, key = datetime.now(UTC), new_user_id(), new_group_id(), generate_key("dev")
    await access.apply(
        TenantBootstrap(
            user=NewUser(TENANT, user, "alex@example.com", "Alex Example"),
            group=NewGroup(TENANT, group, "tenant-admins"),
            grant=NewGrant(Grant(new_grant_id(), group, ResourceRef(TENANT), GrantRole.ADMIN)),
            key=KeyIssue(
                key.key_id,
                Caller(CallerKind.USER, user, TENANT),
                "admin",
                "dev",
                now + timedelta(days=1),
                key.secret_hash,
            ),
        ),
        actor=OPERATOR,
        at=now,
    )
    return group


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[_SqlWorld]:
    """Yield the services and the access store over one migrated SQLite file."""
    dsn = f"sqlite+aiosqlite:///{tmp_path / 'control.db'}"
    run_migrations(dsn)
    engine = create_control_plane_engine(dsn)
    sessions = create_session_factory(engine)
    access = SqlAccessAdminStore(sessions)
    services = project_world(
        replace(
            fake_control_plane([], FakeSecrets()),
            projects=SqlProjectRepository(sessions),
            connections=SqlConnectionRepository(sessions),
            jobs=SqlJobRepository(sessions),
            leases=SqlLeaseRepository(sessions),
        ),
        grants_naming=access.grants_naming,
    )
    try:
        yield _SqlWorld(services, access, await _bootstrap(access))
    finally:
        await services.connections.aclose()
        await engine.dispose()


async def _two_deletes_at_once(services: ProjectWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both requests save a job before either sees the other's; one pass ends only its own."""
    del monkeypatch
    project = await services.project()
    assert project is not None
    services.removal.go_on.clear()
    await services.delete(cascade=True)
    await services.removal.started.wait()
    await services.control_plane.jobs.save(
        project_delete_job(project, job_id="job_second", actor="u", cascade=True)
    )
    services.removal.go_on.set()
    await services.connections.aclose()


async def _a_job_of_an_older_release(
    services: ProjectWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older release left a job that does not say when its project was created."""
    project = await services.project()
    assert project is not None
    job = project_delete_job(project, job_id="job_older", actor="u", cascade=True)
    await _two_deletes_at_once(services, monkeypatch)
    await services.control_plane.jobs.save(replace(job, payload={"project": "demo", "actor": "u"}))


async def _the_last_save_failed(services: ProjectWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The database goes away between the delete of the project row and the job's last save."""
    save = SqlJobRepository.save

    async def lose_the_end(repository: SqlJobRepository, job: Job) -> Job:
        if job.job_type == "delete_project" and job.status == "succeeded":
            raise ConnectionError("database restarted")
        return await save(repository, job)

    with monkeypatch.context() as patched:
        patched.setattr(SqlJobRepository, "save", lose_the_end)
        await services.delete(cascade=True)
        await services.connections.aclose()


async def _recovery_overlapped_the_pass(
    services: ProjectWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovery pass read the job while it ran, and saves its copy after the job ended."""
    save = SqlJobRepository.save
    about_to_save, go_on = asyncio.Event(), asyncio.Event()

    async def save_late(repository: SqlJobRepository, job: Job) -> Job:
        if asyncio.current_task() is recovery:
            about_to_save.set()
            await go_on.wait()
        return await save(repository, job)

    services.removal.go_on.clear()
    await services.delete(cascade=True)
    await services.removal.started.wait()
    with monkeypatch.context() as patched:
        patched.setattr(SqlJobRepository, "save", save_late)
        recovery = asyncio.create_task(services.projects.resume_deletions())
        await about_to_save.wait()
        services.removal.go_on.set()
        await services.connections.aclose()
        go_on.set()
        await recovery


@pytest.mark.parametrize(
    "end_the_first_project",
    [
        _two_deletes_at_once,
        _a_job_of_an_older_release,
        _the_last_save_failed,
        _recovery_overlapped_the_pass,
    ],
)
async def test_a_project_created_again_is_not_deleted_by_the_old_job(
    world: _SqlWorld,
    monkeypatch: pytest.MonkeyPatch,
    end_the_first_project: Callable[[ProjectWorld, pytest.MonkeyPatch], Awaitable[None]],
) -> None:
    """Recovery ends a job whose project row is gone, and leaves the new row alone.

    Each case ends the first project while a job of it can stay ``running``. The project is
    then created again with the same ID and connection before recovery runs. Kills the
    mutant that matches a job to a project by ID: it purges the new connection and deletes
    the new project.
    """
    services = world.services
    await services.create("First", live=True)
    async with asyncio.timeout(HANG_GUARD_SECONDS):
        await end_the_first_project(services, monkeypatch)
    assert await services.project() is None
    created_again = await services.create("Second", live=True, first=False)

    await services.projects.resume_deletions()

    assert await services.project() == created_again
    assert await services.connection_statuses() == {"demo-tickets": "active"}
    assert services.removal.calls == []
    assert {job.status for job in (await services.delete_jobs()).values()} == {"succeeded"}


async def test_a_grant_added_during_the_purge_is_refused_and_the_delete_goes_through(
    world: _SqlWorld,
) -> None:
    """A delete without cascade stops new grants before it purges, as a cascade does.

    The project holds only a connection deleted without purge, so the request purges it at
    once. Kills the mutant that purges with no job saved: the store accepts the grant, the
    documents go, and the project row then cannot be deleted.
    """
    services = world.services
    await services.create("First", kept=True)
    services.removal.go_on.clear()
    deleting = asyncio.create_task(services.delete(cascade=False))
    grant = Grant(
        new_grant_id(), world.admins, ResourceRef(TENANT, ProjectId("demo")), GrantRole.READER
    )
    async with asyncio.timeout(HANG_GUARD_SECONDS):
        await services.removal.started.wait()

        with pytest.raises(UnknownReferenceError, match="project is being removed"):
            await world.access.apply(NewGrant(grant), actor=OPERATOR, at=datetime.now(UTC))
        services.removal.go_on.set()
        answered = await deleting

    (job,) = (await services.delete_jobs()).values()
    assert answered is None
    assert await services.project() is None
    assert await services.connection_statuses() == {}
    assert job.status == "succeeded"
