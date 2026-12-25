"""No grant can be added to a source or project whose removal is under way.

Such a grant keeps the row after the removal deleted the data behind it. The in-memory
store holds no removal state, so these tests run on SQLite and PostgreSQL only.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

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
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schemas import SourceRow
from harborrag_core.contracts.errors import HarborInUseError, UnknownReferenceError
from harborrag_core.domain.job import Job
from harborrag_core.domain.project_removal import project_delete_job
from harborrag_core.schemas.ids import TenantId, new_grant_id
from harborrag_core.security.access_admin import AuditActor, NewGrant
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    TENANT_A,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Grant, GrantRole, ResourceRef

from .conftest import SQL_WORLD_BACKENDS, WorldBackend
from .sql_world import SqlCanaryWorld
from .test_access_admin_store_actor_contract import _HeldStore, _wait_until_blocked

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

ON_EVERY_DATABASE = pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True)
TENANT_A_ID = TenantId(TENANT_A)
AT = CANARY_ISSUED_AT + timedelta(days=1)
OPERATOR = AuditActor.system("test-operator")
PROJECT = canary_project_id(PROJECT_A)
EMPLOYEES = canary_source_id("employees")
HANG_GUARD_SECONDS = 15.0


@pytest_asyncio.fixture
async def engine(world_backend: WorldBackend | None) -> AsyncIterator[AsyncEngine]:
    """Yield the owner's engine on the canary corpus."""
    assert world_backend is not None
    engine = create_control_plane_engine(
        world_backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        yield engine
    finally:
        await engine.dispose()


async def _seeded(engine: AsyncEngine) -> SqlCanaryWorld:
    return await SqlCanaryWorld.seed(
        engine, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
    )


def _grant(world: SqlCanaryWorld, target: ResourceRef) -> NewGrant:
    return NewGrant(Grant(new_grant_id(), world.group_id("Engineering"), target, GrantRole.READER))


async def _source_key(engine: AsyncEngine) -> str:
    async with engine.connect() as connection:
        key = await connection.scalar(
            sa.select(SourceRow.source_key).where(SourceRow.id == EMPLOYEES)
        )
    assert key is not None
    return key


@ON_EVERY_DATABASE
async def test_a_source_being_removed_takes_no_grant_and_a_kept_one_does(
    engine: AsyncEngine,
) -> None:
    """A connection deleted without purge keeps its documents, so it can be granted again.

    Kills the mutants: the status not read, and every status but ``active`` refused.
    """
    world = await _seeded(engine)
    sessions = create_session_factory(engine)
    connections, store = SqlConnectionRepository(sessions), SqlAccessAdminStore(sessions)
    key, grant = (
        await _source_key(engine),
        _grant(world, ResourceRef(TENANT_A_ID, PROJECT, EMPLOYEES)),
    )
    await connections.set_status(tenant_id=TENANT_A, source_key=key, status="deleting")

    with pytest.raises(UnknownReferenceError, match="being removed") as refusal:
        await store.apply(grant, actor=OPERATOR, at=AT)
    await connections.set_status(tenant_id=TENANT_A, source_key=key, status="deleted")

    assert refusal.value.details == {"field": "source_id"}
    assert await store.apply(grant, actor=OPERATOR, at=AT)


@ON_EVERY_DATABASE
@pytest.mark.parametrize("target", ["project", "source"])
async def test_a_project_being_removed_takes_no_grant_until_its_job_ends(
    engine: AsyncEngine, target: str
) -> None:
    """Kills the mutants: the cascade's job not read, and a finished job still refusing."""
    world = await _seeded(engine)
    sessions = create_session_factory(engine)
    jobs, store = SqlJobRepository(sessions), SqlAccessAdminStore(sessions)
    grant = _grant(
        world, ResourceRef(TENANT_A_ID, PROJECT, EMPLOYEES if target == "source" else None)
    )
    job = Job(
        id="job_cascade",
        source_id=PROJECT,
        project_id=PROJECT,
        job_type="delete_project",
        tenant_id=TENANT_A,
        status="running",
    )
    await jobs.save(job)

    with pytest.raises(UnknownReferenceError, match="being removed") as refusal:
        await store.apply(grant, actor=OPERATOR, at=AT)
    job.status = "failed"
    await jobs.save(job)

    assert refusal.value.details == {"field": "project_id"}
    assert await store.apply(grant, actor=OPERATOR, at=AT)


@ON_EVERY_DATABASE
async def test_only_a_job_of_this_project_row_refuses_a_grant(engine: AsyncEngine) -> None:
    """A job left from an earlier project with the same ID says nothing about this one.

    Kills the mutants: the job matched by project ID alone, which refuses every grant until
    recovery ends the old job; and the creation time read from the wrong side, which lets a
    grant in while this very row is being deleted.
    """
    world = await _seeded(engine)
    sessions = create_session_factory(engine)
    jobs, store = SqlJobRepository(sessions), SqlAccessAdminStore(sessions)
    project = await SqlProjectRepository(sessions).get(PROJECT, tenant_ids=None)
    assert project is not None
    earlier = replace(project, created_at=project.created_at - timedelta(days=1))
    target = ResourceRef(TENANT_A_ID, PROJECT)
    await jobs.save(project_delete_job(earlier, job_id="job_earlier", actor="u", cascade=True))

    beside_the_old_job = await store.apply(_grant(world, target), actor=OPERATOR, at=AT)
    await jobs.save(project_delete_job(project, job_id="job_current", actor="u", cascade=False))
    with pytest.raises(UnknownReferenceError, match="being removed"):
        await store.apply(_grant(world, target), actor=OPERATOR, at=AT)

    assert beside_the_old_job


@ON_EVERY_DATABASE
async def test_a_project_row_kept_by_a_grant_says_so(engine: AsyncEngine) -> None:
    """Kills the mutant: every refused delete blamed on connections that are long gone."""
    world = await _seeded(engine)
    sessions = create_session_factory(engine)
    store = SqlAccessAdminStore(sessions)
    await store.apply(_grant(world, ResourceRef(TENANT_A_ID, PROJECT)), actor=OPERATOR, at=AT)

    with pytest.raises(HarborInUseError, match="connection or an access grant"):
        await SqlProjectRepository(sessions).delete(PROJECT, tenant_ids=frozenset({TENANT_A}))


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_a_claim_waits_for_a_grant_that_is_being_stored(acl_postgres_url: sa.URL) -> None:
    """The removal's check after the claim then sees the grant, and removes nothing.

    Kills the mutant that reads the source without a lock: the grant commits after the
    claim and its check, and the purge goes on beside it.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    try:
        world = await _seeded(engine)
        sessions = create_session_factory(engine)
        held, key = _HeldStore(sessions), await _source_key(engine)
        grant = _grant(world, ResourceRef(TENANT_A_ID, PROJECT, EMPLOYEES))
        connections = SqlConnectionRepository(sessions)
        async with asyncio.timeout(HANG_GUARD_SECONDS):
            granting = asyncio.create_task(held.apply(grant, actor=OPERATOR, at=AT))
            await held.written.wait()
            claiming = asyncio.create_task(
                connections.set_status(
                    tenant_id=TENANT_A,
                    source_key=key,
                    status="deleting",
                    only_from=frozenset({"active"}),
                )
            )
            await _wait_until_blocked(engine)
            held.release.set()
            assert await granting
            assert await claiming
        named = await held.grants_naming(TENANT_A_ID, project_id=PROJECT, source_id=EMPLOYEES)
    finally:
        await engine.dispose()

    assert grant.grant.grant_id in named


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_a_grant_waits_for_a_claim_that_is_being_stored(acl_postgres_url: sa.URL) -> None:
    """Kills the mutant: the status read before the claim commits, so the grant lands."""
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    try:
        world = await _seeded(engine)
        store = SqlAccessAdminStore(create_session_factory(engine))
        grant = _grant(world, ResourceRef(TENANT_A_ID, PROJECT, EMPLOYEES))
        async with asyncio.timeout(HANG_GUARD_SECONDS), engine.connect() as claim:
            await claim.execute(
                sa.update(SourceRow).where(SourceRow.id == EMPLOYEES).values(status="deleting")
            )
            granting = asyncio.create_task(store.apply(grant, actor=OPERATOR, at=AT))
            await _wait_until_blocked(engine)
            await claim.commit()
            with pytest.raises(UnknownReferenceError, match="being removed"):
                await granting
    finally:
        await engine.dispose()
