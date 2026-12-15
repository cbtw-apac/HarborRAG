"""FalkorDB knowledge-graph writes, provisioning, verification and parameterized reads."""

from __future__ import annotations

import pytest

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import (
    RELATION_IDENTIFIERS,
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
from harborrag_core.retrieval import (
    GraphAccessScope,
    GraphPathQuery,
    GraphTripletQuery,
)
from harborrag_core.schemas.storage import StorageOperationContext

from .fakes import FakeFalkorDBClient, FakeQueryResult, HeaderItem

pytestmark = pytest.mark.unit

_RELATION_INDEXES = ("tenant_id", "relation_id", "document_version_id")


def write_labels(tenant_id: str = "tenant-1") -> GraphWriteLabels:
    """Return the labels a writer of ``scope-1`` in ``tenant_id`` stamps."""
    return GraphWriteLabels(SourceLabels(tenant_id, "prj_graph", "src_graph"), "scope-1")


def repository(client: FakeFalkorDBClient) -> FalkorKnowledgeGraphRepository:
    """Return a knowledge-graph repository over the fake client."""
    return FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(),
        client=client,  # type: ignore[arg-type]
    )


def nodes() -> tuple[GraphNodeRecord, GraphNodeRecord]:
    """Return a document version node and its section, both of ``scope-1``."""
    return (
        GraphNodeRecord(
            node_key="node-document",
            node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
            entity_type=GraphEntityType.DOCUMENT_VERSION,
            logical_id="version-1",
            ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
            owner_id="tenant-1",
            document_id="document-1",
            document_version_id="version-1",
            source_scope_id="scope-1",
            title="Title with ') DETACH DELETE node //",
            attributes={
                "connector_type": "local",
                "source_item_id": "docs/release.md",
                "source_uri": "file:///docs/release.md",
            },
        ),
        GraphNodeRecord(
            node_key="node-section",
            node_kind=KnowledgeNodeKind.STRUCTURE,
            entity_type=GraphEntityType.SECTION,
            logical_id="section-1",
            ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
            owner_id="tenant-1",
            document_id="document-1",
            document_version_id="version-1",
            source_scope_id="scope-1",
            title="Operations",
        ),
    )


def relation() -> GraphEdgeRecord:
    """Return the containment relation from the document version to its section."""
    return GraphEdgeRecord(
        relation_id="relation-1",
        relation_type=RelationType.CONTAINS,
        source_node_key="node-document",
        target_node_key="node-section",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id="tenant-1",
        source_scope_id="scope-1",
        document_id="document-1",
        document_version_id="version-1",
        source_relation_version="graph-v1",
        source_explicit=False,
    )


@pytest.mark.asyncio
async def test_provision_creates_exact_indexes_and_unique_node_constraint() -> None:
    """Provisioning indexes every filtered property and adds the tenant-keyed constraint."""
    client = FakeFalkorDBClient()

    await repository(client).connect()

    assert client.connected is True
    node_indexes = {
        statement
        for statement, _ in client.write_calls
        if "(node:KnowledgeNode)" in statement and "CREATE INDEX" in statement
    }
    relation_indexes = {
        statement for statement, _ in client.write_calls if "-[relation:" in statement
    }
    assert len(node_indexes) + len(relation_indexes) + 1 == len(client.write_calls)
    assert any("SET node.title_key = toLower(node.title)" in call[0] for call in client.write_calls)
    # tenant_id is filtered by every read, delete, and count, so it must be indexed.
    assert "CREATE INDEX FOR (node:KnowledgeNode) ON (node.tenant_id)" in node_indexes
    assert "CREATE INDEX FOR (node:KnowledgeNode) ON (node.logical_id)" in node_indexes
    assert "CREATE INDEX FOR (node:KnowledgeNode) ON (node.title_key)" in node_indexes
    # owner_id duplicates tenant_id and is filtered by no query; indexing it is pure cost.
    assert not any("owner_id" in statement for statement in node_indexes)
    # Relationship predicates were unindexed scans before; each written type is covered,
    # including the per-document lookups by relation_id and document_version_id that
    # otherwise walk every edge of the type in a single-tenant graph.
    assert relation_indexes
    for property_name in ("tenant_id", "relation_id", "document_version_id"):
        covered = {
            statement.split("-[relation:")[1].split("]")[0]
            for statement in relation_indexes
            if f"ON (relation.{property_name})" in statement
        }
        assert covered == set(RELATION_IDENTIFIERS.values()), property_name
    assert all(
        any(f"ON (relation.{name})" in statement for name in _RELATION_INDEXES)
        for statement in relation_indexes
    )


