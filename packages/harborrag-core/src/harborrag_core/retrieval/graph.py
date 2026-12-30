"""Canonical graph retrieval contracts without provider terminology."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from harborrag_core.base import StrictModel
from harborrag_core.chunking import RelationType
from harborrag_core.ingestion import GraphEdgeRecord, GraphNodeRecord


class GraphDirection(StrEnum):
    """Which way a graph walk follows relations from a node."""

    INCOMING = "incoming"
    OUTGOING = "outgoing"
    BOTH = "both"


class GraphNodeSelectorKind(StrEnum):
    """What a node selector's value names: a node key, a provider ID or an exact title."""

    NODE_KEY = "node_key"
    PROVIDER_ID = "provider_id"
    EXACT_TITLE = "exact_title"


class GraphDocumentAccess(StrEnum):
    """How a graph access scope admits records owned by a document version.

    ``LISTED`` admits only the documents in ``document_ids``. ``BY_SOURCE_SCOPE``
    stands in when the readable documents are too many to list: it admits every
    document of the readable source scopes, a superset the caller must narrow to
    the readable documents after the read.
    """

    LISTED = "listed"
    BY_SOURCE_SCOPE = "by_source_scope"


class GraphAccessScope(StrictModel):
    """Canonical resource allowlists applied by the graph store before selection.

    Attributes:
        document_ids: Readable documents; empty under ``BY_SOURCE_SCOPE``.
        source_scope_ids: Readable source scopes.
        document_access: How records owned by a document version are admitted.
    """

    document_ids: tuple[str, ...] = Field(default=(), max_length=10_000)
    source_scope_ids: tuple[str, ...] = Field(default=(), max_length=10_000)
    document_access: GraphDocumentAccess = GraphDocumentAccess.LISTED

    @model_validator(mode="after")
    def validate_unique_ids(self) -> Self:
        """Refuse repeated IDs, and listed documents under ``BY_SOURCE_SCOPE``."""
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("graph access document_ids must be unique")
        if len(set(self.source_scope_ids)) != len(self.source_scope_ids):
            raise ValueError("graph access source_scope_ids must be unique")
        if self.document_access == GraphDocumentAccess.BY_SOURCE_SCOPE and self.document_ids:
            raise ValueError("graph access by source scope must not list document_ids")
        return self

    @property
    def tenant_visible(self) -> bool:
        """True when the caller may read something, so tenant-owned records are visible."""
        return bool(self.document_ids or self.source_scope_ids)


class GraphNodeResolutionQuery(StrictModel):
    """Resolve an exact portable selector to bounded graph-node candidates.

    Attributes:
        selector_kind: What ``value`` names.
        value: The selector, 1 to 512 characters.
        source_scope_ids: Source scopes to look in, at most ten and unique.
        entity_types: Entity types to keep, at most ten and unique.
        access_scope: The caller's allowlists. Public request schemas do not expose it,
            and the retrieval boundary always overwrites it.
        limit: Most candidates, from 1 to 100. Public surfaces cap it at ten. The wider
            bound lets the runtime over-fetch stale candidates after the repository has
            applied the access scope.
    """

    selector_kind: GraphNodeSelectorKind
    value: str = Field(min_length=1, max_length=512)
    source_scope_ids: tuple[str, ...] = Field(default=(), max_length=10)
    entity_types: tuple[str, ...] = Field(default=(), max_length=10)
    access_scope: GraphAccessScope | None = Field(default=None, exclude=True, repr=False)
    limit: int = Field(default=5, ge=1, le=100)

    @model_validator(mode="after")
    def validate_scopes(self) -> Self:
        """Refuse a blank or repeated source scope or entity type."""
        if any(not item.strip() for item in (*self.source_scope_ids, *self.entity_types)):
            raise ValueError("graph resolver scopes must be non-empty")
        if len(set(self.source_scope_ids)) != len(self.source_scope_ids):
            raise ValueError("source_scope_ids must be unique")
        if len(set(self.entity_types)) != len(self.entity_types):
            raise ValueError("entity_types must be unique")
        return self


