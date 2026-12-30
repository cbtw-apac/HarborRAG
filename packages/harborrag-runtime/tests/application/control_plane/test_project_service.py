"""Project use cases: put with preconditions, paging and cascading deletes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborAuthorizationUnavailableError,
    HarborConflictError,
    HarborInUseError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
    HarborUnavailableError,
)
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import IngestionTaskState
from harborrag_core.schemas.ids import new_grant_id
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeJobRepository,
    FakeProjectRepository,
)
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.application.control_plane.connection_models import (
    ConnectionKey,
    GrantsNaming,
)
from harborrag_runtime.application.control_plane.connections import ConnectionService
from harborrag_runtime.application.control_plane.projects import (
    ProjectIdTakenError,
    ProjectService,
)
from harborrag_runtime.application.control_plane.removal_hold import RemovalHold
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.connectors.models import ConnectionValidationError
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.ingestion.connections import ConnectionUnavailableError
from harborrag_runtime.testing.connection_fakes import (
    JIRA_WRITE,
    GrantsNamingStub,
    Removal,
    Runs,
    Submitter,
    fake_control_plane,
    running_task,
)

pytestmark = pytest.mark.unit

type Services = tuple[ProjectService, ConnectionService, ControlPlaneRepositories, Removal]


@pytest.fixture
def services() -> Services:
    """Return the project and connection services over in-memory stores."""
    return _services(Runs())


@pytest.fixture
def granted() -> tuple[Services, GrantsNamingStub]:
    """Return the services wired to a grants lookup stub."""
    stub = GrantsNamingStub()
    return _services(Runs(), stub), stub


def _services(runs: Runs, grants_naming: GrantsNaming | None = None) -> Services:
    """Build the services over in-memory stores and ``runs``, with the grants lookup when given."""
    removal = Removal()
    control_plane = fake_control_plane(
        [Project(id="theirs", name="T", collection="theirs", tenant_id="other")], FakeSecrets()
    )

    async def provide_runs() -> Runs:
        return runs

    connections = ConnectionService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        ingestions=Submitter(runs),
        removal=lambda: removal,  # type: ignore[arg-type,return-value]
        destination_policy=DestinationPolicy(),
        instance_id="test",
        settings=RuntimeSettings(),
        grants_naming=grants_naming,
    )
    projects = ProjectService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        connections=connections,
        grants_naming=grants_naming,
    )
    return projects, connections, control_plane, removal


@pytest.mark.asyncio
async def test_put_creates_then_updates_under_preconditions(services: Services) -> None:
    """A put creates, then updates under If-Match, and refuses ids it may not use."""
    projects, *_ = services

    view, created, version = await projects.put(
        tenant_id="acme", project_id="demo", name="DEMO", description=None, actor="u"
    )
    assert (created, version) == (True, 1)
    assert view == {
        "project_id": "demo",
        "tenant_id": "acme",
        "project_name": "DEMO",
        "project_description": None,
        "connection_count": 0,
        "document_count": 0,
        "created_at": view["created_at"],
        "updated_at": view["updated_at"],
    }

    _, created, version = await projects.put(
        tenant_id="acme",
        project_id="demo",
        name="DEMO runbooks",
        description="Tickets",
        actor="u",
        expected_version=1,
    )
    assert (created, version) == (False, 2)
    with pytest.raises(HarborPreconditionFailedError):
        await projects.put(
            tenant_id="acme",
            project_id="demo",
            name="x",
            description=None,
            actor="u",
            expected_version=1,
        )
    with pytest.raises(HarborPreconditionFailedError):
        await projects.put(
            tenant_id="acme",
            project_id="demo",
            name="x",
            description=None,
            actor="u",
            create_only=True,
        )
    with pytest.raises(ProjectIdTakenError):
        await projects.put(
            tenant_id="acme", project_id="theirs", name="x", description=None, actor="u"
        )
    with pytest.raises(ConnectionValidationError):
        await projects.put(
            tenant_id="acme", project_id="Bad Id", name="x", description=None, actor="u"
        )


@pytest.mark.asyncio
async def test_put_with_an_unchanged_body_keeps_version_and_activity(services: Services) -> None:
    """A put that changes nothing keeps the version and writes no activity entry."""
    projects, _, control_plane, _ = services
    await projects.put(
        tenant_id="acme", project_id="qc1347-bug", name="Bug repro", description=None, actor="u"
    )
    activity_before = len(control_plane.activity.entries)

    for _ in range(2):
        view, created, version = await projects.put(
            tenant_id="acme",
            project_id="qc1347-bug",
            name="Bug repro",
            description=None,
            actor="u",
        )
        assert (created, version) == (False, 1)

    assert view["project_name"] == "Bug repro"
    assert len(control_plane.activity.entries) == activity_before
    stored = await control_plane.projects.get("qc1347-bug", tenant_ids=None)
    assert stored is not None
    assert stored.version == 1

    with pytest.raises(HarborPreconditionFailedError):
        await projects.put(
            tenant_id="acme",
            project_id="qc1347-bug",
            name="Bug repro",
            description=None,
            actor="u",
            expected_version=0,
        )


def _change_after_the_next_read(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[FakeProjectRepository], Awaitable[object]]
) -> None:
    """Let another request run ``change`` between the next read of a project and its write."""
    read = FakeProjectRepository.get

    async def read_then_change(
        store: FakeProjectRepository, project_id: str, *, tenant_ids: frozenset[str] | None
    ) -> Project | None:
        found = await read(store, project_id, tenant_ids=tenant_ids)
        monkeypatch.setattr(FakeProjectRepository, "get", read)
        await change(store)
        return found

    monkeypatch.setattr(FakeProjectRepository, "get", read_then_change)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("create_only", "refusal"),
    [(False, HarborConflictError), (True, HarborPreconditionFailedError)],
    ids=["unconditional", "if-none-match"],
)
async def test_two_first_puts_of_a_project_create_it_once(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    create_only: bool,
    refusal: type[HarborConflictError],
) -> None:
    """The slower one is refused; with ``If-None-Match: *`` as when the project was there.

    Kills the mutants: the faster one's project written over; the header answered with 409.
    """
    projects, _, control_plane, _ = services
    first = Project(id="demo", name="First", collection="demo", tenant_id="acme")
    _change_after_the_next_read(monkeypatch, lambda store: store.create(first))

    with pytest.raises(HarborConflictError) as refused:
        await projects.put(
            tenant_id="acme",
            project_id="demo",
            name="Second",
            description=None,
            actor="u",
            create_only=create_only,
        )

    assert type(refused.value) is refusal
    assert control_plane.projects.projects["demo"].name == "First"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expected_version", "refusal"),
    [(None, HarborConflictError), (1, HarborPreconditionFailedError)],
    ids=["unconditional", "if-match"],
)
async def test_a_put_does_not_bring_back_a_project_deleted_after_its_read(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    expected_version: int | None,
    refusal: type[HarborConflictError],
) -> None:
    """Kills the mutants: the deleted project stored again; the header answered with 409."""
    projects, _, control_plane, _ = services
    await projects.put(
        tenant_id="acme", project_id="demo", name="DEMO", description=None, actor="u"
    )
    _change_after_the_next_read(monkeypatch, lambda store: store.delete("demo", tenant_ids=None))

    with pytest.raises(HarborConflictError) as refused:
        await projects.put(
            tenant_id="acme",
            project_id="demo",
            name="DEMO runbooks",
            description=None,
            actor="u",
            expected_version=expected_version,
        )

    assert type(refused.value) is refusal
    assert "demo" not in control_plane.projects.projects


@pytest.mark.asyncio
async def test_list_pages_by_id_and_filters_by_name(services: Services) -> None:
    """Projects page in id order, and a query keeps the names that contain it."""
    projects, *_ = services
    for project_id, name in (("b", "Beta"), ("a", "Alpha"), ("c", "Gamma")):
        await projects.put(
            tenant_id="acme", project_id=project_id, name=name, description=None, actor="u"
        )

    first, cursor = await projects.list_page(tenant_id="acme", limit=2)
    second, last = await projects.list_page(tenant_id="acme", limit=2, cursor=cursor)
    filtered, _ = await projects.list_page(tenant_id="acme", query="alp")

    assert [item["project_id"] for item in first + second] == ["a", "b", "c"]
    assert last is None
    assert [item["project_id"] for item in filtered] == ["a"]


@pytest.mark.asyncio
async def test_delete_needs_cascade_once_connections_exist(services: Services) -> None:
    """An empty project is deleted at once; one with connections needs a cascade."""
    projects, connections, control_plane, removal = services
    await projects.put(
        tenant_id="acme", project_id="demo", name="DEMO", description=None, actor="u"
    )
    assert await projects.delete(tenant_id="acme", project_id="demo", actor="u") is None
    await projects.put(
        tenant_id="acme", project_id="demo", name="DEMO", description=None, actor="u"
    )
    await connections.put(ConnectionKey("acme", "demo", "demo-tickets"), JIRA_WRITE, actor="u")

    with pytest.raises(HarborInUseError) as in_use:
        await projects.delete(tenant_id="acme", project_id="demo", actor="u")
    assert in_use.value.details == {"connection_refs": ["demo/demo-tickets"]}

    job_id = await projects.delete(tenant_id="acme", project_id="demo", actor="u", cascade=True)
    await connections.aclose()

    assert job_id is not None
    assert removal.calls[0]["purge"] is True
    with pytest.raises(HarborNotFoundError):
        await projects.get(tenant_id="acme", project_id="demo")
    job = await control_plane.jobs.get(job_id, tenant_ids=None)
    assert job is not None and job.status == "succeeded"


@pytest.mark.asyncio
async def test_a_cascade_that_hits_a_failure_finishes_on_resume(services: Services) -> None:
    """A cascade whose removal fails stays running until a resume finishes it."""
    projects, connections, control_plane, removal = services
    await projects.put(
        tenant_id="acme", project_id="demo", name="DEMO", description=None, actor="u"
    )
    for connection_id in ("demo-tickets", "demo-wiki"):
        await connections.put(ConnectionKey("acme", "demo", connection_id), JIRA_WRITE, actor="u")
    removal.fail = True

    job_id = await projects.delete(tenant_id="acme", project_id="demo", actor="u", cascade=True)
    await connections.aclose()
    assert job_id is not None
    interrupted = await control_plane.jobs.get(job_id, tenant_ids=None)

    await connections.resume_deletions()
    after_connections = await control_plane.jobs.get(job_id, tenant_ids=None)
    still_there = await control_plane.projects.get("demo", tenant_ids=None)
    await projects.resume_deletions()
    finished = await control_plane.jobs.get(job_id, tenant_ids=None)

    assert interrupted is not None and interrupted.status == "running"
    assert interrupted.last_error is not None
    assert after_connections is not None and after_connections.status == "running"
    assert still_there is not None
    assert finished is not None and finished.status == "succeeded"
    assert await control_plane.projects.get("demo", tenant_ids=None) is None


DELETED_KEY = ConnectionKey(TENANT_A, "demo", "demo-wiki")
LIVE_KEY = ConnectionKey(TENANT_A, "demo", "demo-tickets")


async def _project_with_deleted_connection(services: Services, *, live: bool) -> None:
    """Create project ``demo`` with a connection deleted without purge, and a live one if asked."""
    projects, connections, *_ = services
    await projects.put(
        tenant_id=TENANT_A, project_id="demo", name="DEMO", description=None, actor="u"
    )
    await connections.put(DELETED_KEY, JIRA_WRITE, actor="u")
    await connections.delete(DELETED_KEY, actor="u")
    if live:
        await connections.put(LIVE_KEY, JIRA_WRITE, actor="u")
    await connections.aclose()


async def _deleted_rows(control_plane: ControlPlaneRepositories) -> list[str]:
    """Return the IDs of the connections kept as ``deleted``."""
    deleted, _ = await control_plane.connections.list(tenant_ids=None, status="deleted")
    return [connection.id for connection in deleted]


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["cascade", "no_live_connections"])
async def test_project_removal_purges_its_deleted_connections(
    services: Services, path: str
) -> None:
    """Removing a project purges the connections deleted without purge, then the project.

    A project whose only connections are deleted is not refused as in use. Kills the
    mutants that skip the deleted connections on either path: their rows would stay and
    block the project delete on the ``sources`` foreign key.
    """
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=path == "cascade")

    job_id = await projects.delete(
        tenant_id=TENANT_A, project_id="demo", actor="u", cascade=path == "cascade"
    )
    await connections.aclose()

    assert (job_id is not None) is (path == "cascade")
    assert await control_plane.projects.get("demo", tenant_ids=None) is None
    assert await _deleted_rows(control_plane) == []
    purged = {(call["source_key"], call["purge"]) for call in removal.calls[1:]}
    assert ("demo/demo-wiki", True) in purged


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_project_whose_deleted_connection_fails_to_purge_is_kept(
    services: Services,
) -> None:
    """A failed purge keeps the project and answers unavailable, and a retry finishes it."""
    projects, _, control_plane, removal = services
    await _project_with_deleted_connection(services, live=False)
    removal.fail = True

    with pytest.raises(HarborUnavailableError):
        await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u")
    kept = await control_plane.projects.get("demo", tenant_ids=None)
    deleted_after_failure = await _deleted_rows(control_plane)
    retried = await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u")

    assert kept is not None
    assert len(deleted_after_failure) == 1
    assert retried is None
    assert await control_plane.projects.get("demo", tenant_ids=None) is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_connection_revived_after_the_listing_keeps_its_data_and_the_project(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A put that revives a deleted connection between the listing and the claim wins.

    The request purge claims only rows still ``deleted``, so the revived connection
    keeps its data and secrets, the project stays, and the delete answers unavailable.
    Kills the mutant that claims any status but ``deleting``: it would purge the live
    connection and then delete the project.
    """
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=False)
    listed = FakeConnectionRepository.list
    revivals: list[ConnectionKey] = []

    async def list_then_revive(
        repository: FakeConnectionRepository, **filters: Any
    ) -> tuple[list[Connection], str | None]:
        page = await listed(repository, **filters)
        if filters.get("status") == "deleted" and not revivals:
            revivals.append(DELETED_KEY)
            await connections.put(DELETED_KEY, JIRA_WRITE, actor="u_ops")
        return page

    monkeypatch.setattr(FakeConnectionRepository, "list", list_then_revive)
    removals_before = list(removal.calls)

    with pytest.raises(HarborUnavailableError):
        await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u")
    await connections.aclose()

    revived = await connections.stored(DELETED_KEY)
    secrets = control_plane.secrets
    assert isinstance(secrets, FakeSecrets)
    assert revivals == [DELETED_KEY]
    assert revived.status == "active"
    assert removal.calls == removals_before
    assert revived.secret_refs
    assert all((TENANT_A, ref) in secrets.values for ref in revived.secret_refs)
    assert await control_plane.projects.get("demo", tenant_ids=None) is not None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_purge_held_by_another_pass_is_left_deleting_not_restored(
    services: Services,
) -> None:
    """A request purge that finds its connection held by another pass leaves it to that pass.

    Recovery on another process can hold the row once the request claims it. The row
    stays ``deleting`` for the holder to finish, and the delete answers unavailable.
    Kills the mutant that returns the row to ``deleted`` after any pass: a put could
    then revive it while the holder still removes its data.
    """
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=False)
    deleted, _ = await control_plane.connections.list(tenant_ids=None, status="deleted")
    source_key = deleted[0].source_key
    recovery = RemovalHold(
        control_plane=control_plane,
        tenant_id=TENANT_A,
        source_key=source_key,
        job_id="",
        holder="recovery-process",
    )
    assert await control_plane.leases.try_acquire(recovery.lease, recovery.holder, ttl_seconds=60)
    removals_before = list(removal.calls)

    with pytest.raises(HarborUnavailableError):
        await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u")
    await connections.aclose()

    row = await control_plane.connections.get_by_source_key(
        tenant_id=TENANT_A, source_key=source_key
    )
    assert row is not None and row.status == "deleting"
    assert removal.calls == removals_before
    assert await control_plane.projects.get("demo", tenant_ids=None) is not None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_cascade_waits_for_a_deleted_connection_that_fails_to_purge(
    services: Services,
) -> None:
    """A cascade keeps its job running while a connection it claimed remains.

    The cascade claims the deleted connection with the live one when it starts, so
    the one failure leaves a ``deleting`` row and the next pass purges it. Kills the
    mutants: the project deleted without checking what remains, which the remaining row
    would refuse; and the reason of the failure replaced by "connections remain".
    """
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=True)
    removal.fail = True

    job_id = await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u", cascade=True)
    await connections.aclose()
    assert job_id is not None
    interrupted = await control_plane.jobs.get(job_id, tenant_ids=None)
    kept = await control_plane.projects.get("demo", tenant_ids=None)
    await projects.resume_deletions()
    finished = await control_plane.jobs.get(job_id, tenant_ids=None)

    assert interrupted is not None
    assert (interrupted.status, interrupted.last_error) == ("running", "RuntimeError")
    assert kept is not None
    assert finished is not None and finished.status == "succeeded"
    assert await control_plane.projects.get("demo", tenant_ids=None) is None
    assert await _deleted_rows(control_plane) == []


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("cascade", [False, True])
async def test_deleting_a_granted_project_is_refused_up_front(
    granted: tuple[Services, GrantsNamingStub], *, cascade: bool
) -> None:
    """A project a grant names is refused before anything is purged or started.

    The grant may sit on the project or on one of its sources, deleted or not; the store
    answers for both. Kills the mutants with no guard, which fail on the RESTRICT key after
    the deleted connections were purged, and with the guard after that purge.
    """
    services, stub = granted
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=True)
    grants = sorted([new_grant_id(), new_grant_id()])
    stub.named[("demo", None)] = tuple(grants)
    removals_before = len(removal.calls)

    with pytest.raises(HarborInUseError) as refused:
        await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u", cascade=cascade)
    await connections.aclose()

    assert refused.value.details == {"grant_ids": grants}
    assert stub.calls == [("demo", None)]
    assert len(removal.calls) == removals_before
    assert await control_plane.projects.get("demo", tenant_ids=None) is not None
    assert await _deleted_rows(control_plane) != []
    jobs = await control_plane.jobs.list(tenant_ids=None)
    assert [job for job in jobs if job.job_type == "delete_project"] == []


