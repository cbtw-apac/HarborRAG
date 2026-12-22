"""A real FalkorDB admits a tenant's own records only to callers who may read in that tenant.

Two tenants share one graph, as they do without a tenant pool, so only the access rule and
the tenant filter keep them apart.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import urlsplit

import pytest
import pytest_asyncio

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_core.chunking import RelationType
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.retrieval.graph import (
    GraphAccessScope,
    GraphDocumentAccess,
    GraphNodeResolutionQuery,
    GraphNodeSelectorKind,
    GraphSubgraphQuery,
)
from harborrag_core.storage import StorageOperationContext

pytestmark = [pytest.mark.integration, pytest.mark.acl]

TENANT = "CANARY-TENANT-ONE"
OTHER_TENANT = "CANARY-TENANT-TWO"
READABLE_SCOPE = "scope-readable"
CLOSED_SCOPE = "scope-closed"
OTHER_SCOPE = "scope-other-tenant"
CLOSED_DOCUMENT = "document-closed"
GENERIC_DESCRIPTION = "Tenant in the source topology."
"""The text the store gives a tenant's node, whatever the tenant holds."""


@dataclass(frozen=True)
class _Scope:
    """One source scope of a tenant and the records a release writes for it.

    Attributes:
        tenant_id: Tenant that owns the scope.
        scope: Source scope ID.
    """

    tenant_id: str
    scope: str

    @property
    def tenant_node(self) -> GraphNodeRecord:
        """The tenant's own node, which every scope of the tenant writes alike."""
        return GraphNodeRecord(
            node_key=f"tenant:{self.tenant_id}",
            node_kind=KnowledgeNodeKind.TENANT,
            entity_type=GraphEntityType.TENANT,
            logical_id=self.tenant_id,
            ownership_scope=GraphOwnershipScope.TENANT,
            owner_id=self.tenant_id,
            title=self.tenant_id,
        )

    @property
    def source_node(self) -> GraphNodeRecord:
        """The data source node, owned by its scope."""
        return GraphNodeRecord(
            node_key=f"source:{self.scope}",
            node_kind=KnowledgeNodeKind.DATA_SOURCE,
            entity_type=GraphEntityType.DATA_SOURCE,
            logical_id=self.scope,
            ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
            owner_id=self.tenant_id,
            source_scope_id=self.scope,
            title=self.scope,
        )

    @property
    def link(self) -> GraphEdgeRecord:
        """The tenant's link to the data source, owned by the source's scope."""
        return GraphEdgeRecord(
            relation_id=f"has:{self.scope}",
            relation_type=RelationType.HAS_DATA_SOURCE,
            source_node_key=self.tenant_node.node_key,
            target_node_key=self.source_node.node_key,
            ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
            owner_id=self.tenant_id,
            source_scope_id=self.scope,
            source_relation_version="graph-v1",
            source_explicit=True,
        )

    @property
    def labels(self) -> GraphWriteLabels:
        """The labels a release of the scope stamps."""
        return GraphWriteLabels(SourceLabels(self.tenant_id, "prj_live", self.scope), self.scope)


READABLE = _Scope(TENANT, READABLE_SCOPE)
CLOSED = _Scope(TENANT, CLOSED_SCOPE)
OTHER = _Scope(OTHER_TENANT, OTHER_SCOPE)


def _closed_version_node() -> GraphNodeRecord:
    """Return a document version node of the scope the partial caller may not read."""
    return GraphNodeRecord(
        node_key="version:closed",
        node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
        entity_type=GraphEntityType.DOCUMENT_VERSION,
        logical_id=CLOSED_DOCUMENT,
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=CLOSED_SCOPE,
        document_id=CLOSED_DOCUMENT,
        document_version_id="version-closed",
        title="Closed guide",
    )


@pytest_asyncio.fixture
async def graph(acl_falkordb_url: str) -> AsyncIterator[FalkorKnowledgeGraphRepository]:
    """Yield a repository whose one graph holds both tenants, removed after the test."""
    parts = urlsplit(acl_falkordb_url)
    repository = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(
            host=parts.hostname or "localhost",
            port=parts.port or 6379,
            graph_name=f"acl_tenant_records_{secrets.token_hex(6)}",
        )
    )
    await repository.connect()
    try:
        for scope in (READABLE, CLOSED, OTHER):
            extra = (_closed_version_node(),) if scope is CLOSED else ()
            await repository.write_projection(
                (scope.tenant_node, scope.source_node, *extra),
                (scope.link,),
                labels=scope.labels,
                context=StorageOperationContext.system(scope.tenant_id),
            )
        yield repository
    finally:
        database = await repository.database_for(StorageOperationContext.system(TENANT), write=True)
        await database.graph.delete()
        await repository.close()


