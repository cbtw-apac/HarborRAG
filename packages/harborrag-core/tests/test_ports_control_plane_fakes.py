"""Contract tests for the reusable in-memory core port implementations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from harborrag_core.contracts.errors import HarborImmutableFieldError, HarborPreconditionFailedError
from harborrag_core.contracts.events import HarborEvent
from harborrag_core.domain.activity import ActivityEntry
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.domain.job import Job
from harborrag_core.domain.member import Member
from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_core.domain.project import Project
from harborrag_core.domain.provider import Provider
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.domain.source import SourceRecord
from harborrag_core.testing.control_plane_fakes import (
    FakeActivityRepository,
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
    FakeJobRepository,
    FakeMemberRepository,
    FakePendingEffectRepository,
    FakeProjectRepository,
    FakeProviderRepository,
    FakeSettingsRepository,
)
from harborrag_core.testing.fakes import FakeConnector, FakeParser

pytestmark = pytest.mark.whitebox


def _project(project_id: str = "p1") -> Project:
    return Project(
        id=project_id,
        tenant_id="DEFAULT",
        name=f"Project {project_id}",
        collection=f"collection_{project_id}",
    )


def _source(
    source_id: str = "s1", project_id: str = "p1", tenant_id: str = "DEFAULT"
) -> Connection:
    return Connection(
        id=source_id,
        tenant_id=tenant_id,
        project_id=project_id,
        connection_id=source_id,
        source_key=f"{project_id}/{source_id}",
        source_type="local_file",
        name=f"Source {source_id}",
    )


def _job(job_id: str, *, source_id: str = "s1", status: str = "queued") -> Job:
    return Job(
        id=job_id,
        tenant_id="DEFAULT",
        source_id=source_id,
        project_id="p1",
        job_type="bulk_ingest",
        status=status,  # type: ignore[arg-type]
    )


def _activity(entry_id: str, created_at: datetime) -> ActivityEntry:
    return ActivityEntry(
        id=entry_id,
        tenant_id="DEFAULT",
        actor="tester",
        verb="created",
        entity_type="source",
        entity_id="s1",
        summary=f"created {entry_id}",
        created_at=created_at,
    )


def test_fake_connector_and_parser_obey_the_discovery_load_parse_contract() -> None:
    raw = RawDocument(
        id="doc-1",
        source="file:///doc-1.txt",
        content=b"hello",
        content_type="text/plain",
    )
    connector = FakeConnector(documents=[raw])

    assert list(connector.discover()) == [
        SourceRecord(id="doc-1", source_type="text/plain", locator="file:///doc-1.txt")
    ]
    record = next(iter(connector.discover()))
    assert connector.load(record) is raw
    with pytest.raises(KeyError, match="missing"):
        connector.load(SourceRecord(id="missing", source_type="text/plain", locator="missing"))

    parsed = FakeParser(parser_name="fixture").parse(raw)
    assert parsed.content == "hello"
    assert parsed.parser_name == "fixture"
    elements = parsed.elements
    assert elements is not None
    assert [(element.id, element.type, element.content) for element in elements] == [
        ("doc-1:0", "paragraph", "hello")
    ]


@pytest.mark.asyncio
async def test_fake_project_and_source_repositories_cover_crud_and_filters() -> None:
    projects = FakeProjectRepository()
    first = _project()
    assert await projects.get(first.id, tenant_ids=None) is None
    assert await projects.create(first) is first
    assert await projects.list(tenant_ids=None) == [first]
    first.name = "Updated"
    assert await projects.update(first) is first
    got = await projects.get(first.id, tenant_ids=None)
    assert got is not None and got.name == "Updated"
    await projects.delete(first.id, tenant_ids=None)
    assert await projects.list(tenant_ids=None) == []

    sources = FakeConnectionRepository()
    first_source = _source()
    second_source = _source("s2", "p2")
    assert await sources.get_by_id("missing", tenant_ids=None) is None
    assert (await sources.put(first_source))[1] == "created"
    assert (await sources.put(second_source))[1] == "created"
    listed, cursor = await sources.list(tenant_ids=None)
    assert [c.id for c in listed] == ["s1", "s2"] and cursor is None
    assert [c.id for c in (await sources.list(tenant_ids=None, project_id="p1"))[0]] == ["s1"]
    first_source.name = "Updated"
    stored, outcome = await sources.put(first_source)
    assert (outcome, stored.name, stored.version) == ("overwritten", "Updated", 2)
    await sources.delete(tenant_id="DEFAULT", project_id="p1", connection_id="s1")
    assert await sources.get_by_id(first_source.id, tenant_ids=None) is None


@pytest.mark.asyncio
async def test_fake_connection_repository_hides_deleted_rows_and_guards_removals() -> None:
    """A deleted row is hidden and revives as itself; a ``deleting`` row is never written over.

    The adapters' contract suite runs the same rules against SQL; this pins them on
    the fake that the service tests rely on.
    """
    sources = FakeConnectionRepository()
    stored, _ = await sources.put(_source())
    await sources.set_status(tenant_id="DEFAULT", source_key=stored.source_key, status="deleted")

    hidden = await sources.get_by_id(stored.id, tenant_ids=None)
    listed, _ = await sources.list(tenant_ids=None)
    kept, _ = await sources.list(tenant_ids=None, status="deleted")
    with pytest.raises(HarborImmutableFieldError):
        await sources.put(replace(_source(), source_type="jira"))
    revived, outcome = await sources.put(_source())
    claimed = await sources.set_status(
        tenant_id="DEFAULT",
        source_key=stored.source_key,
        status="deleting",
        only_from=frozenset({"active"}),
    )
    with pytest.raises(HarborPreconditionFailedError):
        await sources.put(_source(), expected_version=revived.version)
    await sources.delete(
        tenant_id="DEFAULT", project_id="p1", connection_id="s1", only_from=frozenset({"active"})
    )
    claimed_row = await sources.get_by_id(stored.id, tenant_ids=None)

    assert (hidden, listed) == (None, [])
    assert [connection.id for connection in kept] == [stored.id]
    assert (outcome, revived.id, revived.version) == ("created", stored.id, stored.version + 1)
    assert claimed
    assert claimed_row is not None and claimed_row.status == "deleting"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fake_revisions_delete_for_source_drops_one_connection_of_one_tenant() -> None:
    """The delete takes every snapshot of its connection, and only those.

    The SQL repository has the same test; this pins the rule on the fake that the removal
    tests rely on.

    Mutants killed: the tenant or the source key left out of the filter; only one snapshot
    deleted; a second delete that raises.
    """
    revisions = FakeConnectionRevisionRepository()
    connections = [("acme", "demo/wiki"), ("acme", "demo/other"), ("globex", "demo/wiki")]
    for tenant_id, source_key in connections:
        for space in ("ONE", "TWO"):
            await revisions.save(
                ConnectionSnapshot(
                    tenant_id=tenant_id,
                    source_key=source_key,
                    source_type="confluence",
                    config={"space": space},
                )
            )

    await revisions.delete_for_source(tenant_id="acme", source_key="demo/wiki")
    await revisions.delete_for_source(tenant_id="acme", source_key="demo/wiki")

    left = [
        len(await revisions.list_for_source(tenant_id=tenant_id, source_key=source_key))
        for tenant_id, source_key in connections
    ]
    assert left == [0, 2, 2]


@pytest.mark.asyncio
async def test_fake_project_and_source_repositories_enforce_tenant_scope() -> None:
    """A tenant_ids scope that excludes a record must hide it from list/get,
    and must not delete it -- the exact defect class this port closed."""
    projects = FakeProjectRepository()
    mine = _project("mine")
    theirs = Project(id="theirs", tenant_id="tenant-b", name="Theirs", collection="theirs")
    await projects.create(mine)
    await projects.create(theirs)
    scope = frozenset({"DEFAULT"})

    assert [p.id for p in await projects.list(tenant_ids=scope)] == ["mine"]
    assert await projects.get("theirs", tenant_ids=scope) is None
    assert await projects.get("mine", tenant_ids=scope) is mine

    await projects.delete("theirs", tenant_ids=scope)
    assert await projects.get("theirs", tenant_ids=None) is theirs  # untouched
    await projects.delete("mine", tenant_ids=scope)
    assert await projects.get("mine", tenant_ids=None) is None  # in-scope delete works

    sources = FakeConnectionRepository()
    await sources.put(_source("s-mine"))
    await sources.put(_source("s-theirs", tenant_id="tenant-b"))

    assert [s.id for s in (await sources.list(tenant_ids=scope))[0]] == ["s-mine"]
    assert await sources.get_by_id("s-theirs", tenant_ids=scope) is None
    assert await sources.get_by_id("s-theirs", tenant_ids=None) is not None


@pytest.mark.asyncio
async def test_fake_job_repository_filters_counts_and_records_events() -> None:
    repository = FakeJobRepository()
    queued = _job("queued")
    running = _job("running", source_id="s2", status="running")
    assert await repository.get("missing", tenant_ids=None) is None
    assert await repository.save(queued) is queued
    assert await repository.save(running) is running
    assert await repository.list(tenant_ids=None) == [queued, running]
    assert await repository.list(status="running", tenant_ids=None) == [running]
    assert await repository.list(source_id="s1", tenant_ids=None) == [queued]
    assert await repository.list(status="running", source_id="s2", tenant_ids=None) == [running]
    assert await repository.count_by_status(tenant_ids=None) == {"queued": 1, "running": 1}

    event = HarborEvent(name="job.started", trace_id="trace-1")
    await repository.append_event(running.id, event)
    assert repository.events == {running.id: [event]}


@pytest.mark.asyncio
async def test_fake_job_repository_enforces_tenant_scope() -> None:
    repository = FakeJobRepository()
    mine = _job("mine")
    theirs = Job(
        id="theirs",
        tenant_id="tenant-b",
        source_id="s1",
        project_id="p1",
        job_type="bulk_ingest",
    )
    await repository.save(mine)
    await repository.save(theirs)
    scope = frozenset({"DEFAULT"})

    assert [j.id for j in await repository.list(tenant_ids=scope)] == ["mine"]
    assert await repository.get("theirs", tenant_ids=scope) is None
    assert await repository.count_by_status(tenant_ids=scope) == {"queued": 1}


@pytest.mark.asyncio
async def test_fake_activity_settings_provider_and_member_repositories() -> None:
    now = datetime.now(UTC)
    activity = FakeActivityRepository()
    older = _activity("older", now - timedelta(minutes=1))
    newer = _activity("newer", now)
    await activity.append(older)
    await activity.append(newer)
    assert await activity.list(limit=1, tenant_ids=None) == [newer]

    settings = FakeSettingsRepository()
    assert await settings.get() == WorkspaceSettings(tenant_id="DEFAULT")
    replacement = WorkspaceSettings(tenant_id="DEFAULT", data={"theme": "dark"})
    assert await settings.put(replacement) is replacement
    assert await settings.get() is replacement

    providers = FakeProviderRepository()
    provider = Provider(id="provider-1", tenant_id="DEFAULT", name="Local", family="chat")
    assert await providers.get(provider.id, tenant_ids=None) is None
    assert await providers.save(provider) is provider
    assert await providers.list(tenant_ids=None) == [provider]
    await providers.delete(provider.id, tenant_ids=None)
    assert await providers.list(tenant_ids=None) == []

    members = FakeMemberRepository()
    member = Member(id="member-1", tenant_id="DEFAULT", subject="user-1")
    assert await members.get_by_subject(member.subject) is None
    assert await members.save(member) is member
    assert await members.list(tenant_ids=None) == [member]
    assert await members.get_by_subject(member.subject) is member
    assert await members.get_by_subject("unknown") is None
    await members.delete(member.id, tenant_ids=None)
    assert await members.list(tenant_ids=None) == []


@pytest.mark.asyncio
async def test_fake_activity_append_is_idempotent_by_id() -> None:
    """Mirrors the real table's primary key on id: a pending-effect replay
    (possibly raced by two concurrent recovery drains) reuses the original
    entry's id, so a second append of the same id must not double-log it."""
    now = datetime.now(UTC)
    activity = FakeActivityRepository()
    entry = _activity("act_1", now)

    await activity.append(entry)
    await activity.append(entry)

    assert [e.id for e in await activity.list(limit=50, tenant_ids=None)] == ["act_1"]