@pytest.mark.acl
@pytest.mark.asyncio
async def test_deleting_a_project_no_grant_names_still_removes_it(
    granted: tuple[Services, GrantsNamingStub],
) -> None:
    """A project with no grant on it or its sources is deleted as before.

    Kills the mutant that refuses every project delete once a grants lookup is wired.
    """
    services, stub = granted
    projects, connections, control_plane, _ = services
    await _project_with_deleted_connection(services, live=False)

    job_id = await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u")
    await connections.aclose()

    assert job_id is None
    assert stub.calls[0] == ("demo", None)
    assert {project_id for project_id, _ in stub.calls} == {"demo"}
    assert await control_plane.projects.get("demo", tenant_ids=None) is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_cascade_claims_deleted_connections_so_none_is_revived_meanwhile(
    services: Services,
) -> None:
    """A put of a deleted ``connection_id`` while its project's cascade runs is refused.

    The cascade marks the deleted connections ``deleting`` when it starts, as it does
    the live ones, so a put cannot bring one back, answer 201 and then lose it to the
    cascade's purge. Kills the mutant that claims only the live connections.
    """
    projects, connections, control_plane, _ = services
    await _project_with_deleted_connection(services, live=True)

    await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u", cascade=True)
    with pytest.raises(ConnectionUnavailableError):
        await connections.put(DELETED_KEY, JIRA_WRITE, actor="u_ops")
    await connections.aclose()

    assert await control_plane.projects.get("demo", tenant_ids=None) is None
    assert await _deleted_rows(control_plane) == []


