"""Qdrant payloads and graph rows hold no user, group, grant or key data."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

import pytest

from harborrag_adapters.repositories.graph.falkordb.knowledge_writes import (
    _node_row,
    _relation_row,
)
from harborrag_adapters.repositories.graph.falkordb.topology_mapping import projection_rows
from harborrag_adapters.repositories.graph.falkordb.typed_topology import TypedTopologyBuilder
from harborrag_adapters.repositories.graph.falkordb.unified_topology_builder import (
    UnifiedTopologyBuilder,
)
from harborrag_core.chunking import RelationType
from harborrag_core.ingestion import (
    ArtifactReference,
    GraphEdgeRecord,
    GraphEntityType,
    GraphNodeRecord,
    GraphOwnershipScope,
    KnowledgeNodeKind,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.projection_vector import VectorPayload
from harborrag_core.topology import (
    CanonicalAssertion,
    CanonicalMention,
    DocumentTopologyBuild,
    EvidenceSpan,
    ExtractedAssertion,
    ExtractedEntity,
)
from harborrag_core.topology.derived import ChunkEnrichment

pytestmark = [pytest.mark.unit, pytest.mark.acl]

PRINCIPAL_KEYS = frozenset(
    {
        "user_id",
        "group_id",
        "grant_id",
        "key_id",
        "api_key",
        "principal_id",
        "email",
        "role",
        "grants",
    }
)
"""Keys that would put a caller's identity or permissions into a store record."""

V1_LINK_ROLE_KEY = "role"
"""Key of a semantic-v1 link row that names the link's part in a build, not a caller's role."""

TENANT = "tenant-1"
SCOPE = "scope-1"
LABELS = SourceLabels(TENANT, "prj_graph", "src_graph")
_OWNER = {
    "tenant_id": TENANT,
    "build_id": "build-1",
    "document_id": "document-1",
    "document_version_id": "version-1",
    "chunk_id": "chunk-1",
}


def _node() -> GraphNodeRecord:
    """Return one document version node of ``SCOPE``."""
    return GraphNodeRecord(
        node_key="node-version",
        node_kind=KnowledgeNodeKind.DOCUMENT_VERSION,
        entity_type=GraphEntityType.DOCUMENT_VERSION,
        logical_id="document-1",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=SCOPE,
        document_id="document-1",
        document_version_id="version-1",
        title="Guide",
    )


def _relation() -> GraphEdgeRecord:
    """Return one containment relation of ``SCOPE``."""
    return GraphEdgeRecord(
        relation_id="relation-1",
        relation_type=RelationType.CONTAINS,
        source_node_key="node-version",
        target_node_key="node-section",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        owner_id=TENANT,
        source_scope_id=SCOPE,
        document_id="document-1",
        document_version_id="version-1",
        source_relation_version="graph-v1",
        source_explicit=False,
    )


def _mention(name: str, index: int) -> CanonicalMention:
    """Return a described mention of the service ``name``."""
    span = EvidenceSpan(start=index, end=index + 1, quote=name)
    return CanonicalMention(
        **_OWNER,
        mention_id=name,
        entity_id=name,
        observation=ExtractedEntity(
            local_id=name,
            name=name,
            entity_type="service",
            description=f"{name} is a service.",
            description_evidence=(span,),
            span=span,
        ),
    )


def _topology_build(revision: str) -> DocumentTopologyBuild:
    """Return a one-chunk build with two entities and one claim between them."""
    assertion = CanonicalAssertion(
        **_OWNER,
        assertion_id="claim-1",
        subject_entity_id="A",
        object_entity_id="B",
        observation=ExtractedAssertion(
            local_id="claim-1",
            subject_id="A",
            object_id="B",
            predicate="depends_on",
            span=EvidenceSpan(start=0, end=2, quote="AB"),
        ),
    )
    return DocumentTopologyBuild(
        build_id="build-1",
        job_id="job-1",
        document_id="document-1",
        document_version_id="version-1",
        source_scope_id=SCOPE,
        projection_revision=revision,
        artifact=ArtifactReference(
            bucket="artifacts",
            key="topology/output.json",
            sha256="a" * 64,
            byte_size=2,
            media_type="application/json",
        ),
        chunk_ids=("chunk-1",),
        mentions=(_mention("A", 0), _mention("B", 1)),
        assertions=(assertion,),
        representations=(
            ChunkEnrichment(
                chunk_id="chunk-1",
                title="Services",
                description="Service dependency",
                retrieval_context="A and B service definitions",
            ),
        ),
    )


def _keys(rows: Iterable[Mapping[str, object]]) -> set[str]:
    """Return every key of the rows and of their nested ``properties`` maps."""
    keys: set[str] = set()
    for row in rows:
        keys |= set(row)
        nested = row.get("properties")
        if isinstance(nested, dict):
            keys |= set(nested)
    return keys


def test_no_principal_fields_in_store_records() -> None:
    """No vector payload field or graph row key names a principal or a grant.

    Kills the mutant that adds a principal key, such as ``user_id`` or ``grants``, to the
    vector payload, a knowledge-graph row or a topology row of any projection revision.
    The ``role`` of a semantic-v1 link row is the link's part in the build, so it is the
    one key left out of that check.
    """
    labels = GraphWriteLabels(LABELS, SCOPE)
    unified = UnifiedTopologyBuilder().build(_topology_build("semantic-v6"), TENANT, labels=LABELS)
    typed = TypedTopologyBuilder().build(_topology_build("semantic-v2"), TENANT, labels=LABELS)
    v1_records, v1_links = projection_rows(_topology_build("semantic-v1"), TENANT, labels=LABELS)
    records = {
        "vector payload": set(VectorPayload.model_fields),
        "graph node row": set(_node_row(_node(), labels=labels, tenant_id=TENANT)),
        "graph relation row": set(_relation_row(_relation(), labels=labels, tenant_id=TENANT)),
        "unified topology rows": _keys((*unified.chunks, *unified.entities, *unified.edges)),
        "typed topology rows": _keys((*typed.nodes, *typed.edges)),
        "v1 topology record rows": _keys(v1_records),
        "v1 topology link rows": _keys(v1_links) - {V1_LINK_ROLE_KEY},
    }

    leaks = {name: keys & PRINCIPAL_KEYS for name, keys in records.items() if keys & PRINCIPAL_KEYS}

    assert leaks == {}
    assert all(records.values())
