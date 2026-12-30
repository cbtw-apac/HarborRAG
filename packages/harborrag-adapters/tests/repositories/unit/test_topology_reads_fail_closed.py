"""Caller topology reads keep no tenant-wide branch: a whole-tenant scope alone reads nothing.

Every read here is closed to callers until the graph filter replaces it. Without a readable
permission snapshot each one must answer empty, so the day one reopens it cannot widen to
the whole tenant. Each case also runs once with snapshots the caller may read, which shows
that its data is there to be read.
"""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import timedelta
from pathlib import Path
from typing import Protocol

import pytest

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_core.base import utc_now
from harborrag_core.contracts import HarborConflictError
from harborrag_core.ingestion import SourceCatalogQuery
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessContext, AccessScope
from harborrag_core.summaries import SummaryPolicy
from harborrag_core.topology.config import TenantIndexingConfig
from harborrag_core.topology.permissions import ResolvedPermissionSnapshot

from .ingestion_control_fixtures import advance_to_verified, candidate, make_control_plane
from .test_summary_projection import binding, node
from .topology_fixtures import policy, prepared_build

pytestmark = [pytest.mark.contract, pytest.mark.acl]

TENANT = TenantId("DEFAULT")
SOURCE_SCOPE = "scope-engineering"
CALLER = AccessContext(
    principal_id="reader", tenant_id=TENANT, scope=AccessScope.whole_tenant(TENANT)
)
"""A caller whose grants reach the whole tenant, and who holds no permission snapshot."""
APPROVAL = "approved-v1"
"""The revision of the operator's approval of shared summary processing."""

Reads = tuple[object, ...]
"""What one case read; every item is empty when the read is closed."""


class Case(Protocol):
    """One caller read: it builds its data, with snapshots the caller may read or not."""

    def __call__(
        self, control: IngestionControlPlaneDatabase, *, readable: bool
    ) -> Awaitable[Reads]:
        """Build the case's data in ``control`` and read it as ``CALLER``."""
        ...


async def _publish(control: IngestionControlPlaneDatabase, content: str = "one") -> str:
    """Publish one document of ``SOURCE_SCOPE`` and return its ID."""
    version = candidate(content)
    await advance_to_verified(control, version)
    await control.publisher.publish(
        document_id=str(version.document_id),
        candidate_document_version_id=str(version.document_version_id),
    )
    assert await control.topology.published_source_scope_ids(TENANT) == (SOURCE_SCOPE,)
    return str(version.document_id)


async def _store_snapshots(
    control: IngestionControlPlaneDatabase, document_id: str, *, public: bool
) -> None:
    """Store source and document snapshots that allow processing; ``public`` lets all read."""
    now = utc_now()
    for kind, resource in (("source", SOURCE_SCOPE), ("document", document_id)):
        await control.topology.set_permissions(
            ResolvedPermissionSnapshot(
                tenant_id=TENANT,
                resource_kind=kind,
                resource_id=resource,
                revision="acl-1",
                resolved_at=now,
                expires_at=now + timedelta(hours=1),
                known=True,
                processing_allowed=True,
                public=public,
            )
        )


async def _authorized_documents(control: IngestionControlPlaneDatabase, *, readable: bool) -> Reads:
    """Read the documents the caller may read, listed and by ID."""
    document_id = await _publish(control)
    if readable:
        await _store_snapshots(control, document_id, public=True)
    return (
        await control.topology.allowed_document_ids(TENANT, access=CALLER),
        await control.topology.authorized_document_ids(TENANT, (document_id,), access=CALLER),
    )


async def _serving_build(control: IngestionControlPlaneDatabase, *, readable: bool) -> Reads:
    """Read the mentions of an accepted build, whose snapshots the caller may read or not."""
    version = candidate("one")
    await control.topology.configure_policy(policy())
    await control.topology.configure_indexing(TenantIndexingConfig(tenant_id=TENANT, enabled=True))
    await _store_snapshots(control, str(version.document_id), public=readable)
    await advance_to_verified(control, version)
    await control.publisher.publish(
        document_id=str(version.document_id),
        candidate_document_version_id=str(version.document_version_id),
    )
    job = await control.topology.claim(TENANT)
    assert job is not None
    build = await prepared_build(control, job)
    await control.topology.stage(job, build)
    await control.topology.mark_verified(job, build.build_id)
    assert await control.topology.accept(job, build.build_id)
    return (await control.topology.active_mentions(TENANT, access=CALLER),)


async def _allowed_source_scopes(
    control: IngestionControlPlaneDatabase, *, readable: bool
) -> Reads:
    """List the source scopes the caller may read."""
    document_id = await _publish(control)
    if readable:
        await _store_snapshots(control, document_id, public=True)
    return (await control.topology.allowed_source_scope_ids(TENANT, access=CALLER),)


async def _authorized_source_scopes(
    control: IngestionControlPlaneDatabase, *, readable: bool
) -> Reads:
    """Ask whether the caller may read the published source scope."""
    document_id = await _publish(control)
    if readable:
        await _store_snapshots(control, document_id, public=True)
    return (
        await control.topology.authorized_source_scope_ids(TENANT, (SOURCE_SCOPE,), access=CALLER),
    )