@pytest.mark.asyncio
async def test_provision_replaces_the_pre_tenancy_uniqueness_constraint() -> None:
    """Provisioning drops the node-key-only constraint and keys the new one by tenant."""
    client = FakeFalkorDBClient()

    await repository(client).connect()

    # The constraint must match the merge identity exactly. Keyed on node_key alone it
    # would reject the second tenant of a shared node_key, which is the write that the
    # tenant merge key exists to permit.
    assert client.constraint_calls == [
        ("KnowledgeNode", ("node_key", "graph_schema_version", "tenant_id"))
    ]
    assert client.dropped_constraint_calls == [("KnowledgeNode", ("node_key",))]


@pytest.mark.asyncio
async def test_node_merge_is_keyed_by_tenant_so_a_shared_node_key_cannot_collide() -> None:
    """The same node key written by two tenants merges into two nodes."""
    # Version-owned node keys (DocumentVersion, Structure, Chunk) do not hash the tenant,
    # so an identical node_key reaching two tenants is representable. Without tenant_id in
    # the merge key the second write would overwrite the first tenant's node.
    client = FakeFalkorDBClient()
    graph = repository(client)

    for tenant_id in ("tenant-1", "tenant-2"):
        shared = tuple(node.model_copy(update={"owner_id": tenant_id}) for node in nodes())
        await graph.write_projection(
            shared,
            (),
            labels=write_labels(tenant_id),
            context=StorageOperationContext.system(tenant_id=tenant_id),
        )

    node_statements = [
        statement for statement, _ in client.write_calls if "KnowledgeNode:" in statement
    ]
    assert node_statements
    assert all("tenant_id: row.tenant_id" in statement for statement in node_statements)
    written_tenants = {
        row["tenant_id"]
        for _, parameters in client.write_calls
        for row in parameters.get("rows", ())
    }
    assert written_tenants == {"tenant-1", "tenant-2"}


@pytest.mark.asyncio
async def test_node_writes_replace_properties_so_dropped_fields_cannot_persist() -> None:
    """Node and relation writes replace the whole property map instead of patching it."""
    # SET node += row patches; a property removed from a later projection would survive
    # forever. SET node = row replaces the map, which is what makes re-projection honest.
    client = FakeFalkorDBClient()
    graph = repository(client)
    context = StorageOperationContext.system(tenant_id="tenant-1")

    await graph.write_projection(nodes(), (relation(),), labels=write_labels(), context=context)

    for statement, _ in client.write_calls:
        if "KnowledgeNode:" in statement:
            assert "SET node = row" in statement
            assert "SET node += row" not in statement
        if "MERGE (source)-[relation:" in statement:
            assert "SET relation = row" in statement
            assert "SET relation += row" not in statement


@pytest.mark.asyncio
async def test_replayed_writes_use_merge_and_keep_source_values_parameterized() -> None:
    """A replayed write merges, and source text reaches the store only as a parameter."""
    client = FakeFalkorDBClient()
    graph = repository(client)
    context = StorageOperationContext.system(tenant_id="tenant-1")

    await graph.write_projection(nodes(), (relation(),), labels=write_labels(), context=context)
    await graph.write_projection(nodes(), (relation(),), labels=write_labels(), context=context)

    assert len(client.write_calls) == 6
    node_statements = [
        statement for statement, _ in client.write_calls if "KnowledgeNode:" in statement
    ]
    relation_statements = [
        statement for statement, _ in client.write_calls if "relation:" in statement
    ]
    assert all("MERGE" in statement for statement in (*node_statements, *relation_statements))
    assert all("DETACH DELETE" not in statement for statement in node_statements)
    assert any(
        row["title"] == "Title with ') DETACH DELETE node //"
        for _, parameters in client.write_calls
        for row in parameters.get("rows", ())
    )
    assert any(
        "content_preview" not in row
        and "file:///docs/release.md" in row["attributes"]
        and "local" in row["attributes"]
        for _, parameters in client.write_calls
        for row in parameters.get("rows", ())
    )


@pytest.mark.asyncio
async def test_verification_checks_endpoints_and_duplicate_identities() -> None:
    """A complete read-back with matching endpoints verifies."""
    client = FakeFalkorDBClient()
    client.read_results = [
        FakeQueryResult(
            [HeaderItem("node_key"), HeaderItem("occurrences")],
            [["node-document", 1], ["node-section", 1]],
        ),
        FakeQueryResult(
            [
                HeaderItem("relation_id"),
                HeaderItem("source_node_key"),
                HeaderItem("target_node_key"),
                HeaderItem("occurrences"),
            ],
            [["relation-1", "node-document", "node-section", 1]],
        ),
    ]

    result = await repository(client).verify_projection(
        nodes(),
        (relation(),),
        context=StorageOperationContext.system(tenant_id="tenant-1"),
    )

    assert result.valid is True
    assert result.actual_node_count == 2
    assert result.actual_relation_count == 1


