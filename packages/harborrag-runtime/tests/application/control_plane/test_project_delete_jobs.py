"""The job of a project delete: what it stops meanwhile, and how it ends.

``test_project_delete_over_sql`` runs the cases that need the real stores.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from harborrag_core.contracts.errors import HarborInUseError, HarborUnavailableError
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.domain.project_removal import is_cascade, project_delete_job
from harborrag_core.schemas.ids import new_grant_id
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_core.testing.control_plane_fakes import (
    FakeActivityRepository,
    FakeConnectionRepository,
    FakeJobRepository,
    FakeProjectRepository,
)
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.ingestion.connections import ConnectionUnavailableError
from harborrag_runtime.testing.connection_fakes import (
    JIRA_WRITE,
    GrantsNamingStub,
    fake_control_plane,
)

from .project_delete_fixtures import LIVE_KEY, ProjectWorld, project_world

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

HANG_GUARD_SECONDS = 5.0


@pytest.fixture
def grants() -> GrantsNamingStub:
    """Return the lookup of the grants on project ``demo``, which names none yet."""
    return GrantsNamingStub()


@pytest.fixture
def world(grants: GrantsNamingStub) -> ProjectWorld:
    """Return the services over empty in-memory stores."""
    return project_world(fake_control_plane([], FakeSecrets()), grants_naming=grants)


async def _left_running(world: ProjectWorld, project: Project, *, cascade: bool) -> Job:
    """Store the running job of a delete whose process ended, as a crash leaves it."""
    return await world.control_plane.jobs.save(
        project_delete_job(project, job_id="job_left", actor="u_ops", cascade=cascade)
    )


async def test_a_second_cascade_joins_the_running_one(world: ProjectWorld) -> None:
    """A client that repeats its DELETE gets the running job, and no second one is saved.

    Kills the mutant that saves a job per request: the second job stays ``running`` after
    the first one deleted the project.
    """
    await world.create("Demo", live=True)
    world.removal.go_on.clear()

    first = await world.delete(cascade=True)
    async with asyncio.timeout(HANG_GUARD_SECONDS):
        await world.removal.started.wait()
    second = await world.delete(cascade=True)
    world.removal.go_on.set()
    await world.connections.aclose()

    jobs = await world.delete_jobs()
    assert first is not None
    assert second == first
    assert {job_id: job.status for job_id, job in jobs.items()} == {first: "succeeded"}
    assert await world.project() is None


async def test_a_second_cascade_runs_a_stopped_one_again(world: ProjectWorld) -> None:
    """A repeated DELETE does not wait for recovery when the first process has died.

    Kills the mutant that returns the running job's ID and starts nothing.
    """
    project = await world.create("Demo", live=True)
    job = await _left_running(world, project, cascade=True)

    joined = await world.delete(cascade=True)
    await world.connections.aclose()

    assert joined == job.id
    assert await world.project() is None
    assert (await world.delete_jobs())[job.id].status == "succeeded"


async def test_a_cascade_does_not_join_the_job_of_an_earlier_project(world: ProjectWorld) -> None:
    """A job left from an earlier project ``demo`` would end without deleting this one.

    Kills the mutant that joins any running job with the project's ID.
    """
    earlier = await world.create("First")
    old_job = await _left_running(world, earlier, cascade=True)
    await world.control_plane.projects.delete("demo", tenant_ids=None)
    await world.create("Second", live=True, first=False)

    job_id = await world.delete(cascade=True)
    await world.connections.aclose()

    assert job_id not in {None, old_job.id}
    assert await world.project() is None


async def test_a_cascade_does_not_join_a_delete_without_cascade(world: ProjectWorld) -> None:
    """Such a job never removes a live connection, so the cascade needs one of its own.

    Kills the mutant that joins any running delete of the project: the caller waits for a
    job that fails and leaves the project in place.
    """
    project = await world.create("Demo", live=True)
    other = await _left_running(world, project, cascade=False)

    job_id = await world.delete(cascade=True)
    await world.connections.aclose()

    assert job_id not in {None, other.id}
    assert await world.project() is None


@pytest.mark.parametrize("cascade", [True, False])
async def test_a_project_being_deleted_takes_no_write(
    world: ProjectWorld, *, cascade: bool
) -> None:
    """A put answers as a put of a connection being deleted does, and stores nothing.

    Otherwise it answers 201 or 200 and the delete then takes what it wrote. Kills the
    mutants: the new connection accepted, the change of the project accepted, and only a
    cascade's job looked for.
    """
    project = await world.create("Demo")
    await _left_running(world, project, cascade=cascade)

    with pytest.raises(ConnectionUnavailableError, match="project 'demo' is being deleted") as put:
        await world.connections.put(LIVE_KEY, JIRA_WRITE, actor="u")
    with pytest.raises(ConnectionUnavailableError, match="project 'demo' is being deleted"):
        await world.projects.put(
            tenant_id=TENANT_A, project_id="demo", name="Renamed", description=None, actor="u"
        )

    assert put.value.error_code == "invalid_state"
    assert await world.connection_statuses() == {}
    assert await world.project() == project


async def test_a_job_of_an_earlier_project_stops_no_write(world: ProjectWorld) -> None:
    """Until recovery ends such a job, the project created again takes writes as usual.

    Kills the mutant that refuses for any running job with the project's ID.
    """
    earlier = await world.create("First")
    await _left_running(world, earlier, cascade=True)
    await world.control_plane.projects.delete("demo", tenant_ids=None)
    await world.create("Second", first=False)

    result = await world.connections.put(LIVE_KEY, JIRA_WRITE, actor="u")
    _, created, version = await world.projects.put(
        tenant_id=TENANT_A, project_id="demo", name="Renamed", description=None, actor="u"
    )

    assert result.created
    assert (created, version) == (False, 2)


@pytest.mark.parametrize("live", [True, False], ids=["with_the_same_connection", "empty"])
async def test_a_pass_with_an_old_listing_leaves_the_project_created_again(
    world: ProjectWorld, monkeypatch: pytest.MonkeyPatch, *, live: bool
) -> None:
    """A pass asks again whether its project row is there before each thing it removes.

    The new project's connection has the old one's source key, and a claim names no more
    than that. Kills the mutants that ask only when the pass starts: without the check
    before a claim the new connection is purged, and without the one before the row an empty
    project is deleted.
    """
    project = await world.create("First", live=True)
    job = await _left_running(world, project, cascade=True)
    listed = FakeConnectionRepository.list
    created_again: list[Project] = []

    async def list_then_create_again(
        repository: FakeConnectionRepository, **filters: Any
    ) -> tuple[list[Connection], str | None]:
        page = await listed(repository, **filters)
        if page[0] and not created_again:
            repository.connections.clear()
            await world.control_plane.projects.delete("demo", tenant_ids=None)
            created_again.append(await world.create("Second", live=live, first=False))
        return page

    monkeypatch.setattr(FakeConnectionRepository, "list", list_then_create_again)

    await world.projects.finish_deletion(project, job_id=job.id)

    assert [await world.project()] == created_again
    assert await world.connection_statuses() == ({"demo-tickets": "active"} if live else {})
    assert world.removal.calls == []
    assert (await world.delete_jobs())[job.id].status == "succeeded"


async def test_a_delete_without_cascade_saves_a_job_and_ends_it(world: ProjectWorld) -> None:
    """The job is marked as no cascade, so recovery leaves live connections alone.

    Kills the mutants: the job not marked; and the job left ``running`` after the project
    row is gone.
    """
    await world.create("Demo", kept=True)

    answered = await world.delete(cascade=False)

    (job,) = (await world.delete_jobs()).values()
    assert answered is None
    assert await world.project() is None
    assert job.status == "succeeded"
    assert is_cascade(job) is False


async def test_an_empty_project_is_deleted_without_a_job(world: ProjectWorld) -> None:
    """Nothing is purged before the row goes, so there is nothing a job could protect."""
    await world.create("Demo")

    assert await world.delete(cascade=False) is None

    assert await world.project() is None
    assert await world.delete_jobs() == {}


async def test_a_grant_added_before_the_job_was_saved_refuses_the_purge(
    world: ProjectWorld, grants: GrantsNamingStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grants are read again once the job stops new ones, and before anything is purged.

    Kills the mutants: no second look, so the documents go and the row stays; and the job
    left ``running``, so recovery goes on although the caller was refused.
    """
    await world.create("Demo", kept=True)
    save = FakeJobRepository.save
    grant_id = new_grant_id()

    async def save_then_grant(repository: FakeJobRepository, job: Job) -> Job:
        grants.named[("demo", None)] = (grant_id,)
        return await save(repository, job)

    monkeypatch.setattr(FakeJobRepository, "save", save_then_grant)

    with pytest.raises(HarborInUseError) as refused:
        await world.delete(cascade=False)

    assert refused.value.details == {"grant_ids": [grant_id]}
    assert world.removal.calls == []
    assert await world.connection_statuses() == {"demo-wiki": "deleted"}
    assert [job.status for job in (await world.delete_jobs()).values()] == ["failed"]