class GraphNodeResolutionResult(StrictModel):
    """The graph nodes a selector resolved to.

    Attributes:
        candidates: The matching nodes the caller may read.
        truncated: More nodes matched than ``limit`` allowed.
    """

    candidates: tuple[GraphNodeRecord, ...]
    truncated: bool = False


class GraphTripletQuery(StrictModel):
    """Match canonical subject-predicate-object records by portable fields.

    Attributes:
        subject: The subject node to match, or ``None`` for any.
        predicate: The relation type to match, or ``None`` for any.
        object: The object node to match, or ``None`` for any.
        limit: Most triplets, from 1 to 100.
        access_scope: The caller's allowlists, never taken from a public request.
    """

    subject: str | None = None
    predicate: RelationType | None = None
    object: str | None = None
    limit: int = Field(default=10, ge=1, le=100)
    access_scope: GraphAccessScope | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="after")
    def require_selector(self) -> Self:
        """Refuse a query that names no subject, predicate or object."""
        if not any((self.subject, self.predicate, self.object)):
            raise ValueError("triplet search requires a subject, predicate, or object")
        return self


class GraphTriplet(StrictModel):
    """One relation with the two nodes it joins.

    Attributes:
        subject: The node the relation starts from.
        predicate: The relation.
        object: The node the relation ends at.
    """

    subject: GraphNodeRecord
    predicate: GraphEdgeRecord
    object: GraphNodeRecord

    @model_validator(mode="after")
    def validate_endpoints(self) -> Self:
        """Refuse a relation whose ends are not the subject and the object."""
        if self.predicate.source_node_key != self.subject.node_key:
            raise ValueError("triplet subject does not match the relation source")
        if self.predicate.target_node_key != self.object.node_key:
            raise ValueError("triplet object does not match the relation target")
        return self


class GraphTripletResult(StrictModel):
    """The triplets a query matched.

    Attributes:
        triplets: The matching triplets the caller may read.
        truncated: More triplets matched than ``limit`` allowed.
    """

    triplets: tuple[GraphTriplet, ...]
    truncated: bool = False


class GraphPathQuery(StrictModel):
    """Find bounded paths between two portable node selectors.

    Attributes:
        start_node: Selector of the node a path starts from.
        end_node: Selector of the node a path ends at; not ``start_node``.
        relationship_types: Relation types a path may follow, unique; empty for any.
        max_depth: Most relations on one path, from 1 to 8.
        max_paths: Most paths, from 1 to 100.
        direction: Which way a path follows relations. The default is ``BOTH`` because
            the document spine points from parent to child, so asking which document a
            chunk belongs to walks every relation backwards. Cross-links such as
            ``LINKS_TO`` and ``REPLY_TO`` point their own way, so no single direction
            suits every start node. A directed path must be asked for.
        access_scope: The caller's allowlists, never taken from a public request.
    """

    start_node: str = Field(min_length=1)
    end_node: str = Field(min_length=1)
    relationship_types: tuple[RelationType, ...] = ()
    max_depth: int = Field(default=4, ge=1, le=8)
    max_paths: int = Field(default=10, ge=1, le=100)
    direction: GraphDirection = GraphDirection.BOTH
    access_scope: GraphAccessScope | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="after")
    def validate_endpoints(self) -> Self:
        """Refuse equal endpoints and repeated relation types."""
        if self.start_node == self.end_node:
            raise ValueError("graph path endpoints must be different")
        if len(set(self.relationship_types)) != len(self.relationship_types):
            raise ValueError("graph path relationship types must be unique")
        return self


