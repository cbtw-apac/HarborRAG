"""The in-memory canary sink registers what grants name and records each ingestion."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborInUseError,
    HarborUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.ports.canary import SinkSource
from harborrag_core.schemas.ids import (
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    new_grant_id,
    new_group_id,
)
from harborrag_core.security.access_admin import AuditActor, GrantRevocation, NewGrant, NewGroup
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    TENANT_A,
    TENANT_B,
    CanaryProject,
    canary_documents,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.canary_sinks import InMemoryCanarySink

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId(TENANT_A)
ACTOR = AuditActor.system("sink-test")
AT = datetime(2026, 1, 1, tzinfo=UTC)


async def _group(store: InMemoryAccessStore) -> GroupId:
    store.add_tenant_row(TENANT)
    group_id = new_group_id()
    await store.apply(NewGroup(TENANT, group_id, "Readers"), actor=ACTOR, at=AT)
    return group_id


async def _employees(sink: InMemoryCanarySink) -> SinkSource:
    await sink.ensure_project(CANARY_CORPUS.project(PROJECT_A))
    return await sink.ensure_source(CANARY_CORPUS.source("employees"), tenant_id=TENANT)


@pytest.mark.asyncio
async def test_in_memory_sink_registers_sources_the_store_can_grant_on() -> None:
    """Mutant killed: ``ensure_source`` that lists the source but never registers it.

    The store then refuses the grant with ``UnknownReferenceError``.
    """
    store = InMemoryAccessStore()
    sink = InMemoryCanarySink(store)
    group_id = await _group(store)

    source = await _employees(sink)
    grant = Grant(
        new_grant_id(),
        group_id,
        ResourceRef(TENANT, source.project_id, source.source_id),
        GrantRole.READER,
    )
    await store.apply(NewGrant(grant), actor=ACTOR, at=AT)

    assert await sink.sources(TENANT) == (source,)
    assert await sink.sources(TenantId(TENANT_B)) == ()
    assert source.source_key == "employees"
    assert source.project_id != canary_project_id(PROJECT_A)
    assert source.source_id != canary_source_id("employees")
    assert await _employees(sink) == source


@pytest.mark.asyncio
async def test_in_memory_sink_refuses_to_remove_a_source_a_grant_names() -> None:
    """The sink refuses to remove a source a grant names, as a connection purge does.

    Mutant killed: a removal that ignores grants, which lets a reset remove a source before
    revoking its grants.
    """
    store = InMemoryAccessStore()
    sink = InMemoryCanarySink(store)
    group_id = await _group(store)
    source = await _employees(sink)
    grant = Grant(
        new_grant_id(),
        group_id,
        ResourceRef(TENANT, source.project_id, source.source_id),
        GrantRole.READER,
    )
    await store.apply(NewGrant(grant), actor=ACTOR, at=AT)

    with pytest.raises(HarborInUseError) as refused:
        await sink.remove_source(source, tenant_id=TENANT)
    assert refused.value.details == {"grant_ids": [grant.grant_id]}
    assert await sink.sources(TENANT) == (source,)

    await store.apply(GrantRevocation(TENANT, grant.grant_id), actor=ACTOR, at=AT)
    await sink.remove_source(source, tenant_id=TENANT)
    assert await sink.sources(TENANT) == ()


@pytest.mark.asyncio
async def test_in_memory_sink_lists_a_foreign_source_only_in_its_tenant() -> None:
    """A foreign source shows in its own tenant only, and adding it is not a port call.

    Mutant killed: ``sources`` returning every tenant's sources, which would make the
    reset refuse a clean tenant.
    """
    sink = InMemoryCanarySink(InMemoryAccessStore())

    sink.add_foreign_source(TENANT_B, "intruder")

    assert [source.source_key for source in await sink.sources(TenantId(TENANT_B))] == ["intruder"]
    assert await sink.sources(TENANT) == ()
    assert sink.calls == ["sources", "sources"]


@pytest.mark.asyncio
async def test_in_memory_sink_records_the_last_ingest_and_fails_on_request() -> None:
    """Mutant killed: a failing ingest that still records the source as ingested."""
    sink = InMemoryCanarySink(InMemoryAccessStore())
    employees = await _employees(sink)
    tech = await sink.ensure_source(CANARY_CORPUS.source("tech"), tenant_id=TENANT)
    sink.fail_ingest = "tech"

    await sink.ingest(
        employees, canary_documents(CANARY_CORPUS.source("employees")), tenant_id=TENANT
    )
    with pytest.raises(HarborUnavailableError, match="tech"):
        await sink.ingest(tech, canary_documents(CANARY_CORPUS.source("tech")), tenant_id=TENANT)

    assert sink.ingested == {"employees": ("canary.md", "note-1.md", "note-2.md")}
    assert sink.calls == ["ensure_project", "ensure_source", "ensure_source", "ingest", "ingest"]


@pytest.mark.asyncio
async def test_in_memory_sink_refuses_a_source_before_its_project() -> None:
    """The port says a source's project must exist, and the fake holds it to that.

    Mutant killed: ``ensure_source`` that ignores the project, so a reset that ensures
    sources before projects goes unseen.
    """
    sink = InMemoryCanarySink(InMemoryAccessStore())

    with pytest.raises(UnknownReferenceError):
        await sink.ensure_source(CANARY_CORPUS.source("employees"), tenant_id=TENANT)

    assert await sink.sources(TENANT) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", ["DEFAULT", "CANARY-NOPE"])
async def test_in_memory_sink_refuses_every_call_for_a_tenant_outside_the_corpus(
    tenant: str,
) -> None:
    """Every port method refuses a tenant outside the corpus, touching nothing.

    Mutant killed: the sink's test-tenant guard removed, which lets a direct caller write
    projects and sources into a real tenant.
    """
    store = InMemoryAccessStore()
    sink = InMemoryCanarySink(store)
    tenant_id = TenantId(tenant)
    source = SinkSource("employees", ProjectId("prj_any"), SourceId("src_any"))
    calls = (
        sink.sources(tenant_id),
        sink.ensure_project(CanaryProject(PROJECT_A, "Project A", tenant)),
        sink.ensure_source(CANARY_CORPUS.source("employees"), tenant_id=tenant_id),
        sink.remove_source(source, tenant_id=tenant_id),
        sink.ingest(source, [], tenant_id=tenant_id),
    )

    for call in calls:
        with pytest.raises(CanaryResetRefusedError) as refused:
            await call
        assert refused.value.reason is CanaryRefusal.NOT_A_TEST_TENANT
        assert refused.value.tenant_id == tenant

    assert sink.calls == []
    assert not store.calls