@pytest.mark.parametrize("kept", [True, False], ids=["with_a_kept_connection", "empty"])
async def test_a_grant_that_keeps_the_row_is_named_in_the_refusal(
    world: ProjectWorld, grants: GrantsNamingStub, monkeypatch: pytest.MonkeyPatch, *, kept: bool
) -> None:
    """A grant the checks did not see still blocks the row, and the caller learns which one.

    Kills the mutants: the store's refusal passed on without ``grant_ids``; and the job
    left ``running`` after it.
    """
    await world.create("Demo", kept=kept)
    grant_id = new_grant_id()

    async def refuse(
        repository: FakeProjectRepository, project_id: str, *, tenant_ids: frozenset[str] | None
    ) -> None:
        del repository, project_id, tenant_ids
        grants.named[("demo", None)] = (grant_id,)
        raise HarborInUseError("a connection or an access grant still references the project")

    monkeypatch.setattr(FakeProjectRepository, "delete", refuse)

    with pytest.raises(HarborInUseError) as refused:
        await world.delete(cascade=False)

    assert refused.value.details == {"grant_ids": [grant_id]}
    assert "running" not in {job.status for job in (await world.delete_jobs()).values()}


async def test_a_purge_that_fails_ends_the_job_with_its_reason(world: ProjectWorld) -> None:
    """The caller is told to try again, and the job says what went wrong.

    Kills the mutants: the job left ``running``, which keeps the project from being used;
    and the reason lost to the answer's own error.
    """
    await world.create("Demo", kept=True)
    world.removal.fail = True

    with pytest.raises(HarborUnavailableError):
        await world.delete(cascade=False)

    (job,) = (await world.delete_jobs()).values()
    assert (job.status, job.last_error) == ("failed", "RuntimeError")
    assert await world.connection_statuses() == {"demo-wiki": "deleted"}