@pytest.mark.asyncio
async def test_partial_graph_readback_prevents_verification() -> None:
    """A read-back missing a node and a relation does not verify."""
    client = FakeFalkorDBClient()
    client.read_results = [
        FakeQueryResult(
            [HeaderItem("node_key"), HeaderItem("occurrences")],
            [["node-document", 1]],
        ),
        FakeQueryResult(
            [
                HeaderItem("relation_id"),
                HeaderItem("source_node_key"),
                HeaderItem("target_node_key"),
                HeaderItem("occurrences"),
            ],
            [],
        ),
    ]

    result = await repository(client).verify_projection(
        nodes(),
        (relation(),),
        context=StorageOperationContext.system(tenant_id="tenant-1"),
    )

    assert result.valid is False
    assert result.missing_node_keys == ("node-section",)
    assert result.missing_relation_ids == ("relation-1",)


@pytest.mark.asyncio
async def test_triplet_search_is_parameterized_and_tenant_scoped() -> None:
    """Triplet search binds the tenant, the subject and the readable documents."""
    client = FakeFalkorDBClient()
    subject, object_node = nodes()
    client.read_results = [
        # The subject selector is resolved to a node key first (node_key tier hits).
        FakeQueryResult([HeaderItem("node")], [[subject.model_dump(mode="json")]]),
        FakeQueryResult(
            [HeaderItem("subject"), HeaderItem("predicate"), HeaderItem("object")],
            [
                [
                    subject.model_dump(mode="json"),
                    relation().model_dump(mode="json"),
                    object_node.model_dump(mode="json"),
                ]
            ],
        ),
    ]

    result = await repository(client).search_triplets(
        GraphTripletQuery(
            subject="node-document",
            limit=2,
            access_scope=GraphAccessScope(document_ids=("document-1",)),
        ),
        context=StorageOperationContext.system("tenant-1"),
    )

    resolution_statement, resolution_parameters = client.read_calls[0]
    assert "node.node_key = $selector" in resolution_statement
    assert resolution_parameters["selector"] == "node-document"
    statement, parameters = client.read_calls[1]
    assert "subject.tenant_id = $tenant_id" in statement
    assert "node-document" not in statement
    # The relationship MATCH starts from the resolved, index-bound subject.
    assert "node_key: $subject_key" in statement
    assert "toLower" not in statement
    assert "source_title" not in statement
    assert parameters["subject_key"] == "node-document"
    assert parameters["object_key"] is None
    assert parameters["tenant_id"] == "tenant-1"
    assert parameters["authorized_document_ids"] == ["document-1"]
    assert statement.count("$authorized_document_ids") == 3
    assert statement.index("$authorized_document_ids") < statement.index("LIMIT $limit")
    assert result.triplets[0].predicate.relation_id == "relation-1"


@pytest.mark.asyncio
async def test_path_search_returns_explicit_canonical_paths() -> None:
    """Path search runs a bounded shortest-path query between two resolved nodes."""
    client = FakeFalkorDBClient()
    document, section = nodes()
    path_nodes = [node.model_dump(mode="json") for node in (document, section)]
    path_relations = [relation().model_dump(mode="json")]
    client.read_results = [
        FakeQueryResult([HeaderItem("node")], [[document.model_dump(mode="json")]]),
        FakeQueryResult([HeaderItem("node")], [[section.model_dump(mode="json")]]),
        FakeQueryResult(
            [HeaderItem("path_nodes"), HeaderItem("path_relations")],
            [[path_nodes, path_relations]],
        ),
    ]

    result = await repository(client).find_paths(
        GraphPathQuery(
            start_node="node-document",
            end_node="node-section",
            relationship_types=(RelationType.CONTAINS,),
        ),
        context=StorageOperationContext.system("tenant-1"),
    )

    statement, parameters = client.read_calls[2]
    assert "all(node IN nodes(path) WHERE node.tenant_id = $tenant_id" in statement
    assert "node_key: $start_node_key" in statement
    assert "node_key: $end_node_key" in statement
    assert "start.logical_id = $start_node" not in statement
    # A bounded breadth-first shortest-path search, not an enumeration of every walk up
    # to max_depth sorted by length -- that timed out even for neighbors of a hub.
    assert "allShortestPaths(" in statement
    assert "[:CONTAINS*1..4]" in statement
    assert "ORDER BY" not in statement
    assert parameters["relationship_types"] == ["contains"]
    assert parameters["start_node_key"] == "node-document"
    assert parameters["end_node_key"] == "node-section"
    assert result.paths[0].nodes[1].node_key == "node-section"