async def _summary_reads(control: IngestionControlPlaneDatabase, *, readable: bool) -> Reads:
    """Read a summary card: built under shared processing, or on snapshots the caller reads.

    A card built under the operator's shared processing approval depends on no snapshot, so
    no caller may read it. The readable card depends on public snapshots.
    """
    version = candidate("one")
    await advance_to_verified(control, version)
    await control.publisher.publish(
        document_id=str(version.document_id),
        candidate_document_version_id=str(version.document_version_id),
    )
    if readable:
        await _store_snapshots(control, str(version.document_id), public=True)
        policy = SummaryPolicy(model_fingerprint="model-v1", debounce_seconds=0)
    else:
        control.summaries.allow_shared_processing(TENANT, APPROVAL)
        policy = SummaryPolicy(
            model_fingerprint="model-v1", debounce_seconds=0, processing_policy_revision=APPROVAL
        )
    await control.summaries.configure(TENANT, SOURCE_SCOPE, policy)
    lease = await control.summaries.claim(TENANT)
    assert lease is not None
    snapshot = await control.summaries.snapshot(lease)
    assert bool(snapshot.permission_dependencies) is readable
    target = node(version)
    await control.summaries.accept(lease, snapshot, binding(lease, snapshot, target), target)
    view = (await control.summaries.views(TENANT, (target.node_key,), access=CALLER))[
        target.node_key
    ]
    return (view.card,)


CASES: dict[str, Case] = {
    "authorized_documents": _authorized_documents,
    "build_permissions_current_serving": _serving_build,
    "allowed_source_scope_ids": _allowed_source_scopes,
    "authorized_source_scope_ids": _authorized_source_scopes,
    "summary_reads": _summary_reads,
}
"""Each caller read that once had a tenant-wide branch, by the code that held it."""


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.asyncio
async def test_caller_topology_reads_have_no_tenant_wide_branch(tmp_path: Path, case: str) -> None:
    """A caller with a whole-tenant scope and no readable snapshot reads nothing.

    The same read over snapshots the caller may read returns data, so the empty answer comes
    from the missing snapshot, not from a case that holds nothing to read.

    Mutants killed: the old tenant-wide branch kept under a new predicate, such as
    ``access.scope.coverage is ScopeCoverage.TENANT``, in ``authorized_documents``,
    ``build_permissions_current(serving=True)``, ``allowed_source_scope_ids``,
    ``authorized_source_scope_ids`` or ``summary_reads``, which would widen these closed
    reads to the whole tenant the day they reopen without the graph filter; every read
    answering empty for every caller (``readable_snapshot`` always false, or
    ``_binding_readable`` always false), which the closed run alone would pass.
    """
    closed_path, readable_path = tmp_path / "closed", tmp_path / "readable"
    closed_path.mkdir()
    readable_path.mkdir()
    async with make_control_plane(closed_path) as control:
        closed = await CASES[case](control, readable=False)
    async with make_control_plane(readable_path) as control:
        readable = await CASES[case](control, readable=True)

    assert [read for read in closed if read] == []
    assert all(readable)


@pytest.mark.asyncio
async def test_shared_summary_snapshot_requires_explicit_processing_approval(
    tmp_path: Path,
) -> None:
    """A summary snapshot without permission snapshots needs the operator's approval.

    Mutant killed: the shared snapshot taken for a tenant the operator never approved, which
    sends documents no caller may read to the summary model.
    """
    async with make_control_plane(tmp_path) as control:
        version = candidate("summary input")
        await advance_to_verified(control, version)
        await control.publisher.publish(
            document_id=str(version.document_id),
            candidate_document_version_id=str(version.document_version_id),
        )
        async with control.summaries._client.sessions() as session:
            with pytest.raises(HarborConflictError, match="SUMMARY_PERMISSION_SNAPSHOT_MISSING"):
                await control.summaries._snapshot(session, TENANT, SOURCE_SCOPE)
        control.summaries.allow_shared_processing(TENANT, APPROVAL)
        async with control.summaries._client.sessions() as session:
            approved = await control.summaries._snapshot(session, TENANT, SOURCE_SCOPE)

    assert approved.document_versions[str(version.document_id)] == str(version.document_version_id)
    assert approved.permission_dependencies == ()


@pytest.mark.asyncio
async def test_whole_tenant_reader_lists_a_published_source_without_entity_summaries(
    tmp_path: Path,
) -> None:
    """The source catalog reads the caller's scope, and says a source has no entity cards.

    Publication registers the scope for summaries without a policy, so the source reports
    its entity summaries disabled and no facets, instead of being left out.

    Mutants killed: a whole-tenant scope matching no document in ``scope_condition``, which
    leaves out every source of a whole-tenant reader; a source without a summary policy
    reported with no entity summary state instead of ``disabled``.
    """
    async with make_control_plane(tmp_path) as control:
        version = candidate(
            "shared content",
            labels=SourceLabels("DEFAULT", "project-engineering", "src_engineering"),
        )
        await advance_to_verified(control, version)
        await control.publisher.publish(
            document_id=str(version.document_id),
            candidate_document_version_id=str(version.document_version_id),
        )
        sources = await control.source_scans.list_readable_sources(
            SourceCatalogQuery(tenant_id=TENANT, access=CALLER, limit=10)
        )

    assert [source.source_scope_id for source in sources] == [SOURCE_SCOPE]
    assert sources[0].entity_summaries == "disabled"
    assert sources[0].entity_facets == ()