class GraphPath(StrictModel):
    """One path: its nodes in order and the relations between each adjacent pair.

    Attributes:
        nodes: The nodes, at least two.
        relations: One relation per adjacent pair of nodes.
    """

    nodes: tuple[GraphNodeRecord, ...] = Field(min_length=2)
    relations: tuple[GraphEdgeRecord, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        """Refuse relations that do not join each adjacent pair of nodes."""
        if len(self.relations) != len(self.nodes) - 1:
            raise ValueError("graph path relations must connect each adjacent node")
        for left, relation, right in zip(
            self.nodes[:-1], self.relations, self.nodes[1:], strict=True
        ):
            endpoints = {relation.source_node_key, relation.target_node_key}
            if endpoints != {left.node_key, right.node_key}:
                raise ValueError("graph path relation does not connect its adjacent nodes")
        return self


class GraphPathResult(StrictModel):
    """The paths a query found.

    Attributes:
        paths: The paths the caller may read.
        truncated: More paths were found than ``max_paths`` allowed.
    """

    paths: tuple[GraphPath, ...]
    truncated: bool = False
    unresolved_endpoints: tuple[str, ...] = ()


class GraphSubgraphQuery(StrictModel):
    """Expand a bounded neighborhood around one portable node selector.

    Attributes:
        start_node: Selector of the node to expand around.
        relationship_types: Relation types to follow, unique; empty for any.
        max_depth: Most relations from the start node, from 1 to 8.
        max_nodes: Most nodes, from 1 to 100.
        direction: Which way to follow relations.
        access_scope: The caller's allowlists, never taken from a public request.
    """

    start_node: str = Field(min_length=1)
    relationship_types: tuple[RelationType, ...] = ()
    max_depth: int = Field(default=2, ge=1, le=8)
    max_nodes: int = Field(default=20, ge=1, le=100)
    direction: GraphDirection = GraphDirection.BOTH
    access_scope: GraphAccessScope | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="after")
    def validate_relationship_types(self) -> Self:
        """Refuse repeated relation types."""
        if len(set(self.relationship_types)) != len(self.relationship_types):
            raise ValueError("subgraph relationship types must be unique")
        return self


def compact_node(node: GraphNodeRecord) -> dict[str, object]:
    """Project a node to the fields a caller can act on.

    A full ``model_dump`` also carries ``owner_id``, ``graph_schema_version``,
    ``ownership_scope``, ``logical_id``, and the ``attributes`` blob. Those are write-side
    bookkeeping: they cannot be used as a selector for a follow-up query and cannot be
    cited, so for an LLM caller they are cost without benefit.
    """
    view: dict[str, object] = {
        "node_key": node.node_key,
        "node_kind": node.node_kind.value,
        "entity_type": node.entity_type.value,
    }
    if node.title is not None:
        view["title"] = node.title
    if node.section_path:
        view["section_path"] = list(node.section_path)
    if node.document_id is not None:
        view["document_id"] = str(node.document_id)
    if node.document_version_id is not None:
        view["document_version_id"] = str(node.document_version_id)
    if node.source_scope_id is not None:
        view["source_scope_id"] = node.source_scope_id
    if node.summary is not None:
        view["summary"] = node.summary.model_dump(mode="json", exclude_none=True)
    return view


def compact_relation(relation: GraphEdgeRecord) -> dict[str, object]:
    """Project a relation to its predicate and endpoints."""
    view: dict[str, object] = {
        "relation_id": relation.relation_id,
        "relation_type": relation.relation_type.value,
        "source_node_key": relation.source_node_key,
        "target_node_key": relation.target_node_key,
        "origin": (
            "logical_view"
            if relation.attributes.get("logical_view") is True
            else "source_declared"
            if relation.source_explicit
            else "structural"
        ),
    }
    if relation.source_scope_id is not None:
        view["source_scope_id"] = relation.source_scope_id
    if relation.document_id is not None:
        view["document_id"] = str(relation.document_id)
    if relation.document_version_id is not None:
        view["document_version_id"] = str(relation.document_version_id)
    return view


def compact_triplet(triplet: GraphTriplet) -> dict[str, object]:
    """Project a triplet to its compact nodes, predicate and relation."""
    return {
        "subject": compact_node(triplet.subject),
        "predicate": triplet.predicate.relation_type.value,
        "relation": compact_relation(triplet.predicate),
        "object": compact_node(triplet.object),
    }


def compact_path(path: GraphPath) -> dict[str, object]:
    """Project a path to its compact nodes and relations."""
    return {
        "nodes": [compact_node(node) for node in path.nodes],
        "relations": [compact_relation(relation) for relation in path.relations],
    }