@pytest.mark.asyncio
async def test_fake_pending_effects_list_oldest_first_with_deterministic_ties() -> None:
    """SqlPendingEffectRepository.list_pending orders by (created_at, id), not
    insertion order -- the fake must match, or a recovery-drain test could
    pass here while processing pending effects in a different sequence than
    the real drain would."""
    now = datetime.now(UTC)
    pending = FakePendingEffectRepository()
    newest = PendingControlPlaneEffect(id="c", kind="log_activity", payload={}, created_at=now)
    oldest = PendingControlPlaneEffect(
        id="a", kind="log_activity", payload={}, created_at=now - timedelta(minutes=1)
    )
    # Same created_at as `oldest` -- id must break the tie, ordering it second.
    oldest_tied_by_id = PendingControlPlaneEffect(
        id="a-tiebreak", kind="log_activity", payload={}, created_at=oldest.created_at
    )
    # Enqueued out of timestamp order, mirroring how effects actually arrive.
    for effect in (newest, oldest_tied_by_id, oldest):
        await pending.enqueue(effect)

    listed = await pending.list_pending()

    assert [effect.id for effect in listed] == ["a", "a-tiebreak", "c"]


@pytest.mark.asyncio
async def test_fake_activity_provider_and_member_repositories_enforce_tenant_scope() -> None:
    now = datetime.now(UTC)
    scope = frozenset({"DEFAULT"})

    activity = FakeActivityRepository()
    mine = _activity("mine", now)
    theirs = ActivityEntry(
        id="theirs",
        tenant_id="tenant-b",
        actor="tester",
        verb="created",
        entity_type="source",
        entity_id="s1",
        summary="created theirs",
        created_at=now,
    )
    await activity.append(mine)
    await activity.append(theirs)
    assert [e.id for e in await activity.list(limit=50, tenant_ids=scope)] == ["mine"]

    providers = FakeProviderRepository()
    mine_provider = Provider(id="mine", tenant_id="DEFAULT", name="Local", family="chat")
    their_provider = Provider(id="theirs", tenant_id="tenant-b", name="Other", family="chat")
    await providers.save(mine_provider)
    await providers.save(their_provider)
    assert [p.id for p in await providers.list(tenant_ids=scope)] == ["mine"]
    assert await providers.get("theirs", tenant_ids=scope) is None
    await providers.delete("theirs", tenant_ids=scope)
    assert await providers.get("theirs", tenant_ids=None) is their_provider  # untouched

    members = FakeMemberRepository()
    mine_member = Member(id="mine", tenant_id="DEFAULT", subject="user-1")
    their_member = Member(id="theirs", tenant_id="tenant-b", subject="user-2")
    await members.save(mine_member)
    await members.save(their_member)
    assert [m.id for m in await members.list(tenant_ids=scope)] == ["mine"]
    await members.delete("theirs", tenant_ids=scope)
    assert await members.list(tenant_ids=None) == [mine_member, their_member]  # untouched