async def _resolve(
    graph: FalkorKnowledgeGraphRepository, node_key: str, scope: GraphAccessScope, *, tenant: str
) -> tuple[GraphNodeRecord, ...]:
    """Return the nodes ``node_key`` names for a caller of ``tenant`` with ``scope``."""
    result = await graph.resolve_nodes(
        GraphNodeResolutionQuery(
            selector_kind=GraphNodeSelectorKind.NODE_KEY, value=node_key, access_scope=scope
        ),
        context=StorageOperationContext.system(tenant),
    )
    return result.candidates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(GraphAccessScope(source_scope_ids=(READABLE_SCOPE,)), id="one_source"),
        pytest.param(GraphAccessScope(document_ids=("document-open",)), id="one_document"),
        pytest.param(
            GraphAccessScope(
                source_scope_ids=(READABLE_SCOPE,),
                document_access=GraphDocumentAccess.BY_SOURCE_SCOPE,
            ),
            id="documents_by_source_scope",
        ),
    ],
)
async def test_live_tenant_record_is_admitted_to_a_caller_who_reads_in_the_tenant(
    graph: FalkorKnowledgeGraphRepository, scope: GraphAccessScope
) -> None:
    """The caller gets the tenant's node, which names the tenant and tells nothing of a source.

    Kills the rule that compares the ownership with a word no writer stores, so nobody could
    read the node.
    """
    [node] = await _resolve(graph, READABLE.tenant_node.node_key, scope, tenant=TENANT)

    assert node == READABLE.tenant_node.model_copy(update={"description": GENERIC_DESCRIPTION})


@pytest.mark.asyncio
async def test_live_tenant_record_opens_no_source_the_caller_may_not_read(
    graph: FalkorKnowledgeGraphRepository,
) -> None:
    """Walking out from the tenant reaches the readable source and nothing of the closed one.

    Kills an admission by tenant alone, which would show every source of the tenant, and the
    links to them, to a caller granted one.
    """
    scope = GraphAccessScope(source_scope_ids=(READABLE_SCOPE,))

    reached = await graph.expand_subgraph(
        GraphSubgraphQuery(
            start_node=READABLE.tenant_node.node_key, max_depth=4, max_nodes=50, access_scope=scope
        ),
        context=StorageOperationContext.system(TENANT),
    )

    assert {node.node_key for node in reached.nodes} == {
        READABLE.tenant_node.node_key,
        READABLE.source_node.node_key,
    }
    assert [relation.relation_id for relation in reached.relations] == [READABLE.link.relation_id]
    for closed in (CLOSED.source_node.node_key, _closed_version_node().node_key):
        assert await _resolve(graph, closed, scope, tenant=TENANT) == ()


@pytest.mark.asyncio
async def test_live_tenant_record_is_refused_to_a_caller_who_reads_nothing(
    graph: FalkorKnowledgeGraphRepository,
) -> None:
    """Kills an admission without the grant: a key with no grants would see the tenant."""
    nothing = GraphAccessScope()

    assert await _resolve(graph, READABLE.tenant_node.node_key, nothing, tenant=TENANT) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_scope_id",
    [pytest.param(OTHER_SCOPE, id="own_source"), pytest.param(READABLE_SCOPE, id="foreign_source")],
)
async def test_live_tenant_record_is_refused_across_tenants(
    graph: FalkorKnowledgeGraphRepository, source_scope_id: str
) -> None:
    """A caller of the other tenant sees that tenant's node and never this one's.

    The second case names this tenant's own source, as a mixed-up allowlist would. Kills the
    read without its tenant filter, which the shared graph would answer.
    """
    scope = GraphAccessScope(source_scope_ids=(source_scope_id,))

    foreign = await _resolve(graph, READABLE.tenant_node.node_key, scope, tenant=OTHER_TENANT)
    [own] = await _resolve(graph, OTHER.tenant_node.node_key, scope, tenant=OTHER_TENANT)

    assert foreign == ()
    assert own.logical_id == OTHER_TENANT
