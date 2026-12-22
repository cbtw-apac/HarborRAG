"""Mapping between stored FalkorDB knowledge-graph values and the canonical records.

Write-side properties, the label properties included, never reach a canonical record:
the strict record models would reject them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from harborrag_adapters.repositories.graph.falkordb.mapping import FalkorDBMapper
from harborrag_core.ingestion import (
    GraphEdgeRecord,
    GraphNodeRecord,
    GraphProjectionVerification,
    KnowledgeGraphTraversal,
)
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS
from harborrag_core.retrieval import GraphPath, GraphTriplet
from harborrag_core.security.citation_links import safe_citation_uri


class KnowledgeGraphMapper:
    """Map FalkorDB graph values without retaining provider-internal IDs."""

    @classmethod
    def node(cls, raw: object) -> GraphNodeRecord:
        """Return the canonical node of a stored node or its property map.

        Its source link is kept only when it is a safe web page, whatever rule it was
        written under.
        """
        properties = cls.properties(raw)
        attributes = properties.get("attributes")
        if isinstance(attributes, Mapping) and "source_uri" in attributes:
            properties["attributes"] = _with_safe_source_uri(attributes)
        return GraphNodeRecord.model_validate(properties)

    @classmethod
    def relation(cls, raw: object) -> GraphEdgeRecord:
        """Return the canonical relation of a stored relation or its property map."""
        return GraphEdgeRecord.model_validate(cls.properties(raw))

    @classmethod
    def triplet(cls, row: Mapping[str, Any]) -> GraphTriplet:
        """Return the triplet of a ``subject``, ``predicate`` and ``object`` row."""
        return GraphTriplet(
            subject=cls.node(row["subject"]),
            predicate=cls.relation(row["predicate"]),
            object=cls.node(row["object"]),
        )

    @classmethod
    def path(cls, row: Mapping[str, Any]) -> GraphPath:
        """Return the path of a ``path_nodes`` and ``path_relations`` row."""
        return GraphPath(
            nodes=tuple(cls.node(raw) for raw in row["path_nodes"]),
            relations=tuple(cls.relation(raw) for raw in row["path_relations"]),
        )

    # Write-side-only properties stored on every node/relation row but not part of the
    # GraphNodeRecord/GraphEdgeRecord contract: tenant_id is a filter key, and placeholder
    # (see knowledge_writes._node_row) is a merge-ordering guard used only at write time.
    # Both models are StrictModel (extra="forbid"), so leaving either one in would make
    # every read raise a ValidationError instead of returning the node.
    _INTERNAL_PROPERTY_KEYS = frozenset(
        {
            "tenant_id",
            "title_key",
            "placeholder",
            "source_title",
            "target_title",
            "source_relation",
            "name",
            "generated_title",
            "generated_description",
            "retrieval_context",
            "description_build_id",
            # External-stub markers (knowledge_writes._node_row / upsert_nodes): the
            # top-level flag stub pruning matches on, and its grace-period clock.
            "external",
            "stub_touched_at",
            *LABEL_PAYLOAD_KEYS,
        }
    )

    @classmethod
    def properties(cls, raw: object) -> dict[str, Any]:
        """Return the decoded canonical properties of a stored value, write-side keys dropped.

        Args:
            raw: A stored node or relation, or its property map.

        Returns:
            The properties a canonical record is validated from.

        Raises:
            TypeError: The value is neither a property map nor holds one.
        """
        stored = getattr(raw, "properties", raw)
        if not isinstance(stored, Mapping):
            raise TypeError("graph value carries no property map")
        values = dict(stored)
        decoded = {
            key: FalkorDBMapper.decode_property(value)
            for key, value in values.items()
            if key not in cls._INTERNAL_PROPERTY_KEYS
        }
        # owner_id duplicated tenant_id in every stored row. Reconstruct it at the
        # adapter boundary so the canonical contract remains unchanged while the graph
        # presentation has one fewer opaque identifier.
        if "owner_id" not in decoded and "tenant_id" in values:
            decoded["owner_id"] = FalkorDBMapper.decode_property(values["tenant_id"])
        return decoded

    @staticmethod
    def decoded_list(value: object) -> tuple[Any, ...]:
        """Return a stored list property as a tuple, or an empty tuple for anything else."""
        decoded = FalkorDBMapper.decode_property(value)
        if isinstance(decoded, (list, tuple)):
            return tuple(decoded)
        return ()


def _with_safe_source_uri(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Return the attributes with a link to a safe web page, or without any link.

    ``safe_citation_uri`` decides, without the deployment's object-store hosts, so an
    unsigned link to that store is kept.
    """
    kept = {key: value for key, value in attributes.items() if key != "source_uri"}
    source_uri = safe_citation_uri(attributes["source_uri"])
    return kept if source_uri is None else {**kept, "source_uri": source_uri}


