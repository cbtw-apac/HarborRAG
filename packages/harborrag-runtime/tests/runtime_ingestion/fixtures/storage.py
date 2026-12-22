"""In-memory storage fakes shared by ingestion tests."""

from __future__ import annotations

from harborrag_core.ingestion import GraphProjectionVerification
from harborrag_core.schemas.vector import VectorIndexScanPage
from harborrag_core.testing.graph_fakes import labelled_write


class InMemoryVectorRepository:
    """Vector index double that keeps records per collection in a dict."""

    def __init__(self) -> None:
        self.points: dict[str, dict[str, object]] = {}

    async def ensure_index(self, spec, *, context) -> None:
        """Create the collection if it does not exist yet."""
        del context
        self.points.setdefault(spec.index_name, {})

    async def upsert_records(self, collection, points, *, context) -> None:
        """Insert or replace records by ID."""
        del context
        self.points.setdefault(collection, {}).update((point.id, point) for point in points)

    async def get_records(self, collection, ids, *, context):
        """Return the stored records among ``ids``."""
        del context
        values = self.points.get(collection, {})
        return [values[point_id] for point_id in ids if point_id in values]

    async def delete_records(self, collection, ids, *, context) -> None:
        """Delete records by ID."""
        del context
        for point_id in ids:
            self.points.get(collection, {}).pop(point_id, None)

    async def scan_records(self, collection, *, limit, cursor, filters=None, context):
        """Page through the filtered versions' records, ``should`` read as ``NOT_EQUALS``."""
        del context
        records = list(self.points.get(collection, {}).values())
        if filters is not None:
            versions = set(filters.must[0].value)
            records = [
                record
                for record in records
                if record.payload.get("document_version_id") in versions
                and (
                    not filters.should
                    or any(
                        record.payload.get(condition.field) != condition.value
                        for condition in filters.should
                    )
                )
            ]
        start = int(cursor or 0)
        end = min(len(records), start + limit)
        return VectorIndexScanPage(
            records=records[start:end],
            next_cursor=str(end) if end < len(records) else None,
        )


class InMemoryKnowledgeGraph:
    """Knowledge graph double that keeps every record with the labels rule GL gives it.

    ``labels_by_key`` holds the label properties of each stored node and relation, and
    ``write_labels`` the writer's labels of every write, in call order. A placeholder
    never replaces a concrete node or that node's labels.
    """

    def __init__(self) -> None:
        self.nodes = {}
        self.relations = {}
        self.labels_by_key = {}
        self.write_labels = []
        self.write_batches = []
        self.retracted_relations = []
        self.fail_writes = False

    async def write_projection(self, nodes, relations, *, labels, context) -> None:
        """Store the records and their labels once every record could be labelled."""
        if self.fail_writes:
            raise ConnectionError("graph unavailable")
        write = labelled_write(self.nodes, nodes, relations, labels=labels, context=context)
        self.write_labels.append(labels)
        self.write_batches.append((tuple(nodes), tuple(relations)))
        self.nodes.update((node.node_key, node) for node in write.nodes)
        self.relations.update((relation.relation_id, relation) for relation in relations)
        self.labels_by_key.update(write.labels_by_key)

    async def verify_projection(
        self,
        nodes,
        relations,
        *,
        context,
    ) -> GraphProjectionVerification:
        """Report which of the records are missing from the store."""
        del context
        expected_nodes = {node.node_key for node in nodes}
        expected_relations = {relation.relation_id for relation in relations}
        actual_nodes = expected_nodes & self.nodes.keys()
        actual_relations = expected_relations & self.relations.keys()
        missing_nodes = tuple(sorted(expected_nodes - actual_nodes))
        missing_relations = tuple(sorted(expected_relations - actual_relations))
        return GraphProjectionVerification(
            valid=not any((missing_nodes, missing_relations)),
            expected_node_count=len(nodes),
            actual_node_count=len(actual_nodes),
            expected_relation_count=len(relations),
            actual_relation_count=len(actual_relations),
            missing_node_keys=missing_nodes,
            missing_relation_ids=missing_relations,
        )

    async def delete_relations(self, relations, *, context) -> None:
        """Record the retraction, then delete the relations by ID."""
        del context
        # Recorded, not just applied: repair writes the resolved projection immediately
        # after, so an over-broad retraction of an edge it is about to rewrite leaves no
        # trace in the final graph. What was asked for is the only place it shows.
        self.retracted_relations.extend(relations)
        retracted = {relation.relation_id for relation in relations}
        self.relations = {
            key: relation for key, relation in self.relations.items() if key not in retracted
        }
        # Relations only, exactly like the real repository: the far end left edgeless is
        # not deleted here, because testing its degree would race a concurrent projection
        # that has staged the same placeholder but not yet written its relation.

    async def delete_version(
        self,
        document_version_id,
        *,
        context,
    ) -> None:
        """Delete the version's nodes and relations and every relation touching them."""
        del context
        removed_node_keys = {
            key
            for key, node in self.nodes.items()
            if str(node.document_version_id) == document_version_id
        }
        self.nodes = {key: node for key, node in self.nodes.items() if key not in removed_node_keys}
        self.relations = {
            key: relation
            for key, relation in self.relations.items()
            if str(relation.document_version_id) != document_version_id
            and relation.source_node_key not in removed_node_keys
            and relation.target_node_key not in removed_node_keys
        }

    async def delete_source_scope(self, source_scope_id, *, context) -> None:
        """Delete the scope's relations and nodes, keeping shared external stubs."""
        del context
        removed = {
            key
            for key, node in self.nodes.items()
            if str(node.source_scope_id) == source_scope_id
            and node.attributes.get("external") is not True
        }
        self.nodes = {key: node for key, node in self.nodes.items() if key not in removed}
        self.relations = {
            key: relation
            for key, relation in self.relations.items()
            if str(relation.source_scope_id) != source_scope_id
            and removed.isdisjoint({relation.source_node_key, relation.target_node_key})
        }

    async def replace_source_relations(
        self, document_version_id, nodes, relations, *, labels, context
    ) -> None:
        """Write the new links with their labels, then retract the version's other links."""
        await self.write_projection(nodes, relations, labels=labels, context=context)
        retained = {relation.relation_id for relation in relations}
        obsolete = tuple(
            relation
            for relation in self.relations.values()
            if str(relation.document_version_id) == document_version_id
            and relation.attributes.get("source_relation") is True
            and relation.relation_id not in retained
        )
        await self.delete_relations(obsolete, context=context)

    async def prune_external_stubs(self, *, context, grace_seconds=3600) -> int:
        """Delete external stubs nothing references and return how many."""
        del grace_seconds
        referenced = {
            key
            for relation in self.relations.values()
            for key in (relation.source_node_key, relation.target_node_key)
        }
        stale = [
            key
            for key, node in self.nodes.items()
            if node.attributes.get("external") is True and key not in referenced
        ]
        for key in stale:
            del self.nodes[key]
        return len(stale)

    async def retire_legacy_source_relations(
        self, source_scope_id, nodes, relations, *, context
    ) -> None:
        """Retract the scope's legacy relations once the rebuilt records are all present."""
        verification = await self.verify_projection(nodes, relations, context=context)
        if not verification.valid:
            raise ValueError("rebuilt source manifests failed verification")
        obsolete = tuple(
            relation
            for relation in self.relations.values()
            if relation.owner_id == context.tenant_id
            and relation.source_scope_id == source_scope_id
            and relation.ownership_scope.value == "SOURCE_SCOPE"
            and relation.relation_type.value != "has_data_source"
        )
        await self.delete_relations(obsolete, context=context)
