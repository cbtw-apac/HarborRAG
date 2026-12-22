"""Shared constants and row access for the FalkorDB knowledge-graph modules."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.graph.falkordb.mapping import FalkorDBMapper
from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import HarborDeadlineExceeded
from harborrag_core.ingestion import GraphOwnershipScope, KnowledgeNodeKind
from harborrag_core.ports.indexing import require_graph_access
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.retrieval.graph import GraphDocumentAccess

NODE_LABELS = {
    KnowledgeNodeKind.TENANT: "Tenant",
    KnowledgeNodeKind.DATA_SOURCE: "DataSource",
    KnowledgeNodeKind.SOURCE_ENTITY: "SourceEntity",
    KnowledgeNodeKind.DOCUMENT_VERSION: "DocumentVersion",
    KnowledgeNodeKind.STRUCTURE: "Structure",
    KnowledgeNodeKind.CHUNK: "Chunk",
}
RELATION_IDENTIFIERS = {
    relation_type: FalkorDBMapper.safe_identifier(relation_type.value)
    for relation_type in RelationType
}
RELATIONSHIP_TYPES = tuple(sorted(set(RELATION_IDENTIFIERS.values())))
"""Every knowledge relationship type once, in a stable order."""

TENANT_OWNED = GraphOwnershipScope.TENANT.value
"""The ``ownership_scope`` writers store on a record that belongs to the tenant itself."""

PATH_LIMIT_FACTOR = 4
"""Paths read per requested node in a bounded traversal.

One path contributes several nodes and many paths revisit nodes already seen. Four paths
per requested node keeps the read wide enough to fill ``max_nodes`` after deduplication,
without unbounded fan-out.
"""


def path_limit_for(max_nodes: int) -> int:
    """Return how many paths to read to satisfy a node-bounded traversal."""
    return max_nodes * PATH_LIMIT_FACTOR


def access_predicate(variable: str) -> str:
    """Return the fixed Cypher ACL applied before ordering and limiting graph rows.

    An external stub is checked against the tenant, not its ``source_scope_id``: its key
    is scope-free, so that scope is just the declarer projected last, and checking it
    made the stub (and every link through it) flip with ingestion order. The stub holds
    only a provider id, and each link to it is still checked against its own declaring
    document. ``graph_visibility._record_authorized`` applies the same rule.

    A record the tenant itself owns belongs to no source and holds only the tenant's ID, so
    it is admitted to a caller who may read anything in the tenant. The links to the
    tenant's sources are owned by those sources and stay checked against them.

    When the readable documents are too many to list, ``$documents_by_source_scope``
    admits every document of the readable source scopes instead. That superset only
    bounds the read: the caller still checks each returned document's permissions. No
    parameter admits a record outside the allowlists.
    """
    return f"""(
        ({variable}.document_id IS NOT NULL
            AND {variable}.document_id IN $authorized_document_ids)
        OR ($documents_by_source_scope
            AND {variable}.document_id IS NOT NULL
            AND {variable}.source_scope_id IN $authorized_source_scope_ids)
        OR ({variable}.document_id IS NULL
            AND {variable}.external = true
            AND $tenant_visible)
        OR ({variable}.document_id IS NULL
            AND {variable}.source_scope_id IS NOT NULL
            AND coalesce({variable}.external, false) = false
            AND {variable}.source_scope_id IN $authorized_source_scope_ids)
        OR ({variable}.document_id IS NULL
            AND {variable}.source_scope_id IS NULL
            AND {variable}.ownership_scope = '{TENANT_OWNED}'
            AND $tenant_visible)
    )"""


def access_parameters(scope: GraphAccessScope | None) -> dict[str, Any]:
    """Return the parameters ``access_predicate`` reads, or refuse an unfiltered read.

    Every graph read builds these before its first statement, so a refused scope never
    reaches FalkorDB. An empty scope reads nothing.

    Args:
        scope: The documents and source scopes the caller may read.

    Returns:
        The allowlists as Cypher parameters, never inlined into a statement.

    Raises:
        HarborAccessFilterRequiredError: ``scope`` is missing or tenant-shared.
    """
    granted = require_graph_access(scope)
    return {
        "authorized_document_ids": list(granted.document_ids),
        "documents_by_source_scope": (
            granted.document_access == GraphDocumentAccess.BY_SOURCE_SCOPE
        ),
        "authorized_source_scope_ids": list(granted.source_scope_ids),
        "tenant_visible": granted.tenant_visible,
    }


async def read_rows(
    database: FalkorDBClient,
    statement: str,
    parameters: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Execute a read statement and decode it into plain row mappings."""
    return FalkorDBMapper.rows(await database.read(statement, parameters))


_QUERY_TIMEOUT_MESSAGE = "query timed out"
"""Text of the ``ResponseError`` FalkorDB raises when a read outlives its server TIMEOUT.

The exception type is redis's generic one, so this text is the only thing that tells a
too-expensive read apart from a malformed query.
"""


def is_query_timeout(error: Exception) -> bool:
    """Report whether FalkorDB stopped the statement because it outlived its time limit."""
    return _QUERY_TIMEOUT_MESSAGE in str(error).casefold()


async def read_retrieval_rows(
    database: FalkorDBClient,
    statement: str,
    parameters: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """``read_rows`` for interactive retrieval, with a server timeout made explicit.

    A timed-out traversal is the caller's bounds being too wide for the neighborhood,
    not a broken backend, and a reader tool can only say so if it can tell the two
    apart. Translating it here keeps the provider's error text inside the adapter, and
    only for retrieval: ingestion reads share ``read_rows`` but not this translation,
    because ingestion policy treats ``HarborDeadlineExceeded`` as transient and would
    start retrying reads whose failure classification has not changed.
    """
    try:
        return await read_rows(database, statement, parameters)
    except Exception as exc:
        if is_query_timeout(exc):
            raise HarborDeadlineExceeded("graph query timed out") from exc
        raise


async def relationship_types_matching(
    database: FalkorDBClient,
    predicate: str,
    parameters: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return the knowledge relationship types holding at least one matching ``relation``.

    An untyped ``()-[relation]->()`` pattern can use no relationship index, so it walks
    every edge in the graph -- once per document at ingestion, which makes a large
    source quadratic. Asking each type in one read lets every branch use that type's
    index, and the writes that follow touch only the types that hold something.
    """
    branches = [
        f"MATCH ()-[relation:{identifier}]->() WHERE {predicate} "
        f"RETURN '{identifier}' AS relationship_type, count(relation) AS relations"
        for identifier in RELATIONSHIP_TYPES
    ]
    rows = await read_rows(database, "\nUNION ALL\n".join(branches), parameters)
    return tuple(sorted(str(row["relationship_type"]) for row in rows if int(row["relations"]) > 0))
