"""Idempotent schema provisioning for the FalkorDB knowledge graph.

Every node property a query filters on gets an index, the tenant, project and source
labels included.
"""

from __future__ import annotations

import re

from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import (
    RELATIONSHIP_TYPES,
)
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS

_INDEXED_PROPERTIES = (
    "tenant_id",
    "node_key",
    "logical_id",
    "title_key",
    "graph_schema_version",
    "entity_type",
    "node_kind",
    "ownership_scope",
    "source_scope_id",
    "document_id",
    "document_version_id",
    *LABEL_PAYLOAD_KEYS,
)
"""Node properties the queries filter on, each indexed.

``tenant_id`` leads because every read, delete and count scopes by it. ``node_kind`` is
indexed so health and admin queries can select one kind by property as well as by its
label. ``owner_id`` is left out: it duplicates ``tenant_id`` and no query reads it.
"""

_INDEXED_RELATION_PROPERTIES = ("tenant_id", "relation_id", "document_version_id")
"""Relationship properties indexed per relationship type.

``tenant_id`` covers the filter every relationship query applies. It selects nothing in a
graph that holds one tenant, so the per-document lookups (verify by ``relation_id``,
retract and clean up by ``document_version_id``) need their own indexes, or each one
walks every edge of its type.
"""

_NODE_CONSTRAINT_PROPERTIES = ("node_key", "graph_schema_version", "tenant_id")
"""The node uniqueness constraint, the same triple as the node merge identity.

``node_key`` alone would contradict the tenant merge key and reject a later schema
version that writes the same key.
"""

_LEGACY_NODE_CONSTRAINT_PROPERTIES = ("node_key",)
"""The pre-tenancy constraint on ``node_key`` alone, which provisioning drops.

Left in place, it rejects the second tenant of a shared ``node_key``, which is the write
the tenant merge key exists to allow.
"""

_ALREADY_EXISTS = re.compile(r"already[\s_-]*(exists|indexed)", re.IGNORECASE)
"""Matches FalkorDB's answer to idempotent DDL: "already indexed" or "already exists".

"already" is anchored to the word that follows, because a bare "exist" also matches
"index does not exist", a real failure that must propagate. The separator stays loose
("already-exists", "AlreadyExists") so a provider rewording cannot turn a re-provision
into a startup failure.
"""

_DOES_NOT_EXIST = re.compile(
    r"(does[\s_-]*not[\s_-]*exist|not[\s_-]*found|no[\s_-]*such)", re.IGNORECASE
)
"""Matches a drop of a schema object that was never created, which counts as success.

That is the steady state after the first migration. It stays separate from
``_ALREADY_EXISTS``, which must never treat "does not exist" as benign.
"""


def is_already_exists_error(error: Exception) -> bool:
    """Report whether an error means the schema object was already provisioned."""
    return bool(_ALREADY_EXISTS.search(str(error)))


def is_missing_schema_object_error(error: Exception) -> bool:
    """Report whether an error means the schema object was already absent."""
    return bool(_DOES_NOT_EXIST.search(str(error)))


async def provision_graph(database: FalkorDBClient) -> None:
    """Create exact indexes and the native tenant-scoped uniqueness constraint.

    The legacy ``node_key`` constraint is dropped before the tenant constraint is created,
    never the other way round. The tenant-keyed MERGE is already live when this runs, so a
    create that raised for any reason other than "already exists" would otherwise leave
    the legacy constraint rejecting the second tenant of a shared ``node_key``.
    """
    for property_name in _INDEXED_PROPERTIES:
        await _create_index(database, property_name)
    for relationship_type in RELATIONSHIP_TYPES:
        for property_name in _INDEXED_RELATION_PROPERTIES:
            await _create_relation_index(database, relationship_type, property_name)
    await database.write(
        "MATCH (node:KnowledgeNode) "
        "WHERE node.title_key IS NULL AND node.title IS NOT NULL "
        "SET node.title_key = toLower(node.title)",
        {},
    )
    try:
        await database.drop_unique_node_constraint(
            label="KnowledgeNode",
            properties=_LEGACY_NODE_CONSTRAINT_PROPERTIES,
        )
    except Exception as exc:
        if not is_missing_schema_object_error(exc):
            raise
    try:
        await database.create_unique_node_constraint(
            label="KnowledgeNode",
            properties=_NODE_CONSTRAINT_PROPERTIES,
        )
    except Exception as exc:
        if not is_already_exists_error(exc):
            raise


async def _create_index(database: FalkorDBClient, property_name: str) -> None:
    try:
        await database.write(
            f"CREATE INDEX FOR (node:KnowledgeNode) ON (node.{property_name})",
            {},
        )
    except Exception as exc:
        if not is_already_exists_error(exc):
            raise


async def _create_relation_index(
    database: FalkorDBClient,
    relationship_type: str,
    property_name: str,
) -> None:
    try:
        await database.write(
            f"CREATE INDEX FOR ()-[relation:{relationship_type}]-() ON (relation.{property_name})",
            {},
        )
    except Exception as exc:
        if not is_already_exists_error(exc):
            raise