async def test_a_delete_whose_job_cannot_be_ended_still_answers(
    world: ProjectWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the project row is gone the delete is done, and recovery ends the job.

    Kills the mutant that raises the failed save: the caller would be told that the delete
    failed, and would find no project to delete again.
    """
    await world.create("Demo", kept=True)
    save = FakeJobRepository.save

    async def lose_the_end(repository: FakeJobRepository, job: Job) -> Job:
        if job.status == "succeeded":
            raise ConnectionError("database restarted")
        return await save(repository, job)

    with monkeypatch.context() as patched:
        patched.setattr(FakeJobRepository, "save", lose_the_end)
        answered = await world.delete(cascade=False)
    left = [job.status for job in (await world.delete_jobs()).values()]
    await world.projects.resume_deletions()

    assert answered is None
    assert left == ["running"]
    assert [job.status for job in (await world.delete_jobs()).values()] == ["succeeded"]


async def test_recovery_finishes_an_interrupted_delete_without_cascade(
    world: ProjectWorld,
) -> None:
    """The process ended between two purges; the next pass purges the rest and the project.

    Kills the mutants: such a job ended with the project left behind, half purged; and the
    delete missing from the audit log, which the request writes only at its end.
    """
    project = await world.create("Demo", kept=True)
    job = await _left_running(world, project, cascade=False)

    await world.projects.resume_deletions()

    activity = world.control_plane.activity
    assert isinstance(activity, FakeActivityRepository)
    assert await world.project() is None
    assert await world.connection_statuses() == {}
    assert (await world.delete_jobs())[job.id].status == "succeeded"
    assert [
        (entry.verb, entry.actor) for entry in activity.entries if entry.entity_type == "project"
    ] == [("deleted", "u_ops")]


async def test_recovery_waits_for_a_connection_that_is_still_being_removed(
    world: ProjectWorld,
) -> None:
    """Its own removal, or the request if that still runs, ends first.

    Kills the mutants: the ``deleting`` row taken for a live connection, which fails the
    job; and the project's other connections purged beside a request that still runs.
    """
    project = await world.create("Demo", kept=True)
    job = await _left_running(world, project, cascade=False)
    (kept,), _ = await world.control_plane.connections.list(tenant_ids=None, status="deleted")
    assert await world.connections.claim_removal(kept, job_id=job.id, purge=True)

    await world.projects.resume_deletions()
    waiting = (await world.delete_jobs())[job.id]
    removals_while_waiting = list(world.removal.calls)
    await world.connections.resume_deletions()
    await world.projects.resume_deletions()

    assert (waiting.status, waiting.last_error) == ("running", None)
    assert removals_while_waiting == []
    assert await world.project() is None
    assert (await world.delete_jobs())[job.id].status == "succeeded"


async def test_recovery_never_removes_a_live_connection_for_a_delete_without_cascade(
    world: ProjectWorld,
) -> None:
    """A connection revived meanwhile keeps its data, and the job fails and says why.

    Kills the mutants: the job treated as a cascade, which purges the live connection; and
    the job left ``running``, which refuses every write into a project that stays.
    """
    project = await world.create("Demo", live=True, kept=True)
    job = await _left_running(world, project, cascade=False)

    await world.projects.resume_deletions()

    ended = (await world.delete_jobs())[job.id]
    assert ended.status == "failed"
    assert ended.last_error is not None and "still has connections" in ended.last_error
    assert world.removal.calls == []
    assert await world.connection_statuses() == {"demo-tickets": "active", "demo-wiki": "deleted"}
    assert await world.project() == project


async def test_recovery_ends_a_delete_without_cascade_that_a_grant_blocks(
    world: ProjectWorld, grants: GrantsNamingStub
) -> None:
    """Nothing is purged for a project that has to stay, and it can be used again."""
    project = await world.create("Demo", kept=True)
    job = await _left_running(world, project, cascade=False)
    grants.named[("demo", None)] = (new_grant_id(),)

    await world.projects.resume_deletions()

    ended = (await world.delete_jobs())[job.id]
    assert ended.status == "failed"
    assert ended.last_error is not None and "access grant still names" in ended.last_error
    assert world.removal.calls == []
    assert await world.project() == project


async def test_recovery_tries_a_failed_purge_again(world: ProjectWorld) -> None:
    """A store that is down now may be up at the next pass, so the job stays running.

    Kills the mutant that fails the job, after which nothing finishes the delete.
    """
    project = await world.create("Demo", kept=True)
    job = await _left_running(world, project, cascade=False)
    world.removal.fail = True

    await world.projects.resume_deletions()
    interrupted = (await world.delete_jobs())[job.id]
    await world.projects.resume_deletions()

    assert interrupted.status == "running"
    assert interrupted.last_error is not None
    assert await world.project() is None
    assert (await world.delete_jobs())[job.id].status == "succeeded"


async def test_a_project_that_cannot_be_read_does_not_hold_up_the_others(
    world: ProjectWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery goes on with the next job when it cannot look up one job's project.

    Kills the mutant with the lookup outside the error boundary: one row that no longer
    reads stops every removal of every tenant.
    """
    project = await world.create("Demo")
    job = await _left_running(world, project, cascade=True)
    unreadable = replace(job, id="job_unreadable", project_id="unreadable", source_id="unreadable")
    jobs = world.control_plane.jobs
    assert isinstance(jobs, FakeJobRepository)
    jobs.jobs = {unreadable.id: unreadable, job.id: job}
    get = FakeProjectRepository.get

    async def fail_on_one(
        repository: FakeProjectRepository, project_id: str, *, tenant_ids: frozenset[str] | None
    ) -> Project | None:
        if project_id == "unreadable":
            raise ValueError("the row no longer reads")
        return await get(repository, project_id, tenant_ids=tenant_ids)

    monkeypatch.setattr(FakeProjectRepository, "get", fail_on_one)

    await world.projects.resume_deletions()

    ended = await world.delete_jobs()
    assert ended[job.id].status == "succeeded"
    assert (ended[unreadable.id].status, ended[unreadable.id].last_error) == (
        "running",
        "ValueError",
    )