def build_graph_verification(
    *,
    node_keys: tuple[str, ...],
    relation_ids: tuple[str, ...],
    node_rows: Sequence[Mapping[str, Any]],
    relation_rows: Sequence[Mapping[str, Any]],
) -> GraphProjectionVerification:
    """Compare a staged graph read-back with its deterministic manifest."""
    node_occurrences = {str(row["node_key"]): int(row["occurrences"]) for row in node_rows}
    relation_occurrences = {
        str(row["relation_id"]): int(row["occurrences"]) for row in relation_rows
    }
    expected_nodes = frozenset(node_keys)
    missing_nodes = tuple(sorted(expected_nodes - node_occurrences.keys()))
    missing_relations = tuple(sorted(frozenset(relation_ids) - relation_occurrences.keys()))
    dangling_relations = tuple(
        sorted(
            str(row["relation_id"])
            for row in relation_rows
            if row.get("source_node_key") not in expected_nodes
            or row.get("target_node_key") not in expected_nodes
        )
    )
    duplicate_nodes = tuple(sorted(key for key, count in node_occurrences.items() if count != 1))
    duplicate_relations = tuple(
        sorted(key for key, count in relation_occurrences.items() if count != 1)
    )
    actual_nodes = sum(node_occurrences.values())
    actual_relations = sum(relation_occurrences.values())
    valid = not any(
        (
            missing_nodes,
            missing_relations,
            dangling_relations,
            duplicate_nodes,
            duplicate_relations,
        )
    ) and (actual_nodes, actual_relations) == (len(node_keys), len(relation_ids))
    return GraphProjectionVerification(
        valid=valid,
        expected_node_count=len(node_keys),
        actual_node_count=actual_nodes,
        expected_relation_count=len(relation_ids),
        actual_relation_count=actual_relations,
        missing_node_keys=missing_nodes,
        missing_relation_ids=missing_relations,
        dangling_relation_ids=dangling_relations,
        duplicate_node_keys=duplicate_nodes,
        duplicate_relation_ids=duplicate_relations,
    )


def build_knowledge_traversal(
    rows: Sequence[Mapping[str, Any]],
    *,
    max_nodes: int,
    path_limit: int,
) -> KnowledgeGraphTraversal:
    """Deduplicate bounded path rows into canonical graph records."""
    nodes: dict[str, GraphNodeRecord] = {}
    relations: dict[str, GraphEdgeRecord] = {}
    # row_limit_exceeded reports "more paths existed than we fetched"; node_cap_reached
    # controls when to stop accumulating. Keeping them separate matters because more rows
    # than path_limit is common precisely when the neighborhood is large enough to need
    # full node accumulation — collapsing them into one flag stopped the loop after the
    # first row (a single 2-node path) any time that happened, before max_nodes was ever
    # approached.
    row_limit_exceeded = len(rows) > path_limit
    node_cap_reached = False
    for row in rows[:path_limit]:
        for raw_node in row["path_nodes"]:
            node = KnowledgeGraphMapper.node(raw_node)
            nodes[node.node_key] = node
            if len(nodes) >= max_nodes:
                node_cap_reached = True
                break
        for raw_relation in row["path_relations"]:
            relation = KnowledgeGraphMapper.relation(raw_relation)
            relations[relation.relation_id] = relation
        if node_cap_reached:
            break
    valid_relations = tuple(
        relation
        for relation in relations.values()
        if relation.source_node_key in nodes and relation.target_node_key in nodes
    )
    return KnowledgeGraphTraversal(
        nodes=tuple(nodes.values()),
        relations=valid_relations,
        truncated=row_limit_exceeded or node_cap_reached,
    )