@pytest.mark.acl
@pytest.mark.asyncio
async def test_deleting_a_project_when_the_grants_cannot_be_read_keeps_everything(
    granted: tuple[Services, GrantsNamingStub],
) -> None:
    """An unreadable grants store refuses the project delete and purges nothing.

    Kills the mutant that treats a failed lookup as no grants.
    """
    services, stub = granted
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=False)
    stub.fail = True
    removals_before = len(removal.calls)

    with pytest.raises(HarborAuthorizationUnavailableError):
        await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u")
    await connections.aclose()

    assert len(removal.calls) == removals_before
    assert await control_plane.projects.get("demo", tenant_ids=None) is not None
    assert len(await _deleted_rows(control_plane)) == 1


@pytest.mark.asyncio
async def test_a_cascade_refused_by_an_ingestion_names_the_run_and_its_connection() -> None:
    """The caller learns which run to wait for or cancel, and nothing is removed.

    Kills the mutants that leave out the run's ID or the connection's ref.
    """
    runs = Runs()
    projects, connections, control_plane, removal = _services(runs)
    await projects.put(
        tenant_id="acme", project_id="demo", name="DEMO", description=None, actor="u"
    )
    await connections.put(ConnectionKey("acme", "demo", "demo-tickets"), JIRA_WRITE, actor="u")
    runs.active = running_task("ing_running", IngestionTaskState.RUNNING)

    with pytest.raises(HarborAlreadyRunningError, match="'demo/demo-tickets' is ingesting") as busy:
        await projects.delete(tenant_id="acme", project_id="demo", actor="u", cascade=True)
    await connections.aclose()

    assert busy.value.details == {
        "ingestion_id": "ing_running",
        "connection_ref": "demo/demo-tickets",
    }
    assert await control_plane.projects.get("demo", tenant_ids=None) is not None
    assert removal.calls == []


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_cascade_leaves_a_connection_ingesting_since_it_began_for_a_later_pass() -> None:
    """A cascade pass skips a connection that is ingesting and keeps its job running.

    Such a connection was created after the cascade began, which checked only the
    connections it found then. Kills the mutant that drops the busy check from the
    pass: it would purge the connection's history while its ingestion runs.
    """
    runs = Runs()
    projects, connections, control_plane, removal = _services(runs)
    await projects.put(
        tenant_id=TENANT_A, project_id="demo", name="DEMO", description=None, actor="u"
    )
    await connections.put(LIVE_KEY, JIRA_WRITE, actor="u")
    runs.active = running_task("ing_running", IngestionTaskState.RUNNING)
    project = await control_plane.projects.get("demo", tenant_ids=None)
    job = await control_plane.jobs.save(
        Job(
            id="job_cascade_0001",
            source_id="demo",
            project_id="demo",
            job_type="delete_project",
            tenant_id=TENANT_A,
            status="running",
            payload={"project": "demo", "actor": "u"},
        )
    )
    assert project is not None

    await projects.finish_deletion(project, job_id=job.id)

    finished = await control_plane.jobs.get(job.id, tenant_ids=None)
    kept = await connections.stored(LIVE_KEY)
    assert finished is not None
    assert (finished.status, finished.last_error) == ("running", "connections remain")
    assert kept.status == "active"
    assert removal.calls == []


