"""Source assertions have document lifetimes even when their endpoints do not.

The search tests are skipped while graph search is closed under ACL. Their graph double
answers a missing access scope that the graph store refuses, so they cannot show what an
accepted scope returns until the graph filter lands.
"""

from __future__ import annotations

import pytest

from harborrag_core.chunking import ConnectorType, DocumentKind, RelationType
from harborrag_core.ingestion import (
    ActiveDocumentVersion,
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeGraphTraversal,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.retrieval import (
    GraphPath,
    GraphPathQuery,
    GraphPathResult,
    GraphSubgraphQuery,
    GraphTriplet,
    GraphTripletQuery,
    GraphTripletResult,
)
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.graph_fakes import FakeKnowledgeGraphRepository
from harborrag_engine.ingestion.projections.graph.graph_state import (
    GraphProjectionContext,
    GraphProjectionState,
    GraphRelationSpec,
)
from harborrag_engine.retrieval import AuthoritativeGraphSearch
from harborrag_engine.testing.retrieval_fakes import GRAPH_SEARCH_CLOSED_REASON

pytestmark = pytest.mark.unit

CONTEXT = StorageOperationContext.system("tenant")
LABELS = GraphWriteLabels(SourceLabels("tenant", "prj_pages", "src_pages"), "scope")

type Projected = tuple[GraphNodeRecord, GraphNodeRecord, GraphEdgeRecord]
"""Page ``a``, page ``b`` and the parent link between them."""


def projection(
    document: str, version: str, *, title: str = "Published", explicit: bool = True
) -> Projected:
    """Return page ``a``, page ``b`` and the parent link one version of ``document`` sees."""
    state = GraphProjectionState(
        GraphProjectionContext(
            tenant_id="tenant",
            connection_id="connection",
            document_id=document,
            document_version_id=version,
            source_scope_id="scope",
            source_relation_version="graph-source-supports-v1",
            connector_type=ConnectorType.CONFLUENCE,
            document_kind=DocumentKind.CONFLUENCE_PAGE,
            source_item_id="a",
            source_uri=None,
        )
    )
    source = state.source_node(GraphEntityType.CONFLUENCE_PAGE, "a", title=title)
    target = state.source_node(GraphEntityType.CONFLUENCE_PAGE, "b", title="Target")
    relation = state.relation(
        GraphRelationSpec(
            relation_type=RelationType.PARENT_OF,
            source=source,
            target=target,
            source_explicit=explicit,
        )
    )
    assert relation is not None
    return source, target, relation


@pytest.mark.parametrize(
    ("source_uri", "stored"),
    [
        (
            "https://wiki.example.test/pages/viewpage.action?pageId=42&token=private#section",
            "https://wiki.example.test/pages/viewpage.action?pageId=42",
        ),
        ("https://user:private@wiki.example.test/a?token=private", None),
        ("confluence://eng/42?token=private", None),
    ],
    ids=["page-named-in-the-query", "credentials", "not-a-web-page"],
)
def test_a_document_node_names_its_source_page_without_secrets(
    source_uri: str, stored: str | None
) -> None:
    """The node keeps a web page without its secrets, and names no other link."""
    state = GraphProjectionState(
        GraphProjectionContext(
            tenant_id="tenant",
            connection_id="connection",
            document_id="document",
            document_version_id="version",
            source_scope_id="scope",
            source_relation_version="graph-source-supports-v1",
            connector_type=ConnectorType.CONFLUENCE,
            document_kind=DocumentKind.CONFLUENCE_PAGE,
            source_item_id="a",
            source_uri=source_uri,
        )
    )

    assert state.document_version_node(title="Page").attributes.get("source_uri") == stored


class ServingGraph(FakeKnowledgeGraphRepository):
    """Graph fake that serves every stored relation to the graph search."""

    async def search_triplets(self, query, *, context):
        """Return every stored relation as a triplet."""
        del query, context
        return GraphTripletResult(
            triplets=tuple(
                GraphTriplet(
                    subject=self.nodes[edge.source_node_key],
                    predicate=edge,
                    object=self.nodes[edge.target_node_key],
                )
                for edge in self.relations.values()
            )
        )

    async def find_paths(self, query, *, context):
        """Return every stored relation as a one-hop path."""
        candidates = await self.search_triplets(query, context=context)
        return GraphPathResult(
            paths=tuple(
                GraphPath(nodes=(item.subject, item.object), relations=(item.predicate,))
                for item in candidates.triplets
            )
        )

    async def expand_subgraph(self, query, *, context):
        """Return the whole stored graph."""
        del query, context
        return KnowledgeGraphTraversal(
            nodes=tuple(self.nodes.values()), relations=tuple(self.relations.values())
        )


class ActiveVersions:
    """Active version reader double that records which documents were asked for.

    Args:
        versions: Active version of each document.
    """

    def __init__(self, versions: dict[str, str]) -> None:
        self.versions = versions
        self.requested: set[str] = set()

    async def active_versions(self, document_ids):
        """Return the active versions of the asked documents that have one."""
        self.requested.update(document_ids)
        return {
            document: ActiveDocumentVersion(document_id=document, document_version_id=version)
            for document, version in self.versions.items()
            if document in document_ids
        }


async def _shared_hierarchy_after_one_retires() -> tuple[ServingGraph, Projected, Projected]:
    """Write one hierarchy two documents see, then delete the first document's version."""
    graph = ServingGraph()
    first = projection("document-a", "a-v1", explicit=False)
    second = projection("document-b", "b-v1", explicit=False)
    for source, target, edge in (first, second):
        await graph.write_projection((source, target), (edge,), labels=LABELS, context=CONTEXT)
    await graph.delete_version("a-v1", context=CONTEXT)
    return graph, first, second


@pytest.mark.asyncio
async def test_shared_hierarchy_projects_one_source_scoped_logical_edge() -> None:
    """Two documents seeing the same hierarchy share one scope-owned edge."""
    graph, first, second = await _shared_hierarchy_after_one_retires()

    assert first[0].node_key == second[0].node_key
    assert first[2].relation_id == second[2].relation_id
    assert first[2].ownership_scope == GraphOwnershipScope.SOURCE_SCOPE
    assert first[2].attributes["logical_view"] is True
    assert tuple(graph.relations) == (second[2].relation_id,)
    assert first[0].node_key in graph.nodes


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_shared_edge_is_searchable_without_asking_for_a_version() -> None:
    """The scope-owned edge left after one version retires answers without a version lookup."""
    graph, _, _ = await _shared_hierarchy_after_one_retires()
    versions = ActiveVersions({"document-b": "b-v1"})

    result = await AuthoritativeGraphSearch(graph, versions).triplets(
        GraphTripletQuery(subject="a"), context=CONTEXT
    )

    assert len(result.triplets) == 1
    assert not versions.requested


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["triplets", "paths", "subgraph"])
async def test_unpublished_support_cannot_replace_visible_source_metadata(mode: str) -> None:
    """A failed version's observation never replaces the published title."""
    graph = ServingGraph()
    published = projection("document", "v1")
    failed = projection("document", "v2", title="Unpublished secret title")
    for source, target, edge in (published, failed):
        await graph.write_projection((source, target), (edge,), labels=LABELS, context=CONTEXT)
    versions = ActiveVersions({"document": "v1"})
    search = AuthoritativeGraphSearch(graph, versions)

    if mode == "triplets":
        result = await search.triplets(GraphTripletQuery(subject="a"), context=CONTEXT)
        assert len(result.triplets) == 1
        nodes = (result.triplets[0].subject, result.triplets[0].object)
    elif mode == "paths":
        result = await search.paths(GraphPathQuery(start_node="a", end_node="b"), context=CONTEXT)
        assert len(result.paths) == 1
        nodes = result.paths[0].nodes
    else:
        result = await search.subgraph(GraphSubgraphQuery(start_node="a"), context=CONTEXT)
        assert len(result.graph.relations) == 1
        nodes = result.graph.nodes

    assert versions.requested == {"document"}
    assert {node.title for node in nodes} == {"Published", "Target"}


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_title_selection_cannot_use_unpublished_observation() -> None:
    """A title seen only by a failed version selects nothing."""
    graph = ServingGraph()
    for source, target, edge in (
        projection("document", "v1"),
        projection("document", "v2", title="Unpublished title"),
    ):
        await graph.write_projection((source, target), (edge,), labels=LABELS, context=CONTEXT)
    result = await AuthoritativeGraphSearch(graph, ActiveVersions({"document": "v1"})).triplets(
        GraphTripletQuery(subject="Unpublished title"), context=CONTEXT
    )
    assert not result.triplets


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_legacy_source_owned_assertion_fails_closed_until_rebuild() -> None:
    """A legacy assertion without a document version is hidden and counted as stale."""
    source, target, edge = projection("document", "v1")
    legacy = edge.model_copy(
        update={
            "ownership_scope": GraphOwnershipScope.SOURCE_SCOPE,
            "document_id": None,
            "document_version_id": None,
        }
    )
    graph = ServingGraph()
    await graph.write_projection((source, target), (legacy,), labels=LABELS, context=CONTEXT)
    result = await AuthoritativeGraphSearch(graph, ActiveVersions({})).triplets(
        GraphTripletQuery(subject="a"), context=CONTEXT
    )
    assert not result.triplets
    assert result.diagnostics.stale_count == 1


@pytest.mark.skip(reason=GRAPH_SEARCH_CLOSED_REASON)
@pytest.mark.asyncio
async def test_retired_support_is_hidden_before_physical_cleanup() -> None:
    """A retired version's support is hidden while it still exists in the graph."""
    graph = ServingGraph()
    source, target, edge = projection("document", "v1")
    await graph.write_projection((source, target), (edge,), labels=LABELS, context=CONTEXT)
    result = await AuthoritativeGraphSearch(graph, ActiveVersions({"document": "v2"})).triplets(
        GraphTripletQuery(subject="a"), context=CONTEXT
    )
    assert not result.triplets
    assert edge.relation_id in graph.relations