async def _running_cascade(control_plane: ControlPlaneRepositories, project_id: str) -> Job:
    """Store an empty project and the running job of its cascade, as a crash leaves them."""
    await control_plane.projects.create(
        Project(id=project_id, name=project_id, collection=project_id, tenant_id=TENANT_A)
    )
    return await control_plane.jobs.save(
        Job(
            id=f"job_{project_id}",
            source_id=project_id,
            project_id=project_id,
            job_type="delete_project",
            tenant_id=TENANT_A,
            status="running",
            payload={"project": project_id, "actor": "u"},
        )
    )


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_project_that_cannot_be_deleted_does_not_hold_up_the_others(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery records why one project is kept and still finishes every other one.

    Kills the mutants: the error left to end the round, so no other tenant's project is
    ever removed while the first one is blocked; and the error not recorded, so the job
    says nothing for as long as it fails.
    """
    projects, _, control_plane, _ = services
    for project_id in ("blocked", "older"):
        await _running_cascade(control_plane, project_id)
    delete = FakeProjectRepository.delete

    async def refuse_blocked(
        repository: FakeProjectRepository, project_id: str, *, tenant_ids: frozenset[str] | None
    ) -> None:
        if project_id == "blocked":
            raise HarborInUseError("an access grant still names the project")
        await delete(repository, project_id, tenant_ids=tenant_ids)

    monkeypatch.setattr(FakeProjectRepository, "delete", refuse_blocked)

    resumed = await projects.resume_deletions()

    blocked = await control_plane.jobs.get("job_blocked", tenant_ids=None)
    older = await control_plane.jobs.get("job_older", tenant_ids=None)
    assert resumed == 2
    assert blocked is not None and older is not None
    assert (blocked.status, blocked.last_error) == (
        "running",
        "an access grant still names the project",
    )
    assert older.status == "succeeded"
    assert await control_plane.projects.get("older", tenant_ids=None) is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_grant_added_to_a_project_while_it_is_removed_keeps_its_connections(
    granted: tuple[Services, GrantsNamingStub],
) -> None:
    """Each pass of a cascade asks again before it removes anything, then goes on later.

    Kills the mutant that asks only in the request: every connection is purged, then the
    project's row cannot be deleted because of the grant.
    """
    services, stub = granted
    projects, _, control_plane, removal = services
    await _project_with_deleted_connection(services, live=True)
    project = await control_plane.projects.get("demo", tenant_ids=None)
    assert project is not None
    job = await control_plane.jobs.save(
        Job(
            id="job_cascade",
            source_id="demo",
            project_id="demo",
            job_type="delete_project",
            tenant_id=TENANT_A,
            status="running",
            payload={"project": "demo", "actor": "u"},
        )
    )
    stub.named[("demo", None)] = (new_grant_id(),)
    removals_before = len(removal.calls)

    await projects.finish_deletion(project, job_id=job.id)
    blocked = await control_plane.jobs.get(job.id, tenant_ids=None)
    removals_while_blocked = len(removal.calls)
    stub.named.clear()
    await projects.resume_deletions()

    finished = await control_plane.jobs.get(job.id, tenant_ids=None)
    assert blocked is not None and blocked.status == "running"
    assert blocked.last_error is not None and "access grant still names" in blocked.last_error
    assert removals_while_blocked == removals_before
    assert finished is not None and finished.status == "succeeded"
    assert await control_plane.projects.get("demo", tenant_ids=None) is None


@pytest.mark.acl
@pytest.mark.asyncio
async def test_a_grant_added_while_a_cascade_is_accepted_refuses_it_and_claims_nothing(
    granted: tuple[Services, GrantsNamingStub], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grants are read again once the job exists, which is what stops new ones.

    Kills the mutants: no second check; and the job left ``running`` after the refusal,
    so recovery would delete the project later although the caller was told it was kept.
    """
    services, stub = granted
    projects, connections, control_plane, removal = services
    await _project_with_deleted_connection(services, live=True)
    save = FakeJobRepository.save

    async def save_then_grant(repository: FakeJobRepository, job: Job) -> Job:
        stub.named[("demo", None)] = (new_grant_id(),)
        return await save(repository, job)

    monkeypatch.setattr(FakeJobRepository, "save", save_then_grant)
    removals_before = len(removal.calls)

    with pytest.raises(HarborInUseError):
        await projects.delete(tenant_id=TENANT_A, project_id="demo", actor="u", cascade=True)
    await connections.aclose()

    jobs = [
        job
        for job in await control_plane.jobs.list(tenant_ids=None)
        if job.job_type == "delete_project"
    ]
    assert [job.status for job in jobs] == ["failed"]
    assert (await connections.stored(LIVE_KEY)).status == "active"
    assert len(removal.calls) == removals_before
